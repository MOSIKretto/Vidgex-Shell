import json

from gi.repository import GLib, Gtk

from fabric.hyprland.service import Hyprland
from fabric.widgets.box import Box
from fabric.widgets.revealer import Revealer
from fabric.widgets.shapes import Corner

from services.wayland import WaylandWindow


class MyCorner(Box):
    def __init__(self, corner: str, size: int = 20):
        super().__init__(
            name="corner-container",
            children=(Corner(name="corner", orientation=corner, size=size),),
        )


class Corners(WaylandWindow):
    def __init__(self):
        super().__init__(
            layer="overlay",
            anchor="top bottom left right",
            exclusivity="none",
            pass_through=True,
        )

        self._shown = True

        # Базовые нижние углы экрана
        self.corners_box = Box(
            name="all-corners",
            orientation="v",
            children=(
                Box(v_expand=True),
                Box(
                    name="bottom-corners",
                    orientation="h",
                    children=(
                        MyCorner("bottom-left"),
                        Box(h_expand=True),
                        MyCorner("bottom-right"),
                    ),
                ),
            ),
        )
        self.add(self.corners_box)
        self.show_all()

        # Слушатель полноэкранного режима для скрытия нижних углов
        self.hyprland = Hyprland()
        for event in ("fullscreen", "workspace", "activewindow", "closewindow", "focusedmon"):
            self.hyprland.connect(f"event::{event}", self._refresh_fullscreen)

        # Запуск сканирования и авто-монтирования углов к виджетам
        self._hook_retries = 0
        GLib.idle_add(self._auto_hook_panels)

    def _refresh_fullscreen(self, *_) -> None:
        try:
            reply = self.hyprland.send_command("j/activeworkspace").reply
            show = not json.loads(reply).get("hasfullscreen", False)
        except Exception:
            show = True

        if show != self._shown:
            self._shown = show
            self.corners_box.set_visible(show)

    def _find_by_name(self, parent, name: str):
        if not hasattr(parent, "get_children"):
            return None
        if parent.get_name() == name:
            return parent
        for child in parent.get_children():
            res = self._find_by_name(child, name)
            if res is not None:
                return res
        return None

    def _auto_hook_panels(self) -> bool:
        """
        Геометрический детектор: инспектирует виджеты всех верхнеуровневых окон,
        находит внешние стыки 90° и монтирует скругления.
        """
        for win in Gtk.Window.list_toplevels():
            if win == self or not win.get_visible():
                continue

            # 1. Скругление верхних углов Notch (стык 90° с верхним краем)
            notch_box = self._find_by_name(win, "notch-box")
            if notch_box and not getattr(notch_box, "_corners_done", False):
                notch_box._corners_done = True
                c_left = Box(
                    name="notch-corner-left",
                    orientation="v",
                    h_align="start",
                    children=[MyCorner("top-right")],
                )
                c_right = Box(
                    name="notch-corner-right",
                    orientation="v",
                    h_align="end",
                    children=[MyCorner("top-left")],
                )
                if hasattr(notch_box, "set_start_children"):
                    notch_box.set_start_children(c_left)
                    notch_box.set_end_children(c_right)
                elif hasattr(notch_box, "start_children"):
                    notch_box.start_children = c_left
                    notch_box.end_children = c_right
                c_left.show_all()
                c_right.show_all()

            # 2. Скругление левого островка Bar (AxisWindow / Workspaces)
            left_group = self._find_by_name(win, "bar-group-left")
            if left_group and not getattr(left_group, "_corners_done", False):
                children = left_group.get_children()
                has_cap = any(c.get_name() == "axis-cap" for c in children)
                has_start = any(c.get_name() == "start-container" for c in children)

                # Статический угол на основном баре
                if has_cap:
                    left_group._corners_done = True
                    corner_static = Box(
                        name="bar-left-corner",
                        orientation="v",
                        v_align="start",
                        h_align="start",
                        style="margin-left: -8px;",
                        children=[MyCorner("top-left")],
                    )
                    left_group.add(corner_static)
                    corner_static.show_all()

                # Динамический угол в AxisWindow (скрывается при схлопывании оси)
                elif has_start:
                    left_group._corners_done = True
                    axis_corner = Box(
                        name="bar-left-corner",
                        orientation="v",
                        v_align="start",
                        h_align="start",
                        children=[MyCorner("top-left")],
                    )
                    left_group.add(axis_corner)
                    axis_corner.show_all()

                    ws = getattr(win, "ws", None)
                    if ws:
                        def _sync_axis_corner(_, alloc, c=axis_corner):
                            c.set_opacity(0.0 if alloc.width < 2 else 1.0)
                        ws.connect("size-allocate", _sync_axis_corner)

            # 3. Скругление правого островка Bar (QuickPanel triggers & Power)
            rt = self._find_by_name(win, "bar-group-right-top")
            if rt and not getattr(rt, "_corners_done", False):
                rt._corners_done = True
                c_right_top = Box(
                    name="bar-right-corner",
                    orientation="v",
                    v_align="start",
                    h_align="end",
                    children=[MyCorner("top-right")],
                )
                rt.pack_start(c_right_top, False, False, 0)
                rt.reorder_child(c_right_top, 0)
                c_right_top.show_all()

            rg = self._find_by_name(win, "bar-group-right")
            if rg and not getattr(rg, "_corners_bottom_done", False):
                rg._corners_bottom_done = True
                c_right_bottom = Box(
                    name="bar-right-bottom-corner",
                    orientation="v",
                    v_align="start",
                    h_align="end",
                    children=[MyCorner("top-right")],
                )
                rg.add(c_right_bottom)
                c_right_bottom.show_all()

            # 4. Скругление выпадающего левого SideBar
            panel_col = getattr(win, "panel_col", None)
            if panel_col and not getattr(panel_col, "_corners_done", False):
                panel_col._corners_done = True
                sb_bottom = Box(
                    name="sidebar-bottom-corner",
                    h_align="start",
                    v_align="start",
                    children=[MyCorner("top-left")],
                )
                panel_col.add(sb_bottom)
                sb_bottom.show_all()

            wrapper = getattr(win, "wrapper", None)
            if wrapper and not getattr(wrapper, "_corners_top_done", False):
                wrapper._corners_top_done = True
                sb_top = Box(
                    name="sidebar-top-corner",
                    h_align="start",
                    v_align="start",
                    children=[MyCorner("top-left")],
                )
                revealer_top = Revealer(
                    transition_type="slide-down",
                    transition_duration=200,
                    child_revealed=True,
                    child=sb_top,
                )
                wrapper.add(revealer_top)
                revealer_top.show_all()

                def _sync_sb_top(*_):
                    if hasattr(win, "ws") and not getattr(win, "_destroyed", False):
                        revealer_top.set_reveal_child(
                            win.ws.has_multiple_cols or getattr(win, "_force_revealed", False) or getattr(win, "_is_hidden", False)
                        )
                revealer = getattr(win, "revealer", None)
                if revealer:
                    revealer.connect("notify::child-revealed", _sync_sb_top)

            # 5. Скругление карточки QuickPanel
            card = getattr(win, "card", None)
            rev = getattr(win, "revealer", None)
            if card and rev and not getattr(card, "_corners_done", False):
                card._corners_done = True
                corner_row = Box(
                    orientation="h",
                    children=[
                        Box(h_expand=True),
                        Box(name="quick-panel-bottom-corner", children=[MyCorner("top-right")]),
                    ],
                )
                rev.remove(card)
                wrapped_card = Box(orientation="v", children=[card, corner_row])
                rev.add(wrapped_card)
                wrapped_card.show_all()

        # Повторяем несколько раз с интервалом, пока все окна не инициализируются
        self._hook_retries += 1
        if self._hook_retries < 15:
            GLib.timeout_add(100, self._auto_hook_panels)
        return False