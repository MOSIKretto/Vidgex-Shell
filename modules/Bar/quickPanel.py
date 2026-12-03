from fabric.bluetooth import BluetoothClient
from fabric.widgets.box import Box
from fabric.widgets.label import Label
from fabric.widgets.revealer import Revealer
from fabric.widgets.scrolledwindow import ScrolledWindow
from fabric.widgets.stack import Stack

from gi.repository import GLib, Gtk

import services.Icons.icons as icons
from services.network import NetworkClient
from services.wayland import WaylandWindow as Window

from modules.Bar.QuickPanel.clock import Clock
from modules.Bar.QuickPanel.language import LanguageIndicator
from modules.Bar.QuickPanel.wifiTab import build_trigger_button, WifiTrigger, WifiTab
from modules.Bar.QuickPanel.batteryTab import BatteryTrigger, BatteryTab
from modules.Bar.QuickPanel.toolsTab import ToolsTab
from modules.Bar.QuickPanel.powerTab import PowerTab


def _smootherstep(t: float) -> float:
    return t * t * t * (t * (6.0 * t - 15.0) + 10.0)


class TriggerRow(Box):
    PLATE_CLASS = "trigger-plate"

    def __init__(self, duration_ms=350, **kwargs):
        self._dur = duration_ms * 1000
        self._cur = self._from = self._to = self._t0 = None
        self._tick = 0
        super().__init__(**kwargs)
        self.connect("draw", self._on_draw)

    def move_to(self, x, y, w, h, animate=True):
        self._go((x, y, w, h, self._to[4] if self._to else 1.0), animate)

    def appear_at(self, x, y, w, h, animate=True):
        self._go((x, y, w, h, 1.0), animate, snap=True)

    def disappear(self, animate=True):
        if self._to:
            self._go((*self._to[:4], 0.0), animate)

    def stop(self):
        if self._tick:
            self.remove_tick_callback(self._tick)
            self._tick = 0

    def _go(self, target, animate, snap=False):
        if self._cur is None:
            self._cur = [*target[:4], 0.0]
        if snap:
            self._cur[:4] = list(target[:4])
            self.queue_draw()
        if target == self._to:
            return
        self._to = target
        if not animate and self._tick:
            return
        if not animate or not Gtk.Settings.get_default().get_property("gtk-enable-animations") \
                or not self.get_mapped():
            self.stop()
            self._cur = list(target)
            self.queue_draw()
            return
        self._from, self._t0 = list(self._cur), None
        if not self._tick:
            self._tick = self.add_tick_callback(self._on_tick)

    def _on_tick(self, _w, clock):
        now = clock.get_frame_time()
        self._t0 = self._t0 or now
        t = (now - self._t0) / self._dur
        if t >= 1.0:
            self._cur, self._tick = list(self._to), 0
            self.queue_draw()
            return GLib.SOURCE_REMOVE
        e = _smootherstep(t)
        self._cur = [f + (b - f) * e for f, b in zip(self._from, self._to)]
        self.queue_draw()
        return GLib.SOURCE_CONTINUE

    def _paint(self, cr, x, y, w, h):
        ctx = self.get_style_context()
        ctx.save()
        ctx.add_class(self.PLATE_CLASS)
        Gtk.render_background(ctx, cr, x, y, w, h)
        Gtk.render_frame(ctx, cr, x, y, w, h)
        ctx.restore()

    def _on_draw(self, _w, cr):
        if self._cur is None:
            return False
        x, y, w, h, a = self._cur
        if a <= 0.001:
            return False
        cr.save()
        if a >= 0.999:
            self._paint(cr, x, y, w, h)
        else:
            cr.push_group()
            self._paint(cr, x, y, w, h)
            cr.pop_group_to_source()
            cr.paint_with_alpha(a)
            cr.restore()
        return False


class QuickPanel(Window):
    REVEALER_DURATION, CARD_HEIGHT = 200, 80
    TAB_TRANSITION_MS, TRIGGER_INDICATOR_MS = 480, 350
    CSS_STITCHED, WINDOW_NAME = "quick-panel-stitched", "quick-panel-window"
    TRIGGER_ACTIVE_CLASS = "trigger-active"
    LAYER_RULE_CMD = 'hyprctl keyword layerrule "noanim, {}"'

    def __init__(self, monitor=0, **kwargs):
        super().__init__(exclusivity="none", layer="top", monitor=monitor, keyboard_mode="none")
        self.set_name(self.WINDOW_NAME)
        self.anchor, self.margin = "top right", "0px 0px 0px 0px"
        self.set_app_paintable(True)
        self.set_visual(self.get_screen().get_rgba_visual())
        self._open, self._active = False, None
        self._tabs, self._triggers = {}, {}
        self._locked_w, self._bar_group = None, None
        self.network_client = NetworkClient()
        self.bluetooth_client = BluetoothClient()
        self._build_ui()
        self._build_tabs()
        self.show_all()
        GLib.spawn_command_line_async(self.LAYER_RULE_CMD.format(self.WINDOW_NAME))

    @staticmethod
    def _block_scroll(_w, _e):
        return True

    def _build_ui(self):
        self.stack = Stack(
            name="quick-panel-stack",
            transition_type="slide-left-right",
            h_expand=True,
            v_expand=True,
        )
        self.stack.set_hhomogeneous(False)
        self.stack.set_vhomogeneous(True)
        self.stack.set_interpolate_size(False)
        self.stack.set_transition_duration(self.TAB_TRANSITION_MS)
        self.scrolled = ScrolledWindow(
            name="quick-panel-scroll",
            min_content_size=(-1, self.CARD_HEIGHT),
            propagate_height=False,
            h_expand=True,
            v_expand=True,
            child=self.stack,
        )
        self.scrolled.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.EXTERNAL)
        self.scrolled.set_propagate_natural_width(False)
        self.scrolled.set_kinetic_scrolling(False)
        self.scrolled.connect("scroll-event", self._block_scroll)
        self.scrolled.get_vadjustment().connect("value-changed", self._pin_vscroll)
        self.card = Box(name="quick-panel-card", orientation="v", children=[self.scrolled])

        self.revealer = Revealer(
            name="quick-panel-revealer",
            transition_type="slide-left",
            transition_duration=self.REVEALER_DURATION,
            child_revealed=False,
            child=self.card,
        )
        self._keepalive = Box(name="quick-panel-keepalive", style="background: transparent;")
        self._keepalive.set_size_request(1, 1)
        self.add(Box(orientation="h", children=[self._keepalive, self.revealer]))

    @staticmethod
    def _pin_vscroll(adj):
        if adj.get_value() != 0:
            adj.set_value(0)

    def bind_width_to(self, widget):
        self._bar_group = widget
        widget.connect("size-allocate", self._sync_width)
        self._sync_width(widget)

    def _sync_width(self, widget, *_):
        w = widget.get_allocated_width()
        if w > 0 and w != self._locked_w:
            self._locked_w = w
            self.scrolled.set_min_content_width(w)

    def _set_stitched(self, on):
        for w in (self.card, self._bar_group):
            if w is None:
                continue
            ctx = w.get_style_context()
            (ctx.add_class if on else ctx.remove_class)(self.CSS_STITCHED)

    def _build_tabs(self):
        self._wifi_trigger = WifiTrigger(self.network_client)
        self._battery_trigger = BatteryTrigger()
        self.net_btn = self._wifi_trigger.button
        self.battery_btn = self._battery_trigger.button
        self.util_btn = build_trigger_button(Label(name="button-bar-label", markup=icons.photo))
        self.session_btn = build_trigger_button(Label(name="button-bar-label", markup=icons.shutdown))
        self.add_tab("net", WifiTab(self.network_client), self.net_btn)
        self.add_tab("battery", BatteryTab(self.bluetooth_client), self.battery_btn)
        self.add_tab("util", ToolsTab(self.close), self.util_btn)
        self.add_tab("session", PowerTab(self.close), self.session_btn)
        self._build_trigger_strip()

    def _build_trigger_strip(self):
        self.clock = Clock()
        self.language = LanguageIndicator()
        buttons = list(self._triggers.values())
        self._trigger_row = TriggerRow(
            duration_ms=self.TRIGGER_INDICATOR_MS,
            name="quick-trigger-row",
            orientation="h",
            spacing=4,
            v_align="fill",
            children=[self.clock, self.language, *buttons],
        )
        self.trigger_strip = self._trigger_row
        for btn in buttons:
            btn.connect_after("size-allocate", self._on_trigger_allocate)
        self._trigger_row.connect_after("size-allocate", self._on_trigger_allocate)
        self._trigger_row.show_all()

    def _trigger_rect(self, name):
        btn = self._triggers.get(name) if name else None
        if btn is None:
            return None
        w, h = btn.get_allocated_width(), btn.get_allocated_height()
        if w <= 1 or h <= 1:
            return None
        pos = btn.translate_coordinates(self._trigger_row, 0, 0)
        return None if pos is None else (*pos, w, h)

    def _on_trigger_allocate(self, *_):
        if self._active:
            rect = self._trigger_rect(self._active)
            if rect:
                self._trigger_row.move_to(*rect, animate=False)

    def add_tab(self, name, widget, trigger_button):
        self._tabs[name] = widget
        self.stack.add_named(widget, name)
        trigger_button.connect("clicked", self._on_trigger_clicked, name)
        self._triggers[name] = trigger_button

    def _on_trigger_clicked(self, _btn, name):
        if self._open and self._active == name:
            self.close()
        elif self._open:
            self._switch_tab(name)
        else:
            self.open(name)

    def open(self, name):
        self._open = True
        self._activate_tab(name)
        self.stack.set_visible_child_name(name)
        self.revealer.set_reveal_child(True)
        self._set_stitched(True)
        rect = self._trigger_rect(name)
        if rect:
            self._trigger_row.appear_at(*rect)

    def _switch_tab(self, name):
        if name == self._active:
            return
        self._deactivate_tab(self._active)
        self._activate_tab(name)
        self.stack.set_visible_child_name(name)
        rect = self._trigger_rect(name)
        if rect:
            self._trigger_row.move_to(*rect)

    def _activate_tab(self, name):
        self._active = name
        self._tabs[name].activate()
        self._triggers[name].get_style_context().add_class(self.TRIGGER_ACTIVE_CLASS)

    def _deactivate_tab(self, name):
        if name is None:
            return
        self._tabs[name].deactivate()
        self._triggers[name].get_style_context().remove_class(self.TRIGGER_ACTIVE_CLASS)

    def close(self):
        self._open = False
        self.revealer.set_reveal_child(False)
        self._set_stitched(False)
        self._deactivate_tab(self._active)
        self._active = None
        self._trigger_row.disappear()

    def is_open(self):
        return self._open

    def cleanup(self):
        self._deactivate_tab(self._active)
        self._active, self._open = None, False
        self._trigger_row.stop()
        self._wifi_trigger.cleanup()
        self._battery_trigger.cleanup()
        self.language.cleanup()
        self.clock.destroy()
        self.network_client.cleanup()