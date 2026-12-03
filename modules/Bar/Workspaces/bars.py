import json
import os
import re
import signal

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")

from fabric.widgets.box import Box
from fabric.widgets.button import Button
from fabric.widgets.eventbox import EventBox
from fabric.widgets.label import Label
from fabric.widgets.revealer import Revealer
from gi.repository import Gdk, GLib, GObject, Gtk

from services.Icons.getIcons import add_theme_changed_listener, resolve_app_pixbuf
import services.Icons.icons as icons

__all__ = [
    "AXIS_REVEAL_MS",
    "LifecycleMixin",
    "TopWorkspaces",
    "LeftWorkspaces",
    "AppIconsMixin",
    "DotSlot",
    "matrix_nav",
    "set_matrix_dims",
    "set_matrix_order",
    "state",
    "axis_widgets",
    "sidebars",
    "get_active_ws",
    "clamp_coords",
    "client_ws_id",
    "ipc_json",
    "ipc_raw",
    "cancel_source",
    "joint_flush",
    "sync_joint",
    "sync_occlusion_watch",
    "request_occlusion_check",
    "toggle_order_actions",
    "bind_global_conn",
    "release_global_conn_if_unused",
]

AXIS_REVEAL_MS = 480
_WS_ID_RE = re.compile(r'"id":\s*(-?[0-9]+)')
_HEX_ADDR_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]+$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_ORDER_FILE = os.path.expanduser("~/.cache/vidgex-shell/matrix_order")
_NAV_DELTAS = {"nextR": (0, 1), "nextL": (0, -1), "nextD": (1, 0), "nextU": (-1, 0)}

# Полный перечень событий, влияющих на положение и перекрытие окон
_FULLSCREEN_EVENTS = (
    "event::fullscreen",
    "event::openwindow",
    "event::closewindow",
    "event::movewindow",
    "event::movewindowv2",
)
_GEOMETRY_EVENTS = (
    "event::resizewindow",
    "event::resizewindowv2",
    "event::activewindow",
    "event::activewindowv2",
    "event::changefloatingmode",
    "event::pin",
    "event::moveintogroup",
    "event::moveoutofgroup",
    "event::togglegroup",
    "event::activespecial",
    "event::specialworkspace",
)


class _AxisSpec:
    __slots__ = ("vertical", "orientation", "transition", "css_class", "cross_align")

    def __init__(self, vertical, orientation, transition, css_class, cross_align):
        self.vertical = vertical
        self.orientation = orientation
        self.transition = transition
        self.css_class = css_class
        self.cross_align = cross_align


_AXIS_H = _AxisSpec(False, "h", "slide-right", "ws-axis-h", {"v_align": "center"})
_AXIS_V = _AxisSpec(True, "v", "slide-down", "ws-axis-v", {"h_align": "center"})


class _MatrixState:
    __slots__ = ("rows", "cols", "order_actions_visible")

    def __init__(self, rows: int, cols: int):
        self.rows = rows
        self.cols = cols
        self.order_actions_visible = False


def _lua_anim(style: str) -> str:
    return "; ".join(
        f'hl.animation({{ leaf = "{l}", enabled = true, speed = 6, bezier = "overshot", style = "{style}" }})'
        for l in ("workspaces", "workspacesIn", "workspacesOut")
    )


def cancel_source(tid: int) -> int:
    if tid:
        GLib.source_remove(tid)
    return 0


def _save_matrix_dims(r: int, c: int):
    try:
        os.makedirs(os.path.dirname(_ORDER_FILE), exist_ok=True)
        with open(_ORDER_FILE, "w", encoding="utf-8") as f:
            f.write(f"{r}x{c}")
    except OSError:
        pass


def _load_matrix_dims() -> tuple[int, int]:
    try:
        with open(_ORDER_FILE, "r", encoding="utf-8") as f:
            parts = f.read().strip().split("x", 1)
        return max(1, min(9, int(parts[0]))), max(1, min(9, int(parts[-1])))
    except (OSError, ValueError):
        _save_matrix_dims(3, 3)
        return 3, 3


state = _MatrixState(*_load_matrix_dims())
_conn = None
_ws_hid = 0
_mon_hid = 0
_ready_hid = 0
_fullscreen_hids: list[int] = []
_occlusion_hids: list[int] = []
_win_hids: list[int] = []
_occlusion_tid = 0
_occlusion_settle_tid = 0
_vert_step_tid = 0
_close_tid = 0
_fetch_tid = 0
_rules_initialized = False
_ws_apps: dict[int, tuple[str, ...]] = {}
axis_widgets: list = []
sidebars: list = []


def _toggle_class(widget, cls: str, enabled: bool):
    (widget.add_style_class if enabled else widget.remove_style_class)(cls)


def _set_dot_active(btn: Button, active: bool):
    btn.remove_style_class("empty" if active else "active")
    btn.add_style_class("active" if active else "empty")


def _icon_btn(markup: str, on_click) -> Button:
    btn = Button(
        child=Label(markup=markup, h_align="center", v_align="center"),
        h_align="center",
        v_align="center",
        can_focus=False,
    )
    btn.connect("clicked", on_click)
    return btn


def ipc_raw(cmd: str, conn=None) -> str:
    c = conn or _conn
    if not c or not c.ready:
        return ""
    try:
        reply = c.send_command(cmd).reply
        return reply.decode("utf-8", errors="replace") if isinstance(reply, bytes) else str(reply)
    except Exception:
        return ""


def ipc_json(cmd: str, default, conn=None):
    raw = ipc_raw(cmd, conn)
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def get_active_ws(conn=None) -> int:
    match = _WS_ID_RE.search(ipc_raw("j/activeworkspace", conn))
    return int(match.group(1)) if match else 1


def clamp_coords(ws: int, r: int = 0, c: int = 0) -> tuple[int, int]:
    r, c = r or state.rows, c or state.cols
    return (0, 0) if ws < 1 or ws > r * c else ((ws - 1) // c, (ws - 1) % c)


def client_ws_id(client: dict) -> int:
    ws_info = client.get("workspace", {})
    val = ws_info.get("id", 1) if isinstance(ws_info, dict) else ws_info
    try:
        return int(val) if val is not None else 1
    except (TypeError, ValueError):
        return 1


def dispatch_ws(ws: int, action: str = "workspace", conn=None):
    fn = "window.move" if action == "movetoworkspace" else "focus"
    ipc_raw(f'dispatch hl.dsp.{fn}({{ workspace = "{int(ws)}" }})', conn)


def _cancel_vert_step(conn=None):
    global _vert_step_tid
    if _vert_step_tid:
        _vert_step_tid = cancel_source(_vert_step_tid)
        ipc_raw(f"eval {_lua_anim('slide')}", conn)


def perform_ws_transition(target_ws: int, vertical: bool, action: str = "workspace", conn=None):
    global _vert_step_tid
    c = conn or _conn
    if not c or not c.ready:
        return
    had_pending = _vert_step_tid != 0
    _vert_step_tid = cancel_source(_vert_step_tid)
    if vertical:
        if not had_pending:
            ipc_raw(f"eval {_lua_anim('slidevert')}", c)

        def _step():
            global _vert_step_tid
            _vert_step_tid = 0
            dispatch_ws(target_ws, action, c)
            ipc_raw(f"eval {_lua_anim('slide')}", c)
            request_occlusion_check()
            return False

        _vert_step_tid = GLib.timeout_add(50, _step)
    else:
        if had_pending:
            ipc_raw(f"eval {_lua_anim('slide')}", c)
        dispatch_ws(target_ws, action, c)
        request_occlusion_check()


def _apply_persistent_rules(r: int, c: int, conn=None) -> bool:
    target = conn or _conn
    if not target or not target.ready:
        return False
    total = int(r) * int(c)
    lua = f"for i = 1, 81 do hl.workspace_rule({{ workspace = tostring(i), persistent = i <= {total} }}); end"
    cmds = [f"eval {lua}"] + [f"keyword workspace {i},persistent:false" for i in range(total + 1, 82)]
    ipc_raw(f"[[BATCH]]{' ; '.join(cmds)}", target)
    return True


def _on_workspace_event(*_):
    if (not axis_widgets and not sidebars) or not _conn or not _conn.ready:
        return
    ws = get_active_ws(_conn)
    for w in tuple(axis_widgets):
        w._update_ui(ws=ws)
    for sb in tuple(sidebars):
        sb._trigger_ws_switch(ws=ws)
        if hasattr(sb, "_schedule_occlusion"):
            sb._schedule_occlusion()
    request_occlusion_check()


def _sync_event_group(hids: list[int], events: tuple[str, ...], enabled: bool):
    if enabled and not hids and _conn:
        for ev in events:
            hids.append(_conn.connect(ev, request_occlusion_check))
    elif not enabled and hids:
        if _conn:
            while hids:
                _conn.disconnect(hids.pop())
        else:
            hids.clear()


def _sb_wants_occlusion(sb) -> bool:
    if not hasattr(sb, "_apply_occlusion_data"):
        return False
    has_fs = hasattr(sb, "_needs_fullscreen_watch")
    has_occ = hasattr(sb, "_needs_occlusion_watch")
    if not has_fs and not has_occ:
        return True
    return (sb._needs_fullscreen_watch() if has_fs else False) or (sb._needs_occlusion_watch() if has_occ else False)


def _any_sidebar_needs_watch() -> bool:
    return any(_sb_wants_occlusion(sb) for sb in sidebars)


def sync_occlusion_watch():
    global _occlusion_tid, _occlusion_settle_tid
    watch_any = _conn is not None and _any_sidebar_needs_watch()

    _sync_event_group(_fullscreen_hids, _FULLSCREEN_EVENTS, watch_any)
    _sync_event_group(_occlusion_hids, _GEOMETRY_EVENTS, watch_any)

    if not watch_any:
        _occlusion_tid = cancel_source(_occlusion_tid)
        _occlusion_settle_tid = cancel_source(_occlusion_settle_tid)


def request_occlusion_check(*_):
    global _occlusion_tid
    if not _conn or not _any_sidebar_needs_watch():
        sync_occlusion_watch()
        return

    # Перезапускаем таймер (true trailing debounce), чтобы не пропускать финальную точку движения окна
    if _occlusion_tid:
        _occlusion_tid = cancel_source(_occlusion_tid)
    _occlusion_tid = GLib.timeout_add(40, _run_occlusion, priority=GLib.PRIORITY_DEFAULT_IDLE)


def _run_occlusion() -> bool:
    global _occlusion_tid, _occlusion_settle_tid
    _occlusion_tid = 0

    _do_occlusion_check()

    # Запускаем контрольный прогон через 180 мс для фиксации завершения анимаций Hyprland
    if _occlusion_settle_tid:
        _occlusion_settle_tid = cancel_source(_occlusion_settle_tid)
    _occlusion_settle_tid = GLib.timeout_add(180, _run_settle_check, priority=GLib.PRIORITY_DEFAULT_IDLE)
    return False


def _run_settle_check() -> bool:
    global _occlusion_settle_tid
    _occlusion_settle_tid = 0
    _do_occlusion_check()
    return False


def _do_occlusion_check():
    if not _conn or not _conn.ready:
        return

    active_sbs = [sb for sb in sidebars if _sb_wants_occlusion(sb)]
    if not active_sbs:
        sync_occlusion_watch()
        return

    monitors = ipc_json("j/monitors", None, _conn)
    if monitors is None or not isinstance(monitors, list) or len(monitors) == 0:
        return  # Защита от сбоя IPC: не передавать пустые данные, иначе панель ошибочно откроется

    clients = ipc_json("j/clients", None, _conn)
    if clients is None or not isinstance(clients, list):
        return

    for sb in active_sbs:
        try:
            sb._apply_occlusion_data(monitors, clients)
        except Exception:
            pass


def _parse_clients_map(clients: list) -> dict[int, tuple[str, ...]]:
    grouped: dict[int, dict[str, tuple[int, str]]] = {}
    for c in clients:
        if not isinstance(c, dict) or not c.get("mapped", True):
            continue
        ws = client_ws_id(c)
        key = next((c[k].strip() for k in ("class", "initialClass", "initialTitle", "title") if isinstance(c.get(k), str) and c[k].strip()), "")
        if ws < 1 or not key:
            continue
        try:
            addr = int(str(c.get("address") or 0), 16)
        except ValueError:
            addr = 0
        norm = key.lower()
        if norm not in grouped.setdefault(ws, {}) or addr < grouped[ws][norm][0]:
            grouped[ws][norm] = (addr, key)
    return {ws: tuple(k for _, k in sorted(apps.values())) for ws, apps in grouped.items()}


def solo_desk() -> bool:
    return state.rows * state.cols == 1


def top_dots_displayed() -> bool:
    return any(not w._is_vertical and not w._destroyed and w.get_mapped() and state.cols > 1 for w in axis_widgets)


def get_ws_app_keys(ws_id: int) -> tuple[str, ...]:
    return _ws_apps.get(ws_id, ())


def resolve_slot_ws(is_vertical: bool, idx: int, active_ws: int) -> int:
    r, c = clamp_coords(active_ws)
    return (idx * state.cols + c if is_vertical else r * state.cols + idx) + 1


def refresh_all_axis_icons(ws: int | None = None):
    active = ws if ws is not None else get_active_ws(_conn)
    for w in tuple(axis_widgets):
        if not w._destroyed and isinstance(w, AppIconsMixin):
            w.refresh_app_icons(ws=active)


def _run_clients_sync() -> bool:
    global _fetch_tid, _ws_apps
    _fetch_tid = 0
    if not _conn or not _conn.ready or not any(w.get_mapped() for w in axis_widgets if not w._destroyed):
        return False
    new_map = _parse_clients_map(ipc_json("j/clients", [], _conn))
    if new_map != _ws_apps:
        _ws_apps = new_map
        refresh_all_axis_icons()
    return False


def request_clients_sync(*_):
    global _fetch_tid
    if not _fetch_tid and _conn and axis_widgets:
        _fetch_tid = GLib.idle_add(_run_clients_sync, priority=GLib.PRIORITY_DEFAULT_IDLE)


def _disconnect_conn():
    global _conn, _ws_hid, _mon_hid, _ready_hid, _occlusion_tid, _occlusion_settle_tid, _close_tid, _fetch_tid, _vert_step_tid, _rules_initialized, _ws_apps
    _cancel_vert_step(_conn)
    _close_tid = cancel_source(_close_tid)
    _occlusion_tid = cancel_source(_occlusion_tid)
    _occlusion_settle_tid = cancel_source(_occlusion_settle_tid)
    _fetch_tid = cancel_source(_fetch_tid)
    if _conn:
        if _ws_hid:
            _conn.disconnect(_ws_hid)
            _ws_hid = 0
        if _mon_hid:
            _conn.disconnect(_mon_hid)
            _mon_hid = 0
        if _ready_hid:
            _conn.disconnect(_ready_hid)
            _ready_hid = 0
        while _win_hids:
            _conn.disconnect(_win_hids.pop())
        while _fullscreen_hids:
            _conn.disconnect(_fullscreen_hids.pop())
        while _occlusion_hids:
            _conn.disconnect(_occlusion_hids.pop())
        _rules_initialized = False
        _ws_apps = {}


def bind_global_conn(conn):
    global _conn, _ws_hid, _mon_hid, _ready_hid
    if not conn or _conn is conn:
        return
    _disconnect_conn()
    _conn = conn
    _ws_hid = conn.connect("event::workspace", _on_workspace_event)
    _mon_hid = conn.connect("event::focusedmon", _on_workspace_event)
    for ev in ("openwindow", "closewindow", "movewindow"):
        _win_hids.append(conn.connect(f"event::{ev}", request_clients_sync))
    sync_occlusion_watch()

    def _on_ready(*_):
        global _ready_hid, _rules_initialized
        if _ready_hid and _conn:
            _conn.disconnect(_ready_hid)
            _ready_hid = 0
        if _conn is not conn:
            return
        _rules_initialized = _apply_persistent_rules(state.rows, state.cols, conn)
        ws = get_active_ws(conn)
        for w in tuple(axis_widgets):
            w._update_ui(ws=ws)
        for sb in tuple(sidebars):
            sb._last_row = sb.ws.get_active_row(ws)
            if hasattr(sb, "_schedule_occlusion"):
                sb._schedule_occlusion()
        request_clients_sync()
        request_occlusion_check()

    if conn.ready:
        _on_ready()
    elif not _ready_hid:
        _ready_hid = conn.connect("event::ready", _on_ready)


def release_global_conn_if_unused():
    global _conn
    if axis_widgets or sidebars:
        sync_occlusion_watch()
        return
    _disconnect_conn()
    _conn = None


def joint_flush() -> bool:
    return state.rows > 1 and state.cols == 1 and not state.order_actions_visible and any(sb.is_panel_visible() for sb in sidebars)


def sync_joint():
    flush = joint_flush()
    for w in tuple(axis_widgets):
        w.set_flush(flush)


def toggle_order_actions(*_):
    state.order_actions_visible = not state.order_actions_visible
    for w in tuple(axis_widgets):
        w.sync_visibility()
    for sb in tuple(sidebars):
        sb.set_force_revealed(state.order_actions_visible)
    sync_joint()
    request_occlusion_check()


def _protect_ancestors(pid: int, protected: set[int]):
    while pid > 1 and pid not in protected:
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
                ppid = int(f.read().rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            break
        if ppid <= 1:
            break
        protected.add(ppid)
        pid = ppid


def _kill_process_tree(root_pid: int, protected: set[int]):
    pids, seen = [root_pid], {root_pid}
    for cur in pids:
        try:
            tids = os.listdir(f"/proc/{cur}/task")
        except OSError:
            tids = (str(cur),)
        for tid in tids:
            try:
                with open(f"/proc/{cur}/task/{tid}/children", "r", encoding="utf-8") as f:
                    for token in f.read().split():
                        cpid = int(token)
                        if cpid > 1 and cpid not in seen and cpid not in protected:
                            seen.add(cpid)
                            pids.append(cpid)
            except (OSError, ValueError):
                pass
    for pid in reversed(pids):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _close_excess_windows(new_max: int, force: bool = False, conn=None) -> bool:
    clients = ipc_json("j/clients", [], conn)
    if not clients:
        return False
    live_pids, cmds, candidates = {os.getpid()}, [], set()
    for c in clients:
        if not isinstance(c, dict) or not c.get("mapped", True):
            continue
        pid = c.get("pid") if isinstance(c.get("pid"), int) else 0
        if client_ws_id(c) <= new_max:
            if pid > 1:
                live_pids.add(pid)
            continue
        addr = str(c.get("address") or "")
        if _HEX_ADDR_RE.match(addr):
            cmds.append(f"dispatch closewindow address:{addr if addr.startswith('0x') else f'0x{addr}'}")
        if force and pid > 1:
            candidates.add(pid)
    if cmds:
        ipc_raw(f"[[BATCH]]{' ; '.join(cmds)}", conn)
    targets = candidates - live_pids
    if targets:
        for pid in tuple(live_pids):
            _protect_ancestors(pid, live_pids)
        for pid in targets - live_pids:
            _kill_process_tree(pid, live_pids)
    return bool(cmds or targets)


def matrix_nav(action: str, direction: str):
    if direction not in _NAV_DELTAS:
        return
    ws = get_active_ws(_conn)
    r, c = clamp_coords(ws)
    dr, dc = _NAV_DELTAS[direction]
    next_ws = ((r + dr) % state.rows) * state.cols + ((c + dc) % state.cols) + 1
    if next_ws != ws:
        perform_ws_transition(next_ws, dr != 0, action, _conn)


def set_matrix_dims(new_rows: int, new_cols: int, conn=None):
    global _close_tid, _rules_initialized
    new_rows, new_cols = max(1, min(9, int(new_rows))), max(1, min(9, int(new_cols)))
    if new_rows == state.rows and new_cols == state.cols:
        return
    _cancel_vert_step(conn)
    _close_tid = cancel_source(_close_tid)
    old_rows, old_cols = state.rows, state.cols
    state.rows, state.cols = new_rows, new_cols
    _save_matrix_dims(state.rows, state.cols)
    new_max = state.rows * state.cols

    cur_ws = get_active_ws(conn)
    cur_r, cur_c = clamp_coords(cur_ws, old_rows, old_cols)
    target_ws = min(state.rows - 1, cur_r) * state.cols + min(state.cols - 1, cur_c) + 1
    if target_ws != cur_ws:
        dispatch_ws(target_ws, "workspace", conn)
        cur_ws = target_ws

    if new_max < old_rows * old_cols:
        monitors = ipc_json("j/monitors", [], conn)
        focused = next((m.get("name") for m in monitors if isinstance(m, dict) and m.get("focused")), None)
        mon_cmds = []
        for m in monitors:
            if not isinstance(m, dict) or m.get("focused"):
                continue
            name = m.get("name")
            active_id = m.get("activeWorkspace", {}).get("id", 1) if isinstance(m.get("activeWorkspace"), dict) else 1
            if name and _SAFE_NAME_RE.match(str(name)) and active_id > new_max:
                mon_cmds.extend((f"dispatch focusmonitor {name}", f"dispatch workspace {new_max}"))
        if mon_cmds:
            if focused and _SAFE_NAME_RE.match(str(focused)):
                mon_cmds.append(f"dispatch focusmonitor {focused}")
            ipc_raw(f"[[BATCH]]{' ; '.join(mon_cmds)}", conn)

    if _close_excess_windows(new_max, force=False, conn=conn):
        def _force():
            global _close_tid
            _close_tid = 0
            _close_excess_windows(state.rows * state.cols, force=True, conn=conn)
            return False

        _close_tid = GLib.timeout_add(250, _force)

    if _apply_persistent_rules(state.rows, state.cols, conn):
        _rules_initialized = True
    for w in tuple(axis_widgets):
        w.on_matrix_order_changed(cur_ws)
    for sb in tuple(sidebars):
        sb.on_matrix_dims_changed(cur_ws)
    sync_joint()
    request_occlusion_check()


def set_matrix_order(new_order: int, conn=None):
    set_matrix_dims(new_order, new_order, conn=conn)


add_theme_changed_listener(lambda *_: [w.refresh_app_icons(force_reload=True) for w in tuple(axis_widgets) if not w._destroyed and isinstance(w, AppIconsMixin)])


class DotSlot:
    __slots__ = ("owner", "btn", "icons_box", "revealer", "event_box", "hovered", "_keys", "_rendered", "_hids")

    def __init__(self, owner, btn: Button, is_vertical: bool):
        self.owner = owner
        self.btn = btn
        self.hovered = False
        self._keys: tuple[str, ...] = ()
        self._rendered: tuple[str, ...] = ()

        orient = "v" if is_vertical else "h"
        self.icons_box = Box(orientation=orient, spacing=4, h_align="center", v_align="center")
        self.icons_box.add_style_class(f"ws-app-icons ws-app-icons-{'left' if is_vertical else 'top'}")

        self.revealer = Revealer(
            transition_type="slide-down" if is_vertical else "slide-right",
            transition_duration=250,
            child=self.icons_box,
        )
        inner = Box(orientation=orient, h_align="center", v_align="center", children=[btn, self.revealer])
        inner.add_style_class("ws-dot-slot")

        self.event_box = EventBox(child=inner)
        self.event_box.add_events(Gdk.EventMask.LEAVE_NOTIFY_MASK | Gdk.EventMask.BUTTON_PRESS_MASK)
        btn.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK)
        btn.set_no_show_all(True)

        self._hids = [
            (btn, btn.connect("enter-notify-event", self._on_enter)),
            (self.event_box, self.event_box.connect("leave-notify-event", self._on_leave)),
            (self.event_box, self.event_box.connect("button-press-event", self._on_press)),
        ]
        self._sync_btn()

    def _sync_btn(self):
        self.btn.set_visible(not (solo_desk() and not state.order_actions_visible))

    def _set_hover(self, val: bool):
        if self.hovered != val:
            self.hovered = val
            (self.btn.add_style_class if val else self.btn.remove_style_class)("slot-hovered")
            self.sync_reveal()

    def _on_enter(self, _, ev) -> bool:
        if not state.order_actions_visible and ev.detail != Gdk.NotifyType.INFERIOR:
            self._set_hover(True)
        return False

    def _on_leave(self, _, ev) -> bool:
        if ev.detail != Gdk.NotifyType.INFERIOR:
            self._set_hover(False)
        return False

    def _on_press(self, _, ev) -> bool:
        if ev.button == 1 and ev.type == Gdk.EventType.BUTTON_PRESS and self.hovered:
            self.owner._on_dot_button_clicked(self.btn)
            return True
        return False

    def _update_icons(self):
        if self._rendered == self._keys:
            return
        self._rendered = self._keys
        imgs = self.icons_box.get_children()
        while len(imgs) > len(self._keys):
            imgs.pop().destroy()
        for i, k in enumerate(self._keys):
            pb = resolve_app_pixbuf(k)
            if i < len(imgs):
                imgs[i].set_from_pixbuf(pb) if pb else imgs[i].set_from_icon_name("application-x-executable", Gtk.IconSize.MENU)
            else:
                img = Gtk.Image.new_from_pixbuf(pb) if pb else Gtk.Image.new_from_icon_name("application-x-executable", Gtk.IconSize.MENU)
                img.get_style_context().add_class("ws-app-icon")
                img.show()
                self.icons_box.add(img)

    def _should_show(self) -> bool:
        if self.owner._destroyed or state.order_actions_visible:
            self._set_hover(False)
            return False
        if solo_desk():
            self._set_hover(False)
            return bool(self._keys) and not self.owner._is_vertical
        if not self._keys:
            return False
        idx = self.owner.dots.index(self.btn) if self.btn in self.owner.dots else -1
        if idx != self.owner._active_idx:
            return self.hovered
        return top_dots_displayed() if not self.owner._is_vertical else not top_dots_displayed()

    def set_apps(self, keys: tuple[str, ...], force: bool = False):
        self._keys = keys
        if force:
            self._rendered = ()
        self.sync_reveal()

    def sync_reveal(self):
        self._sync_btn()
        should = self._should_show()
        if should:
            self._update_icons()
        self.revealer.set_reveal_child(should)

    def destroy(self):
        while self._hids:
            obj, hid = self._hids.pop()
            obj.disconnect(hid)
        self.event_box.destroy()


class LifecycleMixin:
    def _init_lifecycle(self):
        self._destroyed = False
        self._subscriptions: list[tuple[object, int]] = []
        self.connect("destroy", self._on_widget_destroy)

    def _connect(self, obj, sig: str, cb):
        hid = obj.connect(sig, cb)
        self._subscriptions.append((obj, hid))
        return hid

    def _on_widget_destroy(self, *_):
        self.cleanup()

    def cleanup(self):
        if getattr(self, "_destroyed", False):
            return
        self._destroyed = True
        while self._subscriptions:
            obj, hid = self._subscriptions.pop()
            if GObject.signal_handler_is_connected(obj, hid):
                obj.disconnect(hid)


class AppIconsMixin:
    def __init__(self, conn, *args, **kwargs):
        self._slots: dict[Button, DotSlot] = {}
        self._last_ws = 1
        super().__init__(conn, *args, **kwargs)
        self._connect(self, "map", self._on_icons_map)
        self._connect(self, "unmap", self._on_unmap)
        bind_global_conn(conn)
        request_clients_sync()

    def _create_dot(self) -> Button:
        btn = super()._create_dot()
        self._slots[btn] = DotSlot(self, btn, self._is_vertical)
        return btn

    def _mount_dot_widget(self, btn: Button):
        self.dots.append(btn)
        self.dots_box.add(self._slots[btn].event_box)
        self._slots[btn].event_box.show_all()

    def _unmount_dot_widget(self, btn: Button):
        slot = self._slots.pop(btn, None)
        if slot:
            self.dots_box.remove(slot.event_box)
            slot.destroy()
        else:
            super()._unmount_dot_widget(btn)

    def _on_icons_map(self, *_):
        request_clients_sync()
        refresh_all_axis_icons(ws=self._last_ws)

    def _on_unmap(self, *_):
        for s in self._slots.values():
            s._set_hover(False)
        if not self._is_vertical:
            refresh_all_axis_icons(ws=self._last_ws)

    def _solo_apps_shown(self) -> bool:
        return not self._is_vertical and solo_desk() and not state.order_actions_visible and bool(get_ws_app_keys(resolve_slot_ws(False, 0, self._last_ws)))

    def _dots_revealed(self) -> bool:
        return self._solo_apps_shown() or super()._dots_revealed()

    def refresh_app_icons(self, ws: int | None = None, force_reload: bool = False):
        if self._destroyed or not self.dots_box:
            return
        active = ws if ws is not None else self._last_ws
        target = self._axis_count()
        for idx, btn in enumerate(self.dots):
            slot = self._slots.get(btn)
            if slot:
                keys = get_ws_app_keys(resolve_slot_ws(self._is_vertical, idx, active)) if idx < target else ()
                slot.set_apps(keys, force=force_reload)
        self._sync_dots_reveal()

    def sync_visibility(self):
        if not self._destroyed:
            super().sync_visibility()
            refresh_all_axis_icons(ws=self._last_ws)

    def _update_ui(self, *_, ws: int | None = None):
        if self._destroyed or not self.dots_box:
            return
        self._last_ws = ws or get_active_ws(self.conn)
        super()._update_ui(ws=self._last_ws)
        self.refresh_app_icons(ws=self._last_ws)

    def cleanup(self):
        if self._destroyed:
            return
        super().cleanup()
        for slot in self._slots.values():
            slot.destroy()
        self._slots.clear()
        release_global_conn_if_unused()
        refresh_all_axis_icons()


class _AxisWorkspaces(LifecycleMixin, Box):
    _spec: _AxisSpec = None

    def __init__(self, conn, **kwargs):
        super().__init__(name="workspaces-axis", orientation=self._spec.orientation, **kwargs)
        self._init_lifecycle()
        self.add_style_class(self._spec.css_class)
        self.conn = conn
        self._flush = False
        self.dots_box = None
        self.revealer_dots = None
        self.dots: list[Button] = []
        self._active_idx = -1

        axis_widgets.append(self)
        bind_global_conn(conn)
        self._build_axis_controls()

    @property
    def _is_vertical(self) -> bool:
        return self._spec.vertical

    def _axis_count(self) -> int:
        return state.rows if self._is_vertical else state.cols

    def _axis_box(self, **kwargs) -> Box:
        box = Box(orientation=self._spec.orientation, **self._spec.cross_align, **kwargs)
        box.add_style_class(self._spec.css_class)
        return box

    def _make_revealer(self, child, revealed: bool) -> Revealer:
        return Revealer(
            transition_type=self._spec.transition,
            transition_duration=AXIS_REVEAL_MS,
            child_revealed=revealed,
            child=child,
        )

    def _dots_revealed(self) -> bool:
        return self._axis_count() > 1 or len(self.dots) > 1 or state.order_actions_visible

    def _sync_dots_reveal(self):
        self.revealer_dots.set_reveal_child(self._dots_revealed())

    def _build_axis_controls(self):
        actions = state.order_actions_visible
        self.revealer_minus = self._make_revealer(self._axis_box(name="workspaces-action", children=[_icon_btn(icons.minus, lambda _: self._resize(-1))]), actions)
        self.dots_box = self._axis_box(name="workspaces-dots", spacing=8)
        self._sync_dots()
        self.revealer_dots = self._make_revealer(self.dots_box, self._dots_revealed())
        self.revealer_plus = self._make_revealer(self._axis_box(name="workspaces-action", children=[_icon_btn(icons.plus, lambda _: self._resize(1))]), actions)

        children = [self.revealer_minus, self.revealer_dots, self.revealer_plus]
        leading = self._make_leading_widget()
        if leading is not None:
            children.insert(0, leading)

        self.event_box = EventBox(child=self._axis_box(children=children))
        self.add(self.event_box)
        self._update_ui()

    def _make_leading_widget(self):
        return None

    def _resize(self, delta: int):
        rows = state.rows + (delta if self._is_vertical else 0)
        cols = state.cols + (0 if self._is_vertical else delta)
        set_matrix_dims(rows, cols, self.conn)

    def _mount_dot_widget(self, btn: Button):
        self.dots.append(btn)
        self.dots_box.add(btn)
        btn.show()

    def _unmount_dot_widget(self, btn: Button):
        self.dots_box.remove(btn)
        btn.destroy()

    def _create_dot(self) -> Button:
        btn = Button(h_expand=False, v_expand=False, h_align="center", v_align="center", can_focus=False)
        btn.add_style_class("ws-dot")
        btn.add_style_class("empty")
        btn.connect("clicked", self._on_dot_button_clicked)
        return btn

    def _sync_dots(self, animate: bool = True):
        target = self._axis_count()
        if self._active_idx >= target:
            if 0 <= self._active_idx < len(self.dots):
                _set_dot_active(self.dots[self._active_idx], False)
            self._active_idx = -1
        while len(self.dots) > target:
            btn = self.dots.pop()
            self._unmount_dot_widget(btn)
        for _ in range(len(self.dots), target):
            self._mount_dot_widget(self._create_dot())

    def on_matrix_order_changed(self, ws: int | None = None):
        if not self._destroyed:
            self._sync_dots()
            self.sync_visibility()
            self._update_ui(ws=ws)

    def set_flush(self, flush: bool):
        if not self._is_vertical and not self._destroyed and self._flush != flush:
            self._flush = flush
            _toggle_class(self, "joint-flush", flush)

    def sync_visibility(self):
        if not self._destroyed:
            self.revealer_minus.set_reveal_child(state.order_actions_visible)
            self._sync_dots_reveal()
            self.revealer_plus.set_reveal_child(state.order_actions_visible)

    def _step_to_index(self, cur_ws: int, target_idx: int):
        cur_row, cur_col = clamp_coords(cur_ws)
        if self._is_vertical:
            target_ws = target_idx * state.cols + cur_col + 1
            vertical = cur_row != target_idx
        else:
            target_ws = cur_row * state.cols + target_idx + 1
            vertical = False
        if target_ws != cur_ws:
            perform_ws_transition(target_ws, vertical, "workspace", self.conn)

    def _on_dot_button_clicked(self, btn: Button):
        if btn in self.dots:
            idx = self.dots.index(btn)
            if 0 <= idx < self._axis_count():
                self._step_to_index(get_active_ws(self.conn), idx)

    def _update_ui(self, *_, ws: int | None = None):
        if self._destroyed or not self.dots_box:
            return
        ws = ws or get_active_ws(self.conn)
        in_bounds = 1 <= ws <= state.rows * state.cols
        new_idx = ((ws - 1) // state.cols if self._is_vertical else (ws - 1) % state.cols) if in_bounds else -1
        if new_idx == self._active_idx:
            return
        if 0 <= self._active_idx < len(self.dots):
            _set_dot_active(self.dots[self._active_idx], False)
        if 0 <= new_idx < len(self.dots):
            _set_dot_active(self.dots[new_idx], True)
        self._active_idx = new_idx

    def cleanup(self):
        if self._destroyed:
            return
        if self in axis_widgets:
            axis_widgets.remove(self)
        super().cleanup()
        release_global_conn_if_unused()


class TopWorkspaces(AppIconsMixin, _AxisWorkspaces):
    _spec = _AXIS_H

    def __init__(self, conn, **kwargs):
        super().__init__(conn, **kwargs)
        self.set_flush(joint_flush())

    def _make_leading_widget(self):
        self.btn_settings = _icon_btn(icons.hash, toggle_order_actions)
        _toggle_class(self.btn_settings, "active", state.order_actions_visible)
        self.num_box = Box(name="workspaces-num-top", children=[self.btn_settings])
        return self.num_box

    def sync_visibility(self):
        if not self._destroyed:
            _toggle_class(self.btn_settings, "active", state.order_actions_visible)
            super().sync_visibility()


class LeftWorkspaces(AppIconsMixin, _AxisWorkspaces):
    _spec = _AXIS_V

    def __init__(self, conn, **kwargs):
        super().__init__(conn, **kwargs)
        self._sidebar = None

    @property
    def has_multiple_rows(self) -> bool:
        return state.rows > 1

    @property
    def has_multiple_cols(self) -> bool:
        return state.cols > 1

    @property
    def actions_visible(self) -> bool:
        return state.order_actions_visible

    def attach_sidebar(self, sidebar):
        self._sidebar = sidebar
        if sidebar not in sidebars:
            sidebars.append(sidebar)
        sync_occlusion_watch()
        request_occlusion_check()

    def get_active_row(self, ws: int | None = None) -> int:
        return clamp_coords(ws or get_active_ws(self.conn))[0]

    @staticmethod
    def client_ws_id(client: dict) -> int:
        return client_ws_id(client)

    @staticmethod
    def sync_joint():
        sync_joint()

    @staticmethod
    def sync_occlusion_watch():
        sync_occlusion_watch()

    @staticmethod
    def request_occlusion_check():
        request_occlusion_check()

    def check_occlusion(self):
        if self._sidebar is not None and hasattr(self._sidebar, "_schedule_occlusion"):
            self._sidebar._schedule_occlusion()
        request_occlusion_check()

    def cleanup(self):
        if self._destroyed:
            return
        if self._sidebar and self._sidebar in sidebars:
            sidebars.remove(self._sidebar)
        self._sidebar = None
        super().cleanup()
        sync_joint()
        sync_occlusion_watch()