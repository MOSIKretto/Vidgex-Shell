import math
import random
import cairo

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk


__all__ = ["Breakout"]

_PALETTE = ("dim", "brick", "paddle", "ball", "hit", "bonus")


def _round_rect(cr, x, y, w, h, r) -> None:
    cr.new_sub_path()
    for ax, ay, a in ((x + w - r, y + r, -math.pi / 2), (x + w - r, y + h - r, 0.0),
                      (x + r, y + h - r, math.pi / 2), (x + r, y + r, math.pi)):
        cr.arc(ax, ay, r, a, a + math.pi / 2)
    cr.close_path()

def _circle(cr, x, y, r, color) -> None:
    cr.arc(x, y, r, 0, 2 * math.pi)
    cr.set_source_rgba(*color)
    cr.fill()


class Breakout(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_name("monitor-breakout")
        self.set_hexpand(True)
        self.set_vexpand(True)
        self._tick_id, self._last = 0, None
        self._cx = self._cy = 0.0
        self._s, self._h = 1.0, 200.0
        self._colors = None
        self._px = 100.0

        self._area = Gtk.DrawingArea()
        self._area.set_name("monitor-breakout-field")
        self._area.set_size_request(1, 250)
        self._area.set_hexpand(True)
        self._area.set_vexpand(True)
        self._area.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_PRESS_MASK)
        for sig, cb in (("draw", self._on_draw), ("size-allocate", self._update_geom),
                        ("style-updated", self._update_geom), ("motion-notify-event", self._on_pointer),
                        ("button-press-event", self._on_pointer), ("unmap", self._reset),
                        ("destroy", self._stop_tick)):
            self._area.connect(sig, cb)
        self.pack_start(self._area, True, True, 0)
        self._new_game()
        self.show_all()

    def on_show(self) -> None:
        self._reset()
        self._area.queue_draw()

    def on_hide(self) -> None:
        self._reset()

    def _reset(self, *_) -> None:
        self._stop_tick()
        self._new_game()

    def _update_geom(self, *_) -> None:
        self._colors = None
        w, h = self._area.get_allocated_width(), self._area.get_allocated_height()
        if w <= 1 or h <= 1:
            return
        ctx, st = self._area.get_style_context(), Gtk.StateFlags.NORMAL
        b, p = ctx.get_border(st), ctx.get_padding(st)
        self._cx, self._cy = b.left + p.left, b.top + p.top
        self._s = max(1.0, w - self._cx - b.right - p.right) / 200.0
        new_h = max(150.0, max(1.0, h - self._cy - b.bottom - p.bottom) / self._s)
        if abs(new_h - self._h) > 0.01:
            self._h = new_h
            if self._state == "ready":
                self._by = self._py() - 3.5

    def _py(self) -> float:
        return self._h - 12.0

    @staticmethod
    def _brick_y(b) -> float:
        return 8.0 + b[1] * 12.0 + b[2]

    def _clamp_px(self, x: float) -> None:
        half = 22.0 + (6.0 if self._cannon > 0 else 0.0)
        self._px = max(half, min(200.0 - half, x))

    def _new_game(self, lost: bool = False) -> None:
        self._bonuses, self._bullets, self._cannon, self._cannon_cd = [], [], 0.0, 0.0

        if lost:
            self._restock()
        else:
            self._dying = []
            self._bricks = [[4.0 + c * 24.5, float(r), 0.0, -1.0] for r in range(5) for c in range(8)]
            
        self._state, self._speed, self._vx, self._vy = "ready", 150.0, 0.0, 0.0
        self._bx, self._by = self._px, self._py() - 3.5

    def _restock(self) -> None:
        cols = {4.0 + c * 24.5: [] for c in range(8)}

        for b in self._bricks:
            cols[b[0]].append(b)
        self._bricks = []

        for x, old in cols.items():
            m = 5 - len(old)
            for i, b in enumerate(sorted(old, key=lambda b: b[1])):
                y = self._brick_y(b)
                b[1] = float(m + i)
                b[2] = y - (8.0 + b[1] * 12.0)
                if b[2] > -0.05:
                    b[2] = 0.0
                elif b[3] < 0:
                    b[3] = 0.0
                self._bricks.append(b)

            self._bricks += [[x, float(k), -(m * 12.0 + 8.0), 0.0] for k in range(m)]

    def _set_speed(self, new: float) -> None:
        new = min(new, 360.0)
        k = new / self._speed
        self._vx, self._vy, self._speed = self._vx * k, self._vy * k, new

    def _brick_at(self, x: float, y: float, r: float):
        for b in self._bricks:
            by = self._brick_y(b)
            if x + r > b[0] and x - r < b[0] + 20.5 and y + r > by and y - r < by + 8.0:
                return b
        return None

    def _break(self, brick) -> None:
        self._bricks.remove(brick)
        y = self._brick_y(brick)
        self._dying.append([brick[0], y, 0.0])
        if y + 8.0 > 0 and random.random() < 0.12:
            self._bonuses.append([brick[0] + 10.25, y + 4.0])
        self._refill()

    def _refill(self) -> None:
        while empty := set(range(5)) - {int(b[1]) for b in self._bricks}:
            row = max(empty)
            for b in self._bricks:
                if b[1] < row:
                    b[1] += 1
                    b[2] -= 12.0
            self._bricks += [[4.0 + c * 24.5, 0.0, -12.0, -1.0] for c in range(8)]

    def _settle(self, dt: float) -> None:
        k = math.exp(-14.0 * dt)

        for b in self._bricks:
            if not b[2]:
                continue
            if b[3] < 0:
                b[2] *= k
                if b[2] > -0.05:
                    b[2] = 0.0
            else:
                b[3] += 900.0 * dt
                b[2] += b[3] * dt
                if b[2] >= 0.0:
                    b[2], b[3] = 0.0, -1.0

    def _start_tick(self) -> None:
        if not self._tick_id:
            self._last = None
            self._tick_id = self._area.add_tick_callback(self._tick)

    def _stop_tick(self, *_) -> None:
        if self._tick_id:
            self._area.remove_tick_callback(self._tick_id)
            self._tick_id = 0

    def _tick(self, widget, clock) -> bool:
        t = clock.get_frame_time() / 1e6
        dt = 0.0 if self._last is None else min(t - self._last, 0.05)
        self._last = t
        self._dying = [[x, y, a + dt] for x, y, a in self._dying if a + dt < 0.4]
        self._settle(dt)

        if self._state == "running":
            self._set_speed(self._speed + dt)
            n = max(1, math.ceil(self._speed * dt / 2.0))
            for _ in range(n): 
                self._advance(dt / n)
                if self._state != "running":
                    break
            if self._state == "running":
                self._step_extras(dt)
        widget.queue_draw()

        if self._state != "running" and not self._dying and not any(b[2] for b in self._bricks):
            self._tick_id = 0
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _step_extras(self, dt: float) -> None:
        if self._cannon > 0:
            self._cannon = max(0.0, self._cannon - dt)
            self._clamp_px(self._px)
            self._cannon_cd -= dt
            if self._cannon_cd <= 0:
                self._cannon_cd = 0.14
                muzzle = self._py() - 3.0
                self._bullets += [[x, muzzle] for x in (self._px - 26.0, self._px + 26.0)]

        if self._bullets:
            n = max(1, math.ceil(360.0 * dt / 3.0))
            for _ in range(n):
                nxt = []
                for bl in self._bullets:
                    bl[1] -= 360.0 * dt / n
                    if bl[1] < -2.0:
                        continue
                    if (b := self._brick_at(bl[0], bl[1], 2.0)) is None:
                        nxt.append(bl)
                    else:
                        self._break(b)
                self._bullets = nxt

        keep = []

        for b in self._bonuses:
            b[1] += 70.0 * dt
            if self._on_paddle(b[0], b[1], 3.5):
                self._cannon, self._cannon_cd = 3.0, 0.0 
            elif b[1] - 3.5 <= self._h:
                keep.append(b)

        self._bonuses = keep

    def _on_paddle(self, x: float, y: float, r: float) -> bool:
        py = self._py()
        hw = (30.0 + 14.0 * max(0.0, min(1.0, (y - py) / 6.0))) / 2
        return py - r <= y <= py + 6.0 and abs(x - self._px) <= hw + r

    def _advance(self, h: float) -> None:
        r = 3.5
        self._bx += self._vx * h
        self._by += self._vy * h

        if self._bx < r:
            self._bx, self._vx = r, abs(self._vx)
        elif self._bx > 200.0 - r:
            self._bx, self._vx = 200.0 - r, -abs(self._vx)
        if self._by < r:
            self._by, self._vy = r, abs(self._vy)
        if self._vy > 0 and self._on_paddle(self._bx, self._by, r):
            ang = max(-1.0, min(1.0, (self._bx - self._px) / 15.0)) * math.radians(60)
            self._vx, self._vy = self._speed * math.sin(ang), -self._speed * math.cos(ang)
            self._by = self._py() - r

        self._hit_bricks()

        if self._by - r > self._h:
            self._new_game(lost=True)

    def _hit_bricks(self) -> None:
        r, bx, by = 3.5, self._bx, self._by
        for b in self._bricks:
            x, y = b[0], self._brick_y(b)
            dx, dy = bx - min(max(bx, x), x + 20.5), by - min(max(by, y), y + 8.0)

            if dx * dx + dy * dy >= r * r:
                continue

            if min(bx + r - x, x + 20.5 - (bx - r)) < min(by + r - y, y + 8.0 - (by - r)):
                s = -1.0 if bx < x + 10.25 else 1.0
                self._vx, self._bx = s * abs(self._vx), (x - r if s < 0 else x + 20.5 + r)
            else:
                s = -1.0 if by < y + 4.0 else 1.0
                self._vy, self._by = s * abs(self._vy), (y - r if s < 0 else y + 8.0 + r)

            self._break(b)
            self._set_speed(self._speed + 0.8)
            return

    def _on_pointer(self, _w, ev) -> bool:
        self._clamp_px((ev.x - self._cx) / self._s)

        if self._state == "ready":
            self._bx = self._px
            if ev.type != Gdk.EventType.MOTION_NOTIFY:
                ang = random.uniform(-math.radians(30), math.radians(30))
                self._vx, self._vy = self._speed * math.sin(ang), -self._speed * math.cos(ang)
                self._state, self._last = "running", None
                self._start_tick()

        self._area.queue_draw()
        return True

    def _on_draw(self, area, cr) -> bool:
        w, h, ctx = area.get_allocated_width(), area.get_allocated_height(), area.get_style_context()

        if self._colors is None:
            self._colors = {}
            for name in _PALETTE:
                ctx.save()
                ctx.add_class(f"bo-{name}")
                c = ctx.get_color(Gtk.StateFlags.NORMAL)
                ctx.restore()
                self._colors[name] = (c.red, c.green, c.blue, c.alpha)

        col = self._colors

        Gtk.render_background(ctx, cr, 0, 0, w, h)
        Gtk.render_frame(ctx, cr, 0, 0, w, h)
        cr.translate(self._cx, self._cy) 
        cr.scale(self._s, self._s)
        cr.rectangle(0, 0, 200.0, self._h)
        cr.clip()
        cr.set_source_rgba(*col["brick"])

        for b in self._bricks:
            _round_rect(cr, b[0], self._brick_y(b), 20.5, 8.0, 2)
        cr.fill()

        for x, y, age in self._dying: 
            p = age / 0.4
            c = [a + (z - a) * min(1.0, p / 0.5) for a, z in zip(col["brick"], col["hit"])]
            _round_rect(cr, x, y, 20.5, 8.0, 2)
            cr.set_source_rgba(c[0], c[1], c[2], c[3] * (1.0 - max(0.0, p - 0.5) / 0.5))
            cr.fill()

        for x, y in self._bonuses:
            _circle(cr, x, y, 3.5, col["bonus"])
        for x, y in self._bullets:
            _circle(cr, x, y, 2.0, col["ball"])

        py = self._py()

        if self._cannon > 0:
            cr.set_source_rgba(*col["paddle"])
            for x in (self._px - 26.0, self._px + 26.0):
                _round_rect(cr, x - 2.0, py - 3.0, 4.0, 9.0, 1)
            cr.fill()

        cr.save()
        cr.move_to(self._px - 21.0, py + 5.0)
        cr.line_to(self._px + 21.0, py + 5.0)
        cr.line_to(self._px + 14.0, py + 1.0)
        cr.line_to(self._px - 14.0, py + 1.0)
        cr.close_path()
        cr.set_source_rgba(*col["paddle"])
        cr.fill_preserve()
        cr.set_line_width(2.0)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()
        cr.restore()

        _circle(cr, self._bx, self._by, 3.5, col["ball"])

        if self._state == "ready":
            cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(13)
            ext = cr.text_extents("Click to start")
            cr.set_source_rgba(*col["dim"])
            cr.move_to(100.0 - (ext.width / 2 + ext.x_bearing), self._h * 0.62)
            cr.show_text("Click to start")
        return False