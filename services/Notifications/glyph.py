import math
import os
import queue
import random
import threading
import time

import cairo
import gi
gi.require_version("Cvc", "1.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Gst", "1.0")
from gi.repository import Cvc, GLib, Gst, Gtk

from fabric.widgets.box import Box

_DUCK_RATIO, _TOL_RATIO = 0.20, 0.01
_FADE_MS, _FADE_S = 30, 0.32
_WARMUP_S, _MAX_PLAY_S = 2, 20
_SINK_BUFFER_US, _SINK_LATENCY_US = 100_000, 20_000
_IDLE, _DUCK, _PLAY, _UNDUCK = range(4)

_APP_ID = "fabric.glyph.sound"
_STREAM_NAME = "fabric-glyph-sound"
_STREAM_PROPS_DESC = (f"props,application.id=(string){_APP_ID},application.name=(string){_STREAM_NAME},"
                      f"media.name=(string){_STREAM_NAME}")
_SOUND_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Glyph", "glyph.wav")
_SOUND_URI = GLib.filename_to_uri(_SOUND_PATH, None)

_DURATION_MS, _BEAT_MS = 1400, 110
_ATTACK_S, _RELEASE_S, _REVEAL_TAU_S = 0.04, 0.12, 0.07
_PROFILE = (0.55, 0.80, 1.00, 0.80, 0.55)
_BAR_T, _GAP, _MAX_L, _MIN_L = 4.0, 3.0, 30.0, 4.0
_PITCH = _BAR_T + _GAP
_TOTAL_T = len(_PROFILE) * _BAR_T + (len(_PROFILE) - 1) * _GAP
_SPAN = _MAX_L - _MIN_L
_ALPHA_K = 0.45 / _SPAN
_ZERO = [_MIN_L] * len(_PROFILE)


def _vol(stream) -> int:
    try:
        return int(stream.get_property("volume"))
    except Exception:
        return 0


class _Player:
    def __init__(self, on_end) -> None:
        self._on_end = on_end
        self._q = queue.SimpleQueue()
        self._pb = None
        self.ok = None
        self._thread = threading.Thread(target=self._run, name="glyph-audio", daemon=True)
        self._thread.start()

    def send(self, cmd: str, gen: int = 0) -> None:
        self._q.put((cmd, gen))

    def close(self) -> None:
        self.send("stop")
        self.send("quit")
        self._thread.join(timeout=0.5)

    def _run(self) -> None:
        try:
            Gst.init(None)
            pb = Gst.ElementFactory.make("playbin", None)
            sink = Gst.ElementFactory.make("pulsesink", None)
            if pb is None or sink is None:
                raise RuntimeError("playbin/pulsesink недоступны")
            props, _ = Gst.Structure.from_string(_STREAM_PROPS_DESC)
            for key, val in (("stream-properties", props), ("client-name", _STREAM_NAME),
                             ("buffer-time", _SINK_BUFFER_US), ("latency-time", _SINK_LATENCY_US)):
                sink.set_property(key, val)
            pb.set_property("audio-sink", sink)
            pb.set_property("flags", 0x02)
            pb.set_property("uri", _SOUND_URI)
            self._pb = pb
            self.ok = True
        except Exception as e:
            self.ok = False
            print(f"[GlyphSound] плеер недоступен: {e}")
        while True:
            cmd, gen = self._q.get()
            if cmd == "quit":
                break
            try:
                if cmd == "play":
                    self._play(gen)
                elif self.ok:
                    self._pb.set_state(Gst.State.PAUSED if cmd == "prepare" else Gst.State.NULL)
            except Exception as e:
                print(f"[GlyphSound] GStreamer: {e}")
                if cmd == "play":
                    GLib.idle_add(self._on_end, gen)
        if self.ok:
            self._pb.set_state(Gst.State.NULL)

    def _play(self, gen: int) -> None:
        pb = self._pb
        if self.ok and pb.set_state(Gst.State.PLAYING) != Gst.StateChangeReturn.FAILURE:
            bus = pb.get_bus()
            deadline = time.monotonic() + _MAX_PLAY_S
            while self._q.empty() and time.monotonic() < deadline:
                msg = bus.timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
                if msg is not None:
                    if msg.type == Gst.MessageType.ERROR:
                        print(f"[GlyphSound] GStreamer: {msg.parse_error()[0].message}")
                    break
        GLib.idle_add(self._on_end, gen)
        if self.ok:
            pb.set_state(Gst.State.NULL)


class GlyphSound:
    def __init__(self) -> None:
        self._closed = self._failed = self._ready = self._wait = False
        self._state, self._t0, self._tid, self._gen = _IDLE, 0.0, None, 0
        self._duck_vol = self._tol = 0
        self._control = None
        self._saved, self._fade = {}, {}
        self._player = _Player(self._on_play_end) if os.path.exists(_SOUND_PATH) else None
        if self._player:
            GLib.timeout_add_seconds(_WARMUP_S, self._open)

    def _open(self) -> bool:
        if self._control is None and not (self._failed or self._closed):
            try:
                control = Cvc.MixerControl(name=_STREAM_NAME)
            except Exception as e:
                self._failed = True
                print(f"[GlyphSound] Cvc недоступен: {e}")
                return False
            control.connect("stream-added", self._on_stream_added)
            control.connect("stream-removed", self._on_stream_removed)
            control.connect("state-changed", self._on_state)
            self._control = control
            control.open()
        return False

    def _on_state(self, _control, state) -> None:
        if self._closed or self._ready or state != Cvc.MixerControlState.READY:
            return
        self._ready = True
        norm = self._control.get_vol_max_norm()
        self._duck_vol = int(norm * _DUCK_RATIO)
        self._tol = max(8, int(norm * _TOL_RATIO))
        if self._wait:
            self._begin()

    @staticmethod
    def _foreign(stream) -> bool:
        own = _APP_ID == stream.get_application_id() or _STREAM_NAME in (stream.get_name(), stream.get_description())
        return isinstance(stream, Cvc.MixerSinkInput) and not own

    def _set(self, stream, vol) -> None:
        vol = max(0, int(vol))
        if _vol(stream) != vol:
            stream.set_volume(vol)
            stream.push_volume()

    def _cancel(self) -> None:
        if self._tid is not None:
            GLib.source_remove(self._tid)
            self._tid = None

    def _start_fade(self, state: int) -> None:
        self._state = state
        self._t0 = time.monotonic()
        self._tid = GLib.timeout_add(_FADE_MS, self._tick)

    def _register(self, stream) -> None:
        cur = _vol(stream)
        if self._foreign(stream) and cur > self._duck_vol + self._tol:
            sid = stream.get_id()
            self._saved.setdefault(sid, (stream, cur))
            self._fade[sid] = (stream, cur, self._duck_vol)

    def _apply_now(self) -> None:
        for stream, _a, target in self._fade.values():
            self._set(stream, target)
        self._fade.clear()

    def _on_stream_added(self, _control, sid: int) -> None:
        if not self._closed and self._state in (_DUCK, _PLAY):
            self._register(self._control.lookup_stream_id(sid))
            if self._state == _PLAY:
                self._apply_now()

    def _on_stream_removed(self, _control, sid: int) -> None:
        self._saved.pop(sid, None)
        self._fade.pop(sid, None)

    def _tick(self) -> bool:
        t = min(1.0, (time.monotonic() - self._t0) / _FADE_S)
        k = 1.0 - (1.0 - t) ** 3
        for stream, a, b in self._fade.values():
            self._set(stream, a + (b - a) * k)
        if t >= 1.0:
            self._tid = None
            (self._start_play if self._state == _DUCK else self._idle)()
        return t < 1.0

    def _start_play(self) -> None:
        self._state = _PLAY
        self._gen += 1
        self._player.send("play", self._gen)

    def _on_play_end(self, gen: int) -> bool:
        if not self._closed and gen == self._gen and self._state == _PLAY:
            self._unduck()
        return False

    def _unduck(self) -> None:
        self._cancel()
        self._fade = {sid: (s, _vol(s), v) for sid, (s, v) in self._saved.items() if _vol(s) != v}
        if self._fade:
            self._start_fade(_UNDUCK)
        else:
            self._idle()

    def _idle(self) -> None:
        self._cancel()
        self._state = _IDLE
        self._fade.clear()
        self._saved.clear()

    def _begin(self) -> None:
        self._wait = False
        playing = self._state == _PLAY
        self._cancel()
        self._fade.clear()
        for stream in self._control.get_sink_inputs():
            self._register(stream)
        if playing:
            self._apply_now()
        if self._fade:
            self._player.send("prepare")
            self._start_fade(_DUCK)
        else:
            self._start_play()

    def play(self) -> None:
        if self._closed or self._player is None or self._player.ok is False:
            return
        self._open()
        if self._ready:
            self._begin()
        elif self._control is not None:
            self._wait = True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel()
        if self._control is not None:
            for stream, saved in self._saved.values():
                self._set(stream, saved)
            self._control.close()
        if self._player is not None:
            self._player.close()


class _Equalizer(Gtk.DrawingArea):
    def __init__(self, name: str, shift: float) -> None:
        super().__init__()
        self.set_name(name)
        self.set_size_request(int(_MAX_L), int(_TOTAL_T))
        self.set_valign(Gtk.Align.CENTER)
        self._shift = shift
        self._len, self._target = list(_ZERO), list(_ZERO)
        self._rev = 0.0
        self._tick_id = None
        self._t0 = self._last = -1.0
        self._finishing = self._hiding = False
        self._color = None
        self.connect("draw", self._on_draw)
        self.connect("style-updated", lambda _w: setattr(self, "_color", None))

    def start(self) -> None:
        self._t0 = -1.0
        self._finishing = self._hiding = False
        if self._tick_id is None:
            self._len[:] = self._target[:] = _ZERO
            self._last = -1.0
            self._tick_id = self.add_tick_callback(self._on_tick)
            self.queue_draw()

    def stop(self, reset: bool = False) -> None:
        if self._tick_id is not None:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = None
        if reset:
            self._len[:] = self._target[:] = _ZERO
            self._rev = 0.0
            self._finishing = self._hiding = False
            self.queue_draw()

    def _on_tick(self, _widget, clock) -> bool:
        now = clock.get_frame_time() / 1e6
        if self._t0 < 0.0:
            self._t0 = self._next_beat = now
        dt = 0.0 if self._last < 0.0 else min(now - self._last, 0.1)
        self._last = now
        elapsed_ms = (now - self._t0) * 1000.0
        targets = self._target
        if not self._finishing:
            if elapsed_ms >= _DURATION_MS:
                self._finishing = True
                targets[:] = _ZERO
            elif now >= self._next_beat:
                self._next_beat = now + _BEAT_MS * random.uniform(0.8, 1.2) / 1000.0
                amp = (1.0 - elapsed_ms / _DURATION_MS) ** 0.7
                targets[:] = [_MIN_L + _SPAN * amp * p * random.uniform(0.35, 1.0) for p in _PROFILE]
        ka = 1.0 - math.exp(-dt / _ATTACK_S)
        kr = 1.0 - math.exp(-dt / _RELEASE_S)
        lens, moved = self._len, False
        for i, (cur, tgt) in enumerate(zip(lens, targets)):
            new = cur + (tgt - cur) * (ka if tgt > cur else kr)
            moved |= abs(new - cur) > 0.02
            lens[i] = new
        if self._finishing and not self._hiding and max(lens) - _MIN_L < 0.3:
            lens[:] = _ZERO
            self._hiding = moved = True
        rev = self._rev
        goal = 0.0 if self._hiding else 1.0
        self._rev = new_rev = rev + (goal - rev) * (1.0 - math.exp(-dt / _REVEAL_TAU_S))
        moved |= abs(new_rev - rev) > 0.001
        if self._hiding and new_rev < 0.01:
            self._rev = 0.0
            self._tick_id = None
            self.queue_draw()
            return False
        if moved:
            self.queue_draw()
        return True

    def _on_draw(self, widget, cr) -> bool:
        rev = self._rev
        if rev < 0.004:
            return False
        if self._color is None:
            c = widget.get_style_context().get_color(widget.get_state_flags())
            self._color = (c.red, c.green, c.blue, c.alpha)
        r, g, b, a = self._color
        w, h = widget.get_allocated_width(), widget.get_allocated_height()
        if rev < 0.999:
            cr.translate(self._shift * (1.0 - rev) * w, 0.0)
        cr.set_line_width(_BAR_T)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        base = math.floor((h - _TOTAL_T) / 2.0) + _BAR_T / 2.0
        for i, length in enumerate(self._len):
            half = max((length - _BAR_T) * 0.5, 0.01)
            cr.set_source_rgba(r, g, b, a * rev * (0.55 + _ALPHA_K * (length - _MIN_L)))
            cr.move_to(w / 2.0 - half, base + i * _PITCH)
            cr.line_to(w / 2.0 + half, base + i * _PITCH)
            cr.stroke()
        return False


class SideGlyph(Gtk.Overlay):
    def __init__(self, side: str, **kwargs):
        super().__init__(valign=Gtk.Align.FILL, vexpand=True, **kwargs)
        spacer = Box(v_expand=True)
        spacer.set_size_request(45, -1)
        self.add(spacer)
        left = side == "left"
        self.eq = _Equalizer(f"side-glyph-{side}", 1.0 if left else -1.0)
        self.eq.set_halign(Gtk.Align.END if left else Gtk.Align.START)
        self.add_overlay(self.eq)
        self.set_overlay_pass_through(self.eq, True)
        self._pending = False
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)
        self.connect("destroy", lambda _w: self.eq.stop())
        self.show_all()

    def trigger(self) -> None:
        if self.get_mapped():
            self.eq.start()
        else:
            self._pending = True

    def _on_map(self, _w) -> None:
        if self._pending:
            self._pending = False
            self.eq.start()

    def _on_unmap(self, _w) -> None:
        self._pending = False
        self.eq.stop(True)