import os
from signal import SIGKILL

from gi.repository import GLib

from fabric.widgets.box import Box
from fabric.widgets.label import Label

import services.Icons.icons as icons
from services.widgets.timer import TimerSplitButton


def _pids(name: str) -> list[int]:
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/comm") as f:
                if f.read().strip() == name:
                    found.append(int(entry))
        except (FileNotFoundError, ProcessLookupError):
            pass
    return found


def _kill(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, SIGKILL)
        except ProcessLookupError:
            pass


class NightMode(TimerSplitButton):
    PAT, START = "hyprsunset", "hyprsunset -t 3500"

    def __init__(self):
        super().__init__(
            name_prefix="night-mode",
            icon_markup=icons.night,
            title_widget=Box(
                orientation="v", h_align="start", v_align="center",
                children=(
                    Label(name="night-mode-label", label="Night",
                          xalign=0, h_align="start", justification="left"),
                    Label(name="night-mode-label", label="Mode",
                          xalign=0, h_align="start", justification="left"),
                ),
            ),
            default_seconds=3600,
        )
        self.update_state()

    def _sync_active(self, active: bool) -> None:
        if active and not self._is_running:
            self.start_timer()
        elif not active and self._is_running:
            self.stop_timer()
        else:
            self._dis_ui(not active)

    def _on_status_click(self, *_):
        pids = _pids(self.PAT)
        if pids:
            _kill(pids)
            self.stop_timer()
        else:
            GLib.spawn_command_line_async(self.START)
            self.start_timer()

    def _on_timer_finished(self):
        _kill(_pids(self.PAT))

    def update_state(self, *_):
        self._sync_active(bool(_pids(self.PAT)))

    def cleanup(self):
        if self._destroyed:
            return
        super().cleanup()
        _kill(_pids(self.PAT))