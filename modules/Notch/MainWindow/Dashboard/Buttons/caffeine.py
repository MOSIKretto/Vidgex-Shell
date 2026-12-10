from pywayland.client import Display
from pywayland.protocol.idle_inhibit_unstable_v1 import ZwpIdleInhibitManagerV1
from pywayland.protocol.wayland import WlCompositor

from fabric.widgets.box import Box
from fabric.widgets.label import Label

import services.Icons.icons as icons
from services.widgets.timer import TimerSplitButton


class CaffeineInhibitor:
    __slots__ = ("display", "surface", "inhibit_manager", "inhibitor")

    def __init__(self):
        self.display = None
        self.surface = None
        self.inhibit_manager = None
        self.inhibitor = None

    def _on_global(self, wl_registry, id_num: int, iface_name: str, version: int) -> None:
        if iface_name == "wl_compositor":
            self.surface = wl_registry.bind(id_num, WlCompositor, version).create_surface()
        elif iface_name == "zwp_idle_inhibit_manager_v1":
            self.inhibit_manager = wl_registry.bind(id_num, ZwpIdleInhibitManagerV1, version)

    def enable(self) -> bool:
        if self.inhibitor is not None:
            return True

        display = Display()
        try:
            display.connect()
        except ValueError:
            return False
        self.display = display

        registry = display.get_registry()
        registry.dispatcher["global"] = self._on_global
        display.roundtrip()

        if self.surface is None or self.inhibit_manager is None:
            self.disable()
            return False

        self.inhibitor = self.inhibit_manager.create_inhibitor(self.surface)
        display.roundtrip()
        return True

    def disable(self) -> None:
        if self.inhibitor is not None:
            self.inhibitor.destroy()
        if self.display is not None:
            self.display.disconnect()
        self.display = self.surface = self.inhibit_manager = self.inhibitor = None

    def toggle(self) -> bool:
        if self.is_enabled:
            self.disable()
            return False
        return self.enable()

    @property
    def is_enabled(self) -> bool:
        return self.inhibitor is not None

    def shutdown(self) -> None:
        self.disable()

    def __enter__(self):
        self.enable()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.disable()


class Caffeine(TimerSplitButton):
    def __init__(self):
        self._caffeine = CaffeineInhibitor()
        super().__init__(
            name_prefix="caffeine",
            icon_markup=icons.coffee,
            title_widget=Box(
                orientation="v", h_align="start", v_align="center",
                children=(
                    Label(name="caffeine-label", label="Caffeine",
                          xalign=0, h_align="start", justification="left"),
                ),
            ),
            default_seconds=3600,
        )
        self.update_state()

    def _sync_active(self, active: bool) -> None:
        if active and not self._is_running:
            self.start_timer()
        elif not active and self._is_running:
            self.stop_timer()
        else:
            self._dis_ui(not active)

    def _on_status_click(self, *_):
        if self._caffeine.toggle():
            self.start_timer()
        else:
            self.stop_timer()

    def _on_timer_finished(self):
        self._caffeine.disable()

    def update_state(self, *_):
        self._sync_active(self._caffeine.is_enabled)
        return False

    def cleanup(self):
        if self._destroyed:
            return
        super().cleanup()
        self._caffeine.disable()