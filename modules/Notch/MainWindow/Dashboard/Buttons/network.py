import services.Icons.icons as icons
from services.network import NetworkClient, WifiIconState, short_ssid
from services.widgets.timer import _dis


class Network:
    PREFIX = "network"
    TITLE = "Wi-Fi"
    ICON = icons.wifi_off
    MENU_ICON = icons.chevron_right

    def __init__(self, widgets):
        self._w = widgets
        self.client = NetworkClient()
        self._btn = None
        self._state = None

    def bind(self, button):
        self._btn = button
        self._state = WifiIconState(
            self.client,
            on_icon=button.set_icon,
            on_subtitle=self._on_subtitle,
            on_status=self._on_status,
        )
        self._state.start()

    def update_state(self):
        pass  # состояние ведёт WifiIconState

    def toggle(self):
        wifi = self.client.wifi_device
        if wifi:
            wifi.toggle_wifi()

    def open_menu(self):
        if self._w:
            self._w.dashboard.board.show_network()

    def _on_status(self, status):
        if self._btn:
            _dis(self._btn.sw, status.disabled)

    def _on_subtitle(self, ssid):
        if not self._btn:
            return
        if ssid:
            self._btn.show_subtitle(short_ssid(ssid))
        else:
            self._btn.hide_subtitle()

    def cleanup(self):
        if self._state:
            self._state.stop()
            self._state = None
        self.client.cleanup()
        self._btn = None
        self._w = None