import ctypes
import gc
import io
import json
import os
import select
import shutil
import socket
import subprocess
import threading
import time
import weakref
from functools import lru_cache

import cairo
import gi
from PIL import Image, ImageOps

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
gi.require_version("Gst", "1.0")
from gi.repository import GtkLayerShell
from gi.repository import Gdk, Gio, GLib, Gst, Gtk

from materialyoucolor.dynamiccolor.material_dynamic_colors import MaterialDynamicColors as MDC
from materialyoucolor.hct import Hct
from materialyoucolor.palettes.tonal_palette import TonalPalette
from materialyoucolor.quantize.celebi import QuantizeCelebi
from materialyoucolor.scheme.scheme_expressive import SchemeExpressive
from materialyoucolor.score.score import Score

Gst.init(None)
Image.MAX_IMAGE_PIXELS = None


__all__ = ["start", "stop", "set_image", "clear", "query", "pause", "resume",
           "configure", "thumbnail", "apply_colors", "set_reloader",
           "set_colors_callback", "CURRENT", "CSS_OUT", "HYPR_OUT"]


IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".webp")
VIDEO_EXTS = (".mp4",)
SUPPORTED_EXTS = IMAGE_EXTS + VIDEO_EXTS

MAX_VIDEO_FPS = 60
VIDEO_BACKEND = "appsink"

_STATE_DIR = os.path.expanduser("~/.cache/vidgex-shell")
_STATE_FILE = os.path.join(_STATE_DIR, "switch-state.json")
_LEGACY_DIR = os.path.join(_STATE_DIR, "switch-anim")

_RELOAD_DELAY_MS = 900   # пауза перед пересозданием слоёв после смены геометрии

_HOME = GLib.get_home_dir()
_CFG = _HOME + "/.config/hypr/Vidgex-Shell/services/Colors/"
CSS_OUT = _CFG + "colors.css"
HYPR_OUT = _CFG + "colors.lua"
CURRENT = _HOME + "/.current.wall"

_STARTED = False
_AUTO_PAUSE = True
_USER_PAUSED = False
_FALLBACK = None
_OUTS = {}
_DISPLAY_IDS = []
_RELOAD_ID = 0
_TRIM_ID = 0

_libc = ctypes.CDLL("libc.so.6")
_libc.mallopt(-8, 2)
_libc.mallopt(-3, 256 * 1024)
_libc.mallopt(-1, 1024 * 1024)


def _do_trim():
    global _TRIM_ID
    _TRIM_ID = 0
    gc.collect()
    _libc.malloc_trim(0)
    return False


def _schedule_trim():
    global _TRIM_ID
    if _TRIM_ID:
        GLib.source_remove(_TRIM_ID)
    _TRIM_ID = GLib.timeout_add(700, _do_trim)


_SEM = threading.BoundedSemaphore(2)


def _spawn(fn, *args):
    def run():
        with _SEM:
            fn(*args)

    threading.Thread(target=run, daemon=True, name="switch-job").start()


_GRAVE = []


def _unbury():
    if _GRAVE:
        _GRAVE.pop(0)
    return False


def _bury(*objs):
    _GRAVE.append(objs)
    GLib.timeout_add(1500, _unbury)


def _mk(factory, **props):
    el = Gst.ElementFactory.make(factory, None)
    for k, v in props.items():
        # «async_» (имя, занятое ключевым словом Python) → свойство «async»
        el.set_property(k.rstrip("_").replace("_", "-"), v)
    return el


def _rgb(s):
    s = str(s or "000000").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    v = int(s[:6], 16)
    return ((v >> 16) & 255, (v >> 8) & 255, v & 255)


def _hex(rgb):
    return "%02x%02x%02x" % tuple(rgb)


def _ext(path):
    return os.path.splitext(str(path))[1].lower()


def _is_video(path):
    return _ext(path) in VIDEO_EXTS


def _usable(path):
    return bool(path) and _ext(path) in SUPPORTED_EXTS and os.path.isfile(path)


# Переход один: плавное растворение. «none»/«simple» — мгновенная смена.
_KINDS = {"none": "none", "simple": "none", "fade": "fade"}


class _Spec:
    __slots__ = ("path", "kind", "duration", "resize", "rgb")

    def __init__(self, path, kind, duration, resize, fill):
        self.path = path
        self.kind = _KINDS.get(str(kind).lower(), "fade")
        self.duration = min(10.0, max(0.0, float(duration)))
        self.resize = resize if resize in ("crop", "fit", "stretch") else "crop"
        self.rgb = _rgb(fill)


def _geom(mon):
    g = mon.get_geometry()
    return (g.width, g.height, int(mon.get_scale_factor() or 1))


class _Pic:
    __slots__ = ("surf", "w", "h", "__weakref__")

    def __init__(self, surf, w, h):
        self.surf = surf
        self.w = w
        self.h = h


_PICS = weakref.WeakValueDictionary()
_PICS_LOCK = threading.Lock()


def _surface(data, w, h):
    surf = cairo.ImageSurface(cairo.FORMAT_RGB24, w, h)
    surf.flush()
    surf.get_data()[:len(data)] = data
    surf.mark_dirty()
    return surf


def _fill(ctx, rgb):
    ctx.set_source_rgb(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)
    ctx.paint()


def _paint_pic(ctx, pic, lw, lh, alpha=1.0):
    ctx.save()
    if pic.w != lw or pic.h != lh:
        ctx.scale(lw / pic.w, lh / pic.h)
    ctx.set_source_surface(pic.surf, 0, 0)
    if alpha >= 1.0:
        ctx.paint()
    else:
        ctx.paint_with_alpha(alpha)
    ctx.restore()


def _resize(im, size, box=None):
    return im.resize(size, Image.Resampling.LANCZOS, box=box, reducing_gap=2.0)


def _compose(im, w, h, mode, rgb):
    if im.mode not in ("RGB", "RGBA"):
        alpha = im.mode in ("LA", "PA") or "transparency" in im.info
        im = im.convert("RGBA" if alpha else "RGB")
    iw, ih = im.size
    ox = oy = 0
    if mode == "stretch":
        res = _resize(im, (w, h))
    elif mode == "fit":
        s = min(w / iw, h / ih)
        nw, nh = max(1, round(iw * s)), max(1, round(ih * s))
        res = _resize(im, (nw, nh))
        ox, oy = (w - nw) // 2, (h - nh) // 2
    else:
        s = max(w / iw, h / ih)
        bw, bh = w / s, h / s
        x0 = max(0.0, (iw - bw) / 2)
        y0 = max(0.0, (ih - bh) / 2)
        res = _resize(im, (w, h), (x0, y0, min(float(iw), x0 + bw), min(float(ih), y0 + bh)))
    if res.size == (w, h) and res.mode == "RGB":
        canvas = res
    else:
        canvas = Image.new("RGB", (w, h), tuple(rgb))
        canvas.paste(res, (ox, oy), res if res.mode == "RGBA" else None)
    return _Pic(_surface(canvas.tobytes("raw", "BGRX"), w, h), w, h)


def _load_image(path, w, h, mode, rgb):
    im = Image.open(path)
    if im.format == "JPEG":
        rotated = im.getexif().get(274, 1) in (5, 6, 7, 8)
        im.draft("RGB", (h, w) if rotated else (w, h))
    return _compose(ImageOps.exif_transpose(im), w, h, mode, rgb)


def _is_non_video_caps(caps):
    return caps.get_structure(0).get_name().startswith(("audio/", "text/", "subpicture/"))


def _discard(pipe, pad):
    fs = _mk("fakesink", sync=False, async_=False)
    pipe.add(fs)
    fs.sync_state_with_parent()
    pad.link(fs.get_static_pad("sink"))


def _video_frame(path, bw, bh):
    pipe = Gst.Pipeline.new("switch-grab")
    src = _mk("filesrc", location=path)
    dec = _mk("decodebin")
    conv = _mk("videoconvert")
    scl = _mk("videoscale")
    cf = _mk("capsfilter", caps=Gst.Caps.from_string(
        f"video/x-raw,format=RGB,width=[1,{bw}],height=[1,{bh}]"))
    sink = _mk("appsink", sync=False, max_buffers=1)
    for e in (src, dec, conv, scl, cf, sink):
        pipe.add(e)
    src.link(dec)
    Gst.Element.link_many(conv, scl, cf, sink)

    def on_pad(_d, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        sp = conv.get_static_pad("sink")
        if caps.get_structure(0).get_name().startswith("video/") and not sp.is_linked():
            pad.link(sp)
        else:
            _discard(pipe, pad)

    dec.connect("pad-added", on_pad)
    dec.connect("autoplug-continue", lambda _d, _p, caps: not _is_non_video_caps(caps))

    pipe.set_state(Gst.State.PAUSED)
    bus = pipe.get_bus()
    smp = None
    t_end = time.monotonic() + 8.0
    while smp is None and time.monotonic() < t_end:
        smp = sink.emit("try-pull-preroll", 200 * Gst.MSECOND)
        if smp is None and bus.pop_filtered(Gst.MessageType.ERROR) is not None:
            break
    frame = None
    if smp is not None:
        st = smp.get_caps().get_structure(0)
        fw, fh = st.get_int("width")[1], st.get_int("height")[1]
        ok, mi = smp.get_buffer().map(Gst.MapFlags.READ)
        if ok:
            data = bytes(mi.data)
            smp.get_buffer().unmap(mi)
            frame = (data, fw, fh, len(data) // fh)
    pipe.set_state(Gst.State.NULL)
    return frame


def _load_pic(path, w, h, mode, rgb, half=True):
    if not _is_video(path):
        return _load_image(path, w, h, mode, rgb)
    bw, bh = (max(2, w // 2), max(2, h // 2)) if half else (w, h)
    fr = _video_frame(path, bw, bh)
    if fr is None:
        return None
    data, fw, fh, stride = fr
    im = Image.frombuffer("RGB", (fw, fh), data, "raw", "RGB", stride, 1)
    return _compose(im, bw, bh, mode, rgb)


def _crop_box(vw, vh, W, H):
    left = right = top = bottom = 0
    if vw * H > vh * W:
        nw = max(2, int(round(vh * W / H)) & ~1)
        left = max(0, ((vw - nw) // 2) & ~1)
        right = max(0, vw - nw - left)
    else:
        nh = max(2, int(round(vw * H / W)) & ~1)
        top = max(0, ((vh - nh) // 2) & ~1)
        bottom = max(0, vh - nh - top)
    if not (left or right or top or bottom):
        return None
    return left, right, top, bottom


def _crop_els(vw, vh, W, H):
    box = _crop_box(vw, vh, W, H)
    if not box:
        return []
    return [_mk("videocrop", left=box[0], right=box[1], top=box[2], bottom=box[3])]


class _Player:
    def __init__(self, out, path):
        self.out = out
        self.path = path
        self.revealed = self.paused = self.got_frame = self.has_frame = self.seeked = False
        self._vlinked = False
        self._wd = 0
        self.pipe = Gst.Pipeline.new("switch")
        src = _mk("filesrc", location=path)
        dec = _mk("decodebin")
        self.pipe.add(src)
        self.pipe.add(dec)
        src.link(dec)
        dec.connect("autoplug-continue", lambda _d, _p, caps: not _is_non_video_caps(caps))
        dec.connect("pad-added", self._on_pad)
        dec.connect("deep-element-added", self._on_deep)
        self.bus = self.pipe.get_bus()
        self.bus.add_signal_watch()
        self._bus_ids = [self.bus.connect(sig, cb) for sig, cb in (
            ("message::error", self._on_error),
            ("message::async-done", self._on_async_done),
            ("message::segment-done", self._on_segment_done),
            ("message::eos", self._on_eos))]

    def _on_deep(self, _dbin, _sub, el):
        f = el.get_factory()
        if f is not None and f.get_name().startswith("avdec_") and el.find_property("max-threads"):
            el.set_property("max-threads", 2)

    def _on_pad(self, _dbin, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        st = caps.get_structure(0)
        if not st.get_name().startswith("video/") or self._vlinked:
            _discard(self.pipe, pad)
            return
        self._vlinked = True
        vw, vh = st.get_int("width")[1], st.get_int("height")[1]
        ok, num, den = st.get_fraction("framerate")
        els = []
        if ok and den and num / den > MAX_VIDEO_FPS + 0.5:
            els.append(_mk("videorate", drop_only=True))
            els.append(_mk("capsfilter", caps=Gst.Caps.from_string(
                f"video/x-raw(ANY),framerate={int(MAX_VIDEO_FPS)}/1")))
        els += self._chain(vw, vh)
        for e in els:
            if e.get_parent() is None:
                self.pipe.add(e)
        for e in els:
            e.sync_state_with_parent()
        Gst.Element.link_many(*els)
        els[-1].get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._probe)
        pad.link(els[0].get_static_pad("sink"))

    def _probe(self, _pad, _info):
        self.got_frame = True
        return Gst.PadProbeReturn.REMOVE

    def start(self):
        self.pipe.set_state(Gst.State.PAUSED)
        self._wd = GLib.timeout_add(4000, self._watchdog)

    def _watchdog(self):
        self._wd = 0
        if not self.got_frame:
            self.out.player_failed(self)
        return False

    def _fail_idle(self):
        self.out.player_failed(self)
        return False

    def _on_error(self, _bus, _msg):
        GLib.idle_add(self._fail_idle)

    def _on_async_done(self, _bus, _msg):
        if not self.seeked:
            self.seeked = True
            self._seek(True)

    def _on_segment_done(self, _bus, _msg):
        self._seek(False)

    def _on_eos(self, _bus, _msg):
        self._seek(True)

    def _seek(self, flush):
        flags = Gst.SeekFlags.SEGMENT | (Gst.SeekFlags.FLUSH if flush else 0)
        self.pipe.seek(1.0, Gst.Format.TIME, flags, Gst.SeekType.SET, 0, Gst.SeekType.NONE, 0)

    def _apply(self):
        self.pipe.set_state(Gst.State.PAUSED if self.paused else Gst.State.PLAYING)

    def set_paused(self, flag):
        self.paused = bool(flag)
        if self.revealed:
            self._apply()

    def reveal(self):
        if self.revealed:
            return
        self.revealed = True
        self._on_reveal()
        self._apply()

    def _on_reveal(self):
        pass

    def _before_stop(self):
        pass

    def paint(self, ctx, lw, lh):
        pass

    def stop(self):
        pipe = self.pipe
        if pipe is None:
            return
        self.pipe = None
        if self._wd:
            GLib.source_remove(self._wd)
            self._wd = 0
        for i in self._bus_ids:
            self.bus.disconnect(i)
        self.bus.remove_signal_watch()
        self._bus_ids = []
        self.bus = None
        self._before_stop()
        pipe.set_state(Gst.State.NULL)
        self._cleanup(pipe)


class _WlVideo(_Player):
    def __init__(self, out, path):
        super().__init__(out, path)
        self.sink = _mk("gtkwaylandsink")
        self.widget = w = self.sink.get_property("widget")
        self.pipe.add(self.sink)
        w.set_halign(Gtk.Align.START)
        w.set_valign(Gtk.Align.START)
        w.set_size_request(2, 2)
        out.overlay.add_overlay(w)
        out.overlay.set_overlay_pass_through(w, True)
        w.show()

    def _chain(self, vw, vh):
        els = _crop_els(vw, vh, self.out.pw, self.out.ph) if self.out.mode == "crop" else []
        return els + [_mk("videoconvert"), self.sink]

    def _on_reveal(self):
        w = self.widget
        w.set_size_request(-1, -1)
        w.set_halign(Gtk.Align.FILL)
        w.set_valign(Gtk.Align.FILL)

    def _before_stop(self):
        self.widget.hide()

    def _cleanup(self, pipe):
        w, sink = self.widget, self.sink
        self.widget = self.sink = None
        self.out.overlay.remove(w)
        _bury(pipe, sink, w)


class _SinkVideo(_Player):
    def __init__(self, out, path):
        super().__init__(out, path)
        self.ring = None
        self.idx = 0
        self.tw = self.th = 2
        self._pending = False

    def _chain(self, vw, vh):
        W, H = self.out.pw, self.out.ph
        mode = self.out.mode
        els = []
        if mode == "crop":
            els = _crop_els(vw, vh, W, H)
            tw, th = W, H
        elif mode == "fit":
            s = min(W / max(1, vw), H / max(1, vh))
            tw, th = round(vw * s), round(vh * s)
        else:
            tw, th = W, H
        self.tw, self.th = max(2, tw & ~1), max(2, th & ~1)
        els.append(_mk("videoscale"))
        els.append(_mk("videoconvert"))
        els.append(_mk("capsfilter", caps=Gst.Caps.from_string(
            f"video/x-raw,format=BGRx,width={self.tw},height={self.th},pixel-aspect-ratio=1/1")))
        sink = _mk("appsink", emit_signals=True, sync=True, max_buffers=1, drop=True)
        sink.connect("new-sample", self._on_sample)
        els.append(sink)
        return els

    def _on_sample(self, sink):
        if self.pipe is None:
            return Gst.FlowReturn.OK
        smp = sink.emit("pull-sample")
        if smp is None:
            return Gst.FlowReturn.OK
        buf = smp.get_buffer()
        ok, mi = buf.map(Gst.MapFlags.READ)
        if ok:
            if mi.size == self.tw * self.th * 4:
                if self.ring is None:
                    self.ring = [cairo.ImageSurface(cairo.FORMAT_RGB24, self.tw, self.th)
                                 for _ in range(3)]
                i = (self.idx + 1) % 3
                surf = self.ring[i]
                surf.flush()
                surf.get_data()[:mi.size] = mi.data[:mi.size]
                surf.mark_dirty()
                self.idx = i
                self.has_frame = True
                if not self._pending:
                    self._pending = True
                    GLib.idle_add(self._redraw)
            buf.unmap(mi)
        return Gst.FlowReturn.OK

    def _redraw(self):
        self._pending = False
        self.out.area.queue_draw()
        return False

    def paint(self, ctx, lw, lh):
        if self.ring is None or not self.has_frame:
            return
        s = self.out.scale
        ctx.save()
        ctx.scale(1.0 / s, 1.0 / s)
        ctx.set_source_surface(self.ring[self.idx],
                               (self.out.pw - self.tw) // 2,
                               (self.out.ph - self.th) // 2)
        ctx.paint()
        ctx.restore()

    def _cleanup(self, pipe):
        self.has_frame = False
        self.ring = None
        _bury(pipe)


def _wl_ok():
    return ("Wayland" in type(Gdk.Display.get_default()).__name__
            and Gst.ElementFactory.find("gtkwaylandsink") is not None)


class _Trans:
    """Плавное растворение: поверх старой картинки проявляется новая."""
    __slots__ = ("old", "new", "dur", "t0", "e")

    def __init__(self, old, new, spec):
        self.old = old
        self.new = new
        self.dur = spec.duration
        self.t0 = None
        self.e = 0.0


class _Output:
    def __init__(self, mon):
        self.mon = mon
        g = mon.get_geometry()
        self.geom = _geom(mon)
        self.scale = max(1, self.geom[2])
        self.pw, self.ph = g.width * self.scale, g.height * self.scale
        self.model = mon.get_model() or mon.get_manufacturer() or "monitor"
        self.alive = True
        self.gen = 0
        self.want = None
        self.path = None
        self.mode = "crop"
        self.rgb = (0, 0, 0)
        self.cur = None
        self.trans = None
        self.tick_id = 0
        self.player = None
        self.auto_paused = False

        win = Gtk.Window()
        win.set_title("switch")
        win.set_decorated(False)
        win.set_app_paintable(True)
        win.set_accept_focus(False)
        win.set_default_size(g.width, g.height)
        if GtkLayerShell.is_supported():
            GtkLayerShell.init_for_window(win)
            GtkLayerShell.set_namespace(win, "switch")
            GtkLayerShell.set_layer(win, GtkLayerShell.Layer.BACKGROUND)
            GtkLayerShell.set_monitor(win, mon)
            for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                         GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
                GtkLayerShell.set_anchor(win, edge, True)
            GtkLayerShell.set_exclusive_zone(win, -1)
            GtkLayerShell.set_keyboard_mode(win, GtkLayerShell.KeyboardMode.NONE)
        else:
            win.set_type_hint(Gdk.WindowTypeHint.DESKTOP)
            win.move(g.x, g.y)
            win.set_keep_below(True)
            win.stick()
            win.set_skip_taskbar_hint(True)
        self.win = win
        self.overlay = Gtk.Overlay()
        self.area = Gtk.DrawingArea()
        self.overlay.add(self.area)
        win.add(self.overlay)
        self.area.connect("draw", self._on_draw)
        win.show_all()
        win.get_window().input_shape_combine_region(cairo.Region(), 0, 0)
        self._hids = [mon.connect(sig, lambda *_: _queue_reload())
                      for sig in ("notify::geometry", "notify::scale-factor")]

    def make_key(self, spec):
        if not os.path.isfile(spec.path):
            return None
        st = os.stat(spec.path)
        return (spec.path, st.st_mtime_ns, st.st_size, self.pw, self.ph, spec.resize, spec.rgb)

    def set_solid(self, rgb):
        self._cancel_trans()
        self._drop_player()
        self.gen += 1
        self.rgb = tuple(rgb)
        self.want = ("solid", self.rgb)
        self.cur = None
        self.path = None
        self.area.queue_draw()
        _schedule_trim()

    def update_pause(self):
        if self.player is not None:
            self.player.set_paused(_USER_PAUSED or self.auto_paused)

    def show(self, pic, spec):
        self._cancel_trans()
        old = self.cur
        self._drop_player()
        self.path = spec.path
        self.mode = spec.resize
        self.rgb = spec.rgb
        if (old is not None and spec.kind != "none" and spec.duration > 0
                and self.win.get_mapped()):
            self.trans = _Trans(old, pic, spec)
            self.tick_id = self.area.add_tick_callback(self._tick)
        else:
            self.cur = pic
            self.area.queue_draw()
        if _is_video(spec.path):
            self._start_player()
        if self.trans is None:
            self._settled()

    def _settled(self):
        if self.player is not None:
            self.player.reveal()
        _sync_watch()
        _schedule_trim()

    def _tick(self, widget, clock):
        tr = self.trans
        if tr is None:
            self.tick_id = 0
            return False
        now = clock.get_frame_time()
        if tr.t0 is None:
            tr.t0 = now
        p = (now - tr.t0) / (tr.dur * 1e6)
        if p >= 1.0:
            self.tick_id = 0
            self.cur = tr.new
            self.trans = None
            widget.queue_draw()
            self._settled()
            return False
        tr.e = p * p * (3.0 - 2.0 * p)
        widget.queue_draw()
        return True

    def _cancel_trans(self):
        if self.tick_id:
            self.area.remove_tick_callback(self.tick_id)
            self.tick_id = 0
        tr = self.trans
        if tr is not None:
            self.cur = tr.new if tr.e >= 0.5 else tr.old
            self.trans = None

    def _make_player(self):
        wl = VIDEO_BACKEND == "wayland" or (VIDEO_BACKEND == "auto" and self.mode != "stretch")
        if wl and _wl_ok():
            return _WlVideo(self, self.path)
        return _SinkVideo(self, self.path)

    def _start_player(self):
        self.player = self._make_player()
        self.player.start()
        self.update_pause()

    def _drop_player(self):
        p = self.player
        self.player = None
        if p is not None:
            p.stop()
        _sync_watch()
        _schedule_trim()

    def player_failed(self, p):
        if p is not self.player:
            return
        revealed = p.revealed
        wl = isinstance(p, _WlVideo)
        self.player = None
        p.stop()
        if wl and self.alive:
            self.player = np = _SinkVideo(self, self.path)
            np.start()
            self.update_pause()
            if revealed:
                np.reveal()
        self.area.queue_draw()
        _sync_watch()
        _schedule_trim()

    def _paint_main(self, ctx, lw, lh):
        p = self.player
        if p is not None and p.has_frame:
            if self.mode == "fit":
                _fill(ctx, self.rgb)
            p.paint(ctx, lw, lh)
        elif self.cur is not None:
            _paint_pic(ctx, self.cur, lw, lh)
        else:
            _fill(ctx, self.rgb)

    def _on_draw(self, area, ctx):
        lw, lh = area.get_allocated_width(), area.get_allocated_height()
        if lw <= 0 or lh <= 0:
            return False
        tr = self.trans
        if tr is None:
            self._paint_main(ctx, lw, lh)
            return False
        # растворение: старая картинка (или заливка) + новая с прозрачностью e
        if tr.old is not None:
            _paint_pic(ctx, tr.old, lw, lh)
        else:
            _fill(ctx, self.rgb)
        if tr.e > 0.0:
            _paint_pic(ctx, tr.new, lw, lh, tr.e)
        return False

    def destroy(self):
        self.alive = False
        self.gen += 1
        self._cancel_trans()
        self._drop_player()
        for hid in self._hids:
            self.mon.disconnect(hid)
        self._hids = []
        self.cur = None
        self.win.destroy()


_EV = {b"workspace", b"workspacev2", b"focusedmon", b"focusedmonv2", b"fullscreen",
       b"openwindow", b"closewindow", b"movewindow", b"movewindowv2",
       b"monitoradded", b"monitorremoved", b"moveworkspace", b"moveworkspacev2",
       b"destroyworkspace", b"createworkspace"}


def _hypr_paths():
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not sig:
        return None
    rt = os.environ.get("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid())
    for base in (os.path.join(rt, "hypr", sig), os.path.join("/tmp/hypr", sig)):
        c = os.path.join(base, ".socket.sock")
        e = os.path.join(base, ".socket2.sock")
        if os.path.exists(c) and os.path.exists(e):
            return c, e
    return None


def _hypr_cmd(path, cmd):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        s.connect(path)
        s.sendall(cmd.encode())
        chunks = []
        while True:
            c = s.recv(65536)
            if not c:
                break
            chunks.append(c)
    return b"".join(chunks).decode("utf-8", "replace")


def _set_autopause(models):
    for o in _OUTS.values():
        o.auto_paused = o.model in models
        o.update_pause()
    return False


class _HyprWatch:
    def __init__(self):
        self._th = None
        self._stop = None

    @property
    def running(self):
        return self._th is not None and self._th.is_alive() and not self._stop.is_set()

    def start(self):
        if self.running:
            return
        paths = _hypr_paths()
        if not paths:
            return
        self._stop = threading.Event()
        self._th = threading.Thread(target=self._run, args=(self._stop, paths),
                                    daemon=True, name="switch-hypr")
        self._th.start()

    def stop(self):
        if self._stop is not None:
            self._stop.set()
        self._th = None

    def _poll(self, cmd_path, stop, last):
        mons = json.loads(_hypr_cmd(cmd_path, "j/monitors") or "[]")
        clients = json.loads(_hypr_cmd(cmd_path, "j/clients") or "[]")
        fs_ws = set()
        for c in clients:
            f = c.get("fullscreen")
            if (f is True or (f or 0) >= 2) and c.get("mapped", True) and not c.get("hidden", False):
                fs_ws.add((c.get("workspace") or {}).get("id"))
        models = frozenset(
            m.get("model") or m.get("description") or m.get("name")
            for m in mons if (m.get("activeWorkspace") or {}).get("id") in fs_ws)
        if models != last and not stop.is_set():
            GLib.idle_add(_set_autopause, models)
        return models

    def _run(self, stop, paths):
        cmd_path, ev_path = paths
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(ev_path)
        last = self._poll(cmd_path, stop, None)
        buf = b""
        dirty = False
        first = 0.0
        while not stop.is_set():
            readable = bool(select.select([s], [], [], 0.1)[0])
            now = time.monotonic()
            if readable:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for ln in lines:
                    if ln.split(b">>", 1)[0] in _EV and not dirty:
                        dirty = True
                        first = now
            if dirty and (not readable or now - first > 0.3):
                dirty = False
                last = self._poll(cmd_path, stop, last)
        s.close()


_WATCH = _HyprWatch()


def _sync_watch():
    if _AUTO_PAUSE and any(o.player is not None for o in _OUTS.values()):
        _WATCH.start()
    elif _WATCH.running:
        _WATCH.stop()
        for o in _OUTS.values():
            if o.auto_paused:
                o.auto_paused = False
                o.update_pause()


def _load_state():
    if not os.path.exists(_STATE_FILE):
        return {}
    with open(_STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _store(entry, names):
    st = {} if names is None else _load_state()
    for n in (names or ("*",)):
        st[n] = entry
    os.makedirs(_STATE_DIR, exist_ok=True)
    tmp = _STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, _STATE_FILE)


# ═════════════════════ Material You: палитра из обоев (схема Expressive) ═════════════════════

_THUMB = (128, 128)
_FRAME_SIZE = 256
_MAX_QUANTIZE_COLORS = 128
_CSS_RELOAD_MS = 60
_FFMPEG_TIMEOUT = 12

_ROLES = {
    "primary": MDC.primary, "on_primary": MDC.onPrimary, "secondary": MDC.secondary,
    "on_secondary": MDC.onSecondary, "tertiary": MDC.tertiary, "on_tertiary": MDC.onTertiary,
    "surface": MDC.surface, "surface_bright": MDC.surfaceBright, "error": MDC.error,
    "outline": MDC.outline, "shadow": MDC.shadow, "background": MDC.background,
    "on_surface": MDC.onSurface,
}

# (css-имя, ключ палитры)
_TPL = (
    ("foreground", "foreground"), ("background", "background"),
    ("primary", "primary"), ("on-primary", "on_primary"),
    ("secondary", "secondary"), ("on-secondary", "on_secondary"),
    ("tertiary", "tertiary"), ("on-tertiary", "on_tertiary"),
    ("surface", "surface"), ("surface-bright", "surface_bright"),
    ("error", "error"), ("error-dim", "error_dim"),
    ("outline", "outline"), ("shadow", "shadow"), ("green", "green"),
)

# зелёный акцент: сдвигается к доминантному оттенку обоев
_G_HUE = 145.0
_G_CHROMA = 55.0
_G_TONE = {True: 65, False: 42}
_G_MAX_SHIFT = 35.0      # макс. сдвиг оттенка для Expressive
_G_CHROMA_MULT = 1.25    # множитель насыщенности для Expressive

_COLORS_LOCK = threading.Lock()      # запись файлов
_COL_STATE = threading.Lock()        # очередь запросов на расчёт
_col_req = None
_col_busy = False
_ON_COLORS = None


def _argb_hex(argb):
    return f"{(argb >> 16) & 0xFF:02x}{(argb >> 8) & 0xFF:02x}{argb & 0xFF:02x}"


def _make_green(seed_hue, dark):
    d = ((seed_hue - _G_HUE + 180.0) % 360.0) - 180.0
    shift = min(abs(d) * 0.5, _G_MAX_SHIFT) * (1.0 if d > 0.0 else -1.0)
    hue = (_G_HUE + shift) % 360.0
    return TonalPalette.from_hue_and_chroma(hue, _G_CHROMA * _G_CHROMA_MULT).tone(_G_TONE[dark])


def _frame_via_gst(path):
    """Кадр видео через тот же GStreamer-захват, что и у миниатюр."""
    try:
        pic = _load_pic(path, _FRAME_SIZE, _FRAME_SIZE, "crop", (0, 0, 0), half=False)
        if pic is None:
            return None
        pic.surf.flush()
        data = bytes(pic.surf.get_data())
        return Image.frombuffer("RGB", (pic.w, pic.h), data, "raw", "BGRX",
                                pic.surf.get_stride(), 1)
    except Exception as e:
        print(f"[switch] кадр видео через GStreamer: {e}")
        return None


def _frame_via_ffmpeg(path):
    for ss in ("1", "0"):
        cmd = ["ffmpeg", "-v", "error", "-ss", ss, "-i", path, "-frames:v", "1",
               "-vf", f"scale={_FRAME_SIZE}:-1", "-f", "image2pipe", "-vcodec", "png", "-"]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=_FFMPEG_TIMEOUT)
        except FileNotFoundError:
            return None
        except Exception as e:
            print(f"[switch] ffmpeg: {e}")
            return None
        if r.returncode == 0 and r.stdout:
            try:
                return Image.open(io.BytesIO(r.stdout)).convert("RGB")
            except Exception:
                pass
    return None


def _open_image(path):
    """RGB-изображение; для видео — кадр."""
    if not _is_video(path):
        im = Image.open(path)
        if im.format == "JPEG":
            im.draft("RGB", _THUMB)       # декодируем сразу в уменьшенном размере
        return im.convert("RGB")
    img = _frame_via_gst(path) or _frame_via_ffmpeg(path)
    if img is None:
        raise RuntimeError(f"не удалось получить кадр из видео {path} "
                           "(GStreamer и ffmpeg не сработали)")
    return img


@lru_cache(maxsize=16)
def _seed_for(path, _mtime):
    """Доминантный цвет (квантование + скоринг), кэш по (путь, mtime)."""
    img = _open_image(path)
    img.thumbnail(_THUMB)
    pixels = list(img.getdata())
    img.close()
    return Score.score(QuantizeCelebi(pixels, _MAX_QUANTIZE_COLORS))[0]


def _extract_seed(path):
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    return _seed_for(path, mtime)


def _build(path, dark, contrast):
    p = path or CURRENT
    if os.path.islink(p):
        p = os.path.realpath(p)
    try:
        seed = _extract_seed(p)
    except Exception as e:
        print(f"[switch] палитра не построена ({p}): {e}")
        raise
    hct = Hct.from_int(seed)
    scheme = SchemeExpressive(hct, dark, contrast)
    c = {role: _argb_hex(color.get_hct(scheme).to_int()) for role, color in _ROLES.items()}
    c["error_dim"] = _argb_hex(scheme.error_palette.tone(60 if dark else 30))
    c["green"] = _argb_hex(_make_green(hct.hue, dark))
    c["foreground"] = c["on_surface"]
    return c


def _write_if_changed(path, text):
    """Пишет файл, только если содержимое изменилось: каждая перезапись colors.lua
    вызывает configreloaded в Hyprland, а colors.css — перезагрузку стиля."""
    try:
        with open(path) as f:
            if f.read() == text:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return True


def _write_css(c, path):
    body = "\n".join(f"    --{css}: #{c[key]};" for css, key in _TPL)
    return _write_if_changed(path, f":vars {{\n{body}\n}}\n")


def _write_hypr(c, path):
    width = max(len(key) for _, key in _TPL)
    last = len(_TPL) - 1
    lines = ["return {"]
    for i, (_, key) in enumerate(_TPL):
        lines.append(f'    {key}{" " * (width - len(key) + 3)}= "#{c[key]}"{"," if i < last else ""}')
    lines.append("}")
    return _write_if_changed(path, "\n".join(lines) + "\n")


# ── тихая перезагрузка CSS ──
_css_reloader = None
_css_src = 0
_main_css = None


def set_reloader(fn):
    """Регистрирует функцию без аргументов, заново загружающую главный стиль
    шелла (ту же, что вызывается при старте). Вызывается в главном потоке GTK."""
    global _css_reloader
    _css_reloader = fn


def _find_main_css():
    global _main_css
    if _main_css and os.path.isfile(_main_css):
        return _main_css
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(8):
        p = os.path.join(d, "main.css")
        if os.path.isfile(p):
            _main_css = p
            return p
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return None


def _default_css_reload():
    fn = getattr(Gio.Application.get_default(), "set_stylesheet_from_file", None)
    path = _find_main_css()
    if fn is None or not path:
        print("[switch] не знаю, как перезагрузить стиль: вызовите switch.set_reloader(fn) в main.py")
        return
    fn(path)


def _do_css_reload():
    global _css_src
    _css_src = 0
    try:
        (_css_reloader or _default_css_reload)()
    except Exception as e:
        print(f"[switch] перезагрузка стиля не удалась: {e}")
    return False


def _request_css_reload():
    """В главном потоке; склеивает частые запросы в один."""
    global _css_src
    if _css_src:
        GLib.source_remove(_css_src)
    _css_src = GLib.timeout_add(_CSS_RELOAD_MS, _do_css_reload)
    return False


def apply_colors(image_path=None, css_path=None, hypr_path=None,
                 dark=True, contrast=0.0):
    """Строит палитру (Expressive) и пишет файлы. Можно звать из любого потока."""
    c = _build(image_path, dark, contrast)
    css_changed = False
    with _COLORS_LOCK:
        if css_path:
            css_changed = _write_css(c, css_path)
        if hypr_path:
            _write_hypr(c, hypr_path)
    if css_changed and css_path == CSS_OUT:
        GLib.idle_add(_request_css_reload)
    return c


def set_colors_callback(fn):
    """fn() вызывается в главном потоке после того, как цвета записаны (None — снять)."""
    global _ON_COLORS
    _ON_COLORS = fn


def _colors_notify():
    cb = _ON_COLORS
    if callable(cb):
        try:
            cb()
        except Exception as e:
            print(f"[switch] on_colors: {e}")
    return False


def _colors_worker():
    global _col_req, _col_busy
    while True:
        with _COL_STATE:
            path = _col_req
            _col_req = None
            if path is None:
                _col_busy = False
                return
        try:
            apply_colors(path, CSS_OUT, HYPR_OUT)
        except Exception as e:
            print(f"[switch] apply_colors: {e}")
            continue
        GLib.idle_add(_colors_notify)


def _request_colors(path):
    """Расчёт сразу, в фоне. Пока считается один путь, новые запросы заменяют
    друг друга: в итоге всегда пишется палитра последних обоев."""
    global _col_req, _col_busy
    with _COL_STATE:
        _col_req = path
        if _col_busy:
            return
        _col_busy = True
    threading.Thread(target=_colors_worker, daemon=True, name="switch-colors").start()


def _link_current(path):
    dst = CURRENT
    tmp = dst + ".tmp"
    try:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass
        os.symlink(path, tmp)
        os.replace(tmp, dst)
    except OSError as e:
        print(f"[switch] symlink: {e}")


# ═════════════════════ применение обоев ═════════════════════

def _load_job(spec, key, targets):
    with _PICS_LOCK:
        pic = _PICS.get(key)
    if pic is None:
        pic = _load_pic(spec.path, key[3], key[4], spec.resize, spec.rgb)
        if pic is not None:
            with _PICS_LOCK:
                _PICS[key] = pic
    GLib.idle_add(_loaded_all, spec, targets, pic)


def _loaded_all(spec, targets, pic):
    for o, gen in targets:
        if not o.alive or o.gen != gen:
            continue
        if pic is None:
            o.want = None
        else:
            o.show(pic, spec)
    return False


def _apply(spec, outs):
    groups = {}
    for o in outs:
        key = o.make_key(spec)
        if key is None or key == o.want:
            continue
        o.want = key
        o.gen += 1
        groups.setdefault(key, []).append((o, o.gen))
    for key, targets in groups.items():
        _spawn(_load_job, spec, key, targets)


def _set_all(spec, names, primary=False):
    if not _STARTED:
        start()
    if primary:
        # цвета считаются сразу, параллельно с загрузкой картинки
        _link_current(spec.path)
        _request_colors(spec.path)
    _apply(spec, [o for o in _OUTS.values() if names is None or o.model in names])
    _store({"path": spec.path, "mode": spec.resize, "color": _hex(spec.rgb)}, names)
    return False


def _clear_all(rgb, names):
    if not _STARTED:
        start()
    for o in _OUTS.values():
        if names is None or o.model in names:
            o.set_solid(rgb)
    _store({"path": "", "mode": "crop", "color": _hex(rgb)}, names)
    return False


def _restore(o):
    st = _load_state()
    e = st.get(o.model) or st.get("*") or {}
    mode = e.get("mode", "crop")
    color = e.get("color", "000000")
    path = e.get("path")
    if e and not path:
        o.set_solid(_rgb(color))
        return
    if not _usable(path):
        path = _FALLBACK if _usable(_FALLBACK) else None
    if path:
        _apply(_Spec(path, "none", 0, mode, color), [o])
    else:
        o.set_solid(_rgb(color))


def _queue_reload():
    global _RELOAD_ID
    if not _STARTED:
        return
    if _RELOAD_ID:
        GLib.source_remove(_RELOAD_ID)
    _RELOAD_ID = GLib.timeout_add(_RELOAD_DELAY_MS, _reload)


def _reload():
    global _RELOAD_ID
    _RELOAD_ID = 0
    if not _STARTED:
        return False
    disp = Gdk.Display.get_default()
    cur = [disp.get_monitor(i) for i in range(disp.get_n_monitors())]
    for mon in list(_OUTS):
        if mon not in cur or _OUTS[mon].geom != _geom(mon):
            _OUTS.pop(mon).destroy()
    for mon in cur:
        if mon not in _OUTS:
            _OUTS[mon] = o = _Output(mon)
            _restore(o)
    _sync_watch()
    _schedule_trim()
    return False


def _names(outputs):
    if outputs is None:
        return None
    names = {outputs} if isinstance(outputs, str) else set(outputs)
    return None if not names or "*" in names else names


def start(fallback=None, auto_pause=True):
    global _STARTED, _AUTO_PAUSE, _FALLBACK
    if _STARTED:
        return True
    disp = Gdk.Display.get_default()
    _STARTED = True
    _AUTO_PAUSE = bool(auto_pause)
    _FALLBACK = os.path.abspath(os.path.expanduser(fallback)) if fallback else None
    _DISPLAY_IDS.append(disp.connect("monitor-added", lambda *_: _queue_reload()))
    _DISPLAY_IDS.append(disp.connect("monitor-removed", lambda *_: _queue_reload()))
    _reload()
    _spawn(shutil.rmtree, _LEGACY_DIR, True)
    return True


def stop():
    global _STARTED, _RELOAD_ID
    if not _STARTED:
        return
    _STARTED = False
    if _RELOAD_ID:
        GLib.source_remove(_RELOAD_ID)
        _RELOAD_ID = 0
    disp = Gdk.Display.get_default()
    for i in _DISPLAY_IDS:
        disp.disconnect(i)
    _DISPLAY_IDS.clear()
    _WATCH.stop()
    for mon in list(_OUTS):
        _OUTS.pop(mon).destroy()
    _schedule_trim()


def set_image(path, transition="fade", duration=0.5, fps=60, resize="crop",
              fill="000000", outputs=None, angle=45.0, pos="center", primary=False):
    """Смена обоев с плавным растворением (transition="none" — мгновенно).

    angle, pos и fps оставлены для совместимости и игнорируются.
    primary=True — это обои главного монитора: обновляется ~/.current.wall
    и сразу пересчитывается тема (colors.css / colors.lua)."""
    p = os.path.abspath(os.path.expanduser(str(path)))
    if not _usable(p):
        return False
    GLib.idle_add(_set_all, _Spec(p, transition, duration, resize, fill),
                  _names(outputs), bool(primary))
    return True


def clear(color="000000", outputs=None):
    GLib.idle_add(_clear_all, _rgb(color), _names(outputs))


def query():
    return [{
        "name": o.model,
        "width": o.geom[0],
        "height": o.geom[1],
        "scale": o.scale,
        "path": o.path,
        "live": o.player is not None,
        "player": type(o.player).__name__ if o.player is not None else None,
        "paused": bool(o.player is not None and o.player.paused),
    } for o in _OUTS.values()]


def pause():
    global _USER_PAUSED
    _USER_PAUSED = True
    for o in _OUTS.values():
        o.update_pause()


def resume():
    global _USER_PAUSED
    _USER_PAUSED = False
    for o in _OUTS.values():
        o.update_pause()


def configure(max_video_fps=None, video_backend=None, **_ignored):
    global MAX_VIDEO_FPS, VIDEO_BACKEND
    if max_video_fps is not None:
        MAX_VIDEO_FPS = max(1, int(max_video_fps))
    if video_backend in ("auto", "wayland", "appsink"):
        VIDEO_BACKEND = video_backend


def thumbnail(path, w, h):
    p = os.path.abspath(os.path.expanduser(str(path)))
    if not _usable(p):
        return None
    pic = _load_pic(p, max(2, int(w)), max(2, int(h)), "crop", (0, 0, 0), half=False)
    if pic is None:
        return None
    return Gdk.pixbuf_get_from_surface(pic.surf, 0, 0, pic.w, pic.h)