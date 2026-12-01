from __future__ import annotations

import json
import math
import os
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

from modules.Notch.MainWindow.Monitors.Wallpapers import switch

__all__ = [
    "WallpaperCarousel",
    "WallpaperSelector",
    "FolderPicker",
    "dir_title",
    "start_wallpapers",
]

# ───────────────────────── константы ─────────────────────────

# ширина колонки обоев (фиксированная): всё рисуется в этих координатах
_DESIGN_W = 300.0

# переключение карусель ↔ проводник (Left-Right)
_STACK_MS = 480

# --- карусель ---
_CARD_W = 280.0
_CARD_H = 158.0
_STEP = 118.0        # смещение соседней карточки от центра (по вертикали)
_TAIL = 72.0         # шаг для карточек дальше соседней
_RADIUS = 14.0       # клип миниатюры; должен совпадать с border-radius .wallpaper-card в CSS
_BADGE = 22.0        # размер бейджа видео в карусели
_BADGE_PAD = 8.0     # отступ бейджа от угла карточки
_EMPTY_TEXT = "No wallpapers in this folder"
_REACH = 3.2         # на сколько «шагов» от центра видны карточки
_THUMB_SCALE = 1.2
_CACHE_MAX = 64
_PREFETCH = 4

# минимальная высота карусели: центральная карточка и соседние
_MIN_H = 320

# --- проводник ---
_COLS = 3            # количество превью в одном ряду
_GRID_GAP = 6        # отступ между превью
_IMG_H = 52          # высота одной миниатюры
_IMG_RADIUS = 8.0    # запасной радиус, если CSS его не отдал
_THUMB_W = 160
_THUMB_H = 90
_DIR_CACHE_MAX = 128
_THUMB_BADGE = 18.0
_THUMB_BADGE_PAD = 4.0
_REVEAL_PAD = 4      # запас при прокрутке указателя в видимую область
_FOCUS_RATE = 14.0   # скорость скольжения рамки и прокрутки

_BADGE_TEXT = "▶"

# CSS-классы элементов, рисуемых вручную
_CLS_CARD = "wallpaper-card"
_CLS_THUMB = "wallpaper-thumb"   # превью в проводнике: без своей рамки и фона
_CLS_BADGE = "wallpaper-badge"
_CLS_EMPTY = "wallpaper-empty"

# живая смена обоев при листании (цвета темы применяются вместе с обоями)
_LIVE_MS = 140           # пауза после последнего движения → меняем обои
_LIVE_VIDEO_MS = 380     # для видео пауза больше (тяжёлая загрузка)
_LIVE_DURATION = 0.45    # длительность перехода на экране, с

# показываем только то, что умеет слой обоев (switch)
_IMG_EXT = set(switch.IMAGE_EXTS)
_VID_EXT = set(switch.VIDEO_EXTS)
_ALL_EXT = _IMG_EXT | _VID_EXT

_STATE = os.path.expanduser("~/.cache/fabric-wallpapers.json")


# ───────────────────────── утилиты ─────────────────────────


def _rr(cr, x, y, w, h, r):
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def _off(d: float) -> float:
    a = abs(d)
    v = a * _STEP if a <= 1.0 else _STEP + (a - 1.0) * _TAIL
    return math.copysign(v, d)


def _short(d: int, n: int) -> int:
    """Кратчайшее знаковое расстояние по кругу из n элементов."""
    if n <= 0:
        return 0
    d %= n
    return d - n if d > n / 2 else d


def _is_video(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in _VID_EXT


def dir_title(d: str) -> str:
    """Короткое имя папки для кнопки."""
    return os.path.basename(d.rstrip("/")) or d or "/"


def _parent(path: str) -> str:
    return os.path.dirname(path.rstrip("/")) or "/"


def _real(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def _css_radius(ctx: Gtk.StyleContext, default: float) -> float:
    """border-radius текущего стиля (чтобы клип картинки совпадал с фоном и рамкой)."""
    try:
        return float(ctx.get_property("border-radius", ctx.get_state()))
    except Exception:
        return default


def _current_wall():
    """Файл, на который указывает ~/.current.wall (или None)."""
    try:
        p = os.path.realpath(os.path.expanduser(os.fspath(switch.CURRENT)))
        return p if os.path.exists(p) else None
    except OSError:
        return None


def start_wallpapers(fallback=None) -> bool:
    """Запускает слой обоев (switch) при старте шелла.

    Восстанавливает сохранённые обои для каждого монитора; если для монитора
    ничего не сохранено — ставит fallback (по умолчанию — текущие обои).
    Безопасно вызывать повторно. Только из главного потока GTK.
    """
    fb = fallback or _current_wall() or ""
    try:
        switch.start(fb)
        return True
    except Exception as e:
        print(f"[wallpapers] switch.start: {e}")
        return False


def _scan(d: str) -> list[str]:
    out = []
    try:
        with os.scandir(d) as it:
            for e in it:
                if e.name.startswith("."):
                    continue
                if os.path.splitext(e.name)[1].lower() not in _ALL_EXT:
                    continue
                try:
                    if e.is_file():
                        out.append(e.path)
                except OSError:
                    pass
    except OSError:
        return []
    out.sort(key=lambda p: os.path.basename(p).lower())
    return out


def _from_file(path: str, tw: int, th: int):
    """Грузит картинку так, чтобы она покрывала tw×th (cover)."""
    fmt, iw, ih = GdkPixbuf.Pixbuf.get_file_info(path)
    if fmt is None or iw <= 0 or ih <= 0:
        return None
    s = max(tw / iw, th / ih)
    nw = max(1, int(iw * s + 0.999))
    nh = max(1, int(ih * s + 0.999))
    return GdkPixbuf.Pixbuf.new_from_file_at_scale(path, nw, nh, False)


def _pixbuf_any(r, tw: int, th: int):
    if r is None:
        return None
    if isinstance(r, GdkPixbuf.Pixbuf):
        return r
    if isinstance(r, (bytes, bytearray)):
        ld = GdkPixbuf.PixbufLoader()
        ld.write(bytes(r))
        ld.close()
        return ld.get_pixbuf()
    if isinstance(r, (str, os.PathLike)):
        p = os.fspath(r)
        if os.path.isfile(p):
            return _from_file(p, tw, th)
    return None


def _load_thumb(path: str, tw: int, th: int):
    """Выполняется в воркер-потоке."""
    try:
        if _is_video(path):
            return _pixbuf_any(switch.thumbnail(path, tw, th), tw, th)
        return _from_file(path, tw, th)
    except Exception:
        return None


def _to_surface(pb) -> cairo.ImageSurface:
    """Поверхность с альфа-каналом: прозрачные места видят подложку карточки."""
    sf = cairo.ImageSurface(cairo.FORMAT_ARGB32, pb.get_width(), pb.get_height())
    c = cairo.Context(sf)
    Gdk.cairo_set_source_pixbuf(c, pb, 0, 0)
    c.paint()
    return sf


def _load_state() -> dict:
    try:
        with open(_STATE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _draw_badge(widget: Gtk.Widget, ctx: Gtk.StyleContext, cr, bx: float, by: float,
                size: float) -> None:
    """Бейдж видео: фон и глиф из CSS-класса wallpaper-badge."""
    ctx.save()
    try:
        ctx.add_class(_CLS_BADGE)
        Gtk.render_background(ctx, cr, bx, by, size, size)
        lay = widget.create_pango_layout(_BADGE_TEXT)
        lay.set_font_description(ctx.get_font(ctx.get_state()))
        tw, th = lay.get_pixel_size()
        Gtk.render_layout(ctx, cr, bx + (size - tw) / 2, by + (size - th) / 2, lay)
    finally:
        ctx.restore()


# ───────────────────────── загрузчик миниатюр ─────────────────────────


class _Thumbs:
    """Фоновая загрузка миниатюр + LRU-кэш поверхностей.

    get(path) — поверхность или None (тогда загрузка ставится в очередь);
    по готовности вызывается on_ready(path) в главном потоке.
    """

    def __init__(self, tw: int, th: int, cache_max: int, on_ready,
                 name: str = "wall-thumb"):
        self._tw = tw
        self._th = th
        self._max = cache_max
        self._on_ready = on_ready
        self._cache: OrderedDict[str, cairo.ImageSurface] = OrderedDict()
        self._pending: set[str] = set()
        self._failed: set[str] = set()
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix=name)
        self._dead = False

    def get(self, path: str):
        sf = self._cache.get(path)
        if sf is not None:
            self._cache.move_to_end(path)
            return sf
        self.request(path)
        return None

    def request(self, path: str) -> None:
        if self._dead or path in self._cache or path in self._pending or path in self._failed:
            return
        self._pending.add(path)
        try:
            fut = self._pool.submit(_load_thumb, path, self._tw, self._th)
        except RuntimeError:
            self._pending.discard(path)
            return
        fut.add_done_callback(lambda f, p=path: GLib.idle_add(self._done, p, f))

    def _done(self, path: str, fut) -> bool:
        self._pending.discard(path)
        if self._dead:
            return False
        try:
            pb = fut.result()
        except Exception:
            pb = None
        if pb is None:
            self._failed.add(path)
            return False
        try:
            self._cache[path] = _to_surface(pb)
        except Exception:
            self._failed.add(path)
            return False
        while len(self._cache) > self._max:
            self._cache.popitem(last=False)
        try:
            self._on_ready(path)
        except Exception as e:
            print(f"[wallpapers] thumb ready: {e}")
        return False

    def stop(self) -> None:
        self._dead = True
        self._pending.clear()
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            self._pool.shutdown(wait=False)
        except Exception:
            pass
        self._cache.clear()


# ───────────────────────── карусель (вертикальная, зацикленная) ─────────────────────────


class WallpaperCarousel(Gtk.DrawingArea):
    """Вертикальная карусель по кругу: после последних обоев идут первые.

    Оформление — только CSS: `#wallpapers-carousel` и классы wallpaper-card
    (состояние :selected — целевая карточка), wallpaper-badge, wallpaper-empty.

    Управление — только мышью (колесо, клик).

    on_change(path)              — любое изменение выбранной карточки;
    on_browse(path, delta)       — выбор изменил ПОЛЬЗОВАТЕЛЬ (колесо, клик);
                                   delta > 0 — вниз, < 0 — вверх;
    on_apply(path)               — явное применение (клик по центральной карточке).
    """

    def __init__(self, on_change=None, on_apply=None, on_browse=None):
        super().__init__(name="wallpapers-carousel")
        self.set_size_request(int(_DESIGN_W), _MIN_H)
        self.set_vexpand(True)
        self.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.SCROLL_MASK
            | Gdk.EventMask.SMOOTH_SCROLL_MASK
        )

        self._on_change = on_change
        self._on_apply = on_apply
        self._on_browse = on_browse

        self._items: list[str] = []
        self._idx = 0          # выбранный индекс, всегда 0..n-1
        self._tpos = 0         # «развёрнутая» целевая позиция (целое, не ограничено)
        self._pos = 0.0        # текущая анимируемая позиция (в тех же координатах)
        self._acc = 0.0

        self._thumbs = _Thumbs(
            int(_CARD_W * _THUMB_SCALE),
            int(_CARD_H * _THUMB_SCALE),
            _CACHE_MAX,
            lambda _p: self.queue_draw(),
            name="wall-thumb",
        )

        self._tick = None
        self._last = 0
        self._dead = False

        self.connect("draw", self._draw)
        self.connect("button-press-event", self._click)
        self.connect("scroll-event", self._scroll)
        self.connect("destroy", lambda *_: self.stop())

    # ── масштаб (по ширине; при штатной ширине равен 1) ──

    @staticmethod
    def _k(alloc):
        return max(min(alloc.width / _DESIGN_W, 1.0), 0.25)

    # ── публичное API ──

    def set_items(self, items, select=None):
        self._items = list(items)
        i = 0
        if select:
            j = self._index_of(select)
            if j >= 0:
                i = j
        self._jump(i)
        self._emit_change()
        self._prefetch()
        self.queue_draw()

    def cur(self):
        if 0 <= self._idx < len(self._items):
            return self._items[self._idx]
        return None

    def goto(self, path) -> bool:
        """Прыжок на файл без сброса списка (не считается действием пользователя)."""
        j = self._index_of(path)
        if j < 0:
            return False
        self._jump(j)
        self._emit_change()
        self._prefetch()
        self.queue_draw()
        return True

    def select(self, i):
        """Выбор по индексу: едем по кратчайшему пути по кругу."""
        n = len(self._items)
        if not n:
            return
        self.step(_short(int(i) - self._idx, n))

    def step(self, delta):
        """Сдвиг на delta карточек по кругу (delta > 0 — вниз)."""
        n = len(self._items)
        delta = int(delta)
        if not n or delta % n == 0:
            return
        self._tpos += delta
        self._idx = self._tpos % n
        self._emit_change()
        self._prefetch()
        self._kick()
        self._emit_browse(delta)

    def stop(self):
        self._dead = True
        if self._tick is not None:
            try:
                self.remove_tick_callback(self._tick)
            except Exception:
                pass
            self._tick = None
        self._thumbs.stop()

    # ── внутреннее ──

    def _jump(self, i):
        self._idx = i
        self._tpos = i
        self._pos = float(i)

    def _index_of(self, path) -> int:
        if not path:
            return -1
        try:
            return self._items.index(path)
        except ValueError:
            pass
        try:
            rp = os.path.realpath(path)
            for i, p in enumerate(self._items):
                if os.path.realpath(p) == rp:
                    return i
        except OSError:
            pass
        return -1

    def _emit_change(self):
        if callable(self._on_change):
            try:
                self._on_change(self.cur())
            except Exception as e:
                print(f"[wallpapers] on_change: {e}")

    def _emit_browse(self, delta):
        p = self.cur()
        if p and callable(self._on_browse):
            try:
                self._on_browse(p, delta)
            except Exception as e:
                print(f"[wallpapers] on_browse: {e}")

    def _emit_apply(self):
        p = self.cur()
        if p and callable(self._on_apply):
            self._on_apply(p)

    def _kick(self):
        if self._tick is None and not self._dead:
            self._last = 0
            self._tick = self.add_tick_callback(self._on_tick)

    def _on_tick(self, _w, clock):
        t = clock.get_frame_time()
        dt = 0.016 if not self._last else min((t - self._last) / 1e6, 0.05)
        self._last = t
        diff = self._tpos - self._pos
        if abs(diff) < 0.002:
            # сворачиваем «развёрнутую» позицию обратно в 0..n-1
            self._jump(self._idx)
            self._tick = None
            self._last = 0
            self.queue_draw()
            return False
        self._pos += diff * (1.0 - math.exp(-dt * 12.0))
        self.queue_draw()
        return True

    def _visible(self):
        """[(j, d)] — карточки в окне видимости; item = items[j % n].

        Окно полуоткрытое, шириной не больше n, поэтому один и тот же файл
        никогда не показывается дважды (даже при малом числе обоев).
        """
        n = len(self._items)
        if not n:
            return []
        half = n / 2.0
        base = int(math.floor(self._pos))
        span = int(math.ceil(min(half, _REACH))) + 1
        out = []
        for j in range(base - span, base + span + 1):
            d = j - self._pos
            if half > _REACH:
                ok = abs(d) < _REACH
            else:
                ok = -half <= d < half
            if ok:
                out.append((j, d))
        return out

    # ── миниатюры ──

    def _request(self, i):
        if 0 <= i < len(self._items) and not self._dead:
            self._thumbs.request(self._items[i])

    def _prefetch(self):
        n = len(self._items)
        if not n:
            return
        for o in range(-_PREFETCH, _PREFETCH + 1):
            self._request((self._idx + o) % n)

    def _surface(self, i):
        return self._thumbs.get(self._items[i])

    # ── рисование ──

    @staticmethod
    def _geom(d):
        """(масштаб, прозрачность) карточки по расстоянию от центра."""
        ad = abs(d)
        return 1.0 - 0.2 * min(ad, 2.0), max(0.0, 1.0 - 0.3 * ad)

    def _draw(self, _w, cr):
        a = self.get_allocation()
        k = self._k(a)
        cx = a.width / k * 0.5
        cy = a.height / k * 0.5

        cr.save()
        cr.scale(k, k)
        if not self._items:
            self._draw_empty(cr, cx, cy)
        else:
            for j, d in sorted(self._visible(), key=lambda t: -abs(t[1])):
                self._draw_card(cr, cx, cy, j, d)
        cr.restore()
        return False

    def _draw_empty(self, cr, cx, cy):
        ctx = self.get_style_context()
        ctx.save()
        try:
            ctx.add_class(_CLS_EMPTY)
            lay = self.create_pango_layout(_EMPTY_TEXT)
            lay.set_font_description(ctx.get_font(ctx.get_state()))
            tw, th = lay.get_pixel_size()
            Gtk.render_layout(ctx, cr, cx - tw / 2, cy - th / 2, lay)
        finally:
            ctx.restore()

    def _draw_card(self, cr, cx, cy, j, d):
        s, alpha = self._geom(d)
        if alpha <= 0.0:
            return
        i = j % len(self._items)
        x, y = -_CARD_W / 2, -_CARD_H / 2
        ctx = self.get_style_context()

        cr.save()
        cr.translate(cx, cy + _off(d))
        cr.scale(s, s)
        cr.push_group()

        # фон, миниатюра, рамка: тень, цвета и скругление — из CSS
        ctx.save()
        try:
            ctx.add_class(_CLS_CARD)
            ctx.set_state(Gtk.StateFlags.SELECTED if j == self._tpos
                          else Gtk.StateFlags.NORMAL)
            Gtk.render_background(ctx, cr, x, y, _CARD_W, _CARD_H)

            sf = self._surface(i)
            if sf is not None:
                iw, ih = sf.get_width(), sf.get_height()
                sc = max(_CARD_W / iw, _CARD_H / ih)
                cr.save()
                _rr(cr, x, y, _CARD_W, _CARD_H, _RADIUS)
                cr.clip()
                cr.translate(-iw * sc / 2, -ih * sc / 2)
                cr.scale(sc, sc)
                cr.set_source_surface(sf, 0, 0)
                cr.paint()
                cr.restore()

            Gtk.render_frame(ctx, cr, x, y, _CARD_W, _CARD_H)
        finally:
            ctx.restore()

        # бейдж видео
        if _is_video(self._items[i]):
            _draw_badge(self, ctx, cr, x + _BADGE_PAD, y + _BADGE_PAD, _BADGE)

        cr.pop_group_to_source()
        cr.paint_with_alpha(alpha)
        cr.restore()

    # ── ввод (только мышь) ──

    def _click(self, _w, e):
        if e.button != 1 or e.type != Gdk.EventType.BUTTON_PRESS:
            return False
        if not self._items:
            return True
        alloc = self.get_allocation()
        k = self._k(alloc)
        rx = (e.x - alloc.width * 0.5) / k
        ry = (e.y - alloc.height * 0.5) / k

        hit = None
        for j, d in sorted(self._visible(), key=lambda t: abs(t[1])):
            s, alpha = self._geom(d)
            if alpha <= 0.0:
                continue
            if abs(rx) <= _CARD_W * s / 2 and abs(ry - _off(d)) <= _CARD_H * s / 2:
                hit = j
                break
        if hit is None:
            return True
        delta = hit - self._tpos
        if delta == 0:
            self._emit_apply()
        else:
            self.step(delta)
        return True

    def _scroll(self, _w, e):
        d = e.direction
        if d in (Gdk.ScrollDirection.UP, Gdk.ScrollDirection.LEFT):
            self.step(-1)
        elif d in (Gdk.ScrollDirection.DOWN, Gdk.ScrollDirection.RIGHT):
            self.step(1)
        elif d == Gdk.ScrollDirection.SMOOTH:
            ok, dx, dy = e.get_scroll_deltas()
            if ok:
                self._acc += dx + dy
                while self._acc >= 1.0:
                    self.step(1)
                    self._acc -= 1.0
                while self._acc <= -1.0:
                    self.step(-1)
                    self._acc += 1.0
        return True


# ───────────────────────── проводник (папки + выбор обоев) ─────────────────────────


class _FolderImage(Gtk.DrawingArea):
    """Компактная карточка превью. Клик — выбрать обои.

    Рамку указателя рисует не она, а FolderPicker поверх всей сетки:
    так рамка может плавно скользить между миниатюрами.
    """

    def __init__(self, path: str, picker: FolderPicker):
        super().__init__(name="wallpapers-carousel")
        self._path = path
        self._picker = picker
        self._is_vid = _is_video(path)
        self.set_size_request(1, _IMG_H)
        self.set_hexpand(False)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.connect("draw", self._on_draw)
        self.connect("button-press-event", self._on_press)

    def _on_press(self, _w, e) -> bool:
        if e.button != 1 or e.type != Gdk.EventType.BUTTON_PRESS:
            return False
        self._picker._pick(self._path)
        return True

    def _card_color(self, ctx: Gtk.StyleContext):
        """Цвет подложки карточки (как под прозрачными местами в карусели)."""
        ctx.save()
        try:
            ctx.add_class(_CLS_CARD)
            ctx.set_state(Gtk.StateFlags.NORMAL)
            return ctx.get_background_color(ctx.get_state())
        except Exception:
            return None
        finally:
            ctx.restore()

    def _on_draw(self, _widget: Gtk.Widget, cr: cairo.Context) -> bool:
        alloc = self.get_allocation()
        w, h = float(alloc.width), float(alloc.height)
        if w <= 1 or h <= 1:
            return False

        ctx = self.get_style_context()
        sf = self._picker._surface(self._path)
        bg = self._card_color(ctx)

        cr.save()

        ctx.save()
        try:
            ctx.add_class(_CLS_CARD)
            ctx.add_class(_CLS_THUMB)
            ctx.set_state(Gtk.StateFlags.NORMAL)
            radius = _css_radius(ctx, _IMG_RADIUS)

            cr.save()
            _rr(cr, 0.0, 0.0, w, h, radius)
            cr.clip()

            # подложка карточки: прозрачный PNG выглядит так же, как в карусели
            if bg is not None and bg.alpha > 0.0:
                cr.set_source_rgba(bg.red, bg.green, bg.blue, bg.alpha)
                cr.paint()

            if sf is not None:
                iw, ih = sf.get_width(), sf.get_height()
                if iw > 0 and ih > 0:
                    sc = max(w / iw, h / ih)
                    cr.translate((w - iw * sc) * 0.5, (h - ih * sc) * 0.5)
                    cr.scale(sc, sc)
                    cr.set_source_surface(sf, 0.0, 0.0)
                    pat = cr.get_source()
                    pat.set_extend(cairo.EXTEND_PAD)
                    pat.set_filter(cairo.FILTER_GOOD)
                    cr.paint()
            cr.restore()

            # у обычного превью рамки нет (стиль wallpaper-thumb)
            Gtk.render_frame(ctx, cr, 0.0, 0.0, w, h)
        finally:
            ctx.restore()

        # бейдж видео поверх карточки
        if self._is_vid:
            _draw_badge(self, ctx, cr, _THUMB_BADGE_PAD, _THUMB_BADGE_PAD, _THUMB_BADGE)

        cr.restore()
        return False


class FolderPicker(Gtk.Box):
    """Проводник: кнопка «вверх», текущий путь, список подпапок и сетка превью.

    Выбор обоев — кликом по превью: on_pick(path), обои применяются сразу.
    Рамка указателя (:selected) плавно скользит к выбранной миниатюре.
    on_navigate(path) — сменилась открытая папка. set_active(path) —
    какие обои сейчас на экране: указатель встаёт на них.
    """

    def __init__(self, on_navigate=None, on_pick=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, name="wallpapers-dirs")
        self.set_hexpand(False)

        self._on_navigate = on_navigate
        self._on_pick = on_pick
        self._path = os.path.expanduser("~")
        self._names: list[str] = []

        # обои текущей папки и указатель
        self._imgs: list[str] = []
        self._index: dict[str, int] = {}
        self._real_map: dict[str, str] | None = None
        self._active: str | None = None
        self._cur: str | None = None

        # анимация рамки указателя (координаты внутри _imgs_box) и прокрутки
        self._hl: list[float] | None = None
        self._scroll_target: float | None = None
        self._tick = None
        self._last = 0

        self._views: dict[str, _FolderImage] = {}
        self._reveal_key: str | None = None
        self._reveal_smooth = False
        self._reveal_id = 0
        self._dead = False
        self._thumbs = _Thumbs(
            _THUMB_W, _THUMB_H, _DIR_CACHE_MAX, self._thumb_ready,
            name="dir-img",
        )

        # скрытый виджет: только источник CSS-контекста для рамки указателя
        self._style_src = Gtk.DrawingArea(name="wallpapers-carousel")

        # строка: «вверх» + путь
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        self._up_btn = Gtk.Button(label="↑", name="wallpapers-dir-btn")
        self._up_btn.set_focus_on_click(False)
        self._up_btn.connect("clicked", self._go_up)
        top.pack_start(self._up_btn, False, False, 0)

        self._path_lbl = Gtk.Label(label="", name="wallpapers-path")
        self._path_lbl.set_xalign(0.0)
        self._path_lbl.set_ellipsize(Pango.EllipsizeMode.START)
        self._path_lbl.set_width_chars(1)
        self._path_lbl.set_max_width_chars(1)  # не даёт длинному пути растягивать панель
        top.pack_start(self._path_lbl, True, True, 0)

        self.pack_start(top, False, False, 0)

        # список папок + сетка превью: EXTERNAL скрывает ползунки и держит фиксированную ширину
        self._scroll = Gtk.ScrolledWindow()
        self._scroll.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.EXTERNAL)
        self._scroll.set_min_content_height(60)

        self._content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        self._list = Gtk.ListBox()
        self._list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._list.connect("row-activated", self._activated)
        self._content.pack_start(self._list, False, False, 0)

        self._imgs_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=_GRID_GAP)
        # после раскладки сетки можно прокрутить к указателю и подвинуть рамку
        self._imgs_box.connect_after("size-allocate", self._on_imgs_alloc)
        # рамка рисуется после детей, то есть поверх миниатюр, и не перехватывает клики
        self._imgs_box.connect_after("draw", self._on_hl_draw)
        self._content.pack_start(self._imgs_box, False, False, 0)

        self._scroll.add(self._content)
        vp = self._scroll.get_child()
        if isinstance(vp, Gtk.Viewport):
            vp.set_shadow_type(Gtk.ShadowType.NONE)

        self.pack_start(self._scroll, True, True, 0)

        self.connect("map", self._on_map)
        self.connect("destroy", self._on_destroy)

    # ── публичное API ──

    @property
    def path(self) -> str:
        """Папка, открытая в проводнике сейчас."""
        return self._path

    def open(self, path: str | None = None):
        """Показывает содержимое path (если не папка — домашняя папка)."""
        if not path or not os.path.isdir(path):
            path = os.path.expanduser("~")
        self._path = path
        self._fill()

    def set_active(self, path: str | None):
        """Какие обои сейчас на экране: указатель встаёт на них (если они в этой папке)."""
        self._active = path or None
        self._move_cursor_to(self._resolve(self._active))

    # ── указатель ──

    def _resolve(self, path: str | None) -> str | None:
        """Файл из текущей папки, соответствующий path (с учётом симлинков)."""
        if not path or not self._imgs:
            return None
        if path in self._index:
            return path
        if self._real_map is None:
            self._real_map = {_real(p): p for p in self._imgs}
        return self._real_map.get(_real(path))

    def _move_cursor_to(self, path: str | None, reveal: bool = False,
                        smooth: bool = True) -> None:
        if path == self._cur:
            return
        self._cur = path
        if path is None:
            self._hl = None
        self._imgs_box.queue_draw()
        if path and self._hl is not None:
            self._kick()                # рамка поедет к новой миниатюре
        if reveal and path:
            self._reveal(path, smooth)

    # ── рамка указателя: рисование и анимация ──

    def _target_rect(self):
        """(x, y, w, h) миниатюры указателя в координатах _imgs_box или None."""
        v = self._views.get(self._cur) if self._cur else None
        if v is None:
            return None
        w, h = v.get_allocated_width(), v.get_allocated_height()
        if w <= 1 or h <= 1:
            return None
        pt = v.translate_coordinates(self._imgs_box, 0, 0)
        if pt is None:
            return None
        return (float(pt[0]), float(pt[1]), float(w), float(h))

    def _on_hl_draw(self, _box: Gtk.Widget, cr: cairo.Context) -> bool:
        if not self._cur or self._dead:
            return False
        if self._hl is None:
            tgt = self._target_rect()
            if tgt is None:
                return False
            self._hl = list(tgt)        # первое появление — без анимации
        x, y, w, h = self._hl
        ctx = self._style_src.get_style_context()
        ctx.save()
        try:
            ctx.add_class(_CLS_CARD)
            ctx.add_class(_CLS_THUMB)
            ctx.set_state(Gtk.StateFlags.SELECTED)
            Gtk.render_frame(ctx, cr, x, y, w, h)
        finally:
            ctx.restore()
        return False

    def _kick(self) -> None:
        if self._tick is None and not self._dead:
            self._last = 0
            self._tick = self._imgs_box.add_tick_callback(self._on_tick)

    def _on_tick(self, _w, clock) -> bool:
        if self._dead:
            self._tick = None
            return False
        t = clock.get_frame_time()
        dt = 0.016 if not self._last else min((t - self._last) / 1e6, 0.05)
        self._last = t
        k = 1.0 - math.exp(-dt * _FOCUS_RATE)
        busy = False

        tgt = self._target_rect()
        if tgt is not None and self._hl is not None and self._cur:
            for i in range(4):
                d = tgt[i] - self._hl[i]
                if abs(d) < 0.3:
                    self._hl[i] = tgt[i]
                else:
                    self._hl[i] += d * k
                    busy = True

        st = self._scroll_target
        if st is not None:
            adj = self._scroll.get_vadjustment()
            cur = adj.get_value()
            d = st - cur
            if abs(d) < 0.5:
                adj.set_value(st)
                self._scroll_target = None
            else:
                new = cur + d * k
                adj.set_value(new)
                if abs(adj.get_value() - new) > 0.01:
                    self._scroll_target = None      # упёрлись в границу прокрутки
                else:
                    busy = True

        self._imgs_box.queue_draw()
        if not busy:
            self._tick = None
            self._last = 0
            return False
        return True

    def _on_map(self, *_):
        if self._cur:
            self._reveal(self._cur, False)

    # ── прокрутка к указателю ──

    def _reveal(self, path: str | None, smooth: bool = False) -> None:
        self._reveal_key = path
        self._reveal_smooth = smooth
        if path and not self._reveal_id and not self._dead:
            self._reveal_id = GLib.idle_add(self._do_reveal)

    def _on_imgs_alloc(self, *_):
        if self._dead:
            return
        if self._reveal_key and not self._reveal_id:
            self._reveal_id = GLib.idle_add(self._do_reveal)
        if self._cur and self._hl is not None:
            self._kick()                # раскладка изменилась — рамка доедет до места

    def _do_reveal(self) -> bool:
        self._reveal_id = 0
        key = self._reveal_key
        v = self._views.get(key) if key else None
        if v is None:
            self._reveal_key = None
            return False
        adj = self._scroll.get_vadjustment()
        h = v.get_allocated_height()
        pt = v.translate_coordinates(self._content, 0, 0)
        if pt is None or adj is None or h <= 1 or adj.get_page_size() <= 1:
            return False        # ещё не размещено: повторим после раскладки
        y = pt[1]
        lo, page = adj.get_value(), adj.get_page_size()
        tv = None
        if y < lo:
            tv = max(0.0, y - _REVEAL_PAD)
        elif y + h > lo + page:
            tv = y + h - page + _REVEAL_PAD
        if tv is not None:
            tv = max(adj.get_lower(), min(tv, adj.get_upper() - page))
            if self._reveal_smooth and self._hl is not None:
                self._scroll_target = tv
                self._kick()
            else:
                self._scroll_target = None
                adj.set_value(tv)
        else:
            self._scroll_target = None
        self._reveal_key = None
        return False

    # ── миниатюры ──

    def _surface(self, path: str) -> cairo.ImageSurface | None:
        return self._thumbs.get(path)

    def _thumb_ready(self, path: str) -> None:
        w = self._views.get(path)
        if w is not None:
            w.queue_draw()

    def _on_destroy(self, *_):
        self._dead = True
        if self._reveal_id:
            GLib.source_remove(self._reveal_id)
            self._reveal_id = 0
        if self._tick is not None:
            try:
                self._imgs_box.remove_tick_callback(self._tick)
            except Exception:
                pass
            self._tick = None
        self._views.clear()
        self._thumbs.stop()

    # ── выбор обоев ──

    def _pick(self, path: str) -> None:
        if self._dead:
            return
        self._move_cursor_to(path, reveal=True, smooth=True)
        if not callable(self._on_pick):
            return
        try:
            self._on_pick(path)
        except Exception as e:
            print(f"[wallpapers] on_pick: {e}")

    # ── внутреннее ──

    def _fill(self):
        self._views.clear()
        self._real_map = None
        self._reveal_key = None
        self._hl = None                 # новая сетка: рамка появится без анимации
        self._scroll_target = None

        for c in self._list.get_children():
            self._list.remove(c)
        for c in self._imgs_box.get_children():
            self._imgs_box.remove(c)

        path = self._path
        self._path_lbl.set_text(path)
        self._up_btn.set_sensitive(_parent(path) != path)

        dirs: list[str] = []
        imgs: list[str] = []
        try:
            with os.scandir(path) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_dir():
                            dirs.append(entry.name)
                        elif entry.is_file():
                            ext = os.path.splitext(entry.name)[1].lower()
                            if ext in _ALL_EXT:
                                imgs.append(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass

        dirs.sort(key=str.lower)
        imgs.sort(key=lambda p: os.path.basename(p).lower())
        self._names = dirs
        self._imgs = imgs
        self._index = {p: i for i, p in enumerate(imgs)}
        # указатель — на обоях, которые сейчас на экране (если они в этой папке)
        self._cur = self._resolve(self._active)

        for n in dirs:
            row = Gtk.ListBoxRow()
            lab = Gtk.Label(label=n)
            lab.set_xalign(0.0)
            lab.set_ellipsize(Pango.EllipsizeMode.END)
            lab.set_width_chars(1)
            lab.set_max_width_chars(1)  # не даёт длинным именам папок расширять список
            row.add(lab)
            self._list.add(row)

        # компактная сетка по _COLS превью в ряд
        for idx in range(0, len(imgs), _COLS):
            chunk = imgs[idx: idx + _COLS]
            row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=_GRID_GAP)
            row_box.set_homogeneous(True)
            for img_path in chunk:
                view = _FolderImage(img_path, self)
                self._views[img_path] = view
                row_box.pack_start(view, True, True, 0)
            # добиваем пустыми ячейками, чтобы неполный последний ряд не растягивался
            for _ in range(_COLS - len(chunk)):
                spacer = Gtk.Box()
                spacer.set_size_request(1, _IMG_H)
                row_box.pack_start(spacer, True, True, 0)
            self._imgs_box.pack_start(row_box, False, False, 0)

        self._content.show_all()
        self._list.set_visible(bool(dirs))
        self._imgs_box.set_visible(bool(imgs))

        adj = self._scroll.get_vadjustment()
        if adj is not None:
            adj.set_value(0)
        if self._cur:
            self._reveal(self._cur, False)
        self._imgs_box.queue_draw()

        if callable(self._on_navigate):
            self._on_navigate(path)

    def _activated(self, _lb, row):
        i = row.get_index()
        if not (0 <= i < len(self._names)):
            return
        self._path = os.path.join(self._path, self._names[i])
        self._fill()

    def _go_up(self, *_):
        parent = _parent(self._path)
        if parent != self._path:
            self._path = parent
            self._fill()


# ───────────────────────── селектор (вертикальная колонка) ─────────────────────────


class WallpaperSelector(Gtk.Box):
    """Два способа выбрать обои:
    1) выбрать папку кнопкой внизу и листать карусель (колесо, клик);
    2) открыть проводник и выбирать обои прямо там (клик).
    """

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, name="wallpapers")
        # Ширину колонки задаёт карусель (_DESIGN_W): так padding этой панели
        # не сжимает карточки.

        # цель: модель монитора (None — все) и «главный» ли он
        self._target: str | None = None
        self._primary = True
        self._active: str | None = None
        self.on_colors = None          # необязательный колбэк после записи цветов темы

        # живая смена обоев
        self._live_id = 0
        self._live_path: str | None = None
        self._live_delta = 0

        self._dir = self._initial_dir(_load_state())

        # ── UI ──
        self._car = WallpaperCarousel(on_apply=self._apply, on_browse=self._on_browse)

        # проводник: навигация по папкам + выбор обоев (клик)
        self._dirs_page = FolderPicker(
            on_navigate=self._on_dir_navigate,
            on_pick=self._on_pick_file,
        )

        # порядок детей задаёт направление Left-Right: карусель → проводник = влево
        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self._stack.set_transition_duration(_STACK_MS)
        self._stack.set_homogeneous(True)
        self._stack.set_vexpand(True)
        self._stack.add_named(self._car, "car")
        self._stack.add_named(self._dirs_page, "dirs")
        self.pack_start(self._stack, True, True, 0)

        # одна кнопка папки (как кнопки Inputs / Outputs в Mixer)
        self._folder_btn = Gtk.Button()
        self._folder_btn.set_name("wallpapers-folder")
        self._folder_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._folder_btn.set_can_focus(False)
        self._folder_btn.set_focus_on_click(False)

        self._folder_lbl = Gtk.Label(label=dir_title(self._dir))
        self._folder_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._folder_lbl.set_xalign(0.5)
        self._folder_lbl.set_width_chars(1)
        self._folder_lbl.set_max_width_chars(1)
        self._folder_btn.add(self._folder_lbl)

        self._folder_btn.connect("clicked", self._on_folder_clicked)
        self.pack_start(self._folder_btn, False, False, 0)

        self.connect("destroy", lambda *_: self._shutdown())
        self.show_all()

        switch.set_colors_callback(self._colors_done)

        current = _current_wall()
        self._car.set_items(_scan(self._dir), select=current)
        self._mark_active(current)

        # идемпотентно: если слой обоев уже запущен, ничего не произойдёт
        start_wallpapers(current or self._car.cur() or "")

    # ── публичное API ──

    def set_target(self, model, primary=True):
        # Незавершённое листание относилось к прежнему монитору.
        self._cancel_live()

        self._target = model or None
        self._primary = bool(primary) or not model

        path = None
        if self._target:
            try:
                for o in switch.query() or []:
                    if o.get("name") == self._target:
                        path = o.get("path")
                        break
            except Exception as e:
                print(f"[wallpapers] query: {e}")
        if not path and self._primary:
            path = _current_wall()
        if path:
            self._mark_active(path)
            self._car.goto(path)
        self._show_car()

    def cleanup(self):
        self._shutdown()

    def _shutdown(self):
        self._cancel_live()
        switch.set_colors_callback(None)
        self._car.stop()

    # ── инициализация ──

    @staticmethod
    def _initial_dir(st) -> str:
        cands = []
        d = st.get("dir")
        if d:
            cands.append(d)
        cp = _current_wall()
        if cp:
            cands.append(os.path.dirname(cp))
        home = os.path.expanduser("~")
        cands += [os.path.join(home, "Pictures", "Wallpapers"),
                  os.path.join(home, "Pictures"), home]
        for c in cands:
            if c and os.path.isdir(c):
                return c
        return home

    def _save(self):
        try:
            os.makedirs(os.path.dirname(_STATE), exist_ok=True)
            with open(_STATE, "w", encoding="utf-8") as f:
                json.dump({"dir": self._dir}, f)
        except OSError:
            pass

    def _mark_active(self, path):
        """Запоминает обои на экране и ставит на них указатель проводника."""
        self._active = path or None
        self._dirs_page.set_active(self._active)

    # ── выбор папки / проводник ──

    def _in_dirs(self) -> bool:
        return self._stack.get_visible_child_name() == "dirs"

    def _on_folder_clicked(self, *_):
        """Закрыт проводник — открыть; открыт — выбрать показанную папку (режим карусели)."""
        if self._in_dirs():
            self._choose_dir(self._dirs_page.path)
        else:
            self._dirs_page.open(self._dir)
            self._stack.set_visible_child_name("dirs")
            self._folder_btn.get_style_context().add_class("active")

    def _on_dir_navigate(self, path):
        """В проводнике сменилась папка: на кнопке показываем, что будет выбрано."""
        self._folder_lbl.set_label(dir_title(path))

    def _on_pick_file(self, path):
        """Клик в проводнике: ставим эти обои сразу, проводник остаётся открытым."""
        self._cancel_live()
        self._apply(path, 0)

    def _choose_dir(self, path):
        if path != self._dir:
            self._set_dir(path)
        elif self._active:
            # папка прежняя, но обои могли смениться из проводника
            self._car.goto(self._active)
        self._show_car()

    def _show_car(self):
        # надпись на кнопке всегда соответствует действующей папке
        self._folder_lbl.set_label(dir_title(self._dir))
        self._folder_btn.get_style_context().remove_class("active")
        if self._in_dirs():
            self._stack.set_visible_child_name("car")

    def _set_dir(self, d):
        if not os.path.isdir(d):
            return
        self._cancel_live()
        self._dir = d
        self._folder_lbl.set_label(dir_title(d))
        self._save()
        # обои не меняются; если текущие есть в новой папке — карусель встанет на них
        self._car.set_items(_scan(d), select=self._active)

    # ── живая смена обоев при листании (карусель) ──

    def _on_browse(self, path, delta):
        """Пользователь листает: после короткой паузы меняем обои на экране."""
        if not path:
            return
        self._live_path = path
        self._live_delta += delta
        if self._live_id:
            GLib.source_remove(self._live_id)
        ms = _LIVE_VIDEO_MS if _is_video(path) else _LIVE_MS
        self._live_id = GLib.timeout_add(ms, self._live_fire)

    def _live_fire(self):
        self._live_id = 0
        p, d = self._live_path, self._live_delta
        self._live_path = None
        self._live_delta = 0
        if p and p != self._active:
            self._apply(p, d)
        return False

    def _cancel_live(self):
        if self._live_id:
            GLib.source_remove(self._live_id)
        self._live_id = 0
        self._live_path = None
        self._live_delta = 0

    def _apply(self, path=None, direction=0):
        """direction > 0 — листали вниз, < 0 — вверх, 0 — без направления (fade)."""
        p = path or self._car.cur()
        if not p:
            return
        if direction == 0:
            direction = self._live_delta
        self._cancel_live()

        if direction:
            kind = "wipe"
            # вниз по списку: новые обои «выезжают» снизу вверх, и наоборот
            angle = 270.0 if direction > 0 else 90.0
        else:
            kind, angle = "fade", 45.0
        try:
            ok = switch.set_image(p, kind, _LIVE_DURATION, 60,
                                  outputs=self._target, angle=angle,
                                  primary=self._primary)
        except Exception as e:
            print(f"[wallpapers] set_image: {e}")
            return
        if not ok:
            print(f"[wallpapers] файл не поддерживается слоем обоев: {p}")
            return
        self._mark_active(p)

    def _colors_done(self):
        cb = self.on_colors
        if cb and callable(cb):
            try:
                cb()
            except Exception as e:
                print(f"[wallpapers] on_colors: {e}")