import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GObject

from fabric.widgets.box import Box

from modules.Bar.Workspaces.bars import TopWorkspaces
from services.wayland import WaylandWindow as Window


_EDGE_PX = 8
_CAP_PX = 8
_CAP_ON_CLASS = "shown"
_ISLAND_ROUND_CLASS = "island-round"
_COLLAPSED_PX = 2

class DetachedTopWorkspaces(TopWorkspaces):
    on_flush_change = None

    def _make_leading_widget(self):
        # Сохраняем созданный ведущий виджет в num_box для внешнего островка, но не монтируем его в ось
        self.num_box = super()._make_leading_widget()
        return None

    def set_flush(self, flush: bool):
        prev = self._flush
        super().set_flush(flush)
        if self._flush != prev and self.on_flush_change:
            self.on_flush_change(self._flush)


class AxisWindow(Window):
    def __init__(self, conn, monitor_id=0):
        super().__init__(
            layer="top",
            exclusivity="normal",
            monitor_id=monitor_id,
            visible=False,
        )
        self._destroyed = False
        self._island_width = 0
        self._cap_on = False
        self._collapsed = False
        self._flush = False
        self._island_round = False
        self.anchor = "left top"

        self.ws = DetachedTopWorkspaces(conn=conn, v_align="center", h_align="start")
        self.island = self.ws.num_box
        self.cap = Box(name="axis-cap")
        self.cap.set_size_request(_CAP_PX, -1)

        self._sync_margin(self.island.get_preferred_width()[1])

        start_container = Box(name="start-container", spacing=4, v_align="start", children=[self.ws])
        left_group = Box(name="bar-group-left", orientation="h", spacing=0, v_align="start", children=[start_container])
        self.add(Box(name="bar-inner", orientation="h", h_align="start", v_align="start", children=[left_group]))

        self._island_hid = self.island.connect("size-allocate", self._on_island_allocate)
        self._ws_hid = self.ws.connect("size-allocate", self._on_ws_allocate)
        self.ws.on_flush_change = self._on_flush_change
        self.connect("destroy", self._on_destroy)
        self.show()

    def _sync_margin(self, island_width: int):
        if island_width != self._island_width:
            self._island_width = island_width
            self.margin = f"0px 0px 0px {island_width - _EDGE_PX}px"

    def _sync_island(self):
        if self._destroyed:
            return
        rounded = self._collapsed and not self._flush
        if rounded != self._island_round:
            self._island_round = rounded
            (self.island.add_style_class if rounded else self.island.remove_style_class)(_ISLAND_ROUND_CLASS)

    def _on_island_allocate(self, _, alloc):
        if alloc.width > 0:
            self._sync_margin(alloc.width)

    def _on_flush_change(self, flush: bool):
        self._flush = flush
        self._sync_island()

    def _on_ws_allocate(self, _, alloc):
        if self._destroyed:
            return
        cap_on = alloc.width >= _CAP_PX
        if cap_on != self._cap_on:
            self._cap_on = cap_on
            (self.cap.add_style_class if cap_on else self.cap.remove_style_class)(_CAP_ON_CLASS)

        collapsed = alloc.width < _COLLAPSED_PX
        if collapsed != self._collapsed:
            self._collapsed = collapsed
            opacity = 0.0 if collapsed else 1.0
            self.ws.set_opacity(opacity)
            self._sync_island()

    def _on_destroy(self, *_):
        if self._destroyed:
            return
        self._destroyed = True
        self.ws.on_flush_change = None
        if GObject.signal_handler_is_connected(self.island, self._island_hid):
            self.island.disconnect(self._island_hid)
        if GObject.signal_handler_is_connected(self.ws, self._ws_hid):
            self.ws.disconnect(self._ws_hid)