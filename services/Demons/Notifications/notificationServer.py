import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from fabric.core.service import Signal
from fabric.notifications.service import Notification, Notifications
from fabric.widgets.box import Box
from gi.repository import GdkPixbuf, GLib, Gtk, Pango

import services.Icons.icons as icons
from services.Demons.Notifications.glyph import GlyphSound, SideGlyph
from services.Icons.getIcons import resolve_app_pixbuf

_CACHE = GLib.get_user_cache_dir() + "/vidgex-shell"
_DND_FLAG = Path(_CACHE, "dnd")

# app_name / desktop_entry, с которыми шелл шлёт собственные уведомления (в нижнем регистре)
_SELF_APP_NAMES = frozenset({"vidgex-shell"})

THUMBNAIL_SIZE = 48
_MAX_SUMMARY = 80
_MAX_BODY = 150
_MAX_APP_NAME = 30
_MAX_ACTION_LABEL = 20

_SHELL_ICON_CLASS = "notification-shell-icon"

_LEFT_GLYPH_STYLE = "margin-right: -10px; margin-top: -8px;"
_RIGHT_GLYPH_STYLE = "margin-left: -10px; margin-top: -8px;"

# Прозрачные pixbuf-маркеры: по ним make_image узнаёт уведомление шелла
_shell_marker_cache: dict[int, GdkPixbuf.Pixbuf] = {}


def _safe_markup(text: str) -> str:
    try:
        Pango.parse_markup(text, -1, "\0")
        return text
    except GLib.Error:
        return GLib.markup_escape_text(text)


def _shell_icon_pixbuf(size: int) -> GdkPixbuf.Pixbuf:
    """Прозрачный маркер вместо настоящей картинки."""
    pb = _shell_marker_cache.get(size)
    if pb is None:
        pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, size, size)
        pb.fill(0x00000000)
        _shell_marker_cache[size] = pb
    return pb


def _is_shell_pixbuf(pixbuf: GdkPixbuf.Pixbuf | None) -> bool:
    return pixbuf is not None and any(pixbuf is p for p in _shell_marker_cache.values())


def _is_shell_notification(raw: Notification) -> bool:
    app_name = str(raw.app_name or "").strip().lower()
    desktop_entry = str(getattr(raw, "desktop_entry", None) or "").strip().lower()
    return app_name in _SELF_APP_NAMES or desktop_entry in _SELF_APP_NAMES


class NotificationData:
    __slots__ = (
        "id",
        "uuid",
        "timestamp",
        "app_name",
        "summary",
        "body",
        "body_markup",
        "timeout",
        "thumbnail",
        "actions",
        "_raw",
    )

    def __init__(self, raw: Notification, notif_id: int, glyph_timeout: int = 2000) -> None:
        self._raw = raw
        self.id = notif_id
        self.uuid = uuid4().hex
        self.timestamp = datetime.now()

        self.app_name = (raw.app_name or "Unknown")[:_MAX_APP_NAME]
        self.summary = str(raw.summary or "")[:_MAX_SUMMARY]
        self.body = str(raw.body or "")[:_MAX_BODY]
        self.body_markup = _safe_markup(self.body)

        # Системное уведомление шелла держится ровно столько, сколько длится глиф
        if _is_shell_notification(raw):
            self.timeout = glyph_timeout
        else:
            self.timeout = raw.timeout

        self.thumbnail = self._load_app_icon(raw)
        self.actions = self._build_actions(raw)

    @staticmethod
    def _load_app_icon(raw: Notification) -> GdkPixbuf.Pixbuf | None:
        if _is_shell_notification(raw):
            return _shell_icon_pixbuf(THUMBNAIL_SIZE)

        key = str(getattr(raw, "desktop_entry", None) or raw.app_name or "").strip()
        if not key:
            return None
        try:
            return resolve_app_pixbuf(key, THUMBNAIL_SIZE)
        except Exception as e:
            print(f"[NotificationData] иконка приложения '{key}': {e}")
            return None

    def _build_actions(self, raw: Notification) -> tuple:
        return tuple(
            (str(a.label)[:_MAX_ACTION_LABEL], self._bind_action(a)) for a in raw.actions
        )

    def _bind_action(self, action):
        def run() -> None:
            action.invoke()
            self._raw.close("dismissed-by-user")

        return run

    def close(self, reason: str = "dismissed-by-user") -> None:
        self._raw.close(reason)

    def connect_closed(self, callback) -> int:
        return self._raw.connect("closed", lambda _n, reason: callback(reason))

    def disconnect_closed(self, handler_id: int) -> None:
        self._raw.disconnect(handler_id)


class NotificationServer(Notifications):
    _default: "NotificationServer | None" = None

    @Signal
    def notification_dnd_added(self, notification_id: int) -> None: ...

    @classmethod
    def get_default(cls) -> "NotificationServer":
        if NotificationServer._default is None:
            raise RuntimeError(
                "NotificationServer не создан: создайте его в main.py до Notch"
            )
        return NotificationServer._default

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        os.makedirs(_CACHE, exist_ok=True)
        self._dnd = _DND_FLAG.exists()
        self._cleaned = False
        self._attached = False
        self._data: dict[int, NotificationData] = {}

        self._left_glyph = SideGlyph("left")
        self._right_glyph = SideGlyph("right")
        self._sound = GlyphSound()
        self.connect("notification-added", self._on_notification_added)

        NotificationServer._default = self

    @property
    def glyph_duration(self) -> int:
        """Длительность проигрыша глифа в миллисекундах."""
        for target in (
            getattr(self, "_left_glyph", None),
            getattr(self, "_right_glyph", None),
            getattr(self, "_sound", None),
            SideGlyph,
            GlyphSound,
        ):
            if target is None:
                continue
            for attr in (
                "duration_ms",
                "duration",
                "DURATION_MS",
                "DURATION",
                "_duration_ms",
                "_duration",
                "total_duration",
                "animation_duration",
            ):
                val = getattr(target, attr, None)
                if isinstance(val, (int, float)) and val > 0:
                    return int(val * 1000) if val < 50 else int(val)

        try:
            import services.Demons.Notifications.glyph as _gm

            for attr in ("GLYPH_DURATION_MS", "GLYPH_DURATION", "DURATION_MS", "DURATION"):
                val = getattr(_gm, attr, None)
                if isinstance(val, (int, float)) and val > 0:
                    return int(val * 1000) if val < 50 else int(val)
        except Exception:
            pass

        return 2000

    @property
    def dnd(self) -> bool:
        return self._dnd

    @dnd.setter
    def dnd(self, value: bool) -> None:
        self._dnd = value
        if value:
            _DND_FLAG.touch()
        else:
            _DND_FLAG.unlink(missing_ok=True)

    def get_data(self, notif_id: int) -> NotificationData:
        data = self._data.get(notif_id)
        if data is None:
            data = self._prepare(notif_id)
        return data

    @staticmethod
    def make_image(pixbuf: GdkPixbuf.Pixbuf) -> Gtk.Widget:
        if _is_shell_pixbuf(pixbuf):
            size = pixbuf.get_width()
            label = Gtk.Label()
            label.set_markup(icons.hash)
            label.set_size_request(size, size)
            label.set_halign(Gtk.Align.CENTER)
            label.set_valign(Gtk.Align.START)
            label.get_style_context().add_class(_SHELL_ICON_CLASS)
            return label

        img = Gtk.Image.new_from_pixbuf(pixbuf)
        img.set_valign(Gtk.Align.START)
        return img

    @staticmethod
    def is_shell_app(app_name) -> bool:
        return str(app_name or "").strip().lower() in _SELF_APP_NAMES

    @staticmethod
    def is_shell_pixbuf(pixbuf: GdkPixbuf.Pixbuf | None) -> bool:
        return _is_shell_pixbuf(pixbuf)

    @staticmethod
    def shell_icon_pixbuf(size: int = THUMBNAIL_SIZE) -> GdkPixbuf.Pixbuf:
        return _shell_icon_pixbuf(size)

    @staticmethod
    def safe_markup(text: str) -> str:
        return _safe_markup(text)

    def attach(self, popup) -> None:
        if self._attached:
            raise RuntimeError("attach() уже вызывался: сервер оформляет один Popup")
        self._attached = True

        popup.side_left.add(Box(children=[self._left_glyph], style=_LEFT_GLYPH_STYLE))
        popup.side_right.add(Box(children=[self._right_glyph], style=_RIGHT_GLYPH_STYLE))

    def _prepare(self, notif_id: int) -> NotificationData:
        raw = self.get_notification_from_id(notif_id)
        data = NotificationData(raw, notif_id, glyph_timeout=self.glyph_duration)
        self._data[notif_id] = data
        data.connect_closed(lambda _reason, i=notif_id: self._data.pop(i, None))
        return data

    def _on_notification_added(self, _server, _notif_id) -> None:
        GLib.idle_add(self._fire_effects)

    def _fire_effects(self) -> bool:
        if self._cleaned:
            return False
        try:
            self._left_glyph.trigger()
            self._right_glyph.trigger()
            self._sound.play()
        except Exception as e:
            print(f"[NotificationServer] эффекты: {e}")
        return False

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        if NotificationServer._default is self:
            NotificationServer._default = None
        self._sound.close()
        self._left_glyph.destroy()
        self._right_glyph.destroy()
        self._data.clear()

    def do_handle_bus_call(
        self, conn, sender, path, interface, target, params, invocation, user_data=None
    ) -> None:
        if target != "Notify" or not self.dnd:
            return super().do_handle_bus_call(
                conn, sender, path, interface, target, params, invocation, user_data
            )
        notif_id = self.new_notification_id()
        notification = Notification(
            id=notif_id,
            raw_variant=params,
            on_closed=self.do_handle_notification_closed,
            on_action_invoked=self.do_handle_notification_action_invoke,
        )
        self._notifications[notif_id] = notification
        self.notification_dnd_added(notif_id)

        invocation.return_value(GLib.Variant("(u)", (notif_id,)))
        notification.close("unknown")
        conn.flush()