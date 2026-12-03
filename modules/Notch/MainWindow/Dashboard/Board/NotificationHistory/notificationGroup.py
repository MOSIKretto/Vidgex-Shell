from functools import partial

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from fabric.widgets.box import Box
from gi.repository import Gdk, GLib, Gtk

from .historyEntry import ANIM_SEC, CardSlide, clamp, ease_in_out
from .historyStorage import SwipeGesture

__all__ = ["CardSlide", "NotificationGroup", "SwipeGesture", "unparent", "_find_app_label"]

_GHOST_OPACITY = (1.0, 0.55)   # непрозрачность корешков в собранном состоянии
_FADE_T = 0.25                 # доля хода (_t), за которую корешок и карта подменяют друг друга


def unparent(widget) -> None:
    parent = widget.get_parent()
    if parent is not None:
        parent.remove(widget)


def _find_app_label(root, app_name: str):
    """Label с именем приложения у карточки HistoryEntry (аргумент app_name сохранён ради контракта)."""
    return root.app_label


def _set_count(container, count: int) -> None:
    """«(N)» рядом с именем приложения; при count <= 1 скрыт. Трогает виджет только при смене значения."""
    badge = container.notification_box.badge
    text = f"({count})" if count > 1 else ""
    if badge.get_label() != text:
        badge.set_label(text)
    badge.set_visible(count > 1)


class _Deck(Gtk.Container):
    """Колода: _cards[0] — верхняя карта, остальные лежат под ней. Карточки живут в колоде
    постоянно. _t: 0 — собрана, 1 — раскрыта. Длительность перехода всегда ANIM_SEC.
    Задний фон — два корешка (Gtk.Box#deck-ghost). Корешок лежит на месте собранной карты
    и гаснет по мере раскрытия ровно так же, как проявляется сама карта (и наоборот при
    сворачивании): подмена карты корешком незаметна. В раскрытом покое корешков нет.
    peek: пока верхнюю карту тащат, она входит, уходит или возвращается, настоящая вторая
    карта лежит под ней на месте верхней, поэтому из-под неё виден живой контент той
    карточки, что встанет на её место, а не пустое место."""
    __gtype_name__ = "NotificationDeck"

    def __init__(self):
        super().__init__()
        self.set_has_window(False)
        self._cards = []
        self._ghosts = [Gtk.Box(name="deck-ghost"), Gtk.Box(name="deck-ghost")]
        self._t = self._target = self._from = 0.0
        self._t0 = 0                     # 0: время берётся с первого кадра
        self._tick = None
        self._dead = self._peek = False
        for ghost, opacity in zip(self._ghosts, _GHOST_OPACITY):
            ghost.set_opacity(opacity)
            ghost.set_parent(self)
            ghost.show()
        self.connect("destroy", self._on_destroy)

    # ── API ──
    def cards(self) -> list:
        return list(self._cards)

    def top(self):
        return self._cards[0] if self._cards else None

    def add_card(self, widget) -> None:
        """Только подчиняет; порядок и видимость выставляет set_card_order."""
        widget.set_parent(self)
        self._cards.append(widget)

    def set_card_order(self, ordered: list) -> None:
        self._cards[:] = ordered
        self._apply()

    def set_peek(self, on: bool) -> None:
        if on != self._peek:
            self._peek = on
            self._apply()

    def is_expanded(self) -> bool:
        return self._target > 0.5

    def toggle(self) -> None:
        self.set_expanded(not self.is_expanded())

    def set_expanded(self, expanded: bool, animate: bool = True) -> None:
        self._target = 1.0 if expanded else 0.0
        self._stop_tick()
        if animate and len(self._cards) > 1 and self.get_mapped() and self._t != self._target:
            self._from, self._t0 = self._t, 0
            self._tick = self.add_tick_callback(self._on_tick)
        else:
            self._t = self._target
        self._apply()                     # после выбора ветки: видимость зависит от _tick

    # ── анимация раскрытия ──
    def _stop_tick(self) -> None:
        if self._tick is not None:
            self.remove_tick_callback(self._tick)
            self._tick = None

    def _on_tick(self, _w, clock) -> bool:
        now = clock.get_frame_time()          # время кадра, а не «сейчас»: ход без рывков
        if not self._t0:
            self._t0 = now                    # первый кадр — ровно u = 0, без скачка
        u = (now - self._t0) / 1e6 / ANIM_SEC
        done = u >= 1.0
        self._t = self._target if done else self._from + (self._target - self._from) * ease_in_out(u)
        if done:
            self._tick = None
            self._apply()                     # видимость карт меняется только в начале и в конце
        else:
            self.queue_resize()
        return not done

    def _apply(self) -> None:
        moving = self._tick is not None
        hidden = self._target == 0.0 and not moving     # собрана и неподвижна: глубокие карты скрыты
        for k, card in enumerate(self._cards):
            card.set_child_visible(k == 0 or not hidden or (k == 1 and self._peek))
        # Корешки нужны в собранном покое и на время анимации (их прозрачность — в size_allocate)
        ghosts = self._target == 0.0 or moving
        for i, ghost in enumerate(self._ghosts, start=1):
            ghost.set_child_visible(ghosts and i < len(self._cards))
        self.queue_resize()

    def _on_destroy(self, _w) -> None:
        self._dead = True
        self._stop_tick()
        for ghost in self._ghosts:
            ghost.unparent()
        self._ghosts = []

    # ── Gtk.Container ──
    def do_add(self, widget):
        self.add_card(widget)
        self._apply()

    def do_remove(self, widget):
        if widget not in self._cards:
            return
        self._cards.remove(widget)
        widget.set_opacity(1.0)
        widget.unparent()
        if not self._dead:
            self._apply()

    def do_forall(self, include_internals, callback, *user_data):
        children = list(reversed(self._cards))
        if include_internals:
            children += self._ghosts
        for child in children:
            callback(child, *user_data)

    def do_child_type(self):
        return Gtk.Widget.get_type()

    def _order(self) -> list:
        """Порядок рисования: глубокие карты первыми, перед картой k — её корешок."""
        out = []
        for k in range(len(self._cards) - 1, 0, -1):
            if k <= len(self._ghosts):
                out.append(self._ghosts[k - 1])
            out.append(self._cards[k])
        return out + self._cards[:1]

    def do_draw(self, cr):
        cr.save()
        cr.rectangle(0, 0, self.get_allocated_width(), self.get_allocated_height())
        cr.clip()
        for child in self._order():
            self.propagate_draw(child, cr)
        cr.restore()
        return False

    # ── размеры ──
    def _calc_height(self, width: int):
        if not self._cards:
            return 0, 0
        h0 = self._cards[0].get_preferred_height_for_width(width)[1]
        h = h0 + 4.0 * min(len(self._cards) - 1, 2)
        if self._t != 0.0:      # скрытые карты измеряем, только когда колода сдвинулась с места
            full = h0 + sum(c.get_preferred_height_for_width(width)[1] + 4.0 for c in self._cards[1:])
            h += (full - h) * self._t
        h = int(round(max(float(h0), h)))
        return h, h

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_get_preferred_width(self):
        sizes = [c.get_preferred_width() for c in self._cards[:2]]
        return max((s[0] for s in sizes), default=0), max((s[1] for s in sizes), default=0)

    def do_get_preferred_height(self):
        w = self.get_allocated_width()
        return self._calc_height(w if w > 1 else self.get_preferred_width()[1])

    def do_get_preferred_height_for_width(self, width):
        return self._calc_height(width)

    @staticmethod
    def _rect(x: float, y: float, w: float, h: float) -> Gdk.Rectangle:
        rect = Gdk.Rectangle()
        rect.x, rect.y = int(round(x)), int(round(y))
        rect.width, rect.height = max(1, int(round(w))), max(1, int(round(h)))
        return rect

    @staticmethod
    def _width(card, total: int, inset: float) -> float:
        return max(total - 2 * inset, min(card.get_preferred_width()[0], total))

    def do_size_allocate(self, a):
        self.set_allocation(a)
        self.set_clip(a)
        if not self._cards:
            return
        W, t = a.width, self._t
        fade = clamp(t / _FADE_T)         # 0 — собрана (карта прозрачна, корешок виден), 1 — наоборот
        top = self._cards[0]
        top.set_opacity(1.0)              # карта, ставшая верхней, могла остаться прозрачной
        h0 = top.get_preferred_height_for_width(W)[1]
        top.size_allocate(self._rect(a.x, a.y, W, h0))
        y_exp = float(h0)
        for k, card in enumerate(self._cards[1:], start=1):
            if k > 2 and not card.get_child_visible():
                break                   # в покое глубокие карты не измеряем и не размещаем
            lv = min(k, 2)
            peek = self._peek and k == 1
            h = card.get_preferred_height_for_width(W)[1]
            w = self._width(card, W, 0.0 if peek else 8.0 * lv * (1.0 - t))
            y_exp += 4.0
            bottom = h0 + 4.0 * lv              # собранная позиция: низ карты выглядывает на 4·lv px
            y0 = 0.0 if peek else bottom - h    # peek: карта лежит ровно под верхней
            card.size_allocate(self._rect(a.x + (W - w) / 2.0, a.y + y0 + (y_exp - y0) * t, w, h))
            card.set_opacity(1.0 if peek else fade)
            if k <= 2:                          # корешок: положение не зависит от t, гаснет вместе с t
                w0, hg = self._width(card, W, 8.0 * lv), min(h, bottom)
                ghost = self._ghosts[k - 1]
                ghost.size_allocate(self._rect(a.x + (W - w0) / 2.0, a.y + bottom - hg, w0, hg))
                ghost.set_opacity(_GHOST_OPACITY[k - 1] * (1.0 - fade))
            y_exp += h


class NotificationGroup(Box):
    # history в теле не используется, но входит в публичную сигнатуру (его передают вызывающие)
    def __init__(self, app_name: str, history, is_expanded: bool = False):
        super().__init__(name="notification-group", orientation="v", h_align="fill", h_expand=True)
        self.set_size_request(320, -1)
        self.app_name = (app_name or "Unknown")[:30]
        self.notification_ids: list = []
        self.latest_arrival_time = None
        self._count = 0
        self._pending = None
        self._dead = False
        # Нажатие на верхнюю карту приходит из SwipeGesture через slide.on_tap
        self.deck = _Deck()
        self.deck.set_hexpand(True)
        self.deck.set_margin_bottom(8)      # отступ лежит внутри слайда и уезжает вместе с группой
        self.deck.show()
        self.slide = CardSlide()
        self.slide.add(self.deck)
        self.slide.show()
        self.add(self.slide)
        if is_expanded:
            self.deck.set_expanded(True, animate=False)
            self.add_style_class("expanded")
        self.connect("destroy", self._on_destroy)

    @property
    def is_expanded(self) -> bool:
        return self.deck.is_expanded()

    @property
    def is_exiting(self) -> bool:
        return self.slide.exiting

    def is_top(self, container) -> bool:
        return self.deck.top() is container

    def play_exit(self, done=None, snappy: bool = False) -> None:
        self.slide.play_exit(done=done, snappy=snappy)

    def play_pending(self) -> None:
        """Проигрывает анимацию появления, запланированную в update_display."""
        pending, self._pending = self._pending, None
        if pending is None or self._dead:
            return
        kind, card = pending
        if kind == "group":
            self.slide.play_enter()
        elif card.get_parent() is not None:
            card.slide.play_enter()

    def _on_card_tap(self, container) -> None:
        if self._dead or self._count <= 1 or self.slide.exiting or not self.is_top(container):
            return
        self.deck.toggle()
        (self.add_style_class if self.deck.is_expanded() else self.remove_style_class)("expanded")

    def update_display(self, containers_by_id: dict) -> None:
        if self._dead or not self.notification_ids:
            return
        valid = sorted((containers_by_id[n] for n in self.notification_ids if n in containers_by_id),
                       key=lambda c: c.arrival_time, reverse=True)
        if not valid:
            return
        top, count = valid[0], len(valid)
        was, self._count = self._count, count
        fresh = [c for c in valid if c.fresh]       # только что пришедшие — для анимации появления
        for c in fresh:
            c.fresh = False
        for card in self.deck.cards():
            if card not in valid:
                self.deck.remove(card)
        added = []
        for i, c in enumerate(valid):
            if c.get_parent() is not self.deck:
                self.deck.add_card(c)
                added.append(c)
            if c.slide.on_tap is None:
                c.slide.on_tap = partial(self._on_card_tap, c)
            c.slide.on_busy = self.deck.set_peek if i == 0 else None   # только верхняя карта
            _set_count(c, count if i == 0 else 0)  # счётчик — только у самой свежей карточки
        self.deck.set_card_order(valid)
        self.deck.set_peek(top.slide.peeking)       # анимация или перетаскивание верхней карты
        for c in added:
            c.show_all()                            # после set_card_order: скрытые карты не маппятся
        if (was > 1) != (count > 1):
            (self.add_style_class if count > 1 else self.remove_style_class)("expandable")
        if count <= 1 and self.deck.is_expanded():
            self.remove_style_class("expanded")
            self.deck.set_expanded(False, animate=False)
        self.latest_arrival_time = top.arrival_time
        if top in fresh:
            self._pending = ("group", None) if count == 1 else ("card", top)

    def add_notification_id(self, nid, arrival_time) -> None:
        if nid not in self.notification_ids:
            self.notification_ids.insert(0, nid)
        if self.latest_arrival_time is None or arrival_time > self.latest_arrival_time:
            self.latest_arrival_time = arrival_time

    def remove_notification_id(self, nid) -> bool:
        if nid in self.notification_ids:
            self.notification_ids.remove(nid)
        return not self.notification_ids

    def get_notification_count(self) -> int:
        return len(self.notification_ids)

    def clear_containers(self) -> None:
        for card in self.deck.cards():
            self.deck.remove(card)
        self.notification_ids.clear()
        self.latest_arrival_time = self._pending = None
        self._count = 0

    def _on_destroy(self, _w) -> None:
        if not self._dead:
            self._dead = True
            self.clear_containers()