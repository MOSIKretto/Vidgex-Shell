import json

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from fabric.hyprland.widgets import get_hyprland_connection
from fabric.widgets.box import Box
from fabric.widgets.centerbox import CenterBox
from fabric.widgets.image import Image
from fabric.widgets.label import Label
from fabric.widgets.revealer import Revealer
from fabric.widgets.stack import Stack

from modules.Notch.controlsOsd import ControlOSD
from modules.Notch.mainWindow import MainWindow
from modules.Notch.notificationsPopup import NotificationsPopup

from services.Icons.getIcons import resolve_app_pixbuf
from services.wayland import WaylandWindow


class Notch(WaylandWindow):
    def __init__(self):
        super().__init__(anchor="top", margin="-36px 0px 0px 0px", monitor=0)

        self._cw: str | None = None
        self._last_win = None
        self._osd_timer = None
        self._conn = get_hyprland_connection()

        self._build()

        for ev in ("workspace", "activewindow", "closewindow", "focusedmon"):
            self._conn.connect(f"event::{ev}", self._refresh)
        self.compact.connect(
            "button-press-event", lambda *_: self.toggle_notch() or True
        )

        self.show_all()
        self._refresh()

    def _build(self) -> None:
        self.win_ic = Image(
            name="notch-window-icon",
            icon_name="application-x-executable",
            icon_size=20,
        )
        self.ws_lbl = Label(name="workspace-label", label="Workspace 1")
        self.awc = Box(
            name="active-window-container",
            spacing=8,
            v_align="center",
            children=[self.win_ic, self.ws_lbl],
        )

        self.cs = Stack(
            name="notch-compact-stack",
            transition_type="slide-up-down",
            transition_duration=220,
        )
        self.cs.set_interpolate_size(True)
        self.cs.add_named(
            Box(name="active-window-box", h_align="center", v_align="center",
                children=[self.awc]),
            "window",
        )
        self.cs.add_named(ControlOSD(on_changed=self._on_ctrl_changed), "control")

        self.compact = Gtk.EventBox(name="notch-compact", visible=True)
        self.compact.add(
            Box(name="compact-content", h_align="center", v_align="center",
                children=[self.cs])
        )
        self.compact.set_size_request(290, 36)

        self.main_window = MainWindow(notch=self)
        self.main_window.set_size_request(1093, 472)

        self.notif_popup = NotificationsPopup(
            is_blocked=lambda: self._cw not in (None, "notification"),
            on_show=self.open_notification,
            on_hide=self.close_notification,
        )
        self.notif_popup.set_size_request(360, -1)

        notif_box = Gtk.EventBox(name="notch-notification-box")
        notif_box.set_above_child(True)
        notif_box.add(self.notif_popup)
        notif_box.connect("button-press-event", lambda *_: self._on_notif_click())
        self.notif_box = notif_box

        self.stack = Stack(
            name="notch-content",
            transition_type="crossfade",
            transition_duration=200,
        )
        self.stack.add_named(self.compact, "compact")
        self.stack.add_named(self.main_window, "main_window")
        self.stack.add_named(self.notif_box, "notification")
        for s in ("panel", "bottom", "Top"):
            self.stack.add_style_class(s)
        self.stack.set_interpolate_size(True)
        self.stack.set_homogeneous(False)

        self.nb = CenterBox(name="notch-box", center_children=self.stack)
        self.nb.add_style_class("notch")

        revealer = Revealer(name="notch-revealer", child_revealed=True, child=self.nb)
        revealer.set_size_request(-1, 1)

        hover_box = Gtk.EventBox(
            name="notch-hover-eventbox",
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.START,
        )
        hover_box.add(Box(name="notch-complete", children=[revealer]))
        hover_box.set_size_request(-1, 4)

        self.add(
            Box(
                name="notch-root-container",
                h_align="center",
                v_align="start",
                children=[self.notif_popup.side_left, hover_box,
                          self.notif_popup.side_right],
            )
        )

    # OSD
    def _on_ctrl_changed(self) -> None:
        if self._cw:
            return
        self._stop_osd()
        self.cs.set_visible_child_name("control")
        self._osd_timer = GLib.timeout_add(2200, self._hide_osd)

    def _hide_osd(self) -> bool:
        self._osd_timer = None
        self.cs.set_visible_child_name("window")
        return False

    def _stop_osd(self) -> None:
        if self._osd_timer is not None:
            GLib.source_remove(self._osd_timer)
            self._osd_timer = None

    # панель
    def _open_panel(self) -> None:
        self._stop_osd()
        self.cs.set_visible_child_name("window")
        self.nb.add_style_class("open")
        self.stack.add_style_class("open")

    def _close_panel(self) -> None:
        self.nb.remove_style_class("open")
        self.stack.remove_style_class("open")
        self._cw = None
        self.stack.set_visible_child(self.compact)
        self._refresh()

    def open_notification(self) -> None:
        self._open_panel()
        self._cw = "notification"
        self.stack.set_visible_child(self.notif_box)

    def close_notification(self) -> None:
        if self._cw == "notification":
            self._close_panel()

    def _on_notif_click(self) -> bool:
        self.toggle_notch()
        GLib.idle_add(self.notif_popup.dismiss)
        return True

    def toggle_notch(self, name: str | None = None) -> None:
        if name is None:
            if self._cw not in (None, "notification"):
                return self.close_notch()
            name = self.main_window.current_section
        elif self._cw == name:
            return self.close_notch()

        self._open_panel()
        self.keyboard_mode = "exclusive"
        self.stack.set_visible_child(self.main_window)
        self.main_window.go_to_section(name)
        self._cw = name

    def close_notch(self) -> None:
        self.keyboard_mode = "none"
        self._close_panel()

    # активное окно
    def _refresh(self, *_) -> None:
        if self._cw:
            return
        try:
            ws = json.loads(self._conn.send_command("j/activeworkspace").reply)["id"]
            win = json.loads(self._conn.send_command("j/activewindow").reply)
        except (OSError, ValueError, KeyError):
            return

        cls = (win.get("class") or win.get("initialClass") or "").strip()
        if (ws, cls) == self._last_win:
            return
        self._last_win = (ws, cls)

        self.ws_lbl.set_label(f"Workspace {ws}")
        if not cls:
            self.win_ic.hide()
            self.awc.set_spacing(0)
            return

        px = resolve_app_pixbuf(cls, 20)
        if px:
            self.win_ic.set_from_pixbuf(px)
        else:
            self.win_ic.set_from_icon_name("application-x-executable-symbolic", 20)
        self.win_ic.show()
        self.awc.set_spacing(8)