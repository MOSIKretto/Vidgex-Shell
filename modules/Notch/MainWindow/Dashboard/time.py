import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from fabric.widgets.box import Box
from fabric.widgets.label import Label


_ANIM_MS = 350
_TIME_PT = 35
_DAY_PT = 15
_SMALL_PT = 8

_NONE = Gtk.StackTransitionType.NONE


def _sized(text: str, pt: int) -> str:
    return f'<span size="{pt * 1024}">{GLib.markup_escape_text(text)}</span>'


class _Swap(Gtk.Stack):
    def __init__(self, name: str, **label_kw):
        super().__init__(
            transition_type=_NONE,
            transition_duration=_ANIM_MS,
            homogeneous=True,
        )
        self._lbls = tuple(Label(name=name, **label_kw) for _ in range(2))
        self._idx = 0
        self._markup = None
        for lbl in self._lbls:
            self.add(lbl)
        self.show_all()

    def set_markup(self, markup: str, kind: Gtk.StackTransitionType = _NONE) -> None:
        if markup == self._markup:
            return
        first = self._markup is None
        self._markup = markup
        self._idx ^= 1
        lbl = self._lbls[self._idx]
        lbl.set_markup(markup)
        self.set_transition_type(_NONE if first else kind)
        self.set_visible_child(lbl)


class _Digits(Box):
    """Группа цифр: анимируются только изменившиеся позиции."""

    def __init__(self, count: int, name: str, pt: int):
        super().__init__(spacing=0, v_align="center")
        self._pt = pt
        self._digits = tuple(_Swap(name, v_align="center") for _ in range(count))
        self._shown = ""
        for d in self._digits:
            self.add(d)

    def set_text(self, text: str) -> None:
        old, self._shown = self._shown, text
        if text == old:
            return
        for i, ch in enumerate(text):
            if old and ch == old[i]:
                continue
            if not old:
                kind = _NONE
            elif ch > old[i]:
                kind = Gtk.StackTransitionType.SLIDE_DOWN
            else:
                kind = Gtk.StackTransitionType.SLIDE_UP
            self._digits[i].set_markup(_sized(ch, self._pt), kind)


def _static(name: str, markup: str, **kw) -> Label:
    lbl = Label(name=name, **kw)
    lbl.set_markup(markup)
    return lbl


def _week_markup(now: GLib.DateTime) -> str:
    cur = now.get_day_of_week()                  # 1 = понедельник
    monday = now.add_days(1 - cur)
    parts = []
    for i in range(1, 8):
        s = GLib.markup_escape_text(monday.add_days(i - 1).format("%a").upper()[:2])
        parts.append(f"<b>{s}</b>" if i == cur else f'<span alpha="40%">{s}</span>')
    return " ".join(parts)


class TimeWidget(Box):
    def __init__(self, **kwargs):
        super().__init__(
            name="time-widget", orientation="v", spacing=4,
            h_align="center", v_align="center",
            h_expand=False, v_expand=True, **kwargs,
        )
        self._h = _Digits(2, "time-label", _TIME_PT)
        self._m = _Digits(2, "time-label", _TIME_PT)
        self._dd = _Digits(2, "date-label", _DAY_PT)
        self._month = _Swap("date-label", h_align="center")
        self._week = _Swap("date-deco", h_align="center")

        self._date_key = ""
        self._tid = None

        time_box = Box(
            h_align="center", v_align="center", spacing=0,
            children=[
                self._h,
                _static("time-label", _sized(":", _TIME_PT), v_align="center"),
                self._m,
            ],
        )
        date_box = Box(
            name="date-box", orientation="v", spacing=0, v_align="center",
            children=[self._dd, self._month],
        )
        divider = Label(name="date-deco", label="│\n│", v_align="center")

        self.add(Box(
            h_align="center", v_align="center", spacing=8,
            children=[time_box, divider, date_box],
        ))
        self.add(self._week)
        self.show_all()

        self._refresh()
        self.connect("map", lambda _: self._sync() if self._tid is None else None)
        self.connect("unmap", lambda _: self._cancel())
        self.connect("destroy", lambda _: self._cancel())

    def _refresh(self) -> int:
        now = GLib.DateTime.new_now_local()

        self._h.set_text(f"{now.get_hour():02d}")
        self._m.set_text(f"{now.get_minute():02d}")

        key = now.format("%Y%j")
        if key != self._date_key:
            self._date_key = key
            self._dd.set_text(f"{now.get_day_of_month():02d}")
            self._month.set_markup(
                _sized(now.format("%b").upper().rstrip("."), _SMALL_PT),
                Gtk.StackTransitionType.SLIDE_UP,
            )
            self._week.set_markup(
                _week_markup(now),
                Gtk.StackTransitionType.CROSSFADE,
            )

        return now.get_second()

    def _sync(self) -> None:
        sec = self._refresh()
        self._tid = GLib.timeout_add_seconds(
            60 - sec, self._on_timer, priority=GLib.PRIORITY_DEFAULT_IDLE
        )

    def _on_timer(self) -> bool:
        self._tid = None
        self._sync()
        return False

    def _cancel(self) -> None:
        if self._tid is not None:
            GLib.source_remove(self._tid)
            self._tid = None