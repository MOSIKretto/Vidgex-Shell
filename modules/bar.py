import weakref

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import GtkLayerShell

from fabric.hyprland.widgets import get_hyprland_connection
from fabric.widgets.box import Box
from fabric.widgets.centerbox import CenterBox

from modules.Bar.quickPanel import QuickPanel
from modules.Bar.workspaces import AxisWindow, SideBarWindow

from services.wayland import WaylandWindow


class Bar(WaylandWindow):
    def __init__(self, monitor_id=0, notch=None):
        super().__init__(exclusivity=36, monitor_id=monitor_id)
        self.mid = monitor_id
        self.notch = notch
        if GtkLayerShell.is_layer_window(self):
            GtkLayerShell.set_exclusive_zone(self, 36)
        self.anchor = "left top right"
        self.margin = "0px -8px 0px -8px"
        self.conn = get_hyprland_connection()
        self.sidebar = SideBarWindow(conn=self.conn, monitor_id=self.mid)
        self.sidebar.show_all()
        self.quick_panel = QuickPanel(monitor=self.mid)
        self.top_window = AxisWindow(conn=self.conn, monitor_id=self.mid)
        self.ws = self.top_window.ws
        self._build()
        self.connect("destroy", lambda _: self.cleanup())

    @property
    def notch(self):
        return self._notch() if self._notch else None

    @notch.setter
    def notch(self, value):
        self._notch = weakref.ref(value) if value else None

    def _build(self):
        self.dt = self.quick_panel.clock
        self.lang_eb = self.quick_panel.language

        power = Box(
            name="power-battery-container",
            spacing=4,
            v_align="fill",
            children=[self.quick_panel.trigger_strip],
        )
        self.quick_panel.bind_width_to(power)

        self.nb = CenterBox(
            name="bar-inner",
            v_align="start",
            start_children=Box(
                name="bar-group-left",
                v_align="start",
                children=[self.top_window.island, self.top_window.cap],
            ),
            end_children=Box(
                name="bar-group-right",
                orientation="v",
                v_align="start",
                children=[
                    Box(
                        name="bar-group-right-top",
                        v_align="start",
                        children=[power],
                    )
                ],
            ),
        )
        self.add(self.nb)

    def cleanup(self):
        if self.conn is None:
            return
        self.conn = self._notch = None
        self.quick_panel.cleanup()
        for w in (self.top_window, self.sidebar, self.quick_panel):
            w.destroy()