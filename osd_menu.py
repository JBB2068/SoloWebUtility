# -*- coding: utf-8 -*-
"""
HDMI settings menu on the controller's HDMI output (stock Solo / SoloLink), from Solo-NG.

Solo-NG's on-screen menu (openipc-artoo bin/menu.py, docs/hdmi-menu.md) for the stock
Solo: it runs here in the utility on the Solo, and the controller keeps its stock programs.

  Input   - controller buttons: the stock stm32 daemon's button events, TCP 10.1.1.1:5016
            (a second client next to the stock app), 12 bytes <u64 ts><u8 id><u8 event><u16 mask>
          - right stick: RC_CHANNELS (65) / RC_CHANNELS_RAW (35) from the Cube on the utility's
            telemetry link (cockpit_mgr). While the menu is open the Cube is asked for
            RC_CHANNELS at 20 Hz (MAV_CMD_SET_MESSAGE_INTERVAL); on close back to its default.
  Drawing - hdmi_osd 0.8+ on the controller: the page as "MENU" text to UDP 10.1.1.1:14591
            (menu_feed in hdmi_osd.c), on every change and once a second while open.
  Writes  - OSD look: controller_mgr.hdmi_osd_set (the overlay's settings.conf, at once)
          - ArduPilot parameters: param_mgr (MAVFTP / PARAM_VALUE read, PARAM_SET with echo check)

  Preset 1 long hold (~3 s)   open / close, only while the vehicle is disarmed
  right stick up / down       move between rows (held: repeats)
  right stick left / right    change the value (on a page or action row: right = open, left = back)
  A click                     open a page, run an action, next value
  B click                     back; on the first page: close (unsaved changes: the first B warns)

With the Solo-NG package on the controller, its own menu (same button, more pages) opens instead:
this one asks first (controller_has_menu) and stays closed.

Safety: the menu only opens while the vehicle is known to be disarmed and closes at once when
it arms, on Fly or Home, or after MENU_IDLE_S without input. With the vehicle disarmed the
right stick does nothing on the stock Solo, and A / B / presets keep their stock meaning
(the stock app ignores shots on the ground). Parameters are never written while armed.
Python 2.7 (the Solo) and 3 (tests).
"""
import socket
import struct
import threading
import time

CONTROLLER_IP = "10.1.1.1"
BUTTON_PORT = 5016
OSD_EXTRAS_PORT = 14591
CTRL_MENU_PORT = 14674    # Solo-NG on the controller: "menu?" -> "menu own" when it has its own menu

VISIBLE = 9               # rows on screen (hdmi_osd draws up to 11)
STICK_ON = 330            # us from centre: a stick "press"
STICK_OFF = 180           # back below this: released
REPEAT_FIRST = 0.45       # s held before auto-repeat
REPEAT_EVERY = 0.16
STICK_STALE = 0.6         # s: an RC_CHANNELS older than this is not used
MENU_IDLE_S = 120
OPEN_WAIT_S = 4.0         # s to wait for a heartbeat when the telemetry link was idle
RC_INTERVAL_US = 50000    # RC_CHANNELS at 20 Hz while open
INVERT_Y = False          # stick forward = lower pitch PWM (ArduPilot RC2)

BTN_FLY, BTN_RTL, BTN_PAUSE, BTN_A, BTN_B, BTN_PRESET1 = 1, 2, 3, 4, 5, 6
EV_PRESS, EV_CLICK_RELEASE, EV_LONG_HOLD = 0, 2, 5
MENU_BUTTON = BTN_PRESET1

DEG = u"°"


def log(msg):
    try:
        print("[osd_menu] %s" % msg)
    except Exception:
        pass


# ------------------------------------------------------------------ menu model (from Solo-NG)

class Choice(object):
    """A setting with a fixed list of values. where "osd": the overlay's settings, written at once."""

    def __init__(self, key, label, options, where="osd"):
        self.key, self.label, self.options, self.where = key, label, options, where

    def names(self):
        return [o[0] for o in self.options]

    def show(self, v):
        for val, name in self.options:
            if val == v:
                return name
        return v if v not in (None, "") else "--"


class Action(object):
    def __init__(self, label, fn, value=""):
        self.label, self.fn, self.value = label, fn, value


class Page(object):
    def __init__(self, label, title=None):
        self.label, self.title = label, title or label


class Info(object):
    def __init__(self, label, fn):
        self.label, self.fn = label, fn


class Param(object):
    """An ArduPilot parameter. Numbers change by step within lo..hi (or cycle through options);
    show() turns the value into text. alias = (old name, scale): ArduCopter 4.7 renamed some
    parameters and moved them to SI units; on an older vehicle the old name is used with
    old value = value * scale (param_mgr.PARAM_ALIASES_PRE_4_7)."""

    def __init__(self, name, label=None, step=1, lo=None, hi=None, show=None, options=None, ro=False,
                 alias=None):
        self.name, self.label = name, label or name
        self.step, self.lo, self.hi, self.fmt, self.options, self.ro = step, lo, hi, show, options, ro
        self.alias = alias

    def show(self, v):
        if v is None:
            return "--"
        if self.options:
            for val, name in self.options:
                if abs(val - v) < 1e-6:
                    return name
        if self.fmt:
            return self.fmt(v)
        return fmt_num(v)

    def stepped(self, v, d):
        if self.options:
            vals = [o[0] for o in self.options]
            i = min(range(len(vals)), key=lambda k: abs(vals[k] - v))
            return vals[(i + d) % len(vals)]
        step = self.step or auto_step(v)
        nv = round((v + d * step) / step) * step
        if self.lo is not None:
            nv = max(self.lo, nv)
        if self.hi is not None:
            nv = min(self.hi, nv)
        return nv


def fmt_num(v):
    if abs(v - round(v)) < 1e-6:
        return "%d" % round(v)
    return ("%.3f" % v).rstrip("0").rstrip(".")


def auto_step(v):
    """Step for a parameter we know nothing about: about 1/10 of its size, 1-2-5."""
    a = abs(v)
    if a < 1e-9:
        return 0.1
    e = 10 ** int(("%e" % a).split("e")[1])
    for m in (0.1, 0.2, 0.5, 1):
        if e * m * 10 >= a * 0.999:
            return e * m
    return e


ACT_THR = [(0, "Off"), (1, "RTL"), (2, "Continue mission"), (3, "Land"), (4, "SmartRTL or RTL"),
           (5, "SmartRTL or Land"), (6, "Auto land or RTL"), (7, "Brake or Land")]
ACT_BATT = [(0, "None"), (1, "Land"), (2, "RTL"), (3, "SmartRTL or RTL"), (4, "SmartRTL or Land"),
            (5, "Terminate")]
OFF_ON = [(0, "Off"), (1, "On")]


def ms(v):
    return "%.1f m/s" % v


# The common ones, with friendly steps; "All parameters" has the rest. Names are ArduCopter
# 4.7's, with the pre-4.7 name as alias where it was renamed (as Solo-NG's menu).
PARAMS = [
    Param("RTL_ALT_M", "RTL altitude", 1, 0, 300, lambda v: "%d m" % round(v), alias=("RTL_ALT", 100.0)),
    Param("RTL_LOIT_TIME", "RTL hover before land", 1000, 0, 60000, lambda v: "%d s" % (v // 1000)),
    Param("LAND_SPD_MS", "Land speed (final)", 0.05, 0.3, 2, lambda v: "%.2f m/s" % v,
          alias=("LAND_SPEED", 100.0)),
    Param("WP_SPD", "Auto / RTL speed", 0.5, 0.5, 20, ms, alias=("WPNAV_SPEED", 100.0)),
    Param("LOIT_SPEED_MS", "Loiter speed", 0.5, 0.5, 20, ms, alias=("LOIT_SPEED", 100.0)),
    Param("PILOT_SPD_UP", "Climb rate", 0.25, 0.5, 5, ms, alias=("PILOT_SPEED_UP", 100.0)),
    Param("PILOT_SPD_DN", "Descent rate (0 = climb)", 0.25, 0, 5, ms, alias=("PILOT_SPEED_DN", 100.0)),
    Param("ATC_ANGLE_MAX", "Max lean angle", 5, 10, 80, lambda v: "%d%s" % (round(v), DEG),
          alias=("ANGLE_MAX", 100.0)),
    Param("FENCE_ENABLE", "Fence", options=OFF_ON),
    Param("FENCE_ALT_MAX", "Fence altitude", 10, 10, 1000, lambda v: "%d m" % v),
    Param("FENCE_RADIUS", "Fence radius", 25, 30, 10000, lambda v: "%d m" % v),
    Param("FS_THR_ENABLE", "Radio loss action", options=ACT_THR),
    Param("BATT_LOW_VOLT", "Battery low voltage", 0.1, 0, 30, lambda v: "%.1f V" % v),
    Param("BATT_FS_LOW_ACT", "Battery low action", options=ACT_BATT),
]

# OSD look: the overlay's own settings (controller_mgr OSD_* names and values)
OSD_ROWS = [
    Choice("units", "Units", [("metric", "Metric"), ("imperial", "Imperial")]),
    Choice("dist_unit", "Distance", [("auto", "From units"), ("m", "m"), ("ft", "ft")]),
    Choice("speed_unit", "Speed", [("auto", "From units"), ("ms", "m/s"), ("kmh", "km/h"),
                                   ("mph", "mph"), ("kn", "kn")]),
    Choice("temp_unit", "Temperature", [("auto", "From units"), ("c", DEG + "C"), ("f", DEG + "F")]),
    Choice("size", "Text size", [("small", "Small"), ("medium", "Medium"), ("large", "Large")]),
    Choice("panels", "Panels", [("dark", "Dark"), ("grey", "Grey"), ("blue", "Blue"),
                                ("none", "None (text only)")]),
    Choice("opacity", "Opacity", [(p, "%d %%" % p) for p in range(10, 101, 5)]),
    Choice("cpu_temp", "Solo CPU panel", [(True, "On"), (False, "Off")]),
    Choice("messages", "Messages bar", [(True, "On"), (False, "Off")]),
]


def build_pages():
    """{page id: (title, [items])}"""
    pages = {}
    pages["main"] = ("Solo settings", [
        Page("osd", "OSD look"),
        Page("params", "ArduPilot parameters"),
        Page("status", "Status"),
        Action("Close", "close")])
    pages["osd"] = ("OSD look", list(OSD_ROWS) + [Action("Hide OSD", "osd_off", "hold Preset 1 to show")])
    pages["params"] = ("ArduPilot parameters", list(PARAMS) + [
        Page("params_all", "All parameters"),
        Action("Save to vehicle", "save")])
    pages["status"] = ("Status", [
        Info("Vehicle", lambda m: m.src.vehicle_text()),
        Info("Battery", lambda m: m.src.battery_text()),
        Info("GPS", lambda m: m.src.gps_text()),
        Info("Solo CPU", lambda m: m.src.cpu_text()),
        Info("Telemetry", lambda m: m.src.link_text()),
        Info("Sticks", lambda m: m.src.stick_text()),
        Info("Parameters", lambda m: m.param_progress())])
    return pages


class Menu(object):
    """The pages, the selection and what is staged. Slow work (SSH to the controller, the
    parameter link) goes to the runner as jobs: run(kind, arg) starts it in a thread and
    the result comes back through done(kind, ok, result)."""

    def __init__(self, src, runner):
        self.src = src            # vehicle state (see VehicleSource)
        self.runner = runner      # fn(kind, arg): start a background job
        self.pages = build_pages()
        self.is_open = False
        self.page = "main"
        self.stack = []
        self.sel = 0
        self.top = 0
        self.staged = {}          # parameter name -> value not saved yet (this page)
        self.warned = False
        self.status = ("", "")
        self.status_t = 0.0
        self.osd = None           # the overlay's settings as last read (None = not yet)
        self.params = {}          # name -> value (from param_mgr)
        self.params_t = 0.0       # when the table was read
        self.busy = ""            # the job running: "", "osd_get", "osd_set", "fetch", "save"
        self.dyn = {}             # generated pages: "params_all", "pg:<PREFIX>"
        self.want_close = False

    # -- values
    def value(self, it):
        if isinstance(it, Param):
            name, scale = self.pname(it)
            v = self.staged[name] if name in self.staged else self.params.get(name)
            return None if v is None else v / scale
        if it.where == "osd":
            return None if self.osd is None else self.osd.get(it.key)
        return None

    def page_def(self, page):
        if page in self.pages:
            return self.pages[page]
        if page not in self.dyn:
            self.dyn[page] = self.make_param_page(page)
        return self.dyn[page]

    def items(self):
        return self.page_def(self.page)[1]

    def make_param_page(self, page):
        if page == "params_all":
            groups = {}
            for n in self.params:
                g = n.split("_", 1)[0]
                groups[g] = groups.get(g, 0) + 1
            rows = [Page("pg:" + g, "%s (%d)" % (g, c)) for g, c in sorted(groups.items())]
            if not rows:
                rows = [Info("Reading parameters", lambda m: m.param_progress())]
            return ("All parameters", rows)
        prefix = page[3:]
        rows = [Param(n, step=None) for n in sorted(self.params) if n.split("_", 1)[0] == prefix]
        return (prefix + " parameters", rows + [Action("Save to vehicle", "save")])

    def param_progress(self):
        if self.busy == "fetch":
            return "reading..."
        if not self.params_t:
            return "not read yet"
        return "%d read" % len(self.params)

    def pname(self, it):
        """(name on this vehicle, scale) of a Param: its alias on pre-4.7 ArduCopter."""
        if it.alias and it.name not in self.params and it.alias[0] in self.params:
            return it.alias
        return it.name, 1.0

    def param_step(self, it, cur, d):
        name, scale = self.pname(it)
        is_int = self.is_int(name)
        if it.step is None and not it.options:
            st = auto_step(cur)
            if is_int:
                st = max(1, int(round(st)))
            it = Param(it.name, step=st)
        nv = it.stepped(cur, d) * scale
        if is_int:
            nv = int(round(nv))
        return nv

    def is_int(self, name):
        v = self.params.get(name)
        return isinstance(v, int) or (isinstance(v, float) and v == int(v) and abs(v) < 1e9 and
                                      not name.endswith(("_P", "_I", "_D", "_FF", "_FLTD", "_FLTT",
                                                         "_FLTE", "_IMAX")))

    def say(self, msg, colour="", now=None):
        self.status = (msg, colour)
        self.status_t = (now or time.time()) + 6.0
        log(msg)

    # -- input
    def open(self, now):
        self.is_open = True
        self.want_close = False
        self.page, self.stack, self.sel, self.top = "main", [], 0, 0
        self.staged, self.warned = {}, False
        self.status = ("", "")
        self.job("osd_get", None)

    def close(self):
        self.is_open = False
        self.staged = {}

    def job(self, kind, arg):
        if self.busy:
            return False
        self.busy = kind
        self.runner(kind, arg)
        return True

    def done(self, kind, ok, result, now=None):
        """A background job finished (called in the menu thread)."""
        now = now or time.time()
        self.busy = ""
        if kind == "osd_get":
            if ok:
                self.osd = result
                if self.is_open and not result.get("enabled", True):
                    # hidden with "Hide OSD": opening the menu (Preset 1 hold) shows it again,
                    # since hdmi_osd draws nothing, menu included, while it is switched off
                    new = dict(result)
                    new["enabled"] = True
                    if self.job("osd_set", new):
                        self.osd = new
                        self.say("OSD on again", "g", now)
            elif self.page == "osd":
                self.say("Overlay: %s" % result, "b", now)
        elif kind == "osd_set":
            if ok:
                self.osd = result
            else:
                self.say("Not saved: %s" % result, "b", now)
        elif kind == "fetch":
            if ok:
                self.params = dict(result)
                self.params_t = now
                self.dyn = {}
                self.say("Read %d parameters" % len(self.params), "g", now)
            else:
                self.say(result or "Vehicle not answering", "b", now)
        elif kind == "save":
            confirmed, failed, msg = result
            for n in confirmed:
                self.params[n] = confirmed[n]
                self.staged.pop(n, None)
            if failed:
                self.say("Saved %d, failed: %s" % (len(confirmed), " ".join(sorted(failed))), "b", now)
            elif ok:
                self.say("Saved %d parameter%s on the vehicle" % (len(confirmed), "" if len(confirmed) == 1 else "s"),
                         "g", now)
            else:
                self.say(msg or "Not saved", "b", now)

    def move(self, d):
        n = len(self.items())
        self.sel = (self.sel + d) % n
        self.warned = False

    def go(self, page, now=None):
        now = now or time.time()
        self.stack.append((self.page, self.sel, self.top))
        self.page, self.sel, self.top = page, 0, 0
        self.staged, self.warned = {}, False
        if page in ("params", "params_all"):
            self.dyn.pop("params_all", None)
            if not self.params_t or now - self.params_t > 300:
                if self.job("fetch", None):
                    self.say("Reading parameters...", "", now)
        elif page.startswith("pg:"):
            self.dyn.pop(page, None)
        elif page == "osd" and self.osd is None:
            self.job("osd_get", None)

    def back(self, now):
        if self.staged and not self.warned:
            self.warned = True
            self.say("Not saved: B again to drop the changes", "w", now)
            return
        self.staged, self.warned = {}, False
        if not self.stack:
            self.want_close = True
            return
        self.page, self.sel, self.top = self.stack.pop()
        self.status = ("", "")
        if self.page == "params_all":
            self.dyn.pop("params_all", None)

    def change(self, d, now):
        it = self.items()[self.sel]
        if isinstance(it, (Page, Action)):
            if d > 0:
                self.select(now)
            else:
                self.back(now)
            return
        if isinstance(it, Param):
            cur = self.value(it)
            if it.ro:
                return
            if cur is None:
                self.say("%s: not read from the vehicle" % it.name, "w", now)
                return
            self.staged[self.pname(it)[0]] = self.param_step(it, cur, d)
            self.warned = False
            return
        if not isinstance(it, Choice):
            return
        if self.osd is None:
            self.say("Overlay settings not read yet", "w", now)
            return
        vals = it.names()
        cur = self.value(it)
        i = vals.index(cur) if cur in vals else (0 if d > 0 else len(vals) - 1) - d
        nv = vals[(i + d) % len(vals)]
        new = dict(self.osd)
        new[it.key] = nv
        if self.job("osd_set", new):
            self.osd = new                       # shown at once; the job confirms or reverts
            self.say("%s: %s" % (it.label, it.show(nv)), "g", now)
        else:
            self.say("Busy: try again", "w", now)

    def select(self, now):
        it = self.items()[self.sel]
        if isinstance(it, Page):
            self.go(it.label, now)
        elif isinstance(it, Action):
            getattr(self, "act_" + it.fn)(now)
        elif isinstance(it, (Choice, Param)):
            self.change(1, now)

    def can_save(self):
        return any(isinstance(it, Action) and it.fn == "save" for it in self.items())

    # -- actions
    def act_close(self, now):
        self.want_close = True

    def act_osd_off(self, now):
        if self.osd is None:
            return
        new = dict(self.osd)
        new["enabled"] = False
        if self.job("osd_set", new):
            self.osd = new
            self.want_close = True

    def act_save(self, now):
        if not self.staged:
            self.say("Nothing changed", "", now)
            return
        if self.src.armed():
            self.say("Vehicle armed: not saved", "b", now)
            return
        if self.job("save", dict(self.staged)):
            self.say("Sending to the vehicle...", "", now)
        else:
            self.say("Busy: try again", "w", now)

    # -- drawing (text for hdmi_osd, see menu_feed in hdmi_osd.c)
    def render(self, now=None):
        now = now or time.time()
        if not self.is_open:
            return u"MENU\nOFF"
        title, items = self.page_def(self.page)
        n = len(items)
        self.sel = min(self.sel, n - 1)
        if self.sel < self.top:
            self.top = self.sel
        if self.sel >= self.top + VISIBLE:
            self.top = self.sel - VISIBLE + 1
        lines = [u"MENU", u"T\t%s\t%d/%d" % (title, self.sel + 1, n)]
        for i in range(self.top, min(n, self.top + VISIBLE)):
            it = items[i]
            fl = "s" if i == self.sel else ""
            val = ""
            if isinstance(it, Page):
                fl += "a"
            elif isinstance(it, Action):
                fl += "a"
                val = it.value
            elif isinstance(it, Info):
                fl += "d" if i != self.sel else ""
                try:
                    val = it.fn(self)
                except Exception:
                    val = "--"
            elif isinstance(it, Param):
                v = self.value(it)
                fl += "d" if (it.ro or v is None) else "e"
                if self.pname(it)[0] in self.staged:
                    fl += "c"
                val = it.show(v)
            elif isinstance(it, Choice):
                v = self.value(it)
                fl += "d" if v is None else "e"
                val = it.show(v)
            if i == self.top and self.top > 0:
                fl += "u"
            if i == self.top + VISIBLE - 1 and i < n - 1:
                fl += "v"
            label = it.title if isinstance(it, Page) else it.label
            lines.append(u"R\t%s\t%s\t%s" % (fl, clean(label), clean(val)))
        msg, col = self.status
        if msg and now < self.status_t:
            lines.append(u"S\t%s\t%s" % (clean(msg), col))
        elif self.staged:
            lines.append(u"S\tChanged: Save to vehicle to keep it\tw")
        elif self.busy == "fetch":
            lines.append(u"S\tReading parameters...\t")
        it = items[self.sel]
        if isinstance(it, (Choice, Param)):
            hint = "Stick: move / change   A: next value   B: back"
        elif not self.stack:
            hint = "Stick: move   A: open   B or hold Preset 1: close"
        else:
            hint = "Stick: move   A: select   B: back"
        lines.append(u"H\t%s" % hint)
        return u"\n".join(lines)


def clean(s):
    if not isinstance(s, type(u"")):
        s = str(s)
        try:
            s = s.decode("utf-8")
        except (AttributeError, UnicodeDecodeError):
            pass
    return s.replace(u"\t", u" ").replace(u"\n", u" ")


class Stick(object):
    """Right stick -> up / down / left / right steps with auto-repeat."""

    def __init__(self, invert_y=False):
        self.dir = None
        self.t0 = 0.0
        self.next = 0.0
        self.inv = invert_y

    def feed(self, roll, pitch, now):
        dx, dy = roll - 1500, pitch - 1500
        if self.inv:
            dy = -dy
        d = None
        if self.dir is not None:
            ax = dx if self.dir in ("left", "right") else dy
            if abs(ax) > STICK_OFF:
                d = self.dir
        if d is None:
            if abs(dy) >= STICK_ON and abs(dy) >= abs(dx):
                d = "up" if dy < 0 else "down"      # stick forward = lower pitch value
            elif abs(dx) >= STICK_ON:
                d = "right" if dx > 0 else "left"
        if d is None:
            self.dir = None
            return None
        if d != self.dir:
            self.dir, self.t0, self.next = d, now, now + REPEAT_FIRST
            return d
        if now >= self.next:
            self.next = now + REPEAT_EVERY
            return d
        return None


# ------------------------------------------------------------------ the utility's side

class VehicleSource(object):
    """What the menu reads from the utility's telemetry (cockpit_mgr.telemetry)."""

    def __init__(self, cm):
        self.cm = cm

    def _t(self):
        return self.cm.telemetry

    def heartbeat_age(self):
        return time.time() - (getattr(self._t(), "last_vehicle_heartbeat", 0.0) or 0.0)

    def armed(self):
        return bool(getattr(self._t(), "armed", False))

    def sticks(self):
        """(roll, pitch, time) of the newest RC channels, or None."""
        return getattr(self._t(), "rc_sticks", None)

    def vehicle_text(self):
        t = self._t()
        if self.heartbeat_age() > 3:
            return "no heartbeat"
        return "%s, %s" % ("ARMED" if t.armed else "disarmed", (t.flight_mode or "?").replace("_", " "))

    def battery_text(self):
        t = self._t()
        pct = int(getattr(t, "battery_remaining", 0) or 0)
        return "%.1f V%s" % (float(getattr(t, "voltage", 0.0) or 0.0), (", %d %%" % pct) if pct > 0 else "")

    def gps_text(self):
        t = self._t()
        return "%d sats, %s" % (int(getattr(t, "satellites", 0) or 0), getattr(t, "gps_fix_label", "") or "no fix")

    def cpu_text(self):
        try:
            c = self.cm.osd_feed.cpu_temp()
        except Exception:
            c = None
        return (u"%.0f %sC" % (c, DEG)) if c is not None else "--"

    def link_text(self):
        t = self._t()
        return "%.1f Hz" % float(getattr(t, "packet_rate", 0.0) or 0.0)

    def stick_text(self):
        s = self.sticks()
        if not s or time.time() - s[2] > 2:
            return "no RC channels"
        return "roll %d, pitch %d" % (s[0], s[1])


class ButtonClient(object):
    """The stock stm32 daemon's button events (TCP 5016 on the controller), reconnecting."""
    MSG = struct.Struct("<QBBH")

    def __init__(self, host=CONTROLLER_IP, port=BUTTON_PORT):
        self.addr = (host, port)
        self.sock = None
        self.buf = b""
        self.next_try = 0.0

    def fileno(self):
        return self.sock.fileno()

    def connect(self, now):
        if self.sock is not None or now < self.next_try:
            return
        self.next_try = now + 5.0
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1.0)
        try:
            s.connect(self.addr)
        except (socket.error, OSError):
            s.close()
            return
        s.setblocking(False)
        self.sock, self.buf = s, b""
        log("buttons: connected to %s:%d" % self.addr)

    def drop(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
        self.sock = None

    def read(self):
        """-> [(button id, event)]"""
        try:
            d = self.sock.recv(1024)
        except (socket.error, OSError):
            d = None
        if not d:
            log("buttons: connection closed")
            self.drop()
            return []
        self.buf += d
        out = []
        n = self.MSG.size
        while len(self.buf) >= n:
            _ts, bid, ev, _mask = self.MSG.unpack(self.buf[:n])
            self.buf = self.buf[n:]
            out.append((bid, ev))
        return out


class MenuService(threading.Thread):
    """Runs the menu: buttons, sticks, the open / close rules and drawing."""

    def __init__(self, cm, controller=None, params=None):
        super(MenuService, self).__init__()
        self.daemon = True
        self.cm = cm                          # cockpit_mgr
        self.controller = controller          # controller_mgr (OSD settings)
        self.pm = params                      # param_mgr
        self.src = VehicleSource(cm)
        self.menu = Menu(self.src, self._start_job)
        self.stick = Stick(INVERT_Y)
        self.buttons = ButtonClient()
        self.out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.lock = threading.Lock()
        self.results = []                     # (kind, ok, result) from job threads
        self.open_pending = 0.0               # time an open was asked while the link was idle
        self.last_input = 0.0
        self.next_draw = 0.0
        self.next_rc_req = 0.0
        self.dirty = False
        cm.add_keepalive(lambda: self.menu.is_open or time.time() < self.open_pending + OPEN_WAIT_S)

    # -- background jobs (SSH to the controller, the parameter link)
    def _start_job(self, kind, arg):
        t = threading.Thread(target=self._job, args=(kind, arg))
        t.daemon = True
        t.start()

    def _job(self, kind, arg):
        try:
            ok, res = self.run_job(kind, arg)
        except Exception as e:                # never let a job kill the menu
            ok, res = False, str(e)
            if kind == "save":
                res = ({}, list(arg or {}), str(e))
        with self.lock:
            self.results.append((kind, ok, res))

    def run_job(self, kind, arg):
        if kind == "osd_get":
            st = self.controller.hdmi_osd_status()
            if not st.get("installed"):
                return False, "not installed on the controller"
            return True, st.get("settings") or {}
        if kind == "osd_set":
            r = self.controller.hdmi_osd_set(arg)
            return (True, r["settings"]) if r.get("success") else (False, r.get("message") or "failed")
        if kind == "fetch":
            ok, msg = self.pm.mgr.fetch_live_mavlink()
            return (True, dict(self.pm.mgr.params)) if ok else (False, msg)
        if kind == "save":
            if self.src.armed():
                return False, ({}, list(arg), "Vehicle armed: not saved")
            ok, msg = self.pm.mgr.set_batch_params(arg)
            res = getattr(self.pm.mgr, "last_batch_result", None) or {}
            confirmed = dict(res.get("confirmed") or {})
            failed = list((res.get("failed") or {}).keys())
            if ok and not confirmed and not failed:
                confirmed = dict(arg)
            return ok, (confirmed, failed, msg)
        return False, "unknown job"

    # -- drawing / the Cube
    def draw(self, now):
        try:
            self.out.sendto(self.menu.render(now).encode("utf-8"), (CONTROLLER_IP, OSD_EXTRAS_PORT))
        except (socket.error, OSError):
            pass
        self.next_draw = now + 1.0
        self.dirty = False

    def rc_rate(self, on):
        """RC_CHANNELS at 20 Hz while open (the Cube's default rate is too slow for a stick);
        interval 0 = back to the default."""
        try:
            self.cm.mav_client.send_command_long(511, [65, RC_INTERVAL_US if on else 0])
        except Exception:
            pass

    def do_open(self, now):
        self.menu.open(now)
        self.stick = Stick(INVERT_Y)
        self.last_input = now
        self.rc_rate(True)
        self.next_rc_req = now + 5.0
        log("open")
        self.dirty = True

    def do_close(self, why, now):
        if not self.menu.is_open:
            return
        self.menu.close()
        self.rc_rate(False)
        log("closed: %s" % why)
        self.draw(now)

    def controller_has_menu(self, addr=(CONTROLLER_IP, CTRL_MENU_PORT)):
        """True when the Solo-NG package on the controller opens its own menu on this button."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for _ in range(4):
                s.settimeout(0.2)
                try:
                    s.sendto(b"menu?", addr)
                    if s.recvfrom(64)[0] == b"menu own":
                        return True
                except (socket.error, OSError):
                    pass
            return False
        finally:
            s.close()

    def on_button(self, bid, ev, now):
        if bid == MENU_BUTTON and ev == EV_CLICK_RELEASE and self.menu.is_open:
            self.do_close("Preset 1", now)       # a click closes too (as Solo-NG)
            return
        if bid == MENU_BUTTON and ev == EV_LONG_HOLD:
            if self.menu.is_open:
                self.do_close("Preset 1", now)
            elif self.controller_has_menu():
                log("not opened: the controller has its own menu")
            else:
                now = time.time()
                self.cm.note_demand()            # wake the telemetry link if it was idle
                self.open_pending = now
            return
        if not self.menu.is_open:
            return
        if bid in (BTN_FLY, BTN_RTL) and ev == EV_PRESS:
            self.do_close("Fly / Home", now)
            return
        if ev != EV_CLICK_RELEASE:
            return
        self.last_input = now
        if bid == BTN_A:
            self.menu.select(now)
            self.dirty = True
        elif bid == BTN_B:
            self.menu.back(now)
            self.dirty = True

    def step(self, now):
        """One pass of the loop, after the inputs were read."""
        # an open asked while the link was idle: wait for a heartbeat, then decide
        if self.open_pending and not self.menu.is_open:
            if self.src.heartbeat_age() < 2.5:
                self.open_pending = 0.0
                if self.src.armed():
                    log("not opened: vehicle armed")
                else:
                    self.do_open(now)
            elif now - self.open_pending > OPEN_WAIT_S:
                self.open_pending = 0.0
                log("not opened: no vehicle heartbeat")
        if self.menu.is_open:
            if self.src.armed():
                self.do_close("armed", now)
                return
            if now - self.last_input > MENU_IDLE_S:
                self.do_close("idle", now)
                return
            st = self.src.sticks()
            if st and now - st[2] < STICK_STALE:
                d = self.stick.feed(st[0], st[1], now)
                if d:
                    self.last_input = now
                    if d == "up":
                        self.menu.move(-1)
                    elif d == "down":
                        self.menu.move(1)
                    else:
                        self.menu.change(1 if d == "right" else -1, now)
                    self.dirty = True
            if now >= self.next_rc_req:
                self.rc_rate(True)               # another GCS may have changed it
                self.next_rc_req = now + 5.0
        with self.lock:
            results, self.results = self.results, []
        for kind, ok, res in results:
            self.menu.done(kind, ok, res, now)
            self.dirty = True
        if self.menu.want_close:
            self.do_close("menu", now)
            return
        if self.menu.is_open and (self.dirty or now >= self.next_draw):
            self.draw(now)

    def run(self):
        import select
        log("up: buttons from %s:%d, drawing to %s:%d" % (CONTROLLER_IP, BUTTON_PORT, CONTROLLER_IP, OSD_EXTRAS_PORT))
        last_err, last_err_t = "", 0.0
        while True:
            now = time.time()
            try:
                self.buttons.connect(now)
                if self.buttons.sock is not None:
                    r = select.select([self.buttons], [], [], 0.05)[0]
                    if r:
                        for bid, ev in self.buttons.read():
                            self.on_button(bid, ev, time.time())
                else:
                    time.sleep(0.05)
                self.step(time.time())
            except Exception as e:               # never let the menu stop the utility
                msg = "error: %s" % e
                if msg != last_err or time.time() - last_err_t > 300:
                    log(msg)                     # the same error at most every 5 minutes
                    last_err, last_err_t = msg, time.time()
                time.sleep(1.0)


_service = []


def start(cm, controller, params):
    """Start the menu (once). cm = cockpit_mgr, controller = controller_mgr, params = param_mgr."""
    if not _service:
        s = MenuService(cm, controller, params)
        s.start()
        _service.append(s)
    return _service[0]
