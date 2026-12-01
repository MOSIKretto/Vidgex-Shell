import json
import os

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk

from fabric.widgets.box import Box
from fabric.widgets.button import Button
from fabric.widgets.label import Label


CACHE_DIR = os.path.expanduser("~/.cache/vidgex-shell")
SETTINGS_FILE = os.path.join(CACHE_DIR, "timer_settings.json")

_MIN_SECONDS = 60
_MAX_SECONDS = 86400
_SCROLL_STEP = 0.25
_SCROLL_DIRECTIONS = {Gdk.ScrollDirection.UP: 1, Gdk.ScrollDirection.DOWN: -1}
_SAVE_DELAY_MS = 500
_MIN_SLIDE_MS = 300


def _cancel(source_id):
    if source_id is not None:
        GLib.source_remove(source_id)
    return None


class _DurationStore:
    __slots__ = ("_data", "_source")

    def __init__(self):
        self._data = None
        self._source = None

    def _load(self) -> dict:
        if self._data is None:
            self._data = {}
            if os.path.exists(SETTINGS_FILE):
                try:
                    with open(SETTINGS_FILE) as f:
                        self._data = json.load(f)
                except (OSError, json.JSONDecodeError):
                    self._data = {}
        return self._data

    def get(self, key: str, default: int) -> int:
        return self._load().get(key, default)

    def set(self, key: str, value: int) -> None:
        self._load()[key] = value
        self._source = _cancel(self._source)
        self._source = GLib.timeout_add(
            _SAVE_DELAY_MS, self._on_timeout, priority=GLib.PRIORITY_DEFAULT_IDLE,
        )

    def flush(self) -> None:
        if self._source is not None:
            self._source = _cancel(self._source)
            self._write()

    def _on_timeout(self) -> bool:
        self._source = None
        self._write()
        return False

    def _write(self) -> None:
        os.makedirs(CACHE_DIR, exist_ok=True)
        GLib.file_set_contents(SETTINGS_FILE, json.dumps(self._data, indent=2).encode())


_durations = _DurationStore()


def _dis(ws, disabled: bool):
    for w in ws:
        (w.add_style_class if disabled else w.remove_style_class)("disabled")


def _get_all_labels(widget) -> list:
    if isinstance(widget, Label):
        return [widget]
    if isinstance(widget, Gtk.Container):
        return [lbl for child in widget.get_children() for lbl in _get_all_labels(child)]
    return []


def _content(ic: Label, title_box: Box) -> Box:
    return Box(h_align="start", v_align="center", spacing=10, children=(ic, title_box))


class _SlideLabel(Gtk.Stack):
    """Две накладываемые метки, между которыми идёт горизонтальный слайд.

    direction > 0 — значение выросло: новая метка приезжает справа налево;
    direction < 0 — значение уменьшилось: новая метка приезжает слева направо;
    direction == 0 — без анимации.
    """

    def __init__(self, label_name: str, text: str):
        super().__init__(
            transition_type=Gtk.StackTransitionType.NONE,
            transition_duration=_MIN_SLIDE_MS,
            homogeneous=True,
        )
        # Обе метки имеют одно и то же имя, поэтому CSS
        # #<prefix>-timer-hh / #<prefix>-timer-mm применяется к обеим.
        self._lbls = (
            Label(name=label_name, label=text, xalign=0.5),
            Label(name=label_name, label=text, xalign=0.5),
        )
        self._idx = 0
        self._text = text
        for lbl in self._lbls:
            self.add(lbl)
        self.show_all()
        self.set_visible_child(self._lbls[0])

    @property
    def labels(self) -> tuple:
        return self._lbls

    def set_text(self, text: str, direction: int = 0) -> None:
        if text == self._text:
            return
        self._text = text
        self._idx ^= 1
        lbl = self._lbls[self._idx]
        lbl.set_label(text)

        if direction > 0:
            tt = Gtk.StackTransitionType.SLIDE_LEFT     # увеличение: справа налево
        elif direction < 0:
            tt = Gtk.StackTransitionType.SLIDE_RIGHT    # уменьшение: слева направо
        else:
            tt = Gtk.StackTransitionType.NONE

        # Тип перехода задаётся до смены видимого child
        self.set_transition_type(tt)
        self.set_visible_child(lbl)


class TimerWidget(Box):
    def __init__(self, name_prefix: str):
        super().__init__(orientation="v", v_align="center", h_align="center")
        self.hh_stack = _SlideLabel(f"{name_prefix}-timer-hh", "00")
        self.mm_stack = _SlideLabel(f"{name_prefix}-timer-mm", "05")
        self.add(self.hh_stack)
        self.add(self.mm_stack)

        self._last_str: str | None = None
        self._last_total: int | None = None

    @property
    def labels(self) -> tuple:
        return (*self.hh_stack.labels, *self.mm_stack.labels)

    def update_time(self, total_seconds: int, animate: bool = True):
        total_minutes = total_seconds // 60
        hh = min(24, total_minutes // 60)
        mm = total_minutes % 60 if hh < 24 else 0
        time_str = f"{hh:02d}:{mm:02d}"
        if time_str == self._last_str:
            return

        # Направление считаем по общему значению, а не по каждой цифре отдельно:
        # иначе переход 59 → 00 минут (при росте часа) выглядел бы как уменьшение.
        total = hh * 60 + mm
        direction = 0
        # Самое первое выставление значения — без анимации
        if animate and self._last_total is not None:
            direction = 1 if total > self._last_total else -1

        self._last_str = time_str
        self._last_total = total
        self.hh_stack.set_text(f"{hh:02d}", direction)
        self.mm_stack.set_text(f"{mm:02d}", direction)


class TimerSplitButton(Box):
    def __init__(self, name_prefix: str, icon_markup: str, title_widget: Box, default_seconds: int = 1500):
        super().__init__(name=f"{name_prefix}-button")
        self._name_prefix = name_prefix

        self._duration = _durations.get(name_prefix, default_seconds)
        self._remaining = self._duration
        self._is_running = False
        self._timer_id = None
        self._pulse_id = None
        self._scroll_acc = 0.0
        self._destroyed = False
        self.connect("destroy", lambda *_: self.cleanup())

        self.icon = Label(name=f"{name_prefix}-icon", markup=icon_markup)
        self.status_button = Button(
            name=f"{name_prefix}-status-button",
            h_expand=True,
            child=_content(self.icon, title_widget),
            on_clicked=self._on_status_click,
        )

        self.timer_widget = TimerWidget(name_prefix)
        self.timer_button = Button(
            name=f"{name_prefix}-timer-button",
            child=self.timer_widget,
            on_clicked=self._on_status_click,
        )

        self.timer_button.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK)
        self.timer_button.connect("scroll-event", self._on_timer_scroll)

        self.add(self.status_button)
        self.add(self.timer_button)

        self._sw = (
            self,
            self.icon,
            self.status_button,
            self.timer_button,
            *self.timer_widget.labels,
            *_get_all_labels(title_widget),
        )
        self._dis_ui(True)
        self.update_timer_display()

    def _dis_ui(self, disabled: bool):
        _dis(self._sw, disabled)

    def update_timer_display(self):
        self.timer_widget.update_time(self._remaining if self._is_running else self._duration)

    def _on_timer_scroll(self, widget, event: Gdk.EventScroll) -> bool:
        if self._is_running:
            return True

        if event.direction == Gdk.ScrollDirection.SMOOTH:
            _, _, dy = event.get_scroll_deltas()
            self._scroll_acc += dy
            steps = int(self._scroll_acc / _SCROLL_STEP)
            self._scroll_acc -= steps * _SCROLL_STEP
            delta_minutes = -steps
        else:
            delta_minutes = _SCROLL_DIRECTIONS.get(event.direction, 0)

        duration = max(_MIN_SECONDS, min(_MAX_SECONDS, self._duration + delta_minutes * 60))
        if duration != self._duration:
            self._duration = self._remaining = duration
            self.update_timer_display()
            _durations.set(self._name_prefix, duration)
        return True

    def _trigger_tick_pulse(self):
        if self._destroyed or self._pulse_id is not None:
            return
        self.timer_button.add_style_class("tick-pulse")
        self._pulse_id = GLib.timeout_add(120, self._clear_pulse)

    def _clear_pulse(self) -> bool:
        self._pulse_id = None
        self.timer_button.remove_style_class("tick-pulse")
        return False

    def start_timer(self):
        if self._is_running:
            return
        self._is_running = True
        self._remaining = self._duration
        self._timer_id = GLib.timeout_add_seconds(
            1, self._tick, priority=GLib.PRIORITY_DEFAULT_IDLE,
        )
        self._dis_ui(False)
        self.update_timer_display()

    def stop_timer(self):
        if not self._is_running:
            return
        self._is_running = False
        self._timer_id = _cancel(self._timer_id)
        self._remaining = self._duration
        self._dis_ui(True)
        self.update_timer_display()

    def _tick(self) -> bool:
        if self._destroyed:
            self._timer_id = None
            return False
        self._remaining -= 1
        if self._remaining <= 0:
            self._timer_id = None
            self._on_timer_finished()
            self.stop_timer()
            return False
        self._trigger_tick_pulse()
        self.update_timer_display()
        return True

    def _on_status_click(self, *_):
        raise NotImplementedError

    def _on_timer_finished(self):
        raise NotImplementedError

    def cleanup(self):
        if self._destroyed:
            return
        self._destroyed = True
        self._timer_id = _cancel(self._timer_id)
        self._pulse_id = _cancel(self._pulse_id)
        _durations.flush()