import json
import math
import subprocess
import time


import gi
gi.require_version('Gst', '1.0')
gi.require_version('Gtk', '3.0')


import cairo
from gi.repository import Gst, GLib, Gtk


from modules.Notch.MainWindow.Dashboard.Controls.volume import Volume


_monitor_cache = {"name": None, "ts": 0.0}


def _detect_system_monitor():
    """Находит монитор вывода звука (Sink Monitor) через доступные утилиты."""
    try:
        sink = subprocess.check_output(
            ["pactl", "get-default-sink"], stderr=subprocess.DEVNULL, text=True, timeout=0.15
        ).strip()
        if sink and not sink.startswith("@"):
            return f"{sink}.monitor"
    except Exception:
        pass

    try:
        out = subprocess.check_output(["pactl", "info"], stderr=subprocess.DEVNULL, text=True, timeout=0.15)
        for line in out.splitlines():
            if "Default Sink:" in line:
                s = line.split(":", 1)[1].strip()
                if s and not s.startswith("@"):
                    return f"{s}.monitor"
    except Exception:
        pass

    try:
        out = subprocess.check_output(["pw-dump", "Node"], stderr=subprocess.DEVNULL, text=True, timeout=0.2)
        for n in json.loads(out):
            props = n.get("info", {}).get("props", {})
            if props.get("media.class") == "Audio/Sink":
                name = props.get("node.name")
                if name:
                    return f"{name}.monitor"
    except Exception:
        pass

    try:
        out = subprocess.check_output(["pactl", "list", "short", "sources"],
                                      stderr=subprocess.DEVNULL, text=True, timeout=0.15)
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].endswith(".monitor"):
                return parts[1]
    except Exception:
        pass

    return None


def _get_system_monitor():
    now = time.monotonic()
    if _monitor_cache["name"] is not None and now - _monitor_cache["ts"] < 30.0:
        return _monitor_cache["name"]
    name = _detect_system_monitor()
    _monitor_cache["name"], _monitor_cache["ts"] = name, now
    return name


def _read_wpctl_volume():
    try:
        out = subprocess.check_output(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"],
                                      stderr=subprocess.DEVNULL, text=True, timeout=0.1).strip()
        if "[MUTED]" in out:
            return 0.0
        for p in out.split()[1:]:
            try:
                return max(0.0, min(1.0, float(p)))
            except ValueError:
                continue
    except Exception:
        pass
    return 1.0


class _SystemVolumePoller:
    """Единый на весь процесс опрос системной громкости через wpctl."""
    _inst = None

    def __init__(self):
        self.value = _read_wpctl_volume()
        self._subs = []
        GLib.timeout_add(400, self._poll)

    @classmethod
    def instance(cls):
        if cls._inst is None:
            cls._inst = cls()
        return cls._inst

    def subscribe(self, cb):
        self._subs.append(cb)

    def unsubscribe(self, cb):
        try:
            self._subs.remove(cb)
        except ValueError:
            pass

    def _poll(self):
        self.value = _read_wpctl_volume()
        for cb in list(self._subs):
            try:
                cb()
            except Exception:
                pass
        return True


def _freq_for_u(u):
    if u <= 0.40:
        return 20.0 * (16.0 ** (u / 0.40))
    if u <= 0.60:
        return 320.0 * ((3500.0 / 320.0) ** ((u - 0.40) / 0.20))
    return 3500.0 * ((16500.0 / 3500.0) ** ((u - 0.60) / 0.40))


def _smooth_and_tilt(vals, n):
    out = [0.0] * n
    for i in range(n):
        prev = vals[i - 1] if i > 0 else vals[i]
        nxt = vals[i + 1] if i < n - 1 else vals[i]
        u = i / float(n - 1)
        out[i] = (vals[i] * 0.52 + (prev + nxt) * 0.24) * (1.0 + (u ** 1.3) * 2.2)
    return out


def _clamp01(x):
    return 0.0 if x < 0.0 else 1.0 if x > 1.0 else x


class _AdaptiveRange:
    """Нормирует значение в 0..1 относительно недавней истории трека.

    decay по умолчанию 0.001537 — это память трека ~13 секунд при 50 fps.
    """

    def __init__(self, min_span=0.10, decay=0.001537):
        self.min_span = min_span
        self.decay = decay
        self.lo = self.hi = None

    def __call__(self, x):
        if self.lo is None:
            self.lo, self.hi = x - self.min_span * 0.5, x + self.min_span * 0.5
        d = (self.hi - self.lo) * self.decay
        self.hi = max(x, self.hi - d)
        self.lo = min(x, self.lo + d)
        if self.hi - self.lo < self.min_span:
            mid = (self.hi + self.lo) * 0.5
            self.lo, self.hi = mid - self.min_span * 0.5, mid + self.min_span * 0.5
        return _clamp01((x - self.lo) / (self.hi - self.lo))


class _Dynamics:
    """Динамика песни. Все пороги и времена подстраиваются под сам трек.

    intensity — «дыхание» трека 0..1: громкость за ~1 удар относительно недавнего диапазона
    flash     — вкл/выкл: на ударе сразу 1.0, дальше затухает
    decay     — затухание вспышки за кадр, выведенное из темпа
    ioi       — средний интервал между ударами, кадров
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.intensity = 0.0
        self.flash = 0.0
        self.ioi = 25.0            # стартовое предположение: ~120 bpm
        self._update_decay()
        self._loud = None
        self._since = 0
        self._armed = True
        self._rng = _AdaptiveRange()                    # диапазон громкости трека
        self._low_rng = _AdaptiveRange(min_span=0.05)   # диапазон энергии низа спектра

    def _update_decay(self):
        # вспышка должна спасть до 10% за 70% интервала между ударами
        d = math.exp(math.log(0.1) / (0.7 * self.ioi))
        self.decay = min(0.95, max(0.80, d))

    def update(self, vals):
        """vals — значения полос 0..1 от низких частот к высоким, усреднённые по L/R."""
        n = len(vals)
        if n == 0:
            return
        ioi = self.ioi

        # интенсивность: громкость за ~1 удар относительно диапазона трека
        loud = sum(vals) / n
        if self._loud is None:
            self._loud = loud
        self._loud += (loud - self._loud) / ioi
        self.intensity += (self._rng(self._loud) - self.intensity) * (2.0 / ioi)

        # уровень энергии низа спектра в диапазоне самого трека (0..1)
        k = max(2, n // 2)
        e = sum(vals[:k]) / k
        level = self._low_rng(e) if e > 0.02 else 0.0

        # вспышка: включилась (уровень > 75% диапазона) → затухает.
        # Повторно включается только после спада ниже 50%
        self._since += 1
        if level < 0.5:
            self._armed = True
        if self._armed and level > 0.75 and self._since >= 8:
            self._armed = False
            self.flash = 1.0
            # темп: интервал между включениями
            if self._since <= 100:
                self.ioi = min(60.0, max(15.0, ioi + (self._since - ioi) * 0.2))
                self._update_decay()
            self._since = 0
        else:
            self.flash *= self.decay


class AudioSpectrum:
    """Индивидуальный анализатор спектра для каждого плеера.

    Число полос FFT (512) должно совпадать с _SPECTRUM_BANDS в player.py.
    """

    def __init__(self, player=None, bands=80):
        self.player = player
        self.bands = bands
        self._half = bands // 2
        self._raw_mags_l = [-80.0] * 512
        self._raw_mags_r = [-80.0] * 512
        self._peak = 0.35
        self._ceil = 0.8       # самое громкое место трека (медленно забывается)
        self._pipeline = None
        self.dyn = _Dynamics()

        nyquist = 22050.0
        self._band_centers = [
            _freq_for_u(i / float(self._half - 1)) / nyquist * (512 - 1)
            for i in range(self._half)
        ]

    def reset_dynamics(self):
        self._peak = 0.35
        self._ceil = 0.8
        self.dyn.reset()

    def is_local_player(self):
        return (hasattr(self.player, "_raw_mags_l")
                or getattr(self.player, "player_name", "") == "Library"
                or "local" in str(type(self.player)).lower())

    def is_playing(self):
        if not self.player:
            return False
        if getattr(self.player, '_dead', False) or getattr(self.player, 'is_dead', False):
            return False
        return str(getattr(self.player, 'playback_status', '')).strip().lower() == 'playing'

    def ensure_pipeline(self):
        if self.is_local_player():
            if self.is_playing():
                self._raw_mags_l = getattr(self.player, "_raw_mags_l", [-80.0] * 512)
                self._raw_mags_r = getattr(self.player, "_raw_mags_r", [-80.0] * 512)
            else:
                self._raw_mags_l = self._raw_mags_r = [-80.0] * 512
            return

        if not self.is_playing():
            self._stop_pipeline()
            self._raw_mags_l = self._raw_mags_r = [-80.0] * 512
            return

        if not self._pipeline:
            self._start_pipeline()

    def _start_pipeline(self):
        self._stop_pipeline()
        mon = _get_system_monitor()
        src_str = f'pulsesrc device="{mon}"' if mon else 'pulsesrc'
        pipe_str = (f'{src_str} ! audioconvert ! audioresample ! '
                    f'audio/x-raw,channels=2,rate=44100 ! '
                    f'spectrum bands=512 threshold=-80 interval=20000000 ! fakesink sync=false')
        try:
            pipe = Gst.parse_launch(pipe_str)
            bus = pipe.get_bus()
            bus.add_signal_watch()
            bus.connect("message::element", self._on_bus_message)
            bus.connect("message::error", self._on_bus_error)
            pipe.set_state(Gst.State.PLAYING)
            self._pipeline = pipe
        except Exception:
            self._pipeline = None

    def _stop_pipeline(self):
        if self._pipeline:
            self._pipeline.set_state(Gst.State.NULL)
            self._pipeline = None

    def _on_bus_error(self, _bus, _msg):
        self._stop_pipeline()

    def _on_bus_message(self, _bus, msg):
        st = msg.get_structure()
        if not (st and st.get_name() == "spectrum"):
            return
        raw = st.get_value("magnitude")
        if not raw:
            return
        try:
            if isinstance(raw[0], (int, float)):
                self._raw_mags_l = self._raw_mags_r = [float(x) for x in raw]
            else:
                self._raw_mags_l = [float(x) for x in raw[0]]
                self._raw_mags_r = [float(x) for x in raw[1]] if len(raw) > 1 else self._raw_mags_l
        except Exception:
            pass

    def _interpolate_mag(self, mags, bin_idx):
        if not mags:
            return 0.0
        idx0 = min(len(mags) - 1, int(bin_idx))
        idx1 = min(len(mags) - 1, idx0 + 1)
        frac = bin_idx - idx0
        v = mags[idx0] * (1.0 - frac) + mags[idx1] * frac
        return max(0.0, min(1.0, (v + 72.0) / 58.0))

    def get_spectrum(self):
        self.ensure_pipeline()
        if not self.is_playing():
            self.reset_dynamics()
            return [0.0] * self.bands

        left = [self._interpolate_mag(self._raw_mags_l, b) for b in self._band_centers]
        right = [self._interpolate_mag(self._raw_mags_r, b) for b in self._band_centers]

        # динамика считается по сырым (не нормированным) значениям
        self.dyn.update([(a + b) * 0.5 for a, b in zip(left, right)])

        bars_raw = _smooth_and_tilt(left, self._half) + _smooth_and_tilt(right, self._half)[::-1]

        # медленное автоусиление: тихие части остаются тихими.
        # Нижняя граница — доля от самого громкого места трека
        cur_max = max(bars_raw) if bars_raw else 0.0
        self._ceil = max(cur_max, self._ceil * (1.0 - 0.001537 * 0.25))
        self._peak += (cur_max - self._peak) * (0.25 if cur_max > self._peak else 0.001537)
        self._peak = max(0.25 * self._ceil, 0.05, self._peak)

        gain = 1.0 / self._peak
        return [max(0.0, min(1.0, v * gain)) for v in bars_raw]

    def cleanup(self):
        self._stop_pipeline()


class _WaveLines:
    """Несколько линий (6) с разной инерцией: передняя быстрая, дальние тянутся следом.
    На ударах линии расходятся, в тишине сходятся в одну плоскую линию внизу."""

    def __init__(self, n):
        self.n = n
        self.y = [[0.0] * n for _ in range(6)]

    def clear(self):
        self.y = [[0.0] * self.n for _ in range(6)]

    def push(self, bars, fall):
        # fall = 1 - decay: скорость спада берётся из темпа трека
        n = len(bars)
        if n != self.n:
            self.n = n
            self.y = [[0.0] * n for _ in range(6)]
        release = min(0.30, max(0.10, fall * 1.4))
        for k, line in enumerate(self.y):
            s = 0.55 ** k
            up = 0.8 * s + 0.05
            down = release * s
            for i, v in enumerate(bars):
                c = line[i]
                line[i] = c + (v - c) * (up if v > c else down)

    def fade(self):
        """Затухание без сигнала. Возвращает True, пока что-то ещё движется."""
        alive = False
        for line in self.y:
            for i in range(len(line)):
                v = max(0.0, line[i] * 0.88 - 0.008)
                line[i] = v
                if v > 0.001:
                    alive = True
        return alive

    def draw(self, cr, w, h, max_h, rgb, intensity, flash):
        n = self.n
        if n < 2 or w <= 0 or h <= 0:
            return

        flash *= 1.0
        quiet = 1.0 - 0.15 * (1.0 - intensity)
        base = h - 3.0
        amp = min(base, max_h * quiet * (1.0 + 0.10 * flash))
        lo = max(0.0, base - amp)

        mix = min(1.0, 0 + 0.35 * flash)
        r, g, b = (c + (1.0 - c) * mix for c in rgb)

        step = w / float(n - 1)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)

        for k in reversed(range(6)):              # дальние первыми
            front = 1.0 - k / 6.0                 # 1.0 у передней
            vis = 1.0 if k == 0 else 0.4 + 0.6 * intensity
            alpha = min(1.0, (0.25 + 0.75 * front ** 1.5) * quiet
                        * (1.0 + 0.35 * flash) * vis)
            if alpha < 0.003:
                continue
            cr.set_source_rgba(r, g, b, alpha)
            cr.set_line_width(3.0 * (0.6 + 0.4 * front) * (1.0 + 0.5 * flash))
            line = self.y[k]
            pts = [(i * step, base - min(1.0, line[i]) * amp) for i in range(n)]
            self._trace(cr, pts, lo, base)
            cr.stroke()

    @staticmethod
    def _trace(cr, pts, lo, hi):
        """Catmull-Rom → кубические Безье. Y контрольных точек зажат в [lo, hi]."""
        n = len(pts)
        cr.new_path()
        cr.move_to(*pts[0])

        def clamp(y):
            return lo if y < lo else hi if y > hi else y

        for i in range(n - 1):
            p0, p1 = pts[max(i - 1, 0)], pts[i]
            p2, p3 = pts[i + 1], pts[min(i + 2, n - 1)]
            cr.curve_to(p1[0] + (p2[0] - p0[0]) / 6, clamp(p1[1] + (p2[1] - p0[1]) / 6),
                        p2[0] - (p3[0] - p1[0]) / 6, clamp(p2[1] - (p3[1] - p1[1]) / 6),
                        p2[0], p2[1])


class Visualizer(Gtk.DrawingArea):
    """Фоновый визуализатор — несколько линий, привязанный к громкости и состоянию своего плеера.

    Оформление (цвет, фон) задаётся только в style.css через #music-visualizer.
    """

    def __init__(self, player=None, local_player=None, bands=80):
        super().__init__()
        self.player = player
        self.local_player = local_player
        self.bands = max(4, bands)
        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.FILL)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_size_request(-1, 200)
        self.set_name("music-visualizer")
        self.show()

        self.analyzer = AudioSpectrum(player=player, bands=self.bands)
        self._lines = _WaveLines(self.bands)
        self._int = 0.0     # интенсивность
        self._flash = 0.0   # вспышка

        self._active = False
        self._vol_target = self._vol_current = 1.0
        self._vol_svc = self._vol_sig_id = None
        self._poller = None
        self._timer_id = None   # должен существовать до _init_volume_tracker()

        self._init_volume_tracker()
        self.connect("draw", self._on_draw)

    # ── public ──────────────────────────────────────────────────────────────
    def set_active(self, active: bool):
        active = bool(active)
        if self._active == active:
            return
        self._active = active
        if active:
            self._ensure_timer()

    def is_source_playing(self):
        if not self.player:
            return False
        if getattr(self.player, '_dead', False) or getattr(self.player, 'is_dead', False):
            return False
        return str(getattr(self.player, 'playback_status', '')).strip().lower() == 'playing'

    # ── volume ──────────────────────────────────────────────────────────────
    def _init_volume_tracker(self):
        if Volume is not None:
            try:
                self._vol_svc = Volume.get_initial()
                self._vol_sig_id = self._vol_svc.connect("changed", self._on_vol_changed)
                self._update_volume()
                return
            except Exception:
                pass
        self._poller = _SystemVolumePoller.instance()
        self._poller.subscribe(self._on_vol_changed)
        self._update_volume()

    def _on_vol_changed(self, *_):
        self._update_volume()

    @staticmethod
    def _norm(v, default=1.0):
        if v is None:
            return default
        try:
            v = float(v)
            return max(0.0, min(1.0, v / 100.0 if v > 1.0 else v))
        except Exception:
            return default

    def _update_volume(self):
        p_vol = self._norm(getattr(self.player, "volume", None)) if self.player else 1.0
        if self._vol_svc:
            s_vol = 0.0 if getattr(self._vol_svc, "muted", False) \
                else self._norm(getattr(self._vol_svc, "volume", 100))
        elif self._poller:
            s_vol = self._poller.value
        else:
            s_vol = 1.0
        self._vol_target = max(0.0, min(1.0, p_vol * s_vol))
        if self._vol_target > 0.001 and self.is_source_playing():
            self._ensure_timer()

    def _ensure_timer(self):
        if self._timer_id is None:
            self._timer_id = GLib.timeout_add(20, self._tick)  # ~50 fps — не менять

    # ── animation ───────────────────────────────────────────────────────────
    def _decay_bars(self):
        has_energy = self._lines.fade()
        self._int *= 0.93
        self._flash *= 0.80
        return has_energy

    def _tick(self):
        self._vol_current += (self._vol_target - self._vol_current) * 0.25
        if abs(self._vol_current - self._vol_target) < 0.005:
            self._vol_current = self._vol_target

        playing = self.is_source_playing() and self._active

        if not playing or self._vol_current <= 0.001:
            has_energy = self._decay_bars()
            self.queue_draw()
            if not has_energy:
                self._lines.clear()
                self._int = self._flash = 0.0
                if self.analyzer:
                    self.analyzer.reset_dynamics()
                if self._vol_target <= 0.001 or not playing:
                    self._timer_id = None
                    return False
            return True

        targets = self.analyzer.get_spectrum()
        d = self.analyzer.dyn

        # скорость спада линий выводится из темпа трека
        self._lines.push(targets, 1.0 - d.decay)

        self._int = d.intensity
        self._flash = d.flash

        self.queue_draw()
        return True

    # ── drawing ─────────────────────────────────────────────────────────────
    def _on_draw(self, _widget, cr):
        if not self.get_visible() or not self.get_window() or self._vol_current <= 0.001:
            return False
        alloc = self.get_allocation()
        w, h = alloc.width, alloc.height
        if w <= 0 or h <= 0:
            return False

        max_h = h * self._vol_current * 0.95
        if max_h < 1.0:
            return False

        # цвет берётся из CSS: @primary, иначе свойство `color` у #music-visualizer
        ctx = self.get_style_context()
        ok, primary = ctx.lookup_color("primary")
        if ok and primary:
            rgb = (primary.red, primary.green, primary.blue)
        else:
            c = ctx.get_color(Gtk.StateFlags.NORMAL)
            rgb = (c.red, c.green, c.blue)

        self._lines.draw(cr, w, h, max_h, rgb, self._int, self._flash)
        return False

    # ── cleanup ─────────────────────────────────────────────────────────────
    def cleanup(self):
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
        if self._poller:
            self._poller.unsubscribe(self._on_vol_changed)
            self._poller = None
        if self._vol_svc and self._vol_sig_id:
            try:
                self._vol_svc.disconnect(self._vol_sig_id)
            except Exception:
                pass
        self._vol_svc = None
        if self.analyzer:
            self.analyzer.cleanup()
            self.analyzer = None