import json
import math
import os
import re
import socket
import threading

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import GLib, Gtk, Pango

from fabric.widgets.box import Box

from services.widgets.list import WheelList

from modules.Notch.MainWindow.Monitors.devices import Mon
from modules.Notch.MainWindow.Monitors.Settings.breakout import Breakout


__all__ = ["MonitorSettings"]


# ── настройки ────────────────────────────────────────────────────────────────
_PANEL_W = 240               # ширина панели настроек (жёсткая, не зависит от содержимого)
_MAX_LABEL_CHARS = 22
_WAYLAND_SCALE_DENOM = 120   # знаменатель протокола wp_fractional_scale_v1
_MIN_LOGICAL_W = 640         # минимальная логическая ширина экрана
_MIN_LOGICAL_H = 360         # минимальная логическая высота экрана
_DEVICES_MIN_H = 48          # запасная высота списка устройств, пока строк нет
_DEVICES_VISIBLE = 2         # столько строк списка Devices видно всегда
_STACK_MS = 480              # анимация left-right: настройки ⇄ мини-игра

# monitors.lua — единственное хранилище раскладки (лежит рядом с colors.lua)
_RULES_OUT = os.path.join(
    GLib.get_home_dir(), ".config/hypr/Vidgex-Shell/vidgex-shell-conf/monitors.lua"
)
_AUTO_BEST_MODE = True       # для неизвестных мониторов — макс. разрешение и частота
_RESTORE_DELAY_MS = 300      # восстановление после старта шелла
_RESTORE_DEBOUNCE_MS = 150   # после monitoradded / configreloaded
_RELOAD_DEBOUNCE_MS = 150    # после monitorremoved
_REFRESH_TOL = 0.5           # допуск при сравнении частоты режима
_REFRESH_EPS = 0.02          # допуск «исходная частота» в панели
_APPLY_DEBOUNCE_MS = 700     # автоприменение после последней правки
_VERIFY_MS = 600             # пауза перед проверкой, что Hyprland принял настройки

_RESTORE_EVENTS = frozenset({
    b"monitoradded", b"monitoraddedv2",
    b"configreloaded",
})
_RELOAD_EVENTS = frozenset({
    b"monitorremoved", b"monitorremovedv2",
})
_MODE_RE = re.compile(r"^(\d+)x(\d+)@([\d.]+)Hz$")     # availableModes из Hyprland
_TRANSFORMS = (
    "Normal", "90°", "180°", "270°",
    "Flipped", "Flipped 90°", "Flipped 180°", "Flipped 270°",
)


def _compute_scales(w: int, h: int, current: float) -> list[float]:
    """Вычисляет допустимые масштабы Wayland (кратные 1/120) для разрешения w×h,
    при которых логический размер экрана делится нацело без дробных пикселей."""
    denom = _WAYLAND_SCALE_DENOM
    g = math.gcd(w * denom, h * denom)
    scales: list[float] = []

    for num in range(denom // 2, denom * 3 + 1):
        if g % num != 0:
            continue
        lw = (w * denom) // num
        lh = (h * denom) // num
        if lw < _MIN_LOGICAL_W or lh < _MIN_LOGICAL_H:
            continue
        val = round(num / denom, 2)
        if not any(abs(val - s) < 0.02 for s in scales):
            scales.append(val)

    if not any(abs(current - s) < 0.02 for s in scales):
        scales.append(round(current, 2))
    scales.sort()
    return scales


# ── Список устройств: строки для панели ──────────────────────────────────────
def _device_rows(canvas) -> list[tuple]:
    """Строки списка Devices: (name, icon, title, subtitle, tooltip).

    Первым идёт сам девайс: заголовок «@hostname», под ним имя монитора
    (например, eDP-1). Дальше — остальные подключённые мониторы по положению
    на раскладке: заголовок — коннектор, под ним модель.
    Иконка и заголовок — те же, что на холсте."""
    mons = canvas.monitors()
    dev = canvas.device()
    ordered = sorted(
        mons, key=lambda m: (m is not dev, round(m.x), round(m.y), m.name)
    )
    rows = []
    for m in ordered:
        icon, title = canvas.identity(m)
        sub = m.name if title != m.name else (m.model or "")

        # в подсказке — полные тексты (в строке они могут быть обрезаны)
        lines: list[str] = []
        if m is dev:
            lines.append("This device")
        for part in (title, sub, m.desc):
            if part and part not in lines:
                lines.append(part)
        rows.append((m.name, icon, title, sub, "\n".join(lines)))
    return rows


# ── Hyprland IPC ─────────────────────────────────────────────────────────────
def _sock_path(name: str) -> str:
    return (
        f"{os.environ['XDG_RUNTIME_DIR']}/hypr/"
        f"{os.environ['HYPRLAND_INSTANCE_SIGNATURE']}/{name}"
    )


def _request(payload: bytes, timeout: float = 1.5) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(_sock_path(".socket.sock"))
        s.sendall(payload)
        s.shutdown(socket.SHUT_WR)
        return b"".join(iter(lambda: s.recv(65536), b""))


def _parse_modes(raw) -> list:
    seen = set()
    for s in raw or ():
        mt = _MODE_RE.match(s)
        if mt:
            seen.add((int(mt[1]), int(mt[2]), float(mt[3])))
    return sorted(seen, key=lambda t: (-t[0] * t[1], -t[0], -t[2]))


def _same_state(want: tuple, got: tuple) -> bool:
    return (want[:4] == got[:4]
            and abs(want[4] - got[4]) < 0.05
            and abs(want[5] - got[5]) < 0.02
            and want[6] == got[6])


def _load_monitors() -> list[Mon]:
    out = []
    for m in json.loads(_request(b"j/monitors")):
        if m.get("disabled"):
            continue
        scale = round(float(m.get("scale") or 1.0), 2)
        pw, ph = int(m["width"]), int(m["height"])
        transform = int(m.get("transform", 0))
        refresh = float(m.get("refreshRate", 60.0))
        x, y = int(m["x"]), int(m["y"])
        mon = Mon(
            name=m["name"], desc=m.get("description") or "",
            model=m.get("model") or "",
            x=x, y=y, w=0.0, h=0.0, pw=pw, ph=ph, refresh=refresh,
            scale=scale, transform=transform, focused=bool(m.get("focused")),
            modes=_parse_modes(m.get("availableModes")),
            orig=(x, y, pw, ph, refresh, scale, transform),
        )
        mon.recalc()
        out.append(mon)
    return out


# ── monitors.lua: конфиг для Hyprland и единственное хранилище ───────────────
_HEADER = "-- generated by Vidgex-Shell (Monitors tab). Do not edit by hand."

_RULE_RE = re.compile(r"hl\.monitor\s*\(\s*\{(.*?)\}\s*\)", re.S)
_KV_RE = re.compile(r'(\w+)\s*=\s*(?:"([^"]*)"|([^,\s}]+))')
_LUA_MODE_RE = re.compile(r"^(\d+)x(\d+)(?:@([\d.]+))?$")
_POS_RE = re.compile(r"^(-?\d+)x(-?\d+)$")
_COMMENT_RE = re.compile(r"^\s*--.*$", re.M)


def _lua_rule(name, pw, ph, refresh, x, y, scale, transform) -> str:
    return (
        f'hl.monitor({{ output = "{name}", mode = "{pw}x{ph}@{refresh:.3f}", '
        f'position = "{round(x)}x{round(y)}", scale = {scale:g}, transform = {transform} }})'
    )


def _read_rules() -> dict:
    """monitors.lua -> {name: {name, pw, ph, refresh, x, y, scale, transform}}"""
    try:
        with open(_RULES_OUT, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return {}

    text = _COMMENT_RE.sub("", text)
    out = {}
    for body in _RULE_RE.findall(text):
        kv = {}
        for m in _KV_RE.finditer(body):
            kv[m.group(1)] = m.group(2) if m.group(2) is not None else m.group(3)

        name = kv.get("output")
        mm = _LUA_MODE_RE.match(kv.get("mode", ""))
        if not name or not mm:               # preferred / disable / auto — пропускаем
            continue
        pm = _POS_RE.match(kv.get("position", "0x0"))
        try:
            out[name] = {
                "name": name,
                "pw": int(mm.group(1)),
                "ph": int(mm.group(2)),
                "refresh": float(mm.group(3)) if mm.group(3) else 0.0,
                "x": int(pm.group(1)) if pm else 0,
                "y": int(pm.group(2)) if pm else 0,
                "scale": float(kv.get("scale", 1)),
                "transform": int(kv.get("transform", 0)),
            }
        except ValueError:
            continue
    return out


def _write_rules(records: dict) -> bool:
    """records: {name: {name, pw, ph, refresh, x, y, scale, transform}}.

    Объединяется с уже лежащим в monitors.lua (правила отключённых мониторов
    не теряются). Пишет атомарно и только при изменении содержимого.
    Возвращает True, если файл изменился."""
    merged = _read_rules()
    merged.update(records)

    lines = [_HEADER]
    for name in sorted(merged):
        lines.append(_lua_rule(**merged[name]))
    text = "\n".join(lines) + "\n"

    try:
        with open(_RULES_OUT, "r", encoding="utf-8") as f:
            if f.read() == text:
                return False
    except OSError:
        pass

    os.makedirs(os.path.dirname(_RULES_OUT), exist_ok=True)
    tmp = _RULES_OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, _RULES_OUT)
    return True


def _record(m: Mon) -> dict:
    return {
        "name": m.name, "pw": m.pw, "ph": m.ph, "refresh": m.refresh,
        "x": round(m.x), "y": round(m.y),
        "scale": m.scale, "transform": m.transform,
    }


def _apply_monitor(m: Mon) -> None:
    """Сначала Lua-конфиг (`eval`), при отказе — классический `keyword monitor`."""
    lua = _lua_rule(m.name, m.pw, m.ph, m.refresh, m.x, m.y, m.scale, m.transform)
    reply = _request(("eval " + lua).encode()).decode(errors="replace").strip()
    if reply in ("ok", ""):
        return
    mode = f"{m.pw}x{m.ph}@{m.refresh:.3f}"
    pos = f"{round(m.x)}x{round(m.y)}"
    kw = f"keyword monitor {m.name},{mode},{pos},{m.scale:g},transform,{m.transform}"
    _request(kw.encode())


def _save_layout(mons: list[Mon]) -> None:
    """Пишет текущее состояние всех подключённых мониторов в monitors.lua;
    правила остальных не трогает."""
    _write_rules({m.name: _record(m) for m in mons})


def _restore_layout() -> int:
    """Применяет раскладку из monitors.lua; для неизвестных мониторов — лучший режим.

    Возвращает число мониторов, к которым была отправлена команда.
    Идемпотентна. Заодно держит monitors.lua в соответствии с раскладкой."""
    mons = _load_monitors()
    if not mons:
        return 0
    saved = _read_rules()
    sent = 0
    records = {}
    for m in mons:
        e = saved.get(m.name)
        if e is not None:
            x, y, pw, ph = e["x"], e["y"], e["pw"], e["ph"]
            rr, sc, tr = e["refresh"], round(e["scale"], 2), e["transform"]
            if m.modes and not any(
                (w, h) == (pw, ph) and abs(r - rr) < _REFRESH_TOL for w, h, r in m.modes
            ):
                pw, ph, rr = m.modes[0]          # сохранённый режим недоступен
        elif _AUTO_BEST_MODE and m.modes:
            pw, ph, rr = m.modes[0]              # макс. разрешение, затем макс. частота
            x, y, sc, tr = round(m.x), round(m.y), m.scale, m.transform
        else:
            continue

        records[m.name] = {
            "name": m.name, "pw": pw, "ph": ph, "refresh": rr,
            "x": x, "y": y, "scale": sc, "transform": tr,
        }

        if (round(m.x) == x and round(m.y) == y and (m.pw, m.ph) == (pw, ph)
                and abs(m.refresh - rr) < _REFRESH_TOL
                and abs(m.scale - sc) < 0.02 and m.transform == tr):
            continue
        m.x, m.y, m.pw, m.ph, m.refresh, m.scale, m.transform = x, y, pw, ph, rr, sc, tr
        m.recalc()
        _apply_monitor(m)
        sent += 1
    try:
        _write_rules(records)
    except OSError as e:
        print(f"[monitors] monitors.lua: {e}")
    return sent


# ── Выпадающий список настроек: WheelList + тонкий адаптер ───────────────────
def _find_button(widget: Gtk.Widget, name: str):
    """Рекурсивно ищет Gtk.Button с заданным именем среди потомков."""
    if isinstance(widget, Gtk.Button) and widget.get_name() == name:
        return widget
    if isinstance(widget, Gtk.Container):
        for child in widget.get_children():
            found = _find_button(child, name)
            if found is not None:
                return found
    return None


class _SettingDropdown(WheelList):
    """Resolution / Refresh rate / Scale / Rotation на базе WheelList
    (тот же список, что и выбор устройства в микшере).

    Элементы для WheelList — индексы строк; подписи берутся из своего списка.
    Снаружи интерфейс прежний: set_items / set_active / get_active / collapse;
    при выборе наружу уходит индекс выбранной строки."""

    def __init__(self, on_change, on_open=None):
        # атрибуты нужны lambda-ам, которые WheelList может вызвать уже
        # внутри своего __init__, поэтому задаём их до super().__init__
        self._sd_labels: list[str] = []
        self._sd_idx: int = -1
        self._sd_on_change = on_change
        self._sd_on_open = on_open

        super().__init__(
            items=lambda: list(range(len(self._sd_labels))),
            current=lambda: self._sd_idx if self._sd_idx >= 0 else None,
            on_select=lambda i: self._sd_select(i),
            text=lambda i: self._sd_labels[i] if 0 <= i < len(self._sd_labels) else "—",
            # в ключе есть подпись: при смене текста список обновится
            key=lambda i: (i, self._sd_labels[i] if 0 <= i < len(self._sd_labels) else ""),
            empty_text="—",
            empty_tooltip="No options",
            max_chars=_MAX_LABEL_CHARS,
            name="device-dropdown-wrap",
            button_name="mixer-ctrl-btn",
            label_name="device-dropdown-label",
            layer_name="device-wheel",
        )

        # при открытии этого списка закрываем остальные: ловим клик по кнопке
        btn = _find_button(self, "mixer-ctrl-btn")
        if btn is not None:
            btn.connect("clicked", lambda *_: self._sd_notify_open())

    # ── данные ───────────────────────────────────────────────────────────────
    def set_items(self, items: list[str], active: int = 0) -> None:
        self._sd_labels = list(items)
        self._sd_idx = active if 0 <= active < len(self._sd_labels) else -1
        self.refresh()

    def get_active(self) -> int:
        return self._sd_idx

    def set_active(self, idx: int) -> None:
        if 0 <= idx < len(self._sd_labels) and idx != self._sd_idx:
            self._sd_idx = idx
            self.refresh()

    def _sd_select(self, idx) -> None:
        if not isinstance(idx, int) or not (0 <= idx < len(self._sd_labels)):
            return
        changed = idx != self._sd_idx
        self._sd_idx = idx
        if changed and callable(self._sd_on_change):
            self._sd_on_change(idx)

    # ── открытие / закрытие ──────────────────────────────────────────────────
    def _sd_notify_open(self) -> None:
        if callable(self._sd_on_open):
            self._sd_on_open(self)

    def collapse(self) -> None:
        """Закрывает барабан (выбор применяется сразу, как при клике мимо)."""
        self._collapse()


# ── Панель настроек активного монитора (вертикальная, всегда видна) ──────────
class _SettingsPanel(Box):
    """Resolution, Refresh rate, Scale, Rotation — списки внутри оверлея панели.
    Ниже — статичный список Devices: сам девайс сверху, затем всё подключённое.

    Верхняя часть — Gtk.Stack с двумя страницами: «settings» (списки) и «game»
    (мини-игра из minigame.py). Пока камера стоит на выбранном мониторе, видны
    списки; стоит холсту сдвинуться, настройки уезжают влево, а справа
    выезжает игра. Список Devices от переключения не зависит.

    Список Devices всегда показывает минимум _DEVICES_VISIBLE строк (основное
    устройство и дополнительный монитор); если мониторов больше, список
    прокручивается колесом/касанием, но без полосы прокрутки.

    Ширина панели жёстко равна _PANEL_W: длинные имена устройств и мониторов
    обрезаются многоточием и никогда не расширяют панель."""

    def __init__(self, on_change, on_pick):
        super().__init__(
            name="monitor-settings",
            orientation="v",
            spacing=0,
            v_expand=True,
        )
        self.set_size_request(_PANEL_W, -1)
        self._on_change = on_change          # (mon)
        self._on_pick = on_pick              # (имя монитора) — выбор из списка Devices
        self._mon: Mon | None = None
        self._modes: list = []               # [(w, h, refresh)] включая текущий режим
        self._sizes: list = []               # [(w, h)] — содержимое списка Resolution
        self._rates: list = []               # [refresh] — содержимое списка Refresh rate
        self._scales: list = []              # [scale] — содержимое списка Scale
        self._dev_rows: list = []            # строки списка Devices (для сравнения)
        self._dev_entries: list[tuple[str, Gtk.Button]] = []

        self.res = _SettingDropdown(on_change=self._on_res, on_open=self._on_dd_open)
        self.hz = _SettingDropdown(on_change=self._on_hz, on_open=self._on_dd_open)
        self.scale = _SettingDropdown(on_change=self._on_scale, on_open=self._on_dd_open)
        self.rot = _SettingDropdown(on_change=self._on_rot, on_open=self._on_dd_open)
        self._dropdowns = (self.res, self.hz, self.scale, self.rot)

        # список устройств: без раскрытия, прокручивается без видимой полосы
        self._dev_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._dev_box.set_name("monitor-devices-list")

        self._dev_scroll = Gtk.ScrolledWindow()
        self._dev_scroll.set_name("monitor-devices-scroll")
        # EXTERNAL: прокрутка работает, а ползунок не рисуется
        self._dev_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.EXTERNAL)
        self._dev_scroll.set_shadow_type(Gtk.ShadowType.NONE)
        self._dev_scroll.set_min_content_height(_DEVICES_MIN_H)
        self._dev_scroll.set_hexpand(True)
        self._dev_scroll.set_vexpand(True)
        self._dev_scroll.add(self._dev_box)

        devices = Box(orientation="v", spacing=2, h_expand=True, v_expand=True)
        devices.pack_start(
            Gtk.Label(label="Devices", xalign=0.0, name="monitor-settings-label"),
            False, False, 0,
        )
        devices.pack_start(self._dev_scroll, True, True, 0)

        # страница «settings»: четыре выпадающих списка
        fields = Box(orientation="v", spacing=8, h_expand=True)
        fields.pack_start(self._field("Resolution", self.res), False, False, 0)
        fields.pack_start(self._field("Refresh rate", self.hz), False, False, 0)
        fields.pack_start(self._field("Scale", self.scale), False, False, 0)
        fields.pack_start(self._field("Rotation", self.rot), False, False, 0)

        # страница «game»: мини-игра (отдельный файл)
        self._game = Breakout()

        # settings добавлена первой → переход к game едет влево, обратно — вправо.
        # Стек гомогенный: высота — по самой высокой странице, Devices не прыгает.
        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self._stack.set_transition_duration(_STACK_MS)
        self._stack.set_homogeneous(True)
        self._stack.set_hexpand(True)
        self._stack.add_named(fields, "settings")
        self._stack.add_named(self._game, "game")

        base = Box(orientation="v", spacing=8, h_expand=True, v_expand=True)
        base.pack_start(self._stack, False, False, 0)
        base.pack_start(devices, True, True, 0)

        self._overlay = Gtk.Overlay()
        self._overlay.set_hexpand(True)
        self._overlay.set_vexpand(True)
        self._overlay.add(base)

        for dd in self._dropdowns:
            dd.attach(self._overlay)

        self.pack_start(self._overlay, True, True, 0)
        self._rebuild_devices()              # заглушка «No devices» до первой загрузки
        self.show_all()
        self._stack.set_visible_child_name("settings")
        self.set_sensitive(False)            # до появления первого монитора

        # CSS строк известен только у показанной панели — пересчитываем высоту списка
        self.connect("map", lambda *_: self._fit_devices_h())

    # ── жёсткая ширина: содержимое не может её изменить ──────────────────────
    def do_get_preferred_width(self):
        return _PANEL_W, _PANEL_W

    def do_get_preferred_width_for_height(self, _height):
        return _PANEL_W, _PANEL_W

    @staticmethod
    def _field(label, widget):
        box = Box(orientation="v", spacing=2)
        box.pack_start(
            Gtk.Label(label=label, xalign=0.0, name="monitor-settings-label"),
            False, False, 0,
        )
        box.pack_start(widget, False, False, 0)
        return box

    def _on_dd_open(self, active_dd: "_SettingDropdown") -> None:
        for dd in self._dropdowns:
            if dd is not active_dd:
                dd.collapse()

    def collapse_all(self) -> None:
        for dd in self._dropdowns:
            dd.collapse()

    def dispose(self) -> None:
        """Освобождает ресурсы выпадающих списков (сигналы, таймеры WheelList)."""
        self.collapse_all()
        for dd in self._dropdowns:
            try:
                dd.cleanup()
            except Exception as e:
                print(f"[monitors] dropdown cleanup: {e}")

    # ── настройки ⇄ мини-игра ────────────────────────────────────────────────
    def set_game(self, on: bool) -> None:
        """True — показать мини-игру (холст сдвинут с монитора), False — настройки."""
        name = "game" if on else "settings"
        if self._stack.get_visible_child_name() == name:
            return
        self.collapse_all()                  # раскрытые списки не должны висеть над игрой
        self._stack.set_visible_child_name(name)
        if on:
            self._game.on_show()
        else:
            self._game.on_hide()

    # ── список устройств ─────────────────────────────────────────────────────
    def set_devices(self, rows: list, active: str | None) -> None:
        """rows: [(name, icon, title, subtitle, tooltip)], первым — сам девайс.
        active: имя монитора в фокусе или None, если в фокусе никого нет
        (тогда все строки неактивны).

        Строки пересоздаются только при изменении содержимого; иначе обновляется
        лишь подсветка активной строки (клик не уничтожает собственную кнопку)."""
        rows = [tuple(r) for r in rows]
        if rows != self._dev_rows:
            self._dev_rows = rows
            self._rebuild_devices()
        self._sync_devices(active)

    def _sync_devices(self, active: str | None) -> None:
        for name, btn in self._dev_entries:
            btn.set_name(
                "monitor-device-row-active" if name == active
                else "monitor-device-row"
            )

    def _fit_devices_h(self) -> None:
        """Минимальная высота списка Devices — ровно на _DEVICES_VISIBLE строк
        (с промежутками и отступами списка из CSS). Если устройств меньше,
        недостающие строки считаются такими же по высоте, как последняя."""
        heights = [btn.get_preferred_height()[1] for _, btn in self._dev_entries]
        if not heights:
            self._dev_scroll.set_min_content_height(_DEVICES_MIN_H)
            return
        spacing = self._dev_box.get_spacing()
        total = self._dev_box.get_preferred_height()[1]
        pad = max(0, total - sum(heights) - spacing * (len(heights) - 1))

        vis = heights[:_DEVICES_VISIBLE]
        while len(vis) < _DEVICES_VISIBLE:
            vis.append(vis[-1])
        self._dev_scroll.set_min_content_height(
            sum(vis) + spacing * (len(vis) - 1) + pad
        )

    @staticmethod
    def _ellipsized(name: str, text: str) -> Gtk.Label:
        """Метка, которая не требует ширины под текст: длинное обрезается «…»."""
        lbl = Gtk.Label(label=text)
        lbl.set_name(name)
        lbl.set_xalign(0.0)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        lbl.set_width_chars(1)
        lbl.set_max_width_chars(1)
        lbl.set_hexpand(True)
        return lbl

    def _rebuild_devices(self) -> None:
        for child in self._dev_box.get_children():
            self._dev_box.remove(child)
            child.destroy()
        self._dev_entries = []

        if not self._dev_rows:
            lbl = Gtk.Label(label="No devices")
            lbl.set_name("monitor-devices-empty")
            lbl.set_xalign(0.5)
            self._dev_box.pack_start(lbl, False, False, 8)
            self._dev_box.show_all()
            self._fit_devices_h()
            return

        for name, icon, title, sub, tip in self._dev_rows:
            btn = Gtk.Button()
            btn.set_name("monitor-device-row")
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_can_focus(False)
            btn.set_hexpand(True)
            btn.set_tooltip_text(tip or None)

            inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

            icon_lbl = Gtk.Label(label=icon)
            icon_lbl.set_name("monitor-device-icon")
            icon_lbl.set_size_request(22, -1)
            icon_lbl.set_xalign(0.5)

            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            text.set_valign(Gtk.Align.CENTER)
            text.set_hexpand(True)
            text.pack_start(self._ellipsized("monitor-device-title", title), False, False, 0)
            if sub:
                text.pack_start(self._ellipsized("monitor-device-sub", sub), False, False, 0)

            inner.pack_start(icon_lbl, False, False, 0)
            inner.pack_start(text, True, True, 0)
            btn.add(inner)

            btn.connect("clicked", lambda _b, n=name: self._pick(n))
            self._dev_box.pack_start(btn, False, False, 0)
            self._dev_entries.append((name, btn))

        self._dev_box.show_all()
        self._fit_devices_h()

    def _pick(self, name: str) -> None:
        self.collapse_all()
        if callable(self._on_pick):
            self._on_pick(name)

    # ── данные ───────────────────────────────────────────────────────────────
    def set_monitor(self, m: Mon | None) -> None:
        if m is None or (self._mon is not None and m.name != self._mon.name):
            self.collapse_all()
        self._mon = m
        if m is None:
            self.set_sensitive(False)
            return
        self.set_sensitive(True)

        modes = list(m.modes)
        if not any((w, h) == (m.pw, m.ph) and abs(r - m.refresh) < _REFRESH_TOL
                   for w, h, r in modes):
            modes.append((m.pw, m.ph, m.refresh))       # текущего режима нет в списке
        modes.sort(key=lambda t: (-t[0] * t[1], -t[0], -t[2]))
        self._modes = modes

        self._fill_sizes(m.pw, m.ph)
        self._fill_rates(m.pw, m.ph, m.refresh)
        self._fill_scales(m.pw, m.ph, m.scale)

        rot_idx = m.transform if 0 <= m.transform < len(_TRANSFORMS) else 0
        self.rot.set_items(list(_TRANSFORMS), active=rot_idx)

    def _fill_sizes(self, w: int, h: int) -> None:
        """Заполняет Resolution уникальными разрешениями (от большего к меньшему)."""
        sizes = list(dict.fromkeys((mw, mh) for mw, mh, _ in self._modes))
        if (w, h) not in sizes:
            sizes.append((w, h))
        self._sizes = sizes
        idx = sizes.index((w, h))
        self.res.set_items([f"{sw}×{sh}" for sw, sh in sizes], active=idx)

    def _fill_rates(self, w: int, h: int, current: float) -> None:
        """Заполняет Refresh rate частотами, доступными для разрешения w×h.
        Выбирает ближайшую к current."""
        rates = sorted({r for mw, mh, r in self._modes if (mw, mh) == (w, h)}, reverse=True)
        if not rates:
            rates = [current]
        self._rates = rates
        idx = min(range(len(rates)), key=lambda i: abs(rates[i] - current))
        self.hz.set_items([f"{round(r, 2):g} Hz" for r in rates], active=idx)

    def _fill_scales(self, w: int, h: int, current: float) -> None:
        """Вычисляет доступные масштабы для разрешения w×h без хардкода."""
        scales = _compute_scales(w, h, current)
        self._scales = scales
        idx = min(range(len(scales)), key=lambda i: abs(scales[i] - current))
        self.scale.set_items([f"{round(s, 2):g}×" for s in scales], active=idx)

    def _commit_mode(self, w: int, h: int, r: float) -> None:
        m = self._mon
        if m is None:
            return
        o = m.orig
        if (w, h) == (o[2], o[3]) and abs(r - o[4]) < _REFRESH_EPS:
            w, h, r = o[2], o[3], o[4]           # исходный режим — без дрейфа частоты
        m.pw, m.ph, m.refresh = w, h, r
        m.recalc()
        self._on_change(m)

    # ── обработчики ──────────────────────────────────────────────────────────
    def _on_res(self, i: int) -> None:
        m = self._mon
        if m is None or not (0 <= i < len(self._sizes)):
            return
        w, h = self._sizes[i]
        # частоты и масштабы пересчитываются под новое разрешение
        self._fill_rates(w, h, m.refresh)
        self._fill_scales(w, h, m.scale)
        ri = self.hz.get_active()
        r = self._rates[ri] if 0 <= ri < len(self._rates) else m.refresh
        self._commit_mode(w, h, r)

    def _on_hz(self, i: int) -> None:
        m = self._mon
        if m is None or not (0 <= i < len(self._rates)):
            return
        self._commit_mode(m.pw, m.ph, self._rates[i])

    def _on_scale(self, i: int) -> None:
        m = self._mon
        if m is None or not (0 <= i < len(self._scales)):
            return
        m.scale = round(self._scales[i], 2)
        m.recalc()
        self._on_change(m)

    def _on_rot(self, i: int) -> None:
        m = self._mon
        if m is None or not (0 <= i < len(_TRANSFORMS)):
            return
        m.transform = i
        m.recalc()
        self._on_change(m)


# ── Контроллер ───────────────────────────────────────────────────────────────
class MonitorSettings:
    """Настройки мониторов: панель, Hyprland IPC, автоприменение, восстановление.

    MonitorSettings(canvas, on_select)
        canvas    — devices.DeviceCanvas (создаётся снаружи, размещается снаружи)
        on_select — колбэк: активный монитор изменился (или обновились его данные)
                    mon: .name, .model, .focused, .desc …

    Виджет для размещения снаружи:
        .panel — настройки активного монитора и список подключённых устройств

    Активный монитор есть всегда: сначала это устройство (сфокусированный
    монитор), дальше его меняет клик по иконке на холсте или по строке списка
    Devices — в обоих случаях камера холста ещё и переезжает на этот монитор.

    Фокус. Пока камера стоит на выбранном мониторе, его строка в Devices
    активна, а сверху видны списки настроек. Стоит сдвинуть холст (хоть на
    пиксель) — строка становится неактивной (активной нет ни у кого), а
    настройки уезжают влево, на их месте появляется мини-игра. Клик по иконке
    или по строке Devices возвращает камеру, фокус и настройки.

    Изменения применяются автоматически через _APPLY_DEBOUNCE_MS после
    последней правки и сохраняются в monitors.lua.
    """

    def __init__(self, canvas, on_select):
        self._on_select_ext = on_select
        self._destroyed = False
        self._stop = threading.Event()
        self._sock = None
        self._reload_id = 0
        self._restore_id = 0
        self._apply_id = 0
        self._verify_id = 0
        self._restoring = False
        self._expected: dict[str, tuple] = {}

        self.canvas = canvas
        self.panel = _SettingsPanel(
            on_change=self._on_panel_change,
            on_pick=self._on_panel_pick,
        )
        self.canvas.on_select = self._on_canvas_select
        self.canvas.on_focus = self._on_canvas_focus

        self.canvas.connect("map", self._on_map)

    # ── публичное API ────────────────────────────────────────────────────────
    def start(self) -> None:
        """Слушатель событий Hyprland и автовосстановление раскладки (при старте шелла).

        Данные мониторов подгружаются сразу, не дожидаясь показа вкладки."""
        self._load(force=True)
        threading.Thread(target=self._events_loop, daemon=True).start()
        self._restore_id = GLib.timeout_add(_RESTORE_DELAY_MS, self._start_restore)

    def cleanup(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self.panel.dispose()
        self._stop.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)   # будим блокирующее чтение потока
            except OSError:
                pass
        for attr in ("_reload_id", "_restore_id", "_apply_id", "_verify_id"):
            sid = getattr(self, attr, 0)
            if sid:
                GLib.source_remove(sid)
                setattr(self, attr, 0)
        self.canvas.stop()

    # ── выбор и фокус ────────────────────────────────────────────────────────
    def _sync_focus_ui(self) -> None:
        """Приводит панель в соответствие с выбором и фокусом камеры:
        строка Devices активна только у монитора в фокусе, а мини-игра
        показывается, когда холст сдвинут с выбранного монитора."""
        m = self.canvas.selected()
        focused = self.canvas.in_focus()
        self.panel.set_game(m is not None and not focused)
        self.panel.set_devices(
            _device_rows(self.canvas),
            m.name if (m is not None and focused) else None,
        )

    def _on_canvas_select(self, m) -> None:
        if self._destroyed:
            return
        self.panel.set_monitor(m)
        self._sync_focus_ui()
        if m is not None:
            self._on_select_ext(m)

    def _on_canvas_focus(self, _focused: bool) -> None:
        if self._destroyed:
            return
        self._sync_focus_ui()

    def _on_panel_pick(self, name: str) -> None:
        """Клик по строке списка Devices: монитор выбирается, камера холста
        плавно переезжает на него (фокус возвращается)."""
        if self._destroyed:
            return
        m = next((x for x in self.canvas.monitors() if x.name == name), None)
        if m is not None:
            self.canvas.focus(m)

    def _on_panel_change(self, m) -> None:
        self.canvas.touch(m, resolve=True)
        self._schedule_apply()

    # ── автовосстановление раскладки ─────────────────────────────────────────
    def _schedule_restore(self) -> bool:
        if self._destroyed:
            return False
        if self._restore_id:
            GLib.source_remove(self._restore_id)
        self._restore_id = GLib.timeout_add(_RESTORE_DEBOUNCE_MS, self._start_restore)
        return False

    def _start_restore(self) -> bool:
        self._restore_id = 0
        if self._destroyed:
            return False
        if self._restoring:
            self._restore_id = GLib.timeout_add(_RESTORE_DEBOUNCE_MS, self._start_restore)
            return False
        self._restoring = True
        threading.Thread(target=self._restore_worker, daemon=True).start()
        return False

    def _restore_worker(self) -> None:
        sent = -1
        try:
            sent = _restore_layout()
        except (OSError, ValueError, KeyError) as e:
            print(f"[monitors] restore: {e}")
        GLib.idle_add(self._restore_done, sent)

    def _restore_done(self, sent: int) -> bool:
        self._restoring = False
        if self._destroyed:
            return False
        if sent > 0:                              # ничего не отправлено — ничего не трогаем
            self._schedule_reload()
        return False

    # ── загрузка / события Hyprland ──────────────────────────────────────────
    def _on_map(self, *_):
        self._load(force=True)

    def _load(self, force: bool = False) -> bool:
        try:
            mons = _load_monitors()
        except (OSError, ValueError, KeyError):
            print("[monitors] нет связи с Hyprland IPC")
            return False
        self.canvas.update_monitors(mons, force)
        return True

    def _schedule_reload(self) -> bool:
        if self._destroyed:
            return False
        if self._reload_id:
            GLib.source_remove(self._reload_id)
        self._reload_id = GLib.timeout_add(_RELOAD_DEBOUNCE_MS, self._do_reload)
        return False

    def _do_reload(self) -> bool:
        self._reload_id = 0
        if self._destroyed:
            return False
        self._load()                              # мягко: выбор и камера не сбрасываются
        return False

    def _events_loop(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.connect(_sock_path(".socket2.sock"))
                    self._sock = s
                    if self._stop.is_set():
                        break
                    delay = 1.0
                    with s.makefile("rb") as stream:
                        for line in stream:
                            ev = line.partition(b">>")[0]
                            if ev in _RESTORE_EVENTS:
                                GLib.idle_add(self._schedule_restore)
                            elif ev in _RELOAD_EVENTS:
                                GLib.idle_add(self._schedule_reload)
            except (OSError, KeyError):
                pass
            finally:
                self._sock = None
            self._stop.wait(delay)
            delay = min(delay * 2.0, 30.0)

    # ── автоприменение ───────────────────────────────────────────────────────
    def _schedule_apply(self) -> None:
        """Откладывает применение: каждая новая правка сдвигает таймер."""
        if self._destroyed:
            return
        if self._apply_id:
            GLib.source_remove(self._apply_id)
        self._apply_id = GLib.timeout_add(_APPLY_DEBOUNCE_MS, self._auto_apply)

    def _auto_apply(self) -> bool:
        self._apply_id = 0
        if self._destroyed:
            return False
        if self._restoring:
            self._schedule_apply()               # идёт восстановление — подождать
            return False
        changes = self.canvas.changed()
        if not changes:
            return False
        self._expected = {m.name: m.state() for m in changes}
        try:
            for m in changes:
                _apply_monitor(m)
        except (OSError, KeyError) as e:
            print(f"[monitors] не удалось отправить команду в Hyprland: {e}")
            self._expected = {}
            return False
        if self._verify_id:
            GLib.source_remove(self._verify_id)
        self._verify_id = GLib.timeout_add(_VERIFY_MS, self._verify_apply)
        return False

    def _verify_apply(self) -> bool:
        self._verify_id = 0
        if self._destroyed:
            return False

        # Пока ждали, пользователь мог продолжить правки — не затираем их.
        states = self.canvas.states()
        if any(states.get(n) != want for n, want in self._expected.items()):
            self._expected = {}
            self._schedule_apply()
            return False

        if not self._load(force=True):           # жёстко: нужно реальное состояние Hyprland
            self._expected = {}
            return False
        actual = self.canvas.states()
        ok = all(
            n in actual and _same_state(want, actual[n])
            for n, want in self._expected.items()
        )
        self._expected = {}
        if not ok:
            print("[monitors] Hyprland принял не всё — показано текущее состояние")

        # Сохраняем то, что реально выставил Hyprland: оно же будет восстановлено при старте.
        try:
            _save_layout(self.canvas.monitors())
        except OSError as e:
            print(f"[monitors] save: {e}")
        return False