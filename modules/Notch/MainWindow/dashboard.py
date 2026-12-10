import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

from fabric.widgets.box import Box

from modules.Notch.MainWindow.Dashboard.calendar import Calendar
from modules.Notch.MainWindow.Dashboard.time import TimeWidget
from modules.Notch.MainWindow.Dashboard.buttons import Buttons
from modules.Notch.MainWindow.Dashboard.controls import ControlSliders
from modules.Notch.MainWindow.Dashboard.systemtray import SystemTray
from modules.Notch.MainWindow.Dashboard.metrics import Metrics
from modules.Notch.MainWindow.Dashboard.board import Board


class Dashboard(Box):
    def __init__(self, notch, **kwargs):
        super().__init__(
            name="dash-widgets",
            h_align="fill", v_align="fill",
            h_expand=True, v_expand=True,
            visible=True,
            **kwargs,
        )

        self.notch = notch
        self.time_widget = TimeWidget()
        self.calendar = Calendar(view_mode="month")

        self._size_group_left = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._size_group_left.add_widget(self.time_widget)
        self._size_group_left.add_widget(self.calendar)

        # Buttons владеет клиентами, но обращается к board только в обработчиках кликов,
        # поэтому порядок создания безопасен.
        self.buttons = Buttons(dashboard=self)
        self.board = Board(
            network_client=self.buttons.network_client,
            bluetooth_client=self.buttons.bluetooth_client,
        )

        self.controls = ControlSliders()
        self.metrics = Metrics(widgets=self)
        self.systray = SystemTray(pixel_size=20)

        self._size_group_right = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._size_group_right.add_widget(self.metrics)
        self._size_group_right.add_widget(self.systray)

        metrics_tray_col = Box(
            name="metrics-tray-col", orientation="v", spacing=8,
            h_expand=False, v_expand=True, v_align="fill",
        )
        metrics_tray_col.pack_start(self.metrics, True, True, 0)
        metrics_tray_col.pack_end(self.systray, False, False, 0)

        self._root_container = Box(
            name="container-2", orientation="v", spacing=8,
            h_expand=True, v_expand=True,
            children=(
                Box(
                    name="top-row", orientation="h", spacing=8,
                    h_expand=True, v_expand=False, v_align="start",
                    children=(
                        self.time_widget,
                        Box(
                            name="buttons-controls-col", orientation="v", spacing=8,
                            h_expand=True, v_expand=True, v_align="fill",
                            children=(
                                Box(v_align="start", v_expand=False, h_expand=True,
                                    children=(self.buttons,)),
                                Box(orientation="v", v_expand=True, v_align="center",
                                    h_expand=True, children=(self.controls,)),
                            ),
                        ),
                    ),
                ),
                Box(
                    name="container-1", orientation="h", spacing=8,
                    h_expand=True, v_expand=True,
                    children=(
                        Box(
                            name="container-sub-1", spacing=8,
                            h_expand=True, v_expand=True,
                            children=(self.calendar, self.board),
                        ),
                        metrics_tray_col,
                    ),
                ),
            ),
        )

        self.add(self._root_container)

    def cleanup(self) -> None:
        for widget in (
            self.board,
            self.controls,
            self.buttons,
            self.time_widget,
            self.systray,
        ):
            widget.cleanup()

        self.remove(self._root_container)
        self._root_container.destroy()