from fabric.widgets.box import Box
from fabric.widgets.button import Button
from fabric.widgets.label import Label
from fabric.widgets.image import Image

import services.Icons.icons as icons
from services.network import (
    DISCONNECTED, WifiIconState, connected_ssid, short_ssid,
    subscribe as net_sub, unsubscribe as net_unsub, fmt_speed_short,
    strength_icon,
)


def build_trigger_button(icon_label: Label, *extra_widgets: Label) -> Button:
    children = [icon_label, *extra_widgets]
    wrapper = Box(
        name="button-bar-content",
        orientation="h", spacing=0,
        h_align="center", v_align="center",
        h_expand=False, v_expand=False,
        children=children,
    )
    return Button(name="button-bar", v_align="center", can_focus=False, child=wrapper)


class WifiTrigger:
    def __init__(self, client):
        self._client = client
        self._label = Label(name="button-bar-label", markup=icons.wifi_off)
        self.button = build_trigger_button(self._label)
        self._state = WifiIconState(client, on_icon=self._label.set_markup)
        self._state.start()

    def cleanup(self) -> None:
        self._state.stop()


class WifiTab(Box):
    def __init__(self, client, **kwargs):
        super().__init__(
            name="wifi-tab", orientation="v", spacing=0,
            h_align="fill", v_align="fill",
            h_expand=True, v_expand=True,
            **kwargs,
        )
        self._client = client

        # ── 1. Иконка уровня сигнала сети (БЕЗ изменений) ────────────
        self._icon = Image(
            name="wifi-tab-icon",
            icon_name="network-wireless-offline-symbolic",
            size=16,
        )

        # ── 2. Название сети (SSID) ──────────────────────────────────
        self._subtitle = Label(
            name="wifi-tab-ssid", label=DISCONNECTED, h_align="start",
            width_chars=15, max_width_chars=15, ellipsization="end",
        )

        # ── 3. Уровень сигнала и герцовка ────────────────────────────
        self._signal_lbl = Label(
            label="—", name="wifi-tab-signal", h_align="start",
            width_chars=14, max_width_chars=14, ellipsization="end",
        )

        # Сборка строки: [Иконка сигнала] [SSID] | [Сигнал GHz]
        row1 = Box(
            name="wifi-tab-row", orientation="h", spacing=8, h_align="center",
            children=[
                self._icon,
                self._subtitle,
                Box(name="wifi-tab-vdivider"),
                self._signal_lbl,
            ],
        )

        # ── 4. Блок скорости передачи данных ─────────────────────────
        self._dl_icon = Label(markup=icons.download, name="wifi-speed-icon")
        self._ul_icon = Label(markup=icons.upload, name="wifi-speed-icon")
        self._dl_lbl = Label(
            label="—", name="wifi-speed-val", h_align="start",
            width_chars=9, max_width_chars=9, ellipsization="end",
        )
        self._ul_lbl = Label(
            label="—", name="wifi-speed-val", h_align="start",
            width_chars=9, max_width_chars=9, ellipsization="end",
        )
        row2 = Box(
            name="wifi-tab-speed", orientation="h", spacing=12, h_align="center",
            children=[
                Box(orientation="h", spacing=4, children=[self._dl_icon, self._dl_lbl]),
                Box(orientation="h", spacing=4, children=[self._ul_icon, self._ul_lbl]),
            ],
        )

        self.add(Box(
            orientation="v", spacing=2,
            h_align="center", v_align="center",
            h_expand=True, v_expand=True,
            children=[row1, row2],
        ))

        self._state = WifiIconState(
            client, on_icon=lambda *_: None, on_subtitle=self._on_subtitle,
        )

    def _on_subtitle(self, text: str | None) -> None:
        self._subtitle.set_label(short_ssid(text) if text else DISCONNECTED)
        self._update_signal()

    def _update_signal(self):
        wifi = self._client.wifi_device
        if wifi and not wifi.enabled:
            self._icon.set_property("icon-name", "network-wireless-disabled-symbolic")
            self._signal_lbl.set_label("—")
        elif connected_ssid(wifi):
            self._icon.set_property("icon-name", strength_icon(wifi.strength))
            self._signal_lbl.set_label(f"{wifi.strength}% · {wifi.frequency / 1000:.1f}GHz")
        else:
            self._icon.set_property("icon-name", "network-wireless-offline-symbolic")
            self._signal_lbl.set_label("—")

    def _on_net_speed(self, dl: float, ul: float) -> None:
        self._dl_lbl.set_label(fmt_speed_short(dl))
        self._ul_lbl.set_label(fmt_speed_short(ul))

    def activate(self) -> None:
        self._state.start()
        net_sub(self)
        self._update_signal()

    def deactivate(self) -> None:
        self._state.stop()
        net_unsub(self)