import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from fabric.widgets.box import Box
from fabric.widgets.label import Label


class _SlideStack(Gtk.Stack):
    """Две метки, между которыми прокручивается одна цифра часов."""

    def __init__(self, duration=480):
        super().__init__(transition_type=Gtk.StackTransitionType.NONE,
                         transition_duration=duration, homogeneous=True)
        self._lbls = (Label(v_align="center"), Label(v_align="center"))
        self._idx = 0
        for lbl in self._lbls:
            self.add(lbl)
        self.show_all()

    def set_text(self, text, transition=Gtk.StackTransitionType.NONE):
        self._idx ^= 1
        lbl = self._lbls[self._idx]
        lbl.set_label(text)
        self.set_transition_type(transition)
        self.set_visible_child(lbl)


class Clock(Box):
    """Часы HH:MM; таймер ставится на границу минуты и стоит, пока виджет скрыт."""

    def __init__(self):
        super().__init__(name="date-time", spacing=0, v_align="center")
        self.set_size_request(46, -1)
        d = tuple(_SlideStack() for _ in range(4))
        self._digits = d
        self.add(Box(h_align="center", h_expand=True, v_align="center", spacing=0,
                     children=[d[0], d[1], Label(label=":", v_align="center"), d[2], d[3]]))
        self._shown, self._tid = "", None
        self._refresh()
        self.connect("map", lambda _: self._tid is None and self._sync())
        self.connect("unmap", lambda _: self._cancel())
        self.connect("destroy", lambda _: self._cancel())
        self.show_all()

    def _refresh(self):
        now = GLib.DateTime.new_now_local()
        text = f"{now.get_hour():02d}{now.get_minute():02d}"
        old = self._shown
        if text != old:
            self._shown = text
            for i, ch in enumerate(text):
                if old and ch == old[i]:
                    continue
                if not old:
                    kind = Gtk.StackTransitionType.NONE
                elif ch > old[i]:
                    kind = Gtk.StackTransitionType.SLIDE_DOWN
                else:
                    kind = Gtk.StackTransitionType.SLIDE_UP
                self._digits[i].set_text(ch, kind)
        return now.get_second()

    def _sync(self):
        sec = self._refresh()
        self._tid = GLib.timeout_add_seconds(60 - sec, self._on_timer,
                                             priority=GLib.PRIORITY_DEFAULT_IDLE)

    def _on_timer(self):
        self._tid = None
        self._sync()
        return False

    def _cancel(self):
        if self._tid is not None:
            GLib.source_remove(self._tid)
            self._tid = None