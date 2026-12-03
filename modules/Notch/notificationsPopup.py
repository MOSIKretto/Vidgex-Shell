from typing import Callable

from gi.repository import GLib

from fabric.widgets.box import Box
from fabric.widgets.label import Label

from services.Demons.Notifications.notificationServer import NotificationServer


class NotificationsPopup(Box):
    def __init__(
        self,
        is_blocked: Callable[[], bool],
        on_show: Callable[[], None],
        on_hide: Callable[[], None],
    ):
        super().__init__(
            name="notch-notification-popup",
            orientation="v",
            h_expand=True,
        )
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
        server.connect("notification-added", self._on_notification_added)

    def dismiss(self) -> None:
        """Убирает текущее уведомление (при раскрытии MainWindow)."""
        self._release()

    def _on_notification_added(self, server, notif_id: int) -> None:
        data = server.get_data(notif_id)
        image = server.make_image(data.thumbnail) if data.thumbnail is not None else None
        self._show(data, image)

    def _show(self, data, image) -> None:
        if self._is_blocked():
            GLib.idle_add(self._discard, data)
            return

        superseded = self._release()
        if superseded is not None:
            superseded.close("unknown")

        self._current = data
        self._closed_handler = data.connect_closed(self._on_closed)
        box = self._build_box(data, image)
        self._inner.add(box)
        box.show_all()
        self._on_show()

        # таймер только если приложение явно запросило таймаут
        if data.timeout > 0:
            self._timeout_id = GLib.timeout_add(data.timeout, self._on_timeout)

    def _build_box(self, data, image) -> Box:
        image_box = Box(name="notification-image")
        if image is not None:
            image_box.add(image)

        summary = Label(
            name="notification-summary",
            label=data.summary,
            h_align="start",
            max_chars_width=20,
            ellipsization="end",
        )
        app_name = Label(
            name="notification-app-name",
            label=data.app_name,
            h_align="start",
            max_chars_width=12,
            ellipsization="end",
        )
        text_children = [
            Box(name="notification-summary-box",
                children=[summary, Box(name="notif-sep"), app_name])
        ]
        if data.body:
            text_children.append(
                Label(
                    name="notification-body",
                    markup=data.body_markup,
                    h_align="start",
                    max_chars_width=40,
                    ellipsization="end",
                )
            )

        content = Box(
            name="notification-content",
            spacing=8,
            h_expand=True,
            children=[
                image_box,
                Box(name="notification-text", orientation="v", v_align="center",
                    h_expand=True, children=text_children),
            ],
        )
        return Box(name="notification-box", orientation="v", h_expand=True,
                   children=[content])

    def _release(self):
        """Останавливает таймер, убирает виджет и возвращает данные текущего уведомления."""
        if self._timeout_id is not None:
            GLib.source_remove(self._timeout_id)
            self._timeout_id = None

        data, self._current = self._current, None
        if data is not None:
            data.disconnect_closed(self._closed_handler)
            for child in self._inner.get_children():
                child.destroy()
        return data

    @staticmethod
    def _discard(data) -> bool:
        data.close("unknown")
        return False

    def _on_timeout(self) -> bool:
        self._timeout_id = None
        self._release().close("expired")
        self._on_hide()
        return False

    def _on_closed(self, _reason) -> None:
        self._release()
        self._on_hide()