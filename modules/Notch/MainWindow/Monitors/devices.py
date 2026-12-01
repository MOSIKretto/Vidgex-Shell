import math
import os
import re
import socket
from dataclasses import dataclass

import gi
gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango

__all__ = ["DeviceCanvas", "Mon"]


# ── геометрия и поведение ────────────────────────────────────────────────────
_ZOOM_MIN = 0.03
_ZOOM_FIT_MAX = 0.14
_CLICK_THRESHOLD = 4         # сдвиг в пикселях, после которого клик становится панорамой
_GRID_BASE = 100
_GRID_MIN_PX = 28
_GRID_DOT = 2                # размер точки сетки, px
_CENTER_MS = 450
_INERTIA_DECAY = 0.92
_INERTIA_MIN = 12.0
_CANVAS_MIN_H = 320
_ICON_MAX_PX = 72.0          # максимальный размер иконки
_HIT_PREFILTER = _ICON_MAX_PX + 8   # запас для грубого отсечения в _hit

# Фокус: выбранный монитор «в фокусе», только пока камера стоит на его центре.
# Любой заметный сдвиг (> LEAVE_PX экранных пикселей) — фокус потерян.
# Вернуться в фокус можно, подойдя ближе, чем на ENTER_PX (небольшой гистерезис,
# чтобы состояние не мигало на границе).
_FOCUS_LEAVE_PX = 0.5
_FOCUS_ENTER_PX = 0.3

# CSS-классы элементов, рисуемых вручную
_CLS_GRID = "grid-dot"
_CLS_ICON = "monitor-icon"
_CLS_LABEL = "monitor-label"

# поля монитора, которые обновляются «мягко» (без сброса вкладки)
_SOFT_FIELDS = ("desc", "model", "x", "y", "w", "h", "pw", "ph",
                "refresh", "scale", "transform", "modes", "orig")


# ── иконки устройств (tabler-icons) ──────────────────────────────────────────
_ICON_LAPTOP = "\ueb64"
_ICON_MONITOR = "\uea89"
_ICON_PC = "\uee7a"
_INTERNAL_RE = re.compile(r"^(eDP|LVDS|DSI)", re.I)   # встроенные панели
_LAPTOP_CHASSIS = frozenset({8, 9, 10, 14, 30, 31, 32})


def _detect_laptop() -> bool:
    try:
        with open("/sys/class/dmi/id/chassis_type", "r", encoding="utf-8") as f:
            if int(f.read().strip()) in _LAPTOP_CHASSIS:
                return True
    except (OSError, ValueError):
        pass
    try:
        return any(n.startswith("BAT") for n in os.listdir("/sys/class/power_supply"))
    except OSError:
        return False


_IS_LAPTOP = _detect_laptop()
try:
    _HOST_LABEL = "@" + (socket.gethostname().split(".")[0] or "localhost")
except OSError:
    _HOST_LABEL = "@localhost"


def _smootherstep(t: float) -> float:
    return t * t * t * (t * (6.0 * t - 15.0) + 10.0)


# ── Модель монитора ──────────────────────────────────────────────────────────
@dataclass(slots=True)
class Mon:
    name: str
    desc: str
    model: str          # = Gdk.Monitor.get_model() → ключ для switch.set_image(outputs=…)
    x: float
    y: float
    w: float            # логический размер (с учётом scale и transform)
    h: float
    pw: int             # физический режим
    ph: int
    refresh: float
    scale: float
    transform: int
    focused: bool
    modes: list         # [(w, h, refresh)], от большего к меньшему
    orig: tuple         # state() на момент загрузки (для dirty)

    def state(self) -> tuple:
        return (round(self.x), round(self.y), self.pw, self.ph,
                self.refresh, self.scale, self.transform)

    def is_dirty(self) -> bool:
        return self.state() != self.orig

    def recalc(self) -> None:
        lw, lh = self.pw / self.scale, self.ph / self.scale
        if self.transform % 2:                 # повороты на 90°/270°
            lw, lh = lh, lw
        self.w, self.h = lw, lh


# ── Раскладка монитора (общая для отрисовки и хитбокса) ──────────────────────
@dataclass(slots=True)
class _Parts:
    flags: Gtk.StateFlags
    icon_lay: Pango.Layout
    icon_xy: tuple                 # позиция layout'а иконки (экранные координаты)
    icon_ink: tuple                # (x, y, w, h) — реальный контур глифа
    label_lay: Pango.Layout | None
    label_xy: tuple


# ── Холст ────────────────────────────────────────────────────────────────────
class DeviceCanvas(Gtk.DrawingArea):
    """Холст: камера в мировых координатах Hyprland, мониторы — иконка и подпись.

    Клик по иконке выбирает монитор и плавно ставит на него камеру (focus);
    перетаскивание двигает холст. Активный монитор есть всегда.

    Хитбокс монитора — контур его иконки (не область монитора и не подпись);
    он считается в `_compose()` из той же геометрии, по которой рисуется иконка.

    Пока пользователь не двигал холст, масштаб автоматически подгоняется
    под размер виджета (в том числе когда размер меняется после старта).

    Фокус. Выбранный монитор «в фокусе», только пока камера стоит на его
    центре. Сдвиг холста даже на пиксель выводит монитор из фокуса; вернуть
    его можно кликом по иконке или по строке списка Devices. Во время
    плавного перелёта камеры состояние считается по конечной точке.
    Если монитор в фокусе, а его размер или положение изменились (смена
    режима, масштаба, перезагрузка раскладки) — камера едет за его центром.

    Курсор при наведении на иконку не меняется (подсветка — только через CSS
    :hover); во время перетаскивания холста показывается «grabbing».

    Оформление — только CSS: `#monitors-canvas` и классы grid-dot,
    monitor-icon, monitor-label (состояния :hover и :selected).

    Колбэки (можно присвоить после создания):
        on_select(mon | None) — активный монитор изменился или обновились его данные.
        on_focus(bool)        — выбранный монитор вошёл в фокус / вышел из него
                                (вызывается из idle, не внутри отрисовки и аллокации).
    """

    def __init__(self, on_select=None, on_focus=None):
        super().__init__(name="monitors-canvas")
        self.on_select = on_select
        self.on_focus = on_focus
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_size_request(-1, _CANVAS_MIN_H)
        self.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )

        self._mons: list[Mon] = []
        self._device: str | None = None
        self._sel: str | None = None
        self._cam = [0.0, 0.0]
        self._zoom = 0.1
        self._w = self._h = 0
        self._auto_fit = True            # подгонка под размер, пока не двигали холст

        self._focused = True             # камера стоит на выбранном мониторе
        self._focus_idle = 0

        self._hover: Mon | None = None
        self._click = None               # нажатие на иконке: станет выбором, если не сдвинули
        self._pan = None
        self._vel = [0.0, 0.0]
        self._anim = None
        self._tick_id = 0
        self._last_frame = None
        self._cursor = None

        self.connect("size-allocate", self._on_alloc)
        self.connect("button-press-event", self._on_press)
        self.connect("button-release-event", self._on_release)
        self.connect("motion-notify-event", self._on_motion)
        self.connect("leave-notify-event", self._on_leave)

    # ── публичное API ────────────────────────────────────────────────────────
    def set_monitors(self, mons: list[Mon]) -> None:
        """Жёсткая замена списка (первая загрузка, смена состава, после применения).

        Камера ставится на устройство только при первой загрузке; дальше она
        остаётся где была (фокус не возвращается на устройство сам).
        """
        prev = self._device
        was_focused = self._focused
        self._mons = mons
        self._device = next(
            (m.name for m in mons if m.focused), mons[0].name if mons else None
        )
        if self._sel not in {m.name for m in mons}:
            self._sel = self._device             # выбранный пропал — выбираем устройство
        self._hover = None
        self._click = None
        if prev is None:
            self.center(animate=False)           # первая загрузка
        elif was_focused:
            self._hold_focus()                   # положение монитора могло измениться
        self._sync_focus(notify=False)
        self._emit_select(self.selected())
        self.queue_draw()

    def update_monitors(self, new: list[Mon], force: bool = False) -> None:
        """Мягкое обновление: камера, выделение и панель не сбрасываются.

        Полная замена — только при force или если изменился состав мониторов.
        Несохранённые правки не затираются.
        """
        old = {m.name: m for m in self._mons}
        if force or set(old) != {m.name for m in new}:
            self.set_monitors(new)
            return
        if self.is_dirty():
            return
        was_focused = self._focused
        changed = False
        for n in new:
            o = old[n.name]
            if any(getattr(o, f) != getattr(n, f) for f in _SOFT_FIELDS):
                for f in _SOFT_FIELDS:
                    setattr(o, f, getattr(n, f))
                changed = True
        if changed:
            if was_focused:
                self._hold_focus()                   # размер/положение могли измениться
            self._sync_focus()
            if self.selected() is not None:
                self._emit_select(self.selected())     # обновить поля панели настроек
            self.queue_draw()

    def monitors(self) -> list[Mon]:
        return list(self._mons)

    def selected(self) -> Mon | None:
        return next((m for m in self._mons if m.name == self._sel), None)

    def in_focus(self) -> bool:
        """Камера стоит на выбранном мониторе (холст не сдвинут с его центра)."""
        return self._focused

    def device(self) -> Mon | None:
        """Устройство, на котором запущен шелл (сфокусированный монитор при загрузке)."""
        return self._device_mon()

    def identity(self, m: Mon) -> tuple:
        """(иконка, подпись) монитора — ровно то, что рисуется на холсте."""
        return self._identity(m)

    def select(self, m: Mon) -> None:
        """Переключает активный монитор. Камера не двигается
        (если монитор не под камерой, он будет не в фокусе)."""
        if m is None or m.name == self._sel:
            return
        self._sel = m.name
        self._sync_focus(notify=False)       # панель узнает состояние из on_select
        self._emit_select(m)
        self.queue_draw()

    def focus(self, m: Mon, animate: bool = True) -> None:
        """Выбирает монитор (как select) и плавно ставит на него камеру.

        Масштаб не меняется. Автоподгонка отключается, чтобы изменение размера
        холста не вернуло камеру обратно на устройство (center() включит её снова).
        Состояние фокуса считается сразу по конечной точке перелёта.
        """
        if m is None:
            return
        changed = m.name != self._sel
        self._sel = m.name
        self._auto_fit = False
        self._go([m.x + m.w / 2, m.y + m.h / 2], self._zoom, animate)
        if changed:
            self._emit_select(m)
        self.queue_draw()

    def touch(self, m: Mon, resolve: bool = False) -> None:
        """Монитор изменён снаружи (панель настроек)."""
        was_focused = self._focused
        if resolve:
            x, y = self._resolve(m, m.x, m.y)
            m.x, m.y = round(x), round(y)
        if was_focused and m.name == self._sel:
            # размер мог измениться — камера плавно едет за новым центром
            self._go([m.x + m.w / 2, m.y + m.h / 2], self._zoom, True)
        else:
            self._sync_focus()
        self.queue_draw()

    def center(self, animate: bool = True) -> None:
        """Камера на устройство (оно же становится выбранным), масштаб по размеру;
        включает автоподгонку."""
        self._auto_fit = True
        dev = self._device_mon()
        moved = dev is not None and dev.name != self._sel
        if moved:
            self._sel = dev.name
        target = self._fit_target()
        if target is None:
            self._park_on_device()
        else:
            self._go(target[0], target[1], animate)
        if moved:
            self._emit_select(dev)

    def is_dirty(self) -> bool:
        return any(m.is_dirty() for m in self._mons)

    def changed(self) -> list[Mon]:
        return [m for m in self._mons if m.is_dirty()]

    def states(self) -> dict[str, tuple]:
        return {m.name: m.state() for m in self._mons}

    def stop(self) -> None:
        if self._tick_id:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = 0
        if self._focus_idle:
            GLib.source_remove(self._focus_idle)
            self._focus_idle = 0

    # ── внутреннее ───────────────────────────────────────────────────────────
    def _emit_select(self, m) -> None:
        cb = self.on_select
        if callable(cb):
            cb(m)

    # ── фокус ────────────────────────────────────────────────────────────────
    def _calc_focus(self) -> bool:
        """Стоит ли камера на центре выбранного монитора
        (по конечной точке, если идёт перелёт)."""
        m = self.selected()
        if m is None:
            return self._focused
        if self._anim is not None:
            cam, zoom = self._anim[3], self._anim[4]
        else:
            cam, zoom = self._cam, self._zoom
        d = math.hypot((m.x + m.w / 2 - cam[0]) * zoom,
                       (m.y + m.h / 2 - cam[1]) * zoom)
        return d <= (_FOCUS_LEAVE_PX if self._focused else _FOCUS_ENTER_PX)

    def _sync_focus(self, notify: bool = True) -> None:
        """Пересчитывает фокус; об изменении сообщает отложенно (через idle),
        чтобы не менять дерево виджетов внутри size-allocate или тика."""
        f = self._calc_focus()
        if f == self._focused:
            return
        self._focused = f
        if notify and not self._focus_idle:
            self._focus_idle = GLib.idle_add(self._emit_focus)

    def _emit_focus(self) -> bool:
        self._focus_idle = 0
        cb = self.on_focus
        if callable(cb):
            cb(self._focused)                # всегда актуальное состояние
        return GLib.SOURCE_REMOVE

    def _hold_focus(self) -> None:
        """Монитор был в фокусе, а его центр сместился: камера остаётся на нём
        (без анимации; если идёт перелёт — меняется его цель)."""
        m = self.selected()
        if m is None:
            return
        c = [m.x + m.w / 2, m.y + m.h / 2]
        if self._anim is not None:
            self._anim[3] = c
        else:
            self._cam = c

    def _park_on_device(self) -> None:
        """Размер холста ещё неизвестен: ставим камеру на устройство, масштаб — позже."""
        dev = self._device_mon()
        if dev is not None:
            self._cam = [dev.x + dev.w / 2, dev.y + dev.h / 2]
        self._sync_focus()
        self.queue_draw()

    def _refit(self) -> None:
        target = self._fit_target()
        if target is None:
            self._park_on_device()
            return
        self._go(target[0], target[1], False)

    def _mon_flags(self, m: Mon) -> Gtk.StateFlags:
        flags = Gtk.StateFlags.NORMAL
        if m.name == self._sel:
            flags |= Gtk.StateFlags.SELECTED
        if m is self._hover:
            flags |= Gtk.StateFlags.PRELIGHT
        return flags

    # ── камера ───────────────────────────────────────────────────────────────
    def _to_screen(self, wx, wy):
        return ((wx - self._cam[0]) * self._zoom + self._w / 2,
                (wy - self._cam[1]) * self._zoom + self._h / 2)

    def _to_world(self, sx, sy):
        return ((sx - self._w / 2) / self._zoom + self._cam[0],
                (sy - self._h / 2) / self._zoom + self._cam[1])

    def _device_mon(self) -> Mon | None:
        return next((m for m in self._mons if m.name == self._device), None)

    def _fit_target(self):
        """Камера по центру устройства, масштаб — чтобы влезли все мониторы."""
        dev = self._device_mon()
        if dev is None or self._w <= 1 or self._h <= 1:
            return None
        cx, cy = dev.x + dev.w / 2, dev.y + dev.h / 2
        ex, ey = dev.w / 2, dev.h / 2
        for m in self._mons:
            ex = max(ex, abs(m.x - cx), abs(m.x + m.w - cx))
            ey = max(ey, abs(m.y - cy), abs(m.y + m.h - cy))
        zoom = min(self._w * 0.5 * 0.85 / ex, self._h * 0.5 * 0.85 / ey)
        zoom = max(_ZOOM_MIN, min(_ZOOM_FIT_MAX, zoom))
        return [cx, cy], zoom

    def _go(self, cam, zoom, animate: bool) -> None:
        self._cancel_motion()
        enabled = Gtk.Settings.get_default().get_property("gtk-enable-animations")
        if not animate or not enabled or not self.get_mapped():
            self._cam = list(cam)
            self._zoom = zoom
            self._sync_focus()
            self.queue_draw()
            return
        self._anim = [None, list(self._cam), self._zoom, list(cam), zoom]
        self._sync_focus()                   # по конечной точке перелёта
        self._ensure_tick()

    def _cancel_motion(self) -> None:
        self._anim = None
        self._vel = [0.0, 0.0]

    def _ensure_tick(self) -> None:
        if not self._tick_id:
            self._last_frame = None
            self._tick_id = self.add_tick_callback(self._on_tick)

    def _on_tick(self, _widget, clock) -> bool:
        now = clock.get_frame_time()
        dt = 0.0 if self._last_frame is None else min((now - self._last_frame) / 1e6, 0.05)
        self._last_frame = now
        busy = False

        a = self._anim
        if a is not None:
            if a[0] is None:
                a[0] = now
            t = (now - a[0]) / (_CENTER_MS * 1000)
            if t >= 1.0:
                self._cam = list(a[3])
                self._zoom = a[4]
                self._anim = None
            else:
                e = _smootherstep(t)
                self._cam[0] = a[1][0] + (a[3][0] - a[1][0]) * e
                self._cam[1] = a[1][1] + (a[3][1] - a[1][1]) * e
                self._zoom = a[2] + (a[4] - a[2]) * e
                busy = True
        elif self._pan is None:
            vx, vy = self._vel
            if max(abs(vx), abs(vy)) * self._zoom > _INERTIA_MIN:
                self._cam[0] += vx * dt
                self._cam[1] += vy * dt
                k = _INERTIA_DECAY ** (dt * 60.0)
                self._vel = [vx * k, vy * k]
                busy = True
            else:
                self._vel = [0.0, 0.0]

        self._sync_focus()
        self.queue_draw()
        if busy:
            return GLib.SOURCE_CONTINUE
        self._tick_id = 0
        return GLib.SOURCE_REMOVE

    # ── раскладка: разрешение пересечений ────────────────────────────────────
    def _resolve(self, m: Mon, x: float, y: float):
        """Если монитор после смены режима/масштаба/поворота налез на соседа — сдвигает его."""
        for _ in range(4):
            moved = False
            for o in self._mons:
                if o is m:
                    continue
                ox = min(x + m.w, o.x + o.w) - max(x, o.x)
                oy = min(y + m.h, o.y + o.h) - max(y, o.y)
                if ox > 1 and oy > 1:
                    if ox < oy:
                        x = o.x + o.w if x + m.w / 2 >= o.x + o.w / 2 else o.x - m.w
                    else:
                        y = o.y + o.h if y + m.h / 2 >= o.y + o.h / 2 else o.y - m.h
                    moved = True
            if not moved:
                break
        return x, y

    # ── раскладка монитора: единый источник для рисования и хитбокса ─────────
    def _identity(self, m: Mon):
        """(иконка, подпись): что рисовать на месте монитора."""
        if _INTERNAL_RE.match(m.name):
            return (_ICON_LAPTOP if _IS_LAPTOP else _ICON_PC), _HOST_LABEL
        if m.name == self._device and not any(
                _INTERNAL_RE.match(o.name) for o in self._mons):
            return _ICON_PC, _HOST_LABEL         # настольный ПК: «этот девайс»
        return _ICON_MONITOR, m.name

    def _compose(self, m: Mon) -> _Parts:
        """Единственное место, где решается, что и где рисуется на мониторе."""
        sx, sy = self._to_screen(m.x, m.y)
        w, h = m.w * self._zoom, m.h * self._zoom
        flags = self._mon_flags(m)
        icon, label = self._identity(m)
        # размер иконки следует за областью монитора, но не исчезает
        isz = max(10.0, min(_ICON_MAX_PX, min(w, h) * 0.5))
        ctx = self.get_style_context()

        # подпись — только если хватает места; сначала измеряем:
        # её высота нужна для вертикального центрирования блока
        lay = None
        lh = 0
        if h >= isz + 34 and w >= 64:
            ctx.save()
            try:
                ctx.add_class(_CLS_LABEL)
                ctx.set_state(flags)
                lay = self.create_pango_layout(label)
                lay.set_font_description(ctx.get_font(flags))
                lay.set_width(int((w - 12) * Pango.SCALE))
                lay.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
                lay.set_alignment(Pango.Alignment.CENTER)
                lh = lay.get_pixel_size()[1]
            finally:
                ctx.restore()

        # иконка: семейство шрифта и цвет — из CSS, размер — по монитору
        ctx.save()
        try:
            ctx.add_class(_CLS_ICON)
            ctx.set_state(flags)
            fd = ctx.get_font(flags).copy()
            fd.set_absolute_size(isz * Pango.SCALE)
            ilay = self.create_pango_layout(icon)
            ilay.set_font_description(fd)
        finally:
            ctx.restore()

        iw, ih = ilay.get_pixel_size()
        total = ih + ((6 + lh) if lay is not None else 0)
        ix = sx + (w - iw) / 2
        iy = sy + (h - total) / 2

        # реальные границы глифа; если шрифт не отдал контур — логический прямоугольник
        ink, logical = ilay.get_pixel_extents()
        r = ink if ink.width > 0 and ink.height > 0 else logical

        return _Parts(
            flags=flags,
            icon_lay=ilay,
            icon_xy=(ix, iy),
            icon_ink=(ix + r.x, iy + r.y, r.width, r.height),
            label_lay=lay,
            label_xy=(sx + 6, iy + ih + 6),
        )

    # ── ввод ─────────────────────────────────────────────────────────────────
    def _hit(self, sx, sy) -> Mon | None:
        """Монитор, на иконку которого указывает курсор (экранные координаты).

        Хитбокс — контур самой иконки: ни область монитора, ни подпись не кликабельны.
        """
        z = self._zoom
        for m in reversed(self._mons):
            # грубое отсечение с запасом (иконка может быть крупнее крошечного монитора);
            # раскладку строим только для мониторов рядом с курсором
            mx, my = self._to_screen(m.x, m.y)
            pad = _HIT_PREFILTER
            if not (mx - pad <= sx <= mx + m.w * z + pad
                    and my - pad <= sy <= my + m.h * z + pad):
                continue
            ix, iy, iw, ih = self._compose(m).icon_ink
            if ix <= sx <= ix + iw and iy <= sy <= iy + ih:
                return m
        return None

    def _set_cursor(self, name) -> None:
        if name == self._cursor:
            return
        win = self.get_window()
        if win is None:
            return
        self._cursor = name
        win.set_cursor(Gdk.Cursor.new_from_name(win.get_display(), name) if name else None)

    def _on_alloc(self, _w, alloc) -> None:
        size = (alloc.width, alloc.height)
        changed = size != (self._w, self._h)
        self._w, self._h = size
        if self._auto_fit and changed:
            self._refit()                # размер изменился (например, после старта) — подгоняем
        else:
            self.queue_draw()

    def _on_press(self, _w, ev) -> bool:
        if ev.type != Gdk.EventType.BUTTON_PRESS:
            return True
        if ev.button not in (1, 2):
            return True

        self._cancel_motion()
        self._sync_focus()               # перелёт прерван: камера осталась где была
        self._pan = {"x": ev.x, "y": ev.y, "t": ev.time}
        hit = self._hit(ev.x, ev.y) if ev.button == 1 else None
        if hit is not None:
            # Пока не сдвинули дальше порога — это клик (выбор монитора).
            # Хранится имя, а не объект: список мог быть перезагружен до отпускания.
            self._click = {"name": hit.name, "start": (ev.x, ev.y)}
        else:
            self._click = None
            self._set_cursor("grabbing")
        return True

    def _on_motion(self, _w, ev) -> bool:
        p = self._pan
        if p is not None:
            c = self._click
            if c is not None:
                if math.hypot(ev.x - c["start"][0], ev.y - c["start"][1]) < _CLICK_THRESHOLD:
                    return True
                self._click = None               # сдвинули — это уже панорама
                self._set_cursor("grabbing")
            self._auto_fit = False               # пользователь взял камеру в руки
            dx, dy = ev.x - p["x"], ev.y - p["y"]
            self._cam[0] -= dx / self._zoom
            self._cam[1] -= dy / self._zoom
            dt = max((ev.time - p["t"]) / 1000.0, 0.004)
            ivx, ivy = -dx / self._zoom / dt, -dy / self._zoom / dt
            self._vel = [0.6 * ivx + 0.4 * self._vel[0], 0.6 * ivy + 0.4 * self._vel[1]]
            p.update(x=ev.x, y=ev.y, t=ev.time)
            self._sync_focus()
            self.queue_draw()
        else:
            hit = self._hit(ev.x, ev.y)
            if hit is not self._hover:
                self._hover = hit            # только подсветка :hover, курсор не меняем
                self.queue_draw()
        return True

    def _on_release(self, _w, ev) -> bool:
        if self._pan is None or ev.button not in (1, 2):
            return True

        click, self._click = self._click, None
        stale = ev.time - self._pan["t"] > 80
        self._pan = None
        self._hover = self._hit(ev.x, ev.y)
        self._set_cursor(None)               # сбрасываем «grabbing»

        if click is not None and ev.button == 1:
            self._vel = [0.0, 0.0]
            m = next((m for m in self._mons if m.name == click["name"]), None)
            if m is not None:
                self.focus(m)                    # клик без сдвига: выбор + камера на монитор
            self.queue_draw()
            return True

        if stale:
            self._vel = [0.0, 0.0]
        elif max(abs(self._vel[0]), abs(self._vel[1])) * self._zoom > _INERTIA_MIN:
            self._ensure_tick()
        self.queue_draw()
        return True

    def _on_leave(self, _w, _ev) -> bool:
        if self._hover is not None and self._pan is None:
            self._hover = None
            self._set_cursor(None)
            self.queue_draw()
        return False

    # ── отрисовка ────────────────────────────────────────────────────────────
    def do_draw(self, cr) -> bool:
        ctx = self.get_style_context()
        Gtk.render_background(ctx, cr, 0, 0, self._w, self._h)

        self._draw_grid(cr)
        for m in self._mons:
            self._draw_monitor(cr, m)
        return False

    def _draw_grid(self, cr) -> None:
        step = _GRID_BASE
        while step * self._zoom < _GRID_MIN_PX:
            step *= 2
        x0, y0 = self._to_world(0, 0)
        x1, y1 = self._to_world(self._w, self._h)
        d = _GRID_DOT

        ctx = self.get_style_context()
        ctx.save()
        try:
            ctx.add_class(_CLS_GRID)
            for i in range(math.floor(x0 / step), math.ceil(x1 / step) + 1):
                sx = (i * step - self._cam[0]) * self._zoom + self._w / 2
                for j in range(math.floor(y0 / step), math.ceil(y1 / step) + 1):
                    sy = (j * step - self._cam[1]) * self._zoom + self._h / 2
                    Gtk.render_background(ctx, cr, sx - d / 2, sy - d / 2, d, d)
        finally:
            ctx.restore()

    def _draw_monitor(self, cr, m: Mon) -> None:
        sx, sy = self._to_screen(m.x, m.y)
        w, h = m.w * self._zoom, m.h * self._zoom
        pad = _HIT_PREFILTER             # иконка может выступать за границы крошечного монитора
        if (sx - pad > self._w or sy - pad > self._h
                or sx + w + pad < 0 or sy + h + pad < 0):
            return

        p = self._compose(m)
        ctx = self.get_style_context()

        ctx.save()
        try:
            ctx.add_class(_CLS_ICON)
            ctx.set_state(p.flags)
            Gtk.render_layout(ctx, cr, p.icon_xy[0], p.icon_xy[1], p.icon_lay)
        finally:
            ctx.restore()

        if p.label_lay is not None:
            ctx.save()
            try:
                ctx.add_class(_CLS_LABEL)
                ctx.set_state(p.flags)
                Gtk.render_layout(ctx, cr, p.label_xy[0], p.label_xy[1], p.label_lay)
            finally:
                ctx.restore()