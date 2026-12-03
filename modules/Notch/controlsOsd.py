import math

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk

from fabric.widgets.box import Box
from fabric.widgets.label import Label

from services.Controls.brightness import Brightness
from services.Controls.microphone import Microphone
from services.Controls.volume import Volume

import services.Icons.icons as icons


_BAR_W = 168
_BAR_H = 12
_INSET = 2
_DOTS = 10
_DOT_R = 2.8
_DOT_PITCH = 16
_DOT_PAD = 12
_ANIM_MS = 350


class ControlOSD(Box):
    def __init__(self, on_changed):
        super().__init__(
            name="control-osd", orientation="h", spacing=8,
            h_align="center", v_align="center",
        )
        self._on_changed = on_changed
        self._armed = False
        self._shown = 0.0
        self._anim = 0

        self._icon_lbl = Label(name="osd-icon-label", v_align="center")
        self._bar = Gtk.DrawingArea(name="osd-bar", valign=Gtk.Align.CENTER)
        self._bar.set_size_request(_BAR_W, _BAR_H)
        self._bar.connect("draw", self._draw_bar)
        self._val_lbl = Label(name="osd-value-label", v_align="center")

        self.add(Box(name="osd-icon-box", v_align="center", children=[self._icon_lbl]))
        self.add(self._bar)
        self.add(self._val_lbl)

        self._vol = vol = Volume.get_initial()
        mic = Microphone.get_initial()
        br = Brightness.get_initial()

        def pct(v):
            return int(v * 100 / br.max_screen) if br.max_screen > 0 else 0

        # последнее показанное (значение, mute) по устройствам
        self._state = {
            "speaker": (vol.volume, vol.muted),
            "microphone": (mic.volume, mic.muted),
            "screen": (0, False),
        }

        vol.connect("changed", lambda _, v: self._update("speaker", v, vol.muted))
        mic.connect("changed", lambda _, v: self._update("microphone", v, mic.muted))
        if br.screen_brightness != -1:
            self._state["screen"] = (pct(br.screen_brightness), False)
            br.connect("screen", lambda _, v: self._update("screen", pct(v)))

        self._render("speaker", vol.volume, vol.muted)
        # игнорируем стартовые события сервисов, чтобы OSD не мигал при запуске
        GLib.idle_add(lambda: setattr(self, "_armed", True))

    def _set_bar(self, frac: float) -> None:
        frac = min(frac, 1.0)
        if self._anim:
            self._bar.remove_tick_callback(self._anim)
            self._anim = 0
        if not self._bar.get_mapped():
            self._shown = frac  # бар скрыт — без анимации
            return

        a, t0 = self._shown, 0

        def tick(_w, clock):
            nonlocal t0
            now = clock.get_frame_time()
            t0 = t0 or now
            t = min((now - t0) / (_ANIM_MS * 1000), 1.0)
            self._shown = a + (frac - a) * t * t * t * (t * (6.0 * t - 15.0) + 10.0)
            self._bar.queue_draw()
            if t < 1.0:
                return True
            self._anim = 0
            return False

        self._anim = self._bar.add_tick_callback(tick)

    def _draw_bar(self, bar, cr) -> bool:
        w, h = bar.get_allocated_width(), bar.get_allocated_height()
        ctx = bar.get_style_context()
        state = ctx.get_state()
        Gtk.render_background(ctx, cr, 0, 0, w, h)

        Gdk.cairo_set_source_rgba(cr, ctx.get_color(state | Gtk.StateFlags.ACTIVE))
        for i in range(_DOTS):
            cr.arc(_DOT_PAD + i * _DOT_PITCH, h / 2, _DOT_R, 0, 2 * math.pi)
            cr.fill()

        x = y = _INSET
        fw, fh = (w - 2 * _INSET) * self._shown, h - 2 * _INSET
        r = min(fw, fh) / 2
        cr.arc(x + fw - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + fw - r, y + fh - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + fh - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
        cr.close_path()
        Gdk.cairo_set_source_rgba(cr, ctx.get_color(state))
        cr.fill()
        return False

    def _icon_for(self, dev: str, val: int, muted: bool) -> str:
        if dev == "speaker":
            off = muted or val <= 0
            if self._vol.is_bluetooth:
                return (icons.bluetooth_disconnected if off
                        else icons.bluetooth_connected if val > 74 else icons.bluetooth)
            return icons.vol_mute if off else icons.vol_high if val > 74 else icons.vol_medium
        if dev == "microphone":
            return icons.mic if (val > 0 and not muted) else icons.mic_mute
        return (icons.brightness_high if val >= 75
                else icons.brightness_medium if val >= 24 else icons.brightness_low)

    def _render(self, dev: str, val: int, muted: bool) -> None:
        eff = 0 if muted else val
        self._icon_lbl.set_markup(self._icon_for(dev, val, muted))
        self._val_lbl.set_label(f"{eff}%")
        self._set_bar(eff / 100)

    def _update(self, dev: str, val: int, muted: bool = False) -> None:
        if not self._armed or self._state[dev] == (val, muted):
            return
        self._state[dev] = (val, muted)
        self._render(dev, val, muted)
        self._on_changed()