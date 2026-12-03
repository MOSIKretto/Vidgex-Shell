import hashlib
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


import gi


gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib


PERSISTENT_DIR = os.path.join(GLib.get_user_cache_dir(), "vidgex-shell", "notifications")
PERSISTENT_HISTORY_FILE = os.path.join(PERSISTENT_DIR, "notification_history.json")
PERSISTENT_IMAGES_DIR = os.path.join(PERSISTENT_DIR, "images")
MAX_NOTIFICATION_HISTORY = 30
MAX_IMAGE_BYTES = 10 * 1024 * 1024


os.makedirs(PERSISTENT_IMAGES_DIR, exist_ok=True)


# Один воркер: файловые операции идут строго по очереди; поток создаётся при первой задаче
_io_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notif-io")


def _image_name(uuid) -> str:
    return hashlib.md5(str(uuid).encode(), usedforsecurity=False).hexdigest() + ".png"


def get_safe_image_path(uuid) -> str:
    return os.path.join(PERSISTENT_IMAGES_DIR, _image_name(uuid))


def is_safe_image_file(path: str) -> bool:
    try:
        st = os.stat(path)
    except OSError:  # миниатюры нет на диске
        return False
    return stat.S_ISREG(st.st_mode) and 0 < st.st_size < MAX_IMAGE_BYTES


def submit_io_task(task) -> None:
    _io_executor.submit(task)


def delete_notification_image(uuid) -> None:
    _io_executor.submit(Path(get_safe_image_path(uuid)).unlink, missing_ok=True)


def _purge_images(keep: frozenset, suffix: str) -> None:
    for entry in os.scandir(PERSISTENT_IMAGES_DIR):
        if entry.name.endswith(suffix) and entry.name not in keep:
            os.remove(entry.path)


def clear_all_notification_images() -> None:
    _io_executor.submit(_purge_images, frozenset(), "")


def cleanup_orphan_images(active_ids) -> None:
    _io_executor.submit(_purge_images, frozenset(_image_name(u) for u in active_ids), ".png")


def load_history() -> list:
    """Читает историю (вызывается в воркере)."""
    try:
        with open(PERSISTENT_HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):  # файла ещё нет или запись оборвалась сбоем
        return []
    return data if isinstance(data, list) else []


def save_history(data: list) -> None:
    """Атомарная запись истории (вызывается в воркере)."""
    tmp = f"{PERSISTENT_HISTORY_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, PERSISTENT_HISTORY_FILE)


# ── Жест «дотянуться до корзины»: только мышь ───────────────────────────────
# Принцип «пока не отпустил»: во время жеста карточка только следует за указателем.
# Удаление решается ровно в момент отпускания кнопки и только если курсор в этот момент
# находится на корзине. Длинный свайп или бросок мимо корзины карточку не удаляют.
_COMMIT = 0.3          # доля ухода, с которой корзина нарисована «полностью» (только визуал)
DRAG_REACH = 0.45      # доля ухода карточки, когда курсор дошёл до центра корзины (и предел жеста)
TRASH_INSET = 34.0     # расстояние от правого края слайда до центра раскрытой корзины, px
_MIN_SPAN = 0.3        # минимальный путь курсора до корзины, доля ширины (если нажали у самого края)


class SwipeGesture:
    """Вешается на Gtk.EventBox, внутри которого лежит CardSlide. Двигается только слайд:
    область жеста остаётся на месте и после ухода карточки из-под курсора.

    Смещение карточки привязано к пути курсора до корзины: когда курсор дошёл до её центра,
    карточка сдвинута ровно на DRAG_REACH. Поэтому до корзины можно дотянуться, откуда бы
    ни началось нажатие."""
    __slots__ = ("_slide", "_commit", "_down", "_drag", "_x0", "_y0", "_org", "_span")

    def __init__(self, area, slide, on_commit):
        self._slide, self._commit = slide, on_commit
        self._down = self._drag = False
        self._x0 = self._y0 = self._org = 0.0
        self._span = 1.0
        slide.gesture = self
        area.set_visible_window(False)
        area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                        | Gdk.EventMask.BUTTON1_MOTION_MASK)
        area.connect("button-press-event", self._on_press)
        area.connect("motion-notify-event", self._on_motion)
        area.connect("button-release-event", self._on_release)
        area.connect("destroy", self._on_destroy)

    def _on_destroy(self, *_) -> None:
        self._down = self._drag = False

    def _local(self, ev):
        """Координаты события в системе слайда или None, если окна ещё нет."""
        slide = self._slide
        win = slide.get_window()
        if win is None:
            return None
        res = win.get_origin()                 # PyGObject: (ok, x, y)
        ox, oy = res[-2], res[-1]
        alloc = slide.get_allocation()
        return ev.x_root - ox - alloc.x, ev.y_root - oy - alloc.y

    def _release(self, hit: bool) -> None:
        slide = self._slide
        slide.end_drag()
        if hit:
            self._commit()
        else:
            slide.play_back()

    def _on_press(self, _w, ev) -> bool:
        if (ev.type != Gdk.EventType.BUTTON_PRESS or ev.button != 1
                or self._slide.is_dead):
            return False
        self._down, self._drag = True, False
        self._x0, self._y0 = ev.x_root, ev.y_root
        return True

    def _on_motion(self, _w, ev) -> bool:
        if not self._down:
            return False
        slide, x = self._slide, ev.x_root
        pos = self._local(ev)
        if not self._drag:
            dx, dy = x - self._x0, ev.y_root - self._y0
            if abs(dx) < 6 or abs(dx) <= abs(dy) * 1.2:
                self._down = abs(dy) < 12      # вертикаль — это прокрутка, не свайп
                return True
            if pos is None or not slide.begin_drag(_COMMIT):
                self._down = False
                return True
            w0 = max(1, slide.get_allocated_width())
            self._drag, self._org = True, x
            # Путь курсора от точки старта до центра корзины (не короче _MIN_SPAN ширины)
            self._span = max(w0 - TRASH_INSET - pos[0], _MIN_SPAN * w0)
        w = max(1, slide.get_allocated_width())
        d = x - self._org
        gain = DRAG_REACH / self._span             # доля ухода на пиксель пути курсора
        raw = d * gain if d > 0 else d / w         # назад — «резина», как раньше
        frac = slide.drag_to(raw)
        # За край не копим запас: возврат работает сразу
        self._org += (raw - frac) / gain if d > 0 else (raw - frac) * w
        if pos is not None:
            slide.set_hint_armed(slide.hits_hint(*pos))   # корзина «взводится» под курсором
        return True

    def _on_release(self, _w, ev) -> bool:
        if not self._down or ev.button != 1:
            return False
        self._down = False
        if not self._drag:
            if abs(ev.x_root - self._x0) < 6 and self._slide.on_tap is not None:
                self._slide.on_tap()
            return True
        self._drag = False
        pos = self._local(ev)
        self._release(pos is not None and self._slide.hits_hint(*pos))
        return True