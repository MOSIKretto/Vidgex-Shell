from gi.repository import GLib

from fabric.widgets.box import Box
from fabric.widgets.label import Label

from services.Demons.Notifications.notificationServer import NotificationServer


class NotificationsPopup(Box):
    def __init__(self, is_blocked, on_show, on_hide):
        super().__init__(name="notch-notification-popup", orientation="v", h_expand=True)
        self._is_blocked = is_blocked
        self._on_show = on_show
        self._on_hide = on_hide

        self._current = None
        self._closed_handler = None
        self._timeout_id = None

        self.side_left = Box(name="notification-side-left")
        self.side_right = Box(name="notification-side-right")

        self._inner = Box(name="notch-notification-inner", orientation="v", h_expand=True)
        self.add(self._inner)

        server = NotificationServer.get_default()
        server.attach(self)
        server.connect("notification-added", self._on_added)

    def dismiss(self) -> None:
        if self._timeout_id is not None:
            GLib.source_remove(self._timeout_id)
            self._timeout_id = None
        if self._current is not None:
            self._current.disconnect_closed(self._closed_handler)
            self._current = None
        for child in self._inner.get_children():
            child.destroy()

    def _on_added(self, server, notif_id: int) -> None:
        data = server.get_data(notif_id)

        if self._is_blocked():
            GLib.idle_add(lambda: data.close("unknown") or False)
            return

        old = self._current
        self.dismiss()
        if old is not None:
            old.close("unknown")

        image_box = Box(name="notification-image")
        if data.thumbnail is not None:
            image_box.add(server.make_image(data.thumbnail))

        text = [
            Box(name="notification-summary-box", children=[
                Label(name="notification-summary", label=data.summary,
                      h_align="start", max_chars_width=20, ellipsization="end"),
                Box(name="notif-sep"),
                Label(name="notification-app-name", label=data.app_name,
                      h_align="start", max_chars_width=12, ellipsization="end"),
            ])
        ]
        if data.body:
            text.append(
                Label(name="notification-body", markup=data.body_markup,
                      h_align="start", max_chars_width=40, ellipsization="end")
            )

        box = Box(name="notification-box", orientation="v", h_expand=True, children=[
            Box(name="notification-content", spacing=8, h_expand=True, children=[
                image_box,
                Box(name="notification-text", orientation="v", v_align="center",
                    h_expand=True, children=text),
            ])
        ])

        self._current = data
        self._closed_handler = data.connect_closed(self._on_closed)
        self._inner.add(box)
        box.show_all()
        self._on_show()

        if data.timeout > 0:
            self._timeout_id = GLib.timeout_add(data.timeout, self._on_timeout)

    def _on_timeout(self) -> bool:
        self._timeout_id = None
        data = self._current
        self.dismiss()
        data.close("expired")
        self._on_hide()
        return False

    def _on_closed(self, _reason) -> None:
        self.dismiss()
        self._on_hide()