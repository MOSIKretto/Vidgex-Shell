import locale
import os
from datetime import date, datetime, timedelta
from functools import partial


from fabric.widgets.box import Box
from fabric.widgets.button import Button
from fabric.widgets.centerbox import CenterBox
from fabric.widgets.label import Label
from fabric.widgets.scrolledwindow import ScrolledWindow
from gi.repository import GLib, Gtk


import services.Icons.icons as icons
from services.Demons.Notifications.notificationServer import NotificationServer


from modules.Notch.MainWindow.Dashboard.Board.NotificationHistory.historyEntry import (
    ANIM_MS,
    HistoricalNotification,
    HistoryEntry,
)
from modules.Notch.MainWindow.Dashboard.Board.NotificationHistory.historyStorage import (
    MAX_NOTIFICATION_HISTORY,
    cleanup_orphan_images,
    clear_all_notification_images,
    delete_notification_image,
    load_history,
    save_history,
    submit_io_task,
)
from modules.Notch.MainWindow.Dashboard.Board.NotificationHistory.notificationGroup import (
    CardSlide,
    NotificationGroup,
    SwipeGesture,
    unparent,
)


try:
    locale.setlocale(locale.LC_TIME, "")
except locale.Error:  # локаль из окружения не установлена в системе
    pass


# Локаль не меняется во время работы — определяем один раз
_IS_RU = (locale.getlocale(locale.LC_TIME)[0] or os.environ.get("LANG", "")).lower().startswith("ru")
_TODAY, _YESTERDAY = ("Сегодня", "Вчера") if _IS_RU else ("Today", "Yesterday")

# Clear All: каскад. Длительность каждой анимации — ANIM_MS; здесь только сдвиги между стартами.
_STEP_GROUP = ANIM_MS // 2     # следующая группа стартует, когда предыдущая прошла половину пути
_STEP_HEADER = ANIM_MS // 4    # заголовок даты уходит быстрее, чем группа, и не задерживает каскад
_REMOVE_GAP = 40               # запас после конца анимации до реального удаления данных


def _is_expired(dt: datetime) -> bool:
    """Храним только сегодня и вчера."""
    return dt.date() < date.today() - timedelta(days=1)


def _parse_time(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):  # пустая или повреждённая запись в файле истории
        return None


def _category(dt: datetime) -> str:
    today, target = date.today(), dt.date()
    if target == today:
        return _TODAY
    if target == today - timedelta(days=1):
        return _YESTERDAY
    return dt.strftime("%d %B" if target.year == today.year else "%d %B %Y").strip()


def _app_key(app_name) -> str:
    return (app_name or "Unknown")[:30]


def _drop(sid: int) -> int:
    """Снимает GLib-источник (если есть) и возвращает 0 для присваивания обратно."""
    if sid:
        GLib.source_remove(sid)
    return 0


class NotificationHistory(Box):
    def __init__(self, server: NotificationServer | None = None, **kwargs):
        super().__init__(name="notification-history", spacing=4, orientation="vertical", **kwargs)
        self._server = server if server is not None else NotificationServer.get_default()
        self.containers: list[Box] = []
        self.containers_by_id: dict[str, Box] = {}
        self.groups: dict[str, NotificationGroup] = {}
        self.persistent_notifications: list[dict] = []
        self._headers: dict[str, CardSlide] = {}      # заголовки дат по категории
        self._dirty: set[str] = set()                 # группы, у которых надо обновить колоду
        self._revive: set[str] = set()                # группы, вернувшиеся на экран во время ухода
        self._loading = True    # UI ещё достраивается из файла (пустое состояние не показываем)
        self._merged = False    # файл прочитан и слит со списком: только после этого можно писать
        self._clearing = self._dead = False
        self._save_id = self._midnight_id = self._flush_id = 0
        self._clear_sources: set[int] = set()
        self._today = date.today()
        self._build_ui()
        self._handlers = (
            self._server.connect("notification-added", self._on_notification_added),
            self._server.connect("notification-dnd-added", self._on_notification_added),
            self._server.connect("notify::dnd", self._sync_dnd),
        )
        self.connect("destroy", self._on_destroy)
        self.connect("map", self._on_map)
        self.connect("unmap", lambda *_: setattr(self, "_midnight_id", _drop(self._midnight_id)))
        GLib.idle_add(self._start_loading, priority=GLib.PRIORITY_LOW)

    # ───────────────────────────── UI ─────────────────────────────
    def _build_ui(self) -> None:
        self.dnd_btn = Button(name="nhh-dnd", on_clicked=self._on_dnd_clicked,
                              child=Label(name="nhh-dnd-label", markup=icons.notifications_off))
        self.clear_btn = Button(name="nhh-button", tooltip_text="Clear all", on_clicked=self.clear_history,
                                child=Label(name="nhh-button-label", markup=icons.trash))
        self._sync_dnd()
        header = CenterBox(
            name="notification-history-header",
            center_children=(Label(name="nhh", label="Notifications", v_align="center"),),
            end_children=(Box(spacing=4, orientation="horizontal",
                              children=(self.dnd_btn, self.clear_btn)),),
        )
        header.set_margin_bottom(8)
        # spacing=0: зазоры лежат внутри слайдов; v_align=start: список занимает естественную
        # высоту и прижат к верху, как раньше в вертикальном Box
        self.notifications_list = Box(name="notifications-list", orientation="vertical",
                                      spacing=0, v_align="start")
        self.notifications_list.set_size_request(320, -1)
        icon = Label(markup=f"<span size='49152'>{icons.notifications_clear}</span>")
        icon.add_style_class("notif-empty-icon")
        text = Label(label="No notifications")
        text.add_style_class("notif-empty-label")
        self.no_notifications_box = Box(
            name="no-notifications-box", orientation="v", spacing=12, v_align="center",
            h_align="center", v_expand=True, h_expand=True, children=(icon, text))
        # Список и заглушка — страницы Gtk.Stack: crossfade рисует сам GTK по такту кадров,
        # своих таймеров нет; в немаппленном состоянии переход мгновенный
        self._pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                                transition_duration=ANIM_MS, hhomogeneous=False, vhomogeneous=False)
        self._pages.add(self.notifications_list)
        self._pages.add(self.no_notifications_box)
        self._pages.show_all()
        self.scroll = ScrolledWindow(
            min_content_size=(-1, -1), h_expand=True, v_expand=True,
            propagate_width=False, propagate_height=False, child=self._pages)
        self.add(header)
        self.add(self.scroll)

    def _on_dnd_clicked(self, *_) -> None:
        self._server.dnd = not self._server.dnd
        self._sync_dnd()

    def _sync_dnd(self, *_) -> None:
        if self._dead:
            return
        on = bool(self._server.dnd)
        (self.dnd_btn.add_style_class if on else self.dnd_btn.remove_style_class)("pressed")
        self.dnd_btn.set_tooltip_text(f"Notifications: {'off' if on else 'on'}")  # DND вкл → уведомления выкл

    def set_clear_busy(self, on: bool) -> None:
        """Анимация scanning-shine на кнопке очистки."""
        for w in (self.clear_btn, self.clear_btn.get_child()):
            (w.add_style_class if on else w.remove_style_class)("scanning")

    def _update_empty_state(self) -> None:
        has = bool(self.containers) or self._loading
        page = self.notifications_list if has else self.no_notifications_box
        if self._pages.get_visible_child() is not page:
            self._pages.set_visible_child(page)
        self.clear_btn.set_sensitive(bool(self.containers))

    # ───────────────────── заголовки дат и порядок ─────────────────────
    def _make_header(self, category: str) -> CardSlide:
        slide = CardSlide()
        slide.set_name("notification-date-slot")
        slide.add(Box(name="notification-date-box", orientation="horizontal", children=[
            Label(name="notification-date-header", label=category, h_align="start")]))
        return slide

    def _discard_header(self, category: str) -> None:
        slide = self._headers.pop(category)
        unparent(slide)
        slide.destroy()

    def _lonely_header(self, group: NotificationGroup) -> CardSlide | None:
        """Заголовок даты, у которого эта группа последняя (уходит вместе с ней)."""
        cat = _category(group.latest_arrival_time)
        if any(g is not group and g.latest_arrival_time and _category(g.latest_arrival_time) == cat
               for g in self.groups.values()):
            return None
        return self._headers.get(cat)

    def _layout(self) -> list:
        """Приводит список к актуальному порядку; возвращает заголовки, которые надо показать анимацией."""
        cats: dict[str, list] = {}
        for g in self.groups.values():
            if g.latest_arrival_time:
                cats.setdefault(_category(g.latest_arrival_time), []).append(g)
        for cat in [c for c in self._headers if c not in cats]:
            self._discard_header(cat)
        shown, order = [], []
        for cat in sorted(cats, key=lambda c: max(g.latest_arrival_time for g in cats[c]), reverse=True):
            header = self._headers.get(cat)
            if header is None:
                header = self._headers[cat] = self._make_header(cat)
                shown.append(header)
            elif header.exiting:       # заголовок уезжал, а для его даты пришло новое уведомление
                header.reset()
                shown.append(header)
            order.append(header)
            order += sorted(cats[cat], key=lambda g: g.latest_arrival_time, reverse=True)
        lst = self.notifications_list
        for widget in order:
            if widget.get_parent() is None:
                lst.pack_start(widget, False, False, 0)
                widget.show_all()
        if lst.get_children() != order:    # порядок трогаем, только если он действительно сменился
            for i, widget in enumerate(order):
                lst.reorder_child(widget, i)
        return shown

    def _group_for(self, app: str) -> NotificationGroup:
        group = self.groups.get(app)
        if group is None:
            group = self.groups[app] = NotificationGroup(app, self, is_expanded=False)
        return group

    def _find_group(self, note_id: str):
        for app, group in self.groups.items():
            if note_id in group.notification_ids:
                return app, group
        return None, None

    def _mark(self, app: str | None = None) -> None:
        """Всплеск добавлений/удалений схлопывается в один проход _flush до перерисовки."""
        if app is not None:
            self._dirty.add(app)
        if not self._flush_id:
            self._flush_id = GLib.idle_add(self._flush, priority=GLib.PRIORITY_HIGH_IDLE)

    def _flush(self) -> bool:
        self._flush_id = 0
        if self._dead:
            return GLib.SOURCE_REMOVE
        apps, revive = self._dirty, self._revive
        self._dirty, self._revive = set(), set()
        groups = [g for g in map(self.groups.get, apps) if g is not None]
        for group in groups:
            group.update_display(self.containers_by_id)
        shown = self._layout()
        self._update_empty_state()
        for header in shown:               # анимации — когда всё уже в дереве
            header.play_enter()
        for group in groups:
            group.play_pending()
        for group in map(self.groups.get, revive):
            if group is not None:
                group.slide.play_enter()
        return GLib.SOURCE_REMOVE

    def _destroy_container(self, container: Box) -> None:
        unparent(container)
        container.destroy()

    def _destroy_group(self, group: NotificationGroup) -> None:
        group.clear_containers()
        unparent(group)
        group.destroy()

    # ───────────────────── карточки и свайп ─────────────────────
    def _make_container(self, entry: HistoryEntry, arrival: datetime, fresh: bool) -> Box:
        # Время — в строке заголовка карточки, после имени приложения и счётчика
        entry.header.add(Box(name="notif-sep"))
        entry.header.add(Label(name="notif-time-label", label=arrival.strftime("%H:%M"), v_align="center"))
        entry.set_hexpand(True)
        card = Box(name="notification-box-hist", spacing=8, h_expand=True, children=[entry])
        slide = CardSlide()
        slide.set_hexpand(True)
        slide.add(card)
        # Область жеста стоит снаружи слайда и не двигается (иначе события тачпада пропадут)
        area = Gtk.EventBox()
        area.set_hexpand(True)
        area.add(slide)
        SwipeGesture(area, slide, partial(self._on_swipe_commit, entry.uuid))
        container = Box(name="notification-container", orientation="v", h_align="fill",
                        h_expand=True, children=[area])
        container.arrival_time, container.notification_box = arrival, entry
        container.slide, container.fresh = slide, fresh
        return container

    def _on_swipe_commit(self, uuid: str) -> None:
        """Пользователь отпустил карточку за порогом (или бросил) — доводим удаление.
        Вызывается строго при отпускании: до этого карточка живёт и её можно вернуть."""
        container = self.containers_by_id.get(uuid)
        if self._dead or container is None:
            return
        group, slide = self._find_group(uuid)[1], container.slide
        if group is None or not container.get_mapped():
            self._remove_ids((uuid,))
            return
        if slide.exiting or group.is_exiting:
            slide.play_back()
            return
        finish = partial(self._finish_remove, uuid)
        if group.get_notification_count() > 1:
            slide.play_exit(done=finish)
            return
        # Последняя карточка: смещение и индикатор переходят на всю группу — без скачка
        offset, (arm_at, _armed) = slide.offset, slide.hint_state()
        slide.reset()
        gslide = group.slide
        gslide.set_offset(offset)
        gslide.set_hint_state(arm_at, True)       # отпустили — значит «взведено»
        header = self._lonely_header(group)
        if header is not None:
            header.play_exit(snappy=True)
        group.play_exit(done=finish)

    def _finish_remove(self, uuid: str) -> None:
        if uuid in self.containers_by_id:
            self._remove_ids((uuid,))

    # ─────────────────────── добавление / удаление ───────────────────────
    def _on_notification_added(self, server, notif_id: int) -> None:
        self.add_notification(server.get_data(notif_id))

    def add_notification(self, data) -> None:
        if self._dead:
            return
        self._check_day()
        record = {"id": data.uuid, "summary": data.summary, "body": data.body,
                  "app_name": data.app_name, "timestamp": data.timestamp.isoformat()}
        self.persistent_notifications.insert(0, record)
        self._schedule_save()
        if len(self.containers) >= MAX_NOTIFICATION_HISTORY:   # вытесняем самые старые (в конце списка)
            self._remove_ids([c.notification_box.uuid for c in self.containers[MAX_NOTIFICATION_HISTORY - 1:]])
        entry = HistoryEntry(HistoricalNotification(**record), self._server, pixbuf=data.thumbnail)
        container = self._make_container(entry, data.timestamp, fresh=True)
        self.containers.insert(0, container)
        self.containers_by_id[data.uuid] = container
        app = _app_key(data.app_name)
        self._group_for(app).add_notification_id(data.uuid, data.timestamp)
        self._mark(app)

    def _remove_ids(self, ids) -> None:
        """Единственный путь удаления: данные, карточки, группы; раскладка — в _flush."""
        ids = set(ids)
        if self._dead or not ids:
            return
        self.persistent_notifications = [n for n in self.persistent_notifications if n.get("id") not in ids]
        touched = set()
        for nid in ids:
            delete_notification_image(nid)
            container = self.containers_by_id.pop(nid, None)
            if container is not None:
                self.containers.remove(container)
                self._destroy_container(container)
            app, group = self._find_group(nid)
            if group is not None:
                group.remove_notification_id(nid)
                touched.add(app)
        for app in touched:
            group = self.groups[app]
            if not group.notification_ids:
                del self.groups[app]
                self._destroy_group(group)
                continue
            # Пока группа уезжала, в неё пришло новое уведомление: возвращаем её на экран
            if group.is_exiting:
                group.slide.reset()
                self._revive.add(app)
            self._dirty.add(app)
        self._mark()
        self._schedule_save()

    def delete_historical_notification(self, note_id: str, container: Box) -> None:
        # container оставлен ради публичной сигнатуры: карточка находится по note_id
        self._remove_ids((note_id,))

    def clear_history_for_app(self, app_name: str) -> None:
        group = self.groups.get(app_name)
        if group is not None:
            self._remove_ids(tuple(group.notification_ids))

    # ───────────────────────────── Clear All ─────────────────────────────
    def clear_history(self, *_) -> None:
        if self._dead or self._clearing or not self.containers:
            return
        if self._loading or not self.groups:
            self._remove_ids(tuple(self.containers_by_id))   # мгновенно, без анимации
            clear_all_notification_images()
            return
        self._clearing = True
        self.set_clear_busy(True)
        adj = self.scroll.get_vadjustment()
        adj.set_value(adj.get_lower())            # чтобы анимацию было видно
        t = last = shown = 0
        tail: list[int] = []
        for widget in self.notifications_list.get_children():
            is_group = isinstance(widget, NotificationGroup)
            ids = tuple(widget.notification_ids) if is_group else ()
            if shown >= 6:                        # дальше шести групп — без анимации
                tail.extend(ids)
                continue
            self._after(t, self._clear_start, widget, is_group)
            if is_group:
                end = t + ANIM_MS + _REMOVE_GAP   # полная анимация ухода + запас до удаления
                self._after(end, self._clear_finish, widget, ids)
                last = max(last, end)
            t += _STEP_GROUP if is_group else _STEP_HEADER
            shown += is_group
        self._after(last + _REMOVE_GAP, self._clear_complete, tail)

    def _after(self, delay_ms: int, fn, *args) -> None:
        def run():
            self._clear_sources.discard(sid)
            if not self._dead and self._clearing:
                fn(*args)
            return GLib.SOURCE_REMOVE
        sid = GLib.timeout_add(max(1, int(delay_ms)), run)
        self._clear_sources.add(sid)

    def _clear_start(self, widget, is_group: bool) -> None:
        if is_group:
            if self.groups.get(widget.app_name) is widget and not widget.is_exiting:
                widget.play_exit()
        elif not widget.is_dead:
            widget.play_exit()

    def _clear_finish(self, group: NotificationGroup, ids: tuple) -> None:
        if self.groups.get(group.app_name) is group:
            self._remove_ids(ids)

    def _clear_complete(self, tail_ids: list) -> None:
        self._remove_ids(tail_ids)
        self._clearing = False
        self.set_clear_busy(False)
        self._mark()
        if not self.containers:
            clear_all_notification_images()

    # ───────────────────────────── загрузка ─────────────────────────────
    def _start_loading(self) -> bool:
        if self._dead:
            return GLib.SOURCE_REMOVE
        self._update_empty_state()
        submit_io_task(lambda: GLib.idle_add(self._on_loaded, load_history(), priority=GLib.PRIORITY_LOW))
        return GLib.SOURCE_REMOVE

    def _on_loaded(self, loaded: list) -> bool:
        if self._dead:
            return GLib.SOURCE_REMOVE
        start = len(self.persistent_notifications)    # то, что пришло, пока читался файл, уже в списке
        known = {n["id"] for n in self.persistent_notifications}
        changed = start > 0                           # новые уведомления ещё не записаны в файл
        for n in loaded:
            if not isinstance(n, dict) or n.get("id") in known:
                continue
            parsed = _parse_time(n.get("timestamp"))
            if parsed is not None and _is_expired(parsed):
                changed = True                        # просроченное не должно остаться в файле
                continue
            self.persistent_notifications.append(n)
        changed = changed or len(self.persistent_notifications) > MAX_NOTIFICATION_HISTORY
        del self.persistent_notifications[MAX_NOTIFICATION_HISTORY:]
        self._merged = True                           # с этого момента запись безопасна
        if changed:
            self._schedule_save()
        self._load_batch(self.persistent_notifications[start:], 0)
        cleanup_orphan_images(n.get("id") for n in self.persistent_notifications)
        return GLib.SOURCE_REMOVE

    def _load_batch(self, notes: list, idx: int) -> bool:
        if self._dead:
            return GLib.SOURCE_REMOVE
        for note in notes[idx:idx + 5]:               # по 5 записей за проход, чтобы не фризить UI
            entry = HistoryEntry(HistoricalNotification(
                id=note.get("id"), summary=note.get("summary", ""), body=note.get("body", ""),
                app_name=note.get("app_name", "Unknown"), timestamp=note.get("timestamp")), self._server)
            container = self._make_container(entry, _parse_time(note.get("timestamp")) or datetime.now(), False)
            self.containers.append(container)
            self.containers_by_id[entry.uuid] = container
        if idx + 5 < len(notes):
            GLib.idle_add(self._load_batch, notes, idx + 5, priority=GLib.PRIORITY_LOW)
        else:
            self._finish_loading()
        return GLib.SOURCE_REMOVE

    def _finish_loading(self) -> None:
        self._loading = False
        for c in self.containers:
            entry = c.notification_box
            self._group_for(_app_key(entry.notification.app_name)).add_notification_id(entry.uuid, c.arrival_time)
        for group in self.groups.values():
            group.update_display(self.containers_by_id)
        self._layout()
        self._update_empty_state()

    # ───────────────────────── смена суток ─────────────────────────
    def _check_day(self) -> None:
        today = date.today()
        if today == self._today or self._clearing:
            return
        self._today = today
        self._remove_ids([c.notification_box.uuid for c in self.containers if _is_expired(c.arrival_time)])
        self._layout()                # «Сегодня» → «Вчера»: категории пересчитываются из дат групп

    def _on_map(self, *_) -> None:
        # Дата проверяется, когда список виден; единственный таймер — до ближайшей полуночи
        self._check_day()
        self._arm_midnight()

    def _arm_midnight(self) -> None:
        self._midnight_id = _drop(self._midnight_id)
        now = datetime.now()
        left = datetime.combine(now.date() + timedelta(days=1), datetime.min.time()) - now
        self._midnight_id = GLib.timeout_add_seconds(
            int(left.total_seconds()) + 1, self._on_midnight, priority=GLib.PRIORITY_LOW)

    def _on_midnight(self) -> bool:
        self._midnight_id = 0
        self._check_day()
        self._arm_midnight()
        return GLib.SOURCE_REMOVE

    # ───────────────────────────── сохранение ─────────────────────────────
    def _schedule_save(self) -> None:
        # До слияния с файлом писать нельзя — затрём старую историю. Опрашивать готовность
        # таймером не нужно: _on_loaded сам запланирует запись, если что-то накопилось.
        if self._merged and not self._save_id:   # пачка изменений схлопывается в одну запись
            self._save_id = GLib.timeout_add_seconds(1, self._do_save, priority=GLib.PRIORITY_LOW)

    def _save_now(self) -> None:
        submit_io_task(partial(save_history, list(self.persistent_notifications)))

    def _do_save(self) -> bool:
        self._save_id = 0
        if not self._dead:
            self._save_now()
        return GLib.SOURCE_REMOVE

    def _on_destroy(self, _widget) -> None:
        if self._dead:
            return
        self._dead = self._clearing = True
        for handler in self._handlers:
            self._server.disconnect(handler)
        for sid in self._clear_sources:
            GLib.source_remove(sid)
        self._clear_sources.clear()
        self._midnight_id = _drop(self._midnight_id)
        self._flush_id = _drop(self._flush_id)
        if self._save_id:             # _save_id ставится только после слияния с файлом
            self._save_now()          # финальная запись только если есть несохранённые изменения
        self._save_id = _drop(self._save_id)
        for c in self.containers:
            c.destroy()
        self.containers.clear()
        self.containers_by_id.clear()