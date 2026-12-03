import math


import cairo
from gi.repository import Gtk, GLib, Gdk, Pango



# ───────────── Настройки барабана ─────────────
_WHEEL_COMMIT_MS = 350        # задержка применения выбора после последнего шага колеса
_WHEEL_ROW_H = 22             # шаг между строками барабана, px
_WHEEL_SCROLL_SPEED = 20.0    # скорость догонялки прокрутки (больше = резче)
_WHEEL_SPREAD_SPEED = 22.0    # скорость раскрытия/закрытия
_WHEEL_FADE = 0.34            # потеря прозрачности строки за каждый шаг от центра
_WHEEL_PAD_X = 10             # border(2) + padding(8) у кнопки: отступ текста слева
_WHEEL_ROWS = 2         # максимум строк над кнопкой (если там есть место)
_WHEEL_PANEL_PAD = 2          # запас панели сверху и снизу от крайних строк
_WHEEL_RADIUS = 10            # должен совпадать с border-radius у .wheel-panel в CSS
_WHEEL_PANEL_FADE_IN = 2.5    # панель проявляется быстрее, чем раскрывается



def _approach(cur: float, target: float, dt: float, speed: float):
    """Плавно приближает cur к target. Возвращает (новое_значение, дошли_ли)."""
    diff = target - cur
    if abs(diff) < 0.005:
        return float(target), True
    return cur + diff * (1.0 - math.exp(-dt * speed)), False



def _truncate(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"



def _rounded_rect(cr, x, y, w, h, r):
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()



class WheelList(Gtk.Box):
    """Универсальный виджет-шаблон: кнопка с текущим значением, по клику
    раскрывается «барабан». Колесо мыши крутит элементы по кругу, выбирается
    строка, стоящая на месте кнопки.

    Параметры:
      items        список элементов или функция, возвращающая список
      on_select    on_select(item): вызывается, когда выбор применён
                   (через _WHEEL_COMMIT_MS после последнего шага колеса
                   или сразу при закрытии)
      current      функция, возвращающая выбранный сейчас элемент.
                   Если не задана, шаблон помнит последний выбранный сам
      text         text(item) -> str, как показывать элемент
      key          key(item) -> hashable, по чему сравнивать элементы
                   (по умолчанию сами элементы)
      empty_text   что показать на кнопке, если элементов нет
      empty_tooltip подсказка кнопки, если элементов нет
      max_chars    максимум символов на кнопке
      name, button_name, label_name, layer_name — CSS-имена

    Правила работы:
      1. pos — какой элемент стоит на месте кнопки. Колесо меняет target,
         pos плавно догоняет target.
      2. spread — раскрыт ли список (0..1). Догоняет 0 или 1.
      3. Элемент i стоит на расстоянии (i - pos) от кнопки по кругу в окне
         из total строк; ушедший за край гаснет и выходит с другой стороны.

    Клики по строкам ничего не выбирают, клавиатура не используется.
    Если элемент один или их нет, кнопка неактивна.

    Кнопка при открытии НЕ ТРОГАЕТСЯ: панель рисуется поверх неё на
    постоянном DrawingArea внутри Gtk.Overlay (см. attach). В закрытом
    состоянии у слоя пустая область ввода, он прозрачен и мышь не
    перехватывает."""

    def __init__(
        self,
        items,
        on_select=None,
        current=None,
        text=str,
        key=None,
        empty_text: str = "—",
        empty_tooltip: str | None = None,
        max_chars: int = 22,
        name: str = "wheel-list",
        button_name: str = "mixer-ctrl-btn",
        label_name: str = "device-dropdown-label",
        layer_name: str = "device-wheel",
    ):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_name(name)
        self.set_hexpand(True)
        self.set_vexpand(False)

        self._items = items if callable(items) else (lambda: list(items))
        self._on_select = on_select
        self._current = current
        self._text = text
        self._key = key or (lambda x: x)
        self._empty_text = empty_text
        self._empty_tooltip = empty_tooltip
        self._max_chars = max_chars
        self._layer_name = layer_name

        self._chosen = None      # последний выбранный (если current не задан)
        self._open = False
        self._overlay: Gtk.Overlay | None = None

        # состояние барабана
        self._layer: Gtk.DrawingArea | None = None
        self._layouts: list[Pango.Layout] = []
        self._text_h = 16
        self._wheel_items: list = []
        self._pos = 0.0          # текущая (анимируемая) позиция
        self._target = 0         # целевая позиция; элемент = target % n
        self._committed_idx = 0
        self._spread = 0.0
        self._spread_target = 0.0
        self._scroll_acc = 0.0
        self._tick_id = None
        self._last_t = 0
        self._commit_id = None

        # геометрия (считается один раз при открытии)
        self._btn_h = 24
        self._cy = 0.0
        self._bx = 0.0
        self._btn_w = 0
        self._top_full = 0.0
        self._bot_full = 0.0
        self._above = 0          # строк над центром
        self._below = 0          # строк под центром

        self._btn = Gtk.Button()
        self._btn.set_name(button_name)
        self._btn.set_relief(Gtk.ReliefStyle.NONE)
        self._btn.set_can_focus(False)
        self._btn.set_focus_on_click(False)
        self._btn.set_hexpand(True)
        self._btn.set_vexpand(False)

        self._lbl = Gtk.Label(label="…")
        self._lbl.set_name(label_name)
        self._lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._lbl.set_xalign(0.0)
        self._lbl.set_width_chars(1)
        self._lbl.set_max_width_chars(1)
        self._lbl.set_hexpand(True)

        self._btn.add(self._lbl)
        self._btn.connect("clicked", self._on_clicked)
        self.pack_start(self._btn, True, True, 0)
        self.show_all()

    # ───────────── публичный интерфейс ─────────────

    def attach(self, overlay: Gtk.Overlay):
        """Привязывает список к Gtk.Overlay, поверх которого он раскрывается.
        Вызывается один раз после того, как виджет и оверлей созданы."""
        self._overlay = overlay
        self._create_layer()

    def refresh(self):
        """Перечитывает элементы и обновляет кнопку.
        Возвращает False, чтобы можно было отдавать в GLib.idle_add."""
        items = self._items()

        # кнопка работает только если есть из чего выбирать
        selectable = len(items) > 1
        if not selectable and self._open:
            self._collapse()
        self._btn.set_sensitive(selectable)

        cur = self._current_item()
        if cur is None and items:
            cur = items[0]
        if cur is not None:
            self._show(cur)
        else:
            self._lbl.set_label(self._empty_text)
            self._btn.set_tooltip_text(self._empty_tooltip)
        return False

    def cleanup(self):
        self._open = False
        self._cancel_commit()
        self._stop_tick()
        self._layouts = []
        self._wheel_items = []
        if self._layer is not None:
            if self._overlay is not None:
                try:
                    self._overlay.remove(self._layer)
                except Exception:
                    pass
            self._layer.destroy()
            self._layer = None
        self._on_select = None
        self._current = None

    # ───────────── элементы ─────────────

    def _current_item(self):
        return self._current() if self._current else self._chosen

    def _label_of(self, item) -> str:
        return str(self._text(item) or "")

    def _show(self, item):
        label = self._label_of(item)
        self._lbl.set_label(_truncate(label, self._max_chars))
        self._btn.set_tooltip_text(label)

    # ───────────── постоянный слой ─────────────

    def _set_layer_input(self, active: bool):
        """Включает/выключает приём мыши слоем.
        Выключено: пустая область ввода, события уходят виджетам под слоем.
        Включено: область ввода сброшена, слой ловит мышь на всей площади."""
        if self._layer is None:
            return
        if active:
            self._layer.input_shape_combine_region(None)
        else:
            self._layer.input_shape_combine_region(cairo.Region())
        if self._overlay is not None:
            self._overlay.set_overlay_pass_through(self._layer, not active)

    def _create_layer(self):
        """Создаём слой один раз. Дальше он никогда не добавляется,
        не удаляется, не показывается и не скрывается."""
        if self._layer is not None or self._overlay is None:
            return

        layer = Gtk.DrawingArea()
        layer.set_name(self._layer_name)
        layer.set_hexpand(True)
        layer.set_vexpand(True)
        layer.set_halign(Gtk.Align.FILL)
        layer.set_valign(Gtk.Align.FILL)
        layer.set_can_focus(False)
        layer.add_events(
            Gdk.EventMask.SCROLL_MASK
            | Gdk.EventMask.SMOOTH_SCROLL_MASK
            | Gdk.EventMask.BUTTON_PRESS_MASK
        )
        layer.connect("draw", self._on_draw)
        layer.connect("scroll-event", self._on_scroll)
        layer.connect("button-press-event", self._on_layer_press)

        self._layer = layer
        self._overlay.add_overlay(layer)
        self._set_layer_input(False)
        layer.show()

    # ───────────── открытие / закрытие ─────────────

    def _on_clicked(self, _w):
        if self._open:
            self._collapse()
        else:
            self._expand()

    def _expand(self):
        if self._open or self._overlay is None or self._layer is None:
            return
        items = self._items()
        n = len(items)
        if n < 2:
            return

        # геометрия фиксируется здесь и дальше не меняется
        coords = self._btn.translate_coordinates(self._overlay, 0, 0)
        bx, by = coords if coords else (0, 0)
        btn_w = self._btn.get_allocated_width()
        btn_h = self._btn.get_allocated_height()
        ov_h = self._overlay.get_allocated_height()

        self._btn_h = btn_h
        self._cy = by + btn_h / 2.0
        self._bx = float(bx)
        self._btn_w = btn_w

        # сколько строк помещается вверх и вниз
        row_h = _WHEEL_ROW_H
        half = row_h / 2.0
        room_up = self._cy - half
        room_dn = ov_h - (self._cy + half)
        max_up = max(0, min(_WHEEL_ROWS, int(room_up // row_h)))
        max_dn = max(0, min(_WHEEL_ROWS, int(room_dn // row_h)))

        # строк ровно по числу элементов, но не больше, чем влезает
        total = min(n, max_up + max_dn + 1)
        above = min(max_up, (total - 1) // 2)
        below = min(max_dn, total - 1 - above)
        above = total - 1 - below
        self._above = above
        self._below = below

        top = self._cy - half - above * row_h - _WHEEL_PANEL_PAD
        bot = self._cy + half + below * row_h + _WHEEL_PANEL_PAD
        # панель не выходит за оверлей и всегда накрывает кнопку целиком
        self._top_full = max(0.0, min(top, by))
        self._bot_full = min(float(ov_h), max(bot, by + btn_h))

        # стартуем с текущего элемента
        cur = self._current_item()
        start = 0
        if cur is not None:
            cur_key = self._key(cur)
            start = next(
                (i for i, it in enumerate(items) if self._key(it) == cur_key),
                0,
            )

        self._wheel_items = items
        self._layouts = []
        self._pos = float(start)
        self._target = start
        self._committed_idx = start
        self._spread_target = 1.0
        self._scroll_acc = 0.0
        self._open = True

        # слой начинает ловить мышь. Кнопка не трогается.
        self._set_layer_input(True)
        self._ensure_tick()

    def _collapse(self):
        if not self._open:
            return
        self._open = False
        self._cancel_commit()
        self._commit()                 # применяем выбор сразу
        self._spread_target = 0.0
        self._set_layer_input(False)   # мышь снова уходит виджетам под слоем
        self._ensure_tick()

    # ───────────── анимация (по кадрам экрана) ─────────────

    def _ensure_tick(self):
        if self._layer is not None and self._tick_id is None:
            self._last_t = 0
            self._tick_id = self._layer.add_tick_callback(self._on_frame)

    def _stop_tick(self):
        if self._tick_id is not None and self._layer is not None:
            try:
                self._layer.remove_tick_callback(self._tick_id)
            except Exception:
                pass
        self._tick_id = None

    def _on_frame(self, _widget, clock):
        now = clock.get_frame_time()
        dt = (now - self._last_t) / 1_000_000.0 if self._last_t else 1.0 / 60.0
        self._last_t = now
        dt = max(0.0, min(dt, 0.05))

        self._pos, pos_done = _approach(
            self._pos, self._target, dt, _WHEEL_SCROLL_SPEED
        )
        self._spread, spread_done = _approach(
            self._spread, self._spread_target, dt, _WHEEL_SPREAD_SPEED
        )
        self._invalidate()

        if not (pos_done and spread_done):
            return GLib.SOURCE_CONTINUE

        self._tick_id = None
        if not self._open:
            # анимация закрытия закончилась: убираем всё, слой снова пустой
            self._layouts = []
            self._wheel_items = []
            self._layer.queue_draw()
        return GLib.SOURCE_REMOVE

    def _invalidate(self):
        """Перерисовываем только прямоугольник панели, а не весь оверлей."""
        if self._layer is None:
            return
        x = max(0, int(self._bx) - 2)
        y = max(0, int(self._top_full) - 2)
        w = int(self._btn_w) + 4
        h = int(self._bot_full - self._top_full) + 4
        self._layer.queue_draw_area(x, y, w, h)

    # ───────────── отрисовка ─────────────

    def _build_layouts(self, widget: Gtk.Widget):
        text_w = max(20, self._btn_w - 2 * _WHEEL_PAD_X)
        self._layouts = []
        for item in self._wheel_items:
            lay = widget.create_pango_layout(self._label_of(item))
            lay.set_ellipsize(Pango.EllipsizeMode.END)
            lay.set_width(int(text_w * Pango.SCALE))
            self._layouts.append(lay)
        if self._layouts:
            self._text_h = self._layouts[0].get_pixel_size()[1]

    @staticmethod
    def _draw_text(ctx, cr, layout, x, y, alpha, current):
        cr.push_group()
        ctx.save()
        ctx.add_class("wheel-item")
        if current:
            ctx.add_class("current")
        Gtk.render_layout(ctx, cr, x, y, layout)
        ctx.restore()
        cr.pop_group_to_source()
        cr.paint_with_alpha(alpha)

    def _visible_rows(self):
        """Для каждого видимого элемента: (индекс, расстояние от центра
        в строках, множитель затухания у края окна).
        Каждый элемент встречается ровно один раз."""
        n = len(self._layouts)
        lo = -self._above - 0.5          # верхний край окна
        hi = self._below + 0.5           # нижний край окна
        for i in range(n):
            d = (i - self._pos - lo) % n + lo      # d в [lo, lo + n)
            if d > hi:
                continue                           # за окном, не рисуем
            edge = min(1.0, 2.0 * min(d - lo, hi - d))
            yield i, d, edge

    def _on_draw(self, widget, cr):
        # в закрытом состоянии слой полностью прозрачен
        if not self._wheel_items:
            return False
        if not self._layouts:
            self._build_layouts(widget)

        ctx = widget.get_style_context()
        spread = self._spread
        row_h = _WHEEL_ROW_H
        half = row_h / 2.0
        x0, w, cy = self._bx, float(self._btn_w), self._cy

        # панель растёт из кнопки вверх и вниз
        btn_top = cy - self._btn_h / 2.0
        btn_bot = cy + self._btn_h / 2.0
        top = btn_top + (self._top_full - btn_top) * spread
        bot = btn_bot + (self._bot_full - btn_bot) * spread
        ph = bot - top

        panel_a = min(1.0, spread * _WHEEL_PANEL_FADE_IN)
        if panel_a > 0.01 and ph > 2:
            cr.push_group()
            ctx.save()
            ctx.add_class("wheel-panel")
            Gtk.render_background(ctx, cr, x0, top, w, ph)
            Gtk.render_frame(ctx, cr, x0, top, w, ph)
            ctx.restore()
            cr.pop_group_to_source()
            cr.paint_with_alpha(panel_a)

        # строки барабана, обрезанные по панели
        cr.save()
        _rounded_rect(cr, x0 + 1, top + 1, w - 2, ph - 2, _WHEEL_RADIUS - 1)
        cr.clip()

        tx = x0 + _WHEEL_PAD_X
        for i, d, edge in self._visible_rows():
            ad = abs(d)
            yc = cy + d * row_h * spread
            if yc + half < top or yc - half > bot:
                continue

            # чем дальше от центра, тем прозрачнее; ближайшая к кнопке строка
            # видна сразу, остальные появляются вместе с раскрытием
            alpha = max(0.0, 1.0 - ad * _WHEEL_FADE)
            alpha *= max(spread, 1.0 - min(ad, 1.0))
            alpha *= edge
            if alpha < 0.02:
                continue

            ty = yc - self._text_h / 2.0
            self._draw_text(ctx, cr, self._layouts[i], tx, ty, alpha, False)

            # плавный переход цвета к «выбранному» у центра
            blend = max(0.0, 1.0 - ad) * spread
            if blend > 0.02:
                self._draw_text(
                    ctx, cr, self._layouts[i], tx, ty, alpha * blend, True
                )

        cr.restore()
        return False

    # ───────────── ввод (только мышь) ─────────────

    def _move(self, step: int):
        if not self._wheel_items:
            return
        self._target += step
        self._cancel_commit()
        self._commit_id = GLib.timeout_add(_WHEEL_COMMIT_MS, self._commit)
        self._ensure_tick()

    def _on_scroll(self, _w, ev):
        if not self._open:
            return False
        if ev.direction == Gdk.ScrollDirection.UP:
            dy = -1.0
        elif ev.direction == Gdk.ScrollDirection.DOWN:
            dy = 1.0
        elif ev.direction == Gdk.ScrollDirection.SMOOTH:
            dy = ev.delta_y
        else:
            return True
        # колесо и тачпад обрабатываются одинаково: копим, целая часть = шаг
        self._scroll_acc += dy
        step = int(self._scroll_acc)
        if step:
            self._scroll_acc -= step
            self._move(step)
        return True

    def _on_layer_press(self, _w, ev):
        """Клик ничего не выбирает. Закрывает список только клик мимо панели
        или по строке на месте кнопки."""
        if not self._open:
            return False
        inside = (
            self._bx <= ev.x <= self._bx + self._btn_w
            and self._top_full <= ev.y <= self._bot_full
        )
        on_button_row = abs(ev.y - self._cy) <= self._btn_h / 2.0
        if not inside or on_button_row:
            self._collapse()
        return True

    # ───────────── применение выбора ─────────────

    def _cancel_commit(self):
        if self._commit_id is not None:
            GLib.source_remove(self._commit_id)
        self._commit_id = None

    def _commit(self):
        """Применяет элемент, который сейчас стоит на месте кнопки."""
        self._commit_id = None
        n = len(self._wheel_items)
        if n:
            idx = self._target % n
            if idx != self._committed_idx:
                self._committed_idx = idx
                item = self._wheel_items[idx]
                self._chosen = item
                self._show(item)
                if self._on_select:
                    self._on_select(item)
        return False