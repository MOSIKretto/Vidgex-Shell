from fabric.widgets.box import Box
from fabric.widgets.stack import Stack

from modules.Notch.MainWindow.Dashboard.Board.notificationHistory import NotificationHistory
from modules.Notch.MainWindow.Dashboard.Board.network import NetworkConnections
from modules.Notch.MainWindow.Dashboard.Board.bluetooth import BluetoothConnections


class Board(Box):
    NOTIFICATIONS = "notifications"
    NETWORK = "network"
    BLUETOOTH = "bluetooth"

    def __init__(self, network_client, bluetooth_client, **kwargs):
        super().__init__(
            name="applet-stack",
            h_align="fill",
            h_expand=True,
            v_expand=True,
            **kwargs,
        )

        self.network_client = network_client
        self.bluetooth_client = bluetooth_client

        self.notifications = NotificationHistory()
        self.network = NetworkConnections(widgets=self)
        self.bluetooth = BluetoothConnections(widgets=self)

        self._stack = Stack(
            transition_type="slide-left-right",
            transition_duration=480,
            h_expand=True,
            v_expand=True,
        )
        for name, page in (
            (self.NOTIFICATIONS, self.notifications),
            (self.NETWORK, self.network),
            (self.BLUETOOTH, self.bluetooth),
        ):
            self._stack.add_named(page, name)

        self.add(self._stack)

    def show_page(self, name: str) -> None:
        self._stack.set_visible_child_name(name)

    def show_notif(self) -> None:
        self.show_page(self.NOTIFICATIONS)

    def show_network(self) -> None:
        self.show_page(self.NETWORK)

    def show_bt(self) -> None:
        self.show_page(self.BLUETOOTH)

    def cleanup(self) -> None:
        self.network.cleanup()
        self.bluetooth.cleanup()
        self.remove(self._stack)
        self._stack.destroy()