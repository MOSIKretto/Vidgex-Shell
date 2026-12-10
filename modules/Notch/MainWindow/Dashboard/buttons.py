from types import SimpleNamespace

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from fabric.widgets.box import Box
from fabric.widgets.button import Button
from fabric.widgets.label import Label

from modules.Notch.MainWindow.Dashboard.Buttons.network import Network
from modules.Notch.MainWindow.Dashboard.Buttons.bluetooth import Bluetooth
from modules.Notch.MainWindow.Dashboard.Buttons.nightMode import NightMode
from modules.Notch.MainWindow.Dashboard.Buttons.caffeine import Caffeine
from modules.Notch.MainWindow.Dashboard.Buttons.workTime import WorkTime


class Buttons(Gtk.Grid):
    def __init__(self, dashboard):
        super().__init__()
        self.set_column_homogeneous(True)
        self.set_hexpand(True)
        self.set_column_spacing(4)

        self.dashboard = dashboard
        self._sources = []

        network = Network(self)
        bluetooth = Bluetooth(self)
        self.network_client = network.client
        self.bluetooth_client = bluetooth.client

        self.network_button = self._status_button(network)
        self.bluetooth_button = self._status_button(bluetooth)
        self.night_mode = NightMode()
        self.caffeine = Caffeine()
        self.work_time = WorkTime()

        self.attach(self.network_button, 0, 0, 1, 1)
        self.attach(self.bluetooth_button, 1, 0, 1, 1)
        self.attach(self.night_mode, 2, 0, 1, 1)
        self.attach(self.caffeine, 3, 0, 1, 1)
        self.attach(self.work_time, 4, 0, 1, 1)

    def _status_button(self, source):
        p = source.PREFIX

        icon = Label(name=f"{p}-icon", markup=source.ICON)
        title_label = Label(name=f"{p}-label", label=source.TITLE, h_align="start")
        subtitle = Label(
            name=f"{p}-ssid", label="", h_align="start", ellipsization="end"
        )
        revealer = Gtk.Revealer(
            transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
            transition_duration=200,
            reveal_child=False,
        )
        revealer.add(subtitle)

        status_button = Button(
            name=f"{p}-status-button",
            h_expand=True,
            h_align="fill",
            child=Box(
                orientation="h",
                spacing=8,
                children=(
                    icon,
                    Box(
                        orientation="v",
                        v_align="center",
                        children=(title_label, revealer),
                    ),
                ),
            ),
            on_clicked=lambda *_: source.toggle(),
        )

        menu_label = Label(name=f"{p}-menu-label", markup=source.MENU_ICON)
        menu_button = Button(
            name=f"{p}-menu-button",
            child=menu_label,
            on_clicked=lambda *_: source.open_menu(),
        )

        box = Box(
            name=f"{p}-button",
            orientation="h",
            h_expand=True,
            h_align="fill",
            children=(status_button, menu_button),
        )

        handle = SimpleNamespace(
            flush_id=0,
            sw=(box, icon, title_label, subtitle, status_button, menu_button, menu_label),
            set_icon=icon.set_markup,
        )

        def show_subtitle(text):
            subtitle.set_text(text)
            revealer.set_reveal_child(True)

        def hide_subtitle():
            revealer.set_reveal_child(False)

        def flush():
            handle.flush_id = 0
            source.update_state()
            return False

        def schedule(*_):
            if handle.flush_id:
                return
            handle.flush_id = GLib.timeout_add(100, flush)

        handle.show_subtitle = show_subtitle
        handle.hide_subtitle = hide_subtitle
        handle.schedule = schedule

        self._sources.append((source, handle))
        source.bind(handle)
        return box

    def cleanup(self):
        for source, handle in self._sources:
            if handle.flush_id:
                GLib.source_remove(handle.flush_id)
                handle.flush_id = 0
            source.cleanup()
        self._sources.clear()

        for child in (self.night_mode, self.caffeine, self.work_time):
            child.cleanup()