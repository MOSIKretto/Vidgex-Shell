import os
from signal import SIGKILL

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from fabric.bluetooth import BluetoothClient
from fabric.widgets.box import Box
from fabric.widgets.button import Button
from fabric.widgets.label import Label

import services.Icons.icons as icons
from services.network import NetworkClient, Subscriptions, WifiIconState, short_ssid
from services.widgets.timer import TimerSplitButton, _cancel, _dis, _content

from modules.Notch.MainWindow.Dashboard.Buttons.caffeine import Caffeine
from modules.Notch.MainWindow.Dashboard.Buttons.workTime import WorkTime
from modules.Notch.MainWindow.Dashboard.Buttons.network import NetworkConnections
from modules.Notch.MainWindow.Dashboard.Buttons.bluetooth import BluetoothConnections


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

def _text_label(name: str, **kwargs) -> Label:
    return Label(name=name, xalign=0, h_align="start", justification="left", **kwargs)

def _title_box(*children) -> Box:
    return Box(orientation="v", h_align="start", v_align="center", children=children)


class _StatusButton(Box):
    def __init__(self, widgets, client, prefix: str, title: str, icon_markup: str):
        super().__init__(name=f"{prefix}-button")
        self._w = widgets
        self._cl = client
        self._uid = None
        self._destroyed = False
        self._subs = Subscriptions()

        self._icon = Label(name=f"{prefix}-icon", markup=icon_markup)
        self._subtitle = _text_label(f"{prefix}-ssid")
        self._revealer = Gtk.Revealer(
            halign=Gtk.Align.START,
            valign=Gtk.Align.CENTER,
            transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
            transition_duration=400,
        )
        self._revealer.add(self._subtitle)

        title_label = _text_label(f"{prefix}-label", label=title)
        status_button = Button(
            name=f"{prefix}-status-button",
            h_expand=True,
            child=_content(self._icon, _title_box(title_label, self._revealer)),
            on_clicked=self._on_status_click,
        )
        menu_label = Label(name=f"{prefix}-menu-label", markup=icons.chevron_right)
        menu_button = Button(
            name=f"{prefix}-menu-button",
            child=menu_label,
            on_clicked=self._on_menu_click,
        )
        self.add(status_button)
        self.add(menu_button)

        self._sw = (
            self, self._icon, title_label, self._subtitle, status_button, menu_button, menu_label,
        )
        self.connect("destroy", lambda *_: self.cleanup())

    def _toggle(self) -> None:
        raise NotImplementedError

    def _open_menu(self) -> None:
        raise NotImplementedError

    def update_state(self) -> None:
        raise NotImplementedError

    def _on_status_click(self, *_) -> None:
        if not self._destroyed:
            self._toggle()

    def _on_menu_click(self, *_) -> None:
        if not self._destroyed:
            self._open_menu()

    def _sched(self, *_) -> None:
        if self._uid is None:
            self._uid = GLib.timeout_add(100, self._flush)

    def _flush(self) -> bool:
        self._uid = None
        self.update_state()
        return False

    def _show_subtitle(self, text: str) -> None:
        # Правило сокращения — единое, из services.network (short_ssid).
        self._subtitle.set_label(short_ssid(text))
        self._revealer.set_reveal_child(True)

    def _hide_subtitle(self) -> None:
        self._revealer.set_reveal_child(False)

    def cleanup(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self._uid = _cancel(self._uid)
        self._subs.clear()
        self._cl = self._w = None


class NetworkButton(_StatusButton):
    def __init__(self, widgets=None):
        super().__init__(widgets, widgets.network_client, "network", "Wi-Fi", icons.wifi_off)
        self._state = WifiIconState(
            self._cl,
            on_icon=self._icon.set_markup,
            on_subtitle=self._on_subtitle,
            on_status=self._on_status,
        )
        self._state.start()

    def _toggle(self) -> None:
        wifi = self._cl.wifi_device
        if wifi is not None:
            wifi.toggle_wifi()

    def _open_menu(self) -> None:
        self._w.show_network_applet()

    def _on_status(self, status) -> None:
        _dis(self._sw, status.disabled)

    def _on_subtitle(self, ssid) -> None:
        if ssid:
            self._show_subtitle(ssid)
        else:
            self._hide_subtitle()

    def update_state(self) -> None:
        if not self._destroyed:
            self._state.update_state()

    def cleanup(self) -> None:
        if self._destroyed:
            return
        self._state.stop()
        super().cleanup()


class BluetoothButton(_StatusButton):
    def __init__(self, widgets=None):
        super().__init__(widgets, widgets.bluetooth_client, "bluetooth", "Bluetooth", icons.bluetooth_off)
        self._en = None
        self._pending_id = None
        self._subs.connect(self._cl, "changed", self._sched)
        self._sched()

    def _toggle(self) -> None:
        if self._pending_id is not None:
            return
        target = not self._cl.powered
        self._cl.toggle_power()
        self._upd_ui(target, ())
        self._pending_id = GLib.timeout_add(1000, self._clear_pending)

    def _open_menu(self) -> None:
        self._w.show_bt()

    def _clear_pending(self) -> bool:
        self._pending_id = None
        self.update_state()
        return False

    def _upd_ui(self, en: bool, connected) -> None:
        if self._en != en:
            self._en = en
            self._icon.set_markup(icons.bluetooth if en else icons.bluetooth_off)
            _dis(self._sw, not en)

        if not (en and connected):
            self._hide_subtitle()
            return

        dev = min(connected, key=lambda d: (d.alias or d.name or "").lower())
        self._show_subtitle(dev.alias or dev.name or dev.address)

    def update_state(self, *_) -> bool:
        if self._destroyed:
            return False
        if self._pending_id is None:
            self._upd_ui(self._cl.enabled, self._cl.connected_devices)
        return False

    def cleanup(self) -> None:
        self._pending_id = _cancel(self._pending_id)
        super().cleanup()


class _StateTimerButton(TimerSplitButton):
    def _sync_active(self, active: bool) -> None:
        if active and not self._is_running:
            self.start_timer()
        elif not active and self._is_running:
            self.stop_timer()
        else:
            self._dis_ui(not active)


class NightModeButton(_StateTimerButton):
    PAT, START = "hyprsunset", "hyprsunset -t 3500"

    def __init__(self):
        super().__init__(
            name_prefix="night-mode",
            icon_markup=icons.night,
            title_widget=_title_box(
                _text_label("night-mode-label", label="Night"),
                _text_label("night-mode-label", label="Mode"),
            ),
            default_seconds=3600,
        )
        self.update_state()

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


class CaffeineButton(_StateTimerButton):
    def __init__(self):
        self._caffeine = Caffeine()
        super().__init__(
            name_prefix="caffeine",
            icon_markup=icons.coffee,
            title_widget=_title_box(_text_label("caffeine-label", label="Caffeine")),
            default_seconds=3600,
        )
        self.update_state()

    def _on_status_click(self, *_):
        if self._caffeine.toggle():
            self.start_timer()
        else:
            self.stop_timer()

    def _on_timer_finished(self):
        self._caffeine.disable()

    def update_state(self, *_):
        self._sync_active(self._caffeine.is_enabled)
        return False

    def cleanup(self):
        if self._destroyed:
            return
        super().cleanup()
        self._caffeine.disable()


class WorkTimeButton(TimerSplitButton):
    def __init__(self):
        self._work_time = WorkTime(update_callback=self._on_work_time_update)
        super().__init__(
            name_prefix="work-time",
            icon_markup=icons.clock,
            title_widget=_title_box(
                _text_label("work-time-label", label="Work"),
                _text_label("work-time-label", label="Time"),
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


class Buttons(Gtk.Grid):
    def __init__(self, dashboard=None):
        super().__init__(name="buttons-grid")

        self.set_row_homogeneous(True)
        self.set_column_homogeneous(True)
        self.set_row_spacing(4)
        self.set_column_spacing(4)
        self.set_vexpand(False)

        self._dashboard = dashboard
        self._destroyed = False
        self.network_client = NetworkClient()
        self.bluetooth_client = BluetoothClient()
        self.network_connections = NetworkConnections(widgets=self)
        self.bluetooth = BluetoothConnections(widgets=self)

        self.network_button = NetworkButton(widgets=self)
        self.bluetooth_button = BluetoothButton(widgets=self)
        self.night_mode_button = NightModeButton()
        self.caffeine_button = CaffeineButton()
        self.work_time_button = WorkTimeButton()

        for i, btn in enumerate((
            self.network_button, self.bluetooth_button, self.night_mode_button,
            self.caffeine_button, self.work_time_button,
        )):
            self.attach(btn, i, 0, 1, 1)

        self.connect("destroy", lambda *_: self.cleanup())
        self.show_all()

    def show_network_applet(self) -> None:
        self._dashboard.show_network_applet()

    def show_bt(self) -> None:
        self._dashboard.show_bt()

    def show_notif(self) -> None:
        self._dashboard.show_notif()

    def cleanup(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        for child in self.get_children():
            child.cleanup()
        self.bluetooth.cleanup()
        self.network_connections.cleanup()
        self.network_client.cleanup()