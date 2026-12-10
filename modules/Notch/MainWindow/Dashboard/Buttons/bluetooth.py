from gi.repository import GLib

from fabric.bluetooth import BluetoothClient

import services.Icons.icons as icons
from services.network import short_ssid
from services.widgets.timer import _dis


class Bluetooth:
    PREFIX = "bluetooth"
    TITLE = "Bluetooth"
    ICON = icons.bluetooth_off
    MENU_ICON = icons.chevron_right

    def __init__(self, widgets):
        self._w = widgets
        self.client = BluetoothClient()
        self._btn = None
        self._handler = 0
        self._pending_id = 0

    def bind(self, button):
        self._btn = button
        self._handler = self.client.connect("changed", button.schedule)
        button.schedule()

    def toggle(self):
        if self._pending_id:
            return
        self.client.toggle_power()
        self._pending_id = GLib.timeout_add(1000, self._pending_done)

    def _pending_done(self):
        self._pending_id = 0
        if self._btn:
            self._btn.schedule()
        return False

    def open_menu(self):
        if self._w:
            self._w.dashboard.board.show_bt()

    def update_state(self):
        btn = self._btn
        if not btn:
            return
        en = self.client.enabled
        btn.set_icon(icons.bluetooth if en else icons.bluetooth_off)
        _dis(btn.sw, not en)

        devices = self.client.connected_devices
        if en and devices:
            btn.show_subtitle(short_ssid(devices[0].name))
        else:
            btn.hide_subtitle()

    def cleanup(self):
        if self._pending_id:
            GLib.source_remove(self._pending_id)
            self._pending_id = 0
        if self._handler:
            self.client.disconnect(self._handler)
            self._handler = 0
        self._btn = None
        self._w = None