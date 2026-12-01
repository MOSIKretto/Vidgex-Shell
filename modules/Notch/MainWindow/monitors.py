import gi
gi.require_version("Gtk", "3.0")

from fabric.widgets.box import Box

from modules.Notch.MainWindow.Monitors.devices import DeviceCanvas
from modules.Notch.MainWindow.Monitors.settings import MonitorSettings
from modules.Notch.MainWindow.Monitors.wallpapers import WallpaperSelector


__all__ = ["Monitor"]


class Monitor(Box):
    def __init__(self, **kwargs):
        super().__init__(name="monitors", orientation="h", spacing=0, **kwargs)

        self._destroyed = False
        self._target = None          # (model, focused) — текущая цель обоев

        # Обои создаём до запуска редактора: start() сразу вызывает on_select,
        # и ему нужен готовый селектор.
        self.canvas = DeviceCanvas()
        self.editor = MonitorSettings(self.canvas, on_select=self._on_select)
        self._wall = WallpaperSelector()

        # Явная упаковка: Box.add() растягивал бы все три блока одинаково.
        self.pack_start(self.editor.panel, False, False, 0)
        self.pack_start(self.canvas, True, True, 0)
        self.pack_start(self._wall, False, False, 0)

        self.connect("destroy", lambda *_: self.cleanup())
        self.show_all()

        # При старте шелла (а не при открытии вкладки): сохранённая раскладка.
        self.editor.start()

    # ── выбор монитора: переключаем цель обоев ───────────────────────────────
    def _on_select(self, m) -> None:
        if self._destroyed or self._wall is None or m is None:
            return
        target = (m.model or None, bool(m.focused))
        if target == self._target:
            # обновились только данные того же монитора — листание не прерываем
            return
        self._target = target
        self._wall.set_target(target[0], primary=target[1])

    # ── жизненный цикл ───────────────────────────────────────────────────────
    def cleanup(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self.editor.cleanup()
        wall, self._wall = self._wall, None
        if wall is not None:
            wall.destroy()