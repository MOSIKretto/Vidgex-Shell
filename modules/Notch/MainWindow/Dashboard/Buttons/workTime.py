from gi.repository import Gio, GLib

from fabric.widgets.box import Box
from fabric.widgets.label import Label

import services.Icons.icons as icons
from services.widgets.timer import TimerSplitButton


_session_bus: Gio.DBusConnection | None = None
_pending_break_requests: list = []


def _send_break_notification(bus: Gio.DBusConnection) -> None:
    bus.call(
        "org.freedesktop.Notifications",
        "/org/freedesktop/Notifications",
        "org.freedesktop.Notifications",
        "Notify",
        GLib.Variant("(susssasa{sv}i)", ("Vidgex-Shell", 0, "", "Work Time", "Take a break!", [], {}, -1)),
        None, Gio.DBusCallFlags.NONE, -1, None, None,
    )


def _on_session_bus_ready(_source, result) -> None:
    global _session_bus
    pending = _pending_break_requests[:]
    _pending_break_requests.clear()
    try:
        _session_bus = Gio.bus_get_finish(result)
    except GLib.Error:
        # Сессионная шина недоступна (например, запущено вне графической
        # сессии) — уведомление о перерыве не критично, тихо пропускаем.
        return
    for request in pending:
        request(_session_bus)


def _notify_break() -> None:
    if _session_bus is not None:
        _send_break_notification(_session_bus)
        return
    _pending_break_requests.append(_send_break_notification)
    if len(_pending_break_requests) == 1:
        Gio.bus_get(Gio.BusType.SESSION, None, _on_session_bus_ready)


class WorkTimer:
    __slots__ = ("update_callback", "remaining", "WORK_TIME", "_timer_id")

    def __init__(self, update_callback=None, work_time: int = 3600):
        self.update_callback = update_callback
        self.WORK_TIME = work_time
        self.remaining = work_time
        self._timer_id = None

    @property
    def is_running(self) -> bool:
        return self._timer_id is not None

    @property
    def state(self) -> str:
        return "WORK" if self.is_running else "STOPPED"

    def start(self) -> None:
        if self.is_running:
            return
        self.remaining = self.WORK_TIME
        self._timer_id = GLib.timeout_add_seconds(
            1, self._tick, priority=GLib.PRIORITY_DEFAULT_IDLE,
        )
        self._notify()

    def stop(self) -> None:
        if not self.is_running:
            return
        GLib.source_remove(self._timer_id)
        self._timer_id = None
        self.remaining = self.WORK_TIME
        self._notify()

    def toggle(self) -> None:
        if self.is_running:
            self.stop()
        else:
            self.start()

    def cleanup(self) -> None:
        self.stop()

    def _tick(self) -> bool:
        self.remaining -= 1
        if self.remaining > 0:
            self._notify()
            return True
        self._timer_id = None
        self.remaining = self.WORK_TIME
        _notify_break()
        self._notify()
        return False

    def _notify(self) -> None:
        if self.update_callback:
            self.update_callback(self.get_status_text(), self.is_running)

    def get_status_text(self) -> str:
        if not self.is_running:
            return "Disabled"
        mins, secs = divmod(self.remaining, 60)
        return f"Work {mins:02d}:{secs:02d}"


class WorkTime(TimerSplitButton):
    def __init__(self):
        self._work_time = WorkTimer(update_callback=self._on_work_time_update)
        super().__init__(
            name_prefix="work-time",
            icon_markup=icons.clock,
            title_widget=Box(
                orientation="v", h_align="start", v_align="center",
                children=(
                    Label(name="work-time-label", label="Work",
                          xalign=0, h_align="start", justification="left"),
                    Label(name="work-time-label", label="Time",
                          xalign=0, h_align="start", justification="left"),
                ),
            ),
            default_seconds=self._work_time.WORK_TIME,
        )
        self._push_duration()
        self.update_state()

    def _push_duration(self) -> None:
        self._work_time.WORK_TIME = self._duration
        self._work_time.remaining = self._duration

    def _on_status_click(self, *_):
        self._work_time.toggle()
        self.update_state()

    def _on_work_time_update(self, status_text: str, is_running: bool):
        if self._destroyed:
            return
        self._is_running = is_running
        self._remaining = self._work_time.remaining
        self._dis_ui(not is_running)
        self.update_timer_display()
        if is_running:
            self._trigger_tick_pulse()

    def _on_timer_scroll(self, widget, event) -> bool:
        if self._is_running:
            return True
        res = super()._on_timer_scroll(widget, event)
        self._push_duration()
        return res

    def update_state(self, *_):
        is_run = self._work_time.is_running
        self._is_running = is_run
        self._dis_ui(not is_run)
        self._remaining = self._work_time.remaining if is_run else self._duration
        self.update_timer_display()
        return False

    def cleanup(self):
        if self._destroyed:
            return
        super().cleanup()
        self._work_time.stop()