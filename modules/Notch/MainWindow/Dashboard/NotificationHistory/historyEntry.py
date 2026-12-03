import math


import gi


gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Pango", "1.0")
from fabric.widgets.box import Box
from fabric.widgets.label import Label
from gi.repository import GdkPixbuf, GLib, Gtk, Pango


from .historyStorage import (
    DRAG_REACH,
    TRASH_INSET,
    get_safe_image_path,
    is_safe_image_file,
    submit_io_task,
)


# Единая длительность ВСЕХ анимаций модуля: появление, уход, возврат, раскрытие колоды, crossfade
ANIM_MS = 480
ANIM_SEC = ANIM_MS / 1000.0


_BODY_LINES = 2   # сколько строк текста уведомления видно в истории; остальное — многоточие


# «Резина» при движении мыши против жеста: смещение = frac * _RUBBER, но не больше _RUBBER_MAX по модулю
_RUBBER, _RUBBER_MAX = 0.12, 0.15
# Допустимый диапазон frac у drag_to: вперёд — не дальше DRAG_REACH (курсор на корзине)
_FRAC_MIN, _FRAC_MAX = -_RUBBER_MAX / _RUBBER, DRAG_REACH


# Попадание в корзину: радиус (px) и минимальная раскрытость (px), с которой корзину можно «взять»
_HIT_RADIUS = 30.0
_HIT_MIN_REVEAL = 40.0


# Корзина в сетке 24×24: ломаные (x0, y0, x1, y1, ...)
_TRASH = ((4.5, 7, 19.5, 7), (9.5, 7, 9.5, 4.5, 14.5, 4.5, 14.5, 7),
          (6.5, 7, 7.6, 19.5, 16.4, 19.5, 17.5, 7), (10.2, 10.5, 10.2, 16), (13.8, 10.5, 13.8, 16))


def clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def ease_out(u: float) -> float:
    return 1.0 - (1.0 - clamp(u)) ** 3


def ease_in_out(u: float) -> float:
    u = clamp(u)
    return 4.0 * u ** 3 if u < 0.5 else 1.0 - (2.0 - 2.0 * u) ** 3 / 2.0


class CardSlide(Gtk.Bin):
    """Обёртка над одним виджетом: сдвиг по горизонтали с обрезкой, перетаскивание и
    индикатор удаления. Смещение _dx — доля ухода: 1.0 означает, что карточка целиком
    уехала ВЛЕВО (в эту сторону она уходит), отрицательные значения — карточка правее места.
    Сдвиг рисуется трансформацией cairo: потомок не пересчитывается на каждом кадре.
    Размеры и размещение потомка — стандартные для Gtk.Bin.
    Тик-колбэк живёт только во время анимации. Во время перетаскивания слайд ничего не
    удаляет и не решает сам: исход определяется только отпусканием (см. SwipeGesture):
    карточка удаляется, только если курсор в этот момент находится на корзине (hits_hint).
    on_busy(True) приходит в начале перетаскивания, входа и выхода, on_busy(False) — когда
    карточка снова лежит на месте: всё это время колода держит под ней следующую карту."""
    __gtype_name__ = "NotificationCardSlide"

    def __init__(self):
        super().__init__()
        self.set_has_window(False)
        self._dx, self._op, self._t0 = 0.0, 1.0, 0     # доля ухода, прозрачность, старт анимации
        self._anim = self._tick = None                  # (total, step, done) / id тик-колбэка
        self._dead = self._hint = self._armed = self.exiting = self._dragging = False
        self._arm_at = 0.32                             # доля ухода, с которой корзина видна «полностью»
        self.gesture = self.on_tap = self.on_busy = None  # on_busy(bool): под картой нужна следующая
        self.connect("destroy", self._on_destroy)

    @property
    def is_dead(self) -> bool:
        return self._dead

    @property
    def offset(self) -> float:
        return self._dx

    @property
    def busy(self) -> bool:
        return self._anim is not None

    @property
    def peeking(self) -> bool:
        """Нужна ли сейчас видимая следующая карта под этой: идёт анимация или карту тащат."""
        return self._dragging or self._anim is not None

    # ── публичный API ──
    def set_offset(self, dx: float) -> None:
        if not self._dead:
            self._hint = dx > 0
            self._set(dx)

    def hint_state(self) -> tuple:
        return self._arm_at, self._armed

    def set_hint_state(self, arm_at: float, armed: bool) -> None:
        self._arm_at, self._armed = max(0.05, arm_at), armed
        self.queue_draw()

    def set_hint_armed(self, armed: bool) -> None:
        if armed != self._armed and not self._dead:
            self._armed = armed
            self.queue_draw()

    def hits_hint(self, x: float, y: float) -> bool:
        """Находится ли точка (в координатах слайда) на корзине.
        Вправо от корзины зона бесконечно снисходительна: курсор за краем на той же высоте
        тоже считается попаданием. Пока корзина раскрыта меньше _HIT_MIN_REVEAL — попадания нет."""
        child = self.get_child()
        if self._dead or child is None or not self._hint or self._dx <= 0.002:
            return False
        w, h = self.get_allocated_width(), self.get_allocated_height()
        cx, cy, _y0, _y1, reveal, fade = self._hint_geometry(w, h, child)
        if reveal < _HIT_MIN_REVEAL or fade <= 0.0:
            return False
        return math.hypot(max(0.0, cx - x), y - cy) <= _HIT_RADIUS

    def play_enter(self, done=None) -> None:
        """Выезд справа налево."""
        if self._dead:
            return
        self._hint = self._armed = self.exiting = self._dragging = False
        self._run(ANIM_SEC, lambda e: self._set(-(1.0 - ease_out(e / ANIM_SEC))), done, True)

    def play_exit(self, done=None, snappy: bool = False) -> None:
        """Уезд влево с текущего места."""
        if self._dead or self.exiting:
            return
        self.exiting, self._dragging = True, False
        dx0 = self._dx
        self._hint = self._armed = dx0 > 0.001      # из покоя (Clear All) — без индикатора
        ease = ease_out if snappy or dx0 > 0.001 else ease_in_out
        self._run(ANIM_SEC, lambda e: self._set(dx0 + (1.0 - dx0) * ease(e / ANIM_SEC)), done, True)

    def play_back(self) -> None:
        """Возвращает карточку на место (свайп не удался)."""
        if self._dead or self.exiting:
            return
        self._dragging = self._armed = False
        dx0 = self._dx
        if abs(dx0) < 1e-3:
            self._hint = False
            self._set(0.0)
            self._set_busy(False)       # анимации не будет — следующая карта больше не нужна
            return
        self._run(ANIM_SEC, lambda e: self._set(dx0 * (1.0 - ease_out(e / ANIM_SEC))), None)

    def reset(self) -> None:
        self._stop()
        self.exiting = self._dragging = self._hint = self._armed = False
        self._set(0.0)
        self._set_busy(False)

    def begin_drag(self, commit: float = 0.32) -> bool:
        # Во время любой анимации перетаскивание не начинаем
        if self._dead or self.exiting or self._anim is not None:
            return False
        self._dragging = self._hint = True
        self._armed = False
        self._arm_at = max(0.05, commit)
        self._set_busy(True)            # под карточкой сразу видна та, что встанет на её место
        return True

    def drag_to(self, frac: float) -> float:
        """Смещение за жестом (положительный frac — карточка уезжает влево, не дальше DRAG_REACH).
        Возвращает frac, зажатый в допустимый диапазон: вызывающий обязан подтянуть к нему
        точку отсчёта жеста. Тогда «ушёл за край и продолжил вести» не копит невидимый запас,
        и обратное движение возвращает карточку сразу."""
        frac = clamp(frac, _FRAC_MIN, _FRAC_MAX)
        if self._dragging and not self._dead:
            self._set(frac if frac > 0 else frac * _RUBBER)   # «резина» вправо
        return frac

    def end_drag(self) -> None:
        self._dragging = False

    # ── анимация ──
    def _set_busy(self, on: bool) -> None:
        if self.on_busy is not None:
            self.on_busy(on)

    def _run(self, total: float, step, done, peek: bool = False) -> None:
        self._stop()
        if not self.get_mapped():       # невидимому виджету кадры не придут — сразу финал
            step(total)
            self._complete(done)
            return
        self._anim, self._t0 = (total, step, done), 0    # отсчёт — с первого кадра
        step(0.0)
        self._tick = self.add_tick_callback(self._on_tick)
        if peek:
            self._set_busy(True)        # колода покажет под этой картой следующую

    def _stop(self) -> None:
        if self._tick is not None:
            self.remove_tick_callback(self._tick)
        self._tick = self._anim = None

    def _on_tick(self, _w, clock) -> bool:
        total, step, done = self._anim
        now = clock.get_frame_time()    # время кадра: ход без рывков
        if not self._t0:
            self._t0 = now
        e = (now - self._t0) / 1e6
        if e < total:
            step(e)
            return True
        self._tick = self._anim = None
        step(total)
        self._complete(done)
        return False

    def _complete(self, done) -> None:
        self._hint = self._armed = False
        self.queue_draw()
        if done is not None:
            done()                      # может уничтожить слайд — тогда on_busy уже None
        self._set_busy(False)

    def _set(self, dx: float) -> None:
        if dx == self._dx:
            return
        self._dx = dx
        child = self.get_child()
        if child is not None:
            op = 1.0 - clamp((dx - 0.12) / 0.88) ** 1.5 if dx > 0 else 1.0   # гаснет при уходе влево
            if op != self._op:
                self._op = op
                child.set_opacity(op)
        self.queue_draw()               # сдвиг — только перерисовка, без размещения потомка

    def _on_destroy(self, _w) -> None:
        self._dead = True
        self._stop()
        self.on_tap = self.gesture = self.on_busy = None

    # ── Gtk.Widget ──
    def do_draw(self, cr):
        child = self.get_child()
        if child is None:
            return False
        w, h = self.get_allocated_width(), self.get_allocated_height()
        cr.save()
        cr.rectangle(0, 0, w, h)
        cr.clip()
        if self._hint and self._dx > 0.002:
            self._draw_hint(cr, w, h, child)
        cr.translate(-round(self._dx * w), 0)    # положительная доля ухода — карточка едет влево
        self.propagate_draw(child, cr)
        cr.restore()
        return False

    def _hint_geometry(self, w: int, h: int, child) -> tuple:
        """Центр корзины и связанные величины. Общая для рисования и проверки попадания,
        чтобы курсор «видел» корзину ровно там, где она нарисована.
        Возвращает (cx, cy, y0, y1, reveal, fade)."""
        reveal = self._dx * w
        y0 = float(max(0, child.get_margin_top()))
        y1 = float(h - max(0, child.get_margin_bottom()))
        fade = 1.0 - clamp((self._dx - 0.6) / 0.35)
        cx = w - min(reveal / 2.0, TRASH_INSET)
        return cx, (y0 + y1) / 2.0, y0, y1, reveal, fade

    def _draw_hint(self, cr, w: int, h: int, child) -> None:
        """Круг с корзиной в месте, которое освободила карточка (справа)."""
        cx, cy, y0, y1, reveal, fade = self._hint_geometry(w, h, child)
        r = min(17.0 * (1.16 if self._armed else 1.0), (y1 - y0) / 2.0 - 1.0, reveal / 2.0 - 3.0)
        if r < 3 or fade <= 0.0:
            return
        p = clamp(self._dx / self._arm_at)
        cr.set_source_rgba(0.92, 0.34, 0.36, (1.0 if self._armed else 0.16 + 0.16 * p) * fade)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.fill()
        size = r * 1.1
        cr.save()
        cr.translate(cx - size / 2.0, cy - size / 2.0)
        cr.scale(size / 24.0, size / 24.0)
        cr.set_source_rgba(*((1.0, 1.0, 1.0) if self._armed else (0.92, 0.34, 0.36)),
                           clamp((r - 5.0) / 8.0) * (0.6 + 0.4 * p) * fade)
        cr.set_line_width(1.9)
        cr.set_line_cap(1)
        cr.set_line_join(1)
        for seg in _TRASH:
            cr.move_to(seg[0], seg[1])
            for i in range(2, len(seg), 2):
                cr.line_to(seg[i], seg[i + 1])
            cr.stroke()
        cr.restore()


class HistoricalNotification:
    __slots__ = ("id", "summary", "body", "app_name", "timestamp")

    def __init__(self, *, id, summary, body, app_name, timestamp):
        self.id = id
        self.summary = summary
        self.body = body
        self.app_name = app_name
        self.timestamp = timestamp


class HistoryEntry(Box):
    def __init__(self, notification: HistoricalNotification, server,
                 pixbuf: GdkPixbuf.Pixbuf | None = None):
        super().__init__(name="notification-box", orientation="v", h_align="fill", h_expand=True)
        self.notification = notification
        self.uuid = notification.id
        self._server = server
        self._destroyed = False
        self._map_handler = 0
        self._thumb_path = get_safe_image_path(self.uuid)
        self.connect("destroy", self._on_destroy)
        self.image_box = Box(name="notification-image", orientation="v")
        self._load_image(pixbuf)
        self.add(self._create_content())

    def _load_image(self, pixbuf) -> None:
        server = self._server
        # Шелл после перезапуска: на диске маркера нет (он прозрачный и не сохраняется),
        # поэтому узнаём уведомление по имени приложения и берём маркер заново
        if pixbuf is None and server.is_shell_app(self.notification.app_name):
            pixbuf = server.shell_icon_pixbuf()
        if pixbuf is not None:
            self._apply_pixbuf(pixbuf)
            if not server.is_shell_pixbuf(pixbuf):   # прозрачный маркер на диск не пишем
                path = self._thumb_path
                submit_io_task(lambda: self._save_pixbuf_sync(pixbuf, path))
            return
        # Миниатюра читается с диска только когда карточка впервые стала видимой
        self._map_handler = self.connect("map", self._on_first_map)

    def _on_first_map(self, _w) -> None:
        self.disconnect(self._map_handler)
        self._map_handler = 0
        submit_io_task(self._read_thumbnail)

    def _read_thumbnail(self) -> None:
        if self._destroyed or not is_safe_image_file(self._thumb_path):
            return
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file(self._thumb_path)
        except GLib.Error:  # файл повреждён или удалён между проверкой и чтением
            return
        GLib.idle_add(self._apply_pixbuf, pb)

    @staticmethod
    def _save_pixbuf_sync(pb: GdkPixbuf.Pixbuf, path: str) -> None:
        if is_safe_image_file(path):
            return
        try:
            pb.savev(path, "png", [], [])
        except GLib.Error:  # нет места на диске или каталог исчез
            pass

    def _apply_pixbuf(self, pb) -> bool:
        if not self._destroyed:
            self.image_box.add(self._server.make_image(pb))
            self.image_box.show_all()
        return False

    def _create_content(self) -> Box:
        n = self.notification
        summary = Label(name="notification-summary", label=str(n.summary), h_align="start",
                        max_chars_width=20, ellipsization="end")
        # Имя отправителя — целиком, с переносом, без обрезки
        self.app_label = Label(name="notification-app-name", label=n.app_name or "Unknown",
                               h_align="start")
        self.app_label.set_line_wrap(True)
        self.app_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        # Счётчик «(N)» создаётся сразу и скрыт; показывает его группа
        self.badge = Gtk.Label(name="notification-app-count", xalign=0.0, margin_start=4,
                               no_show_all=True)
        self.header = Box(name="notification-summary-box", orientation="h",
                          children=[summary, Box(name="notif-sep"), self.app_label, self.badge])
        text = [self.header]
        if n.body:
            body = Label(name="notification-body", markup=self._server.safe_markup(str(n.body)),
                         h_align="start", max_chars_width=40, ellipsization="end")
            # Текст виден до _BODY_LINES строк, а не одной обрезанной; дальше — многоточие
            body.set_line_wrap(True)
            body.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            body.set_lines(_BODY_LINES)
            body.set_xalign(0.0)
            text.append(body)
        return Box(name="notification-content", spacing=8, h_expand=True, children=[
            self.image_box,
            Box(name="notification-text", orientation="v", v_align="center", h_expand=True,
                children=text)])

    def _on_destroy(self, _w) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        if self._map_handler:
            self.disconnect(self._map_handler)
            self._map_handler = 0
        self.notification = self._server = None