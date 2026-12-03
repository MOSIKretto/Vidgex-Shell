import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

from fabric.hyprland.widgets import HyprlandLanguage
from fabric.widgets.box import Box
from fabric.widgets.eventbox import EventBox
from fabric.widgets.label import Label


class LanguageIndicator(EventBox):
    """Индикатор раскладки: две буквы, обновляется по notify::label (без поллинга)."""

    def __init__(self):
        self._lbls = tuple(Label(name="lang-label", xalign=0.5, v_align="center") for _ in range(2))
        self._idx = 0
        self._last = ""
        self._stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT,
                                transition_duration=480, homogeneous=True)
        self._stack.set_size_request(32, -1)
        for lbl in self._lbls:
            self._stack.add(lbl)
        self._stack.show_all()
        super().__init__(v_align="center", child=Box(
            name="HyprlandLanguage-indicator", v_align="center", children=[self._stack]))
        self._lang = HyprlandLanguage()
        self._lang_id = self._lang.connect("notify::label", self._on_label)
        self._on_label()
        self.connect("destroy", lambda _: self.cleanup())

    def _on_label(self, *_):
        short = self._lang.get_label()[:2].upper()
        if short == self._last:
            return
        self._last = short
        self._idx ^= 1
        lbl = self._lbls[self._idx]
        lbl.set_label(short)
        self._stack.set_visible_child(lbl)

    def cleanup(self):
        if self._lang is None:
            return
        self._lang.disconnect(self._lang_id)
        self._lang = None