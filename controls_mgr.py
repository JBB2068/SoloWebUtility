# -*- coding: utf-8 -*-
"""
Controller extras from Solo-NG for a stock Solo: the camera button, the zoom wheel and the
A / B button actions. Runs in the utility on the Solo; nothing on the controller is changed.

  Camera button - a click starts / stops a recording on a SIYI camera (MNT1_TYPE 8) through
                  ArduPilot. With a GoPro in the stock gimbal nothing is sent: the Solo's shot
                  manager already records on the click. (Clicks come from osd_menu's button link.)
  Zoom wheel    - the wheel between the presets, 0-1000 in the stock stm32 daemon's input reports
                  (TCP 10.1.1.1:5021, about one a second), is a SIYI camera's zoom in percent.
                  Only movement is sent, and only once the Cube says a SIYI camera is set up.
  A / B         - click: the shot manager's own setting (TCP 5507, messages 5 get / 6 set, what
                  the Solo app sets); short / long hold: /usr/bin/extSettings.conf (controller_mgr).
                  An action is "s<shot>", "m<ArduCopter mode>" (m-1 = nothing) or "f<function>".

When Solo-NG runs its own menu on the controller (stock_menu.py) it does all of this itself, so
the utility's menu, camera button and zoom wheel then stay quiet.
Python 2.7 (the Solo) and 3 (tests).
"""
import json
import os
import select
import socket
import struct
import threading
import time

CONTROLLER_IP = "10.1.1.1"
INPUT_PORT = 5021
MSG_INPUT_REPORT = 2003
SETTINGS_FILE = "/log/solowebutility_controls.json"
MENU_BUTTONS = ("preset1", "preset2")
DEFAULTS = {"cam_button": True, "zoom_wheel": True, "zoom_reverse": False, "menu_button": "preset1"}

ZOOM_STEP_PCT = 2          # send when the wheel moved this much
ZOOM_TX_S = 0.2            # at most 5 zoom commands a second
NO_CAMERA_S = 60.0         # the Cube said "no SIYI": ask again after this long
NO_ANSWER_S = 5.0
CAMERA_CHECK_S = 4.0
SOLONG_CHECKS = (5.0, 45.0, 180.0)   # s after the controller's buttons connect (its programs start late)

SHOT_MSG_GET_BUTTON = 5
SHOT_MSG_SET_BUTTON = 6
CLICK_EVENT = 2
CLICK_KEYS = {"A_CLICK": 4, "B_CLICK": 5}
HOLD_KEYS = {"A_SHORT": "4,7", "A_LONG": "4,5", "B_SHORT": "5,7", "B_LONG": "5,5"}
BUTTON_ROWS = (("A_CLICK", "A click"), ("A_SHORT", "A short hold"), ("A_LONG", "A long hold"),
               ("B_CLICK", "B click"), ("B_SHORT", "B short hold"), ("B_LONG", "B long hold"))

CLICK_OPTIONS = [("m-1", "Nothing"), ("m5", "Loiter (FLY)"), ("m2", "Alt hold (manual)"),
                 ("m16", "Position hold"), ("m0", "Stabilize"), ("m13", "Sport"), ("m11", "Drift"),
                 ("m17", "Brake"), ("m3", "Auto"), ("m6", "RTL"), ("m21", "Smart RTL"), ("m9", "Land"),
                 ("s1", "Orbit shot"), ("s2", "Cable cam shot"), ("s6", "Multipoint cable cam"),
                 ("s3", "Zip line shot"), ("s7", "Pano shot"), ("s8", "Rewind shot"),
                 ("s9", "Transect shot"), ("s10", "Return home shot")]
# Holds can also run one of Open Solo's extFunctions. 1 and 2 (landing gear) do nothing in Open Solo.
HOLD_OPTIONS = CLICK_OPTIONS + [
    ("f3", "Gimbal lock (toggle)"), ("f4", "Servo 6 low"), ("f5", "Servo 6 mid"), ("f6", "Servo 6 high"),
    ("f7", "Servo 7 low"), ("f8", "Servo 7 mid"), ("f9", "Servo 7 high"), ("f10", "Servo 8 low"),
    ("f11", "Servo 8 mid"), ("f12", "Servo 8 high"), ("f13", "Gripper close"), ("f14", "Gripper open")]


def log(msg):
    try:
        print("[controls] %s" % msg)
    except Exception:
        pass


def to_action(shot, mode, func=-1):
    if shot >= 0:
        return "s%d" % shot
    if mode < 0 and func >= 0:
        return "f%d" % func
    return "m%d" % mode


def from_action(v):
    """(shot, mode, func) of an action."""
    n = int(v[1:])
    return (n if v[0] == "s" else -1, n if v[0] == "m" else -1, n if v[0] == "f" else -1)


class ZoomWheel(threading.Thread):
    """The stock stm32 daemon's input reports -> SIYI zoom."""
    MSG = struct.Struct("<IIQHHHH")       # id, length, time, gimbal y, wheel (0-1000), battery, spare

    def __init__(self, controls, host=CONTROLLER_IP, port=INPUT_PORT):
        super(ZoomWheel, self).__init__()
        self.daemon = True
        self.controls = controls
        self.addr = (host, port)
        self.sock = None
        self.buf = b""
        self.next_try = 0.0
        self.wheel = None
        self.sent = None                  # percent last sent, or where the wheel was found
        self.next_tx = 0.0

    def drop(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
        self.sock, self.buf, self.wheel, self.sent = None, b"", None, None

    def connect(self, now):
        if self.sock is not None or now < self.next_try:
            return
        self.next_try = now + 10.0
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1.0)
        try:
            s.connect(self.addr)
        except (socket.error, OSError):
            s.close()
            return
        self.sock, self.buf = s, b""
        log("zoom wheel: connected to %s:%d" % self.addr)

    def feed(self, data):
        self.buf += data
        n = self.MSG.size
        while len(self.buf) >= n:
            msg_id, _ln, _ts, _gy, wheel, _batt, _spare = self.MSG.unpack(self.buf[:n])
            self.buf = self.buf[n:]
            if msg_id != MSG_INPUT_REPORT:
                self.buf = b""            # out of step: wait for the next whole report
                return
            self.wheel = min(1000, wheel)

    def tick(self, now):
        """Send the wheel's position when it moved. -> the percent sent, or None."""
        if self.wheel is None:
            return None
        pct = int(round(self.wheel / 10.0))
        if self.controls.get("zoom_reverse"):
            pct = 100 - pct
        if self.sent is None:
            self.sent = pct               # where it stands when we connect is not a command
            return None
        if pct == self.sent or (abs(pct - self.sent) < ZOOM_STEP_PCT and pct not in (0, 100)):
            return None
        if now < self.next_tx:
            return None
        self.sent = pct
        self.next_tx = now + ZOOM_TX_S
        if self.controls.blocked() or not self.controls.camera_ready(now):
            return None
        self.controls.cm.note_demand()
        self.controls.cm.mav_client.send_command_long(
            self.controls.cm.MAV_CMD_SET_CAMERA_ZOOM, [self.controls.cm.ZOOM_TYPE_RANGE, float(pct), 0.0])
        return pct

    def run(self):
        while True:
            try:
                if not self.controls.get("zoom_wheel") or self.controls.solong:
                    self.drop()           # never stay connected without reading
                    time.sleep(1.0)
                    continue
                self.connect(time.time())
                if self.sock is None:
                    time.sleep(1.0)
                    continue
                if select.select([self.sock], [], [], 0.5)[0]:
                    data = self.sock.recv(4096)
                    if not data:
                        self.drop()
                        continue
                    self.feed(data)
                self.tick(time.time())
            except Exception as e:        # never let the wheel hurt the utility
                log("zoom wheel: %s" % e)
                self.drop()
                time.sleep(2.0)


class Controls(object):
    """Settings, the camera button and the A / B actions. cm = cockpit_mgr, controller = controller_mgr."""

    def __init__(self, cm, controller=None, path=SETTINGS_FILE):
        self.cm = cm
        self.controller = controller
        self.path = path
        self.lock = threading.Lock()
        self.cam_lock = threading.Lock()      # one camera click at a time
        self.click_lock = threading.Lock()    # one connection to the shot manager at a time
        self.settings = self._load()
        self.next_check = 0.0
        self.solong = False                   # Solo-NG's own menu runs on the controller
        self._solong_due = []
        self.wheel = ZoomWheel(self)

    # -- settings
    def _load(self):
        s = dict(DEFAULTS)
        try:
            with open(self.path, "r") as f:
                s = self._checked(json.load(f), s)
        except (IOError, OSError, ValueError, TypeError, AttributeError):
            pass
        return s

    @staticmethod
    def _checked(new, base):
        s = dict(base)
        for k in ("cam_button", "zoom_wheel", "zoom_reverse"):
            if k in new:
                if not isinstance(new[k], bool):
                    raise ValueError("%s must be true or false." % k)
                s[k] = new[k]
        if "menu_button" in new:
            if new["menu_button"] not in MENU_BUTTONS:
                raise ValueError("The menu button must be preset1 or preset2.")
            s["menu_button"] = str(new["menu_button"])
        return s

    def get(self, key):
        return self.settings.get(key, DEFAULTS.get(key))

    def all(self):
        return dict(self.settings)

    def set(self, new):
        """-> (ok, message). Applies at once."""
        with self.lock:
            try:
                s = self._checked(new or {}, self.settings)
            except (ValueError, TypeError) as e:
                return False, str(e)
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w") as f:
                    json.dump(s, f)
                    f.flush()
                    os.fsync(f.fileno())
                if os.name == "nt" and os.path.exists(self.path):     # tests on a PC
                    os.remove(self.path)
                os.rename(tmp, self.path)
            except (IOError, OSError) as e:
                return False, "Could not save the settings: %s" % e
            self.settings = s
        return True, "Saved."

    # -- Solo-NG on the controller
    def buttons_connected(self, now=None):
        """The controller's button link came up: look for Solo-NG's menu there in a moment."""
        now = now or time.time()
        self._solong_due = [now + t for t in SOLONG_CHECKS]

    def poll(self, now):
        """Called often by the menu thread; looks for Solo-NG's menu when it is time."""
        if self._solong_due and now >= self._solong_due[0]:
            self._solong_due.pop(0)
            t = threading.Thread(target=self.check_solong)
            t.daemon = True
            t.start()

    def check_solong(self):
        if self.controller is None:
            return self.solong
        # [u]: the pattern must not find the shell that runs this very command
        try:
            _rc, out = self.controller._osd_ssh(
                "grep -l 'stock_men[u].py' /proc/[0-9]*/cmdline >/dev/null 2>&1 && echo SOLONG; echo CHECKED")
        except Exception as e:
            log("Solo-NG check: %s" % e)
            return self.solong
        if "CHECKED" in (out or ""):
            found = "SOLONG" in out
            if found != self.solong:
                log("Solo-NG's own menu %s on the controller" % ("runs" if found else "is gone"))
            self.solong = found
        return self.solong

    # -- camera
    def blocked(self):
        """The Cube is busy (flashing) or Solo-NG handles the buttons."""
        return bool(self.solong or getattr(self.cm.mav_client, "paused", False) or self.cm._flash_running())

    def camera_ready(self, now=None):
        """True when the Cube has a SIYI camera set up (asks it when that isn't known yet)."""
        now = now or time.time()
        cam = self.cm.gimbal_camera
        if cam.gimbal is not None:
            return True
        if now < self.next_check:
            return False
        self.next_check = now + NO_ANSWER_S
        values = self.cm.mav_client.read_params(self.cm.GIMBAL_PARAMS, timeout=CAMERA_CHECK_S,
                                                max_age=self.cm.GIMBAL_CHECK_MAX_AGE,
                                                resend=self.cm.GIMBAL_CHECK_RESEND / 2.0)
        cam.check_report(values)
        if values.get("MNT1_TYPE") is not None and cam.gimbal is None:
            self.next_check = now + NO_CAMERA_S
        return cam.gimbal is not None

    def camera_click(self):
        """The camera button was clicked (called from the menu thread, works in its own)."""
        if not self.get("cam_button") or self.blocked():
            return False
        t = threading.Thread(target=self.camera_toggle)
        t.daemon = True
        t.start()
        return True

    def camera_toggle(self):
        """Start / stop the SIYI's recording. -> (ok, message), or None when it isn't ours to do."""
        if not self.cam_lock.acquire(False):
            return None
        try:
            self.cm.note_demand()
            if self.cm.gopro.connected() or not self.camera_ready():
                return None                   # a GoPro (the shot manager records) or no camera
            ok, msg = self.cm.gimbal_camera.toggle_recording()
            if not ok:
                self.cm.osd_feed.show(msg, 4)
            log("camera button: %s" % msg)
            return ok, msg
        except Exception as e:
            log("camera button: %s" % e)
            return False, str(e)
        finally:
            self.cam_lock.release()

    # -- A / B
    def _clicks(self, values=None, timeout=2.0):
        """Read (and first write) the shot manager's A / B click actions. -> ({key: action}, error)."""
        cm = self.cm
        if cm.is_vehicle_armed():
            return {}, "Only while the Solo is disarmed."
        app = cm.find_app_on_shotmanager()
        if app:
            return {}, "Solex (or another app) at %s is connected: close it first." % app
        shots = cm.smart_shots
        if shots.sock is not None or shots.starting:
            return {}, "A Smart Shot is running."
        out = {}
        with self.click_lock:
            try:
                s = socket.create_connection((cm.SOLO_COPTER_IP, cm.SOLO_SHOTMGR_PORT), timeout)
            except (socket.error, OSError) as e:
                return {}, "The Solo's shot manager is not answering (%s)." % e
            try:
                for key in sorted(values or {}):
                    shot, mode, _f = from_action(values[key])
                    s.sendall(cm.pack_shot_packet(SHOT_MSG_SET_BUTTON, "<iiii", CLICK_KEYS[key], CLICK_EVENT, shot, mode))
                if values:
                    time.sleep(0.3)
                for key in sorted(CLICK_KEYS):
                    s.sendall(cm.pack_shot_packet(SHOT_MSG_GET_BUTTON, "<iiii", CLICK_KEYS[key], CLICK_EVENT, 0, 0))
                buf, end = b"", time.time() + timeout
                while len(out) < len(CLICK_KEYS) and time.time() < end:
                    s.settimeout(max(0.05, end - time.time()))
                    data = s.recv(4096)
                    if not data:
                        break
                    packets, buf = cm.split_shot_packets(buf + data)
                    for typ, body in packets:
                        if typ == SHOT_MSG_GET_BUTTON and len(body) == 16:
                            b, ev, shot, mode = struct.unpack("<iiii", body)
                            for key, bid in CLICK_KEYS.items():
                                if bid == b and ev == CLICK_EVENT:
                                    out[key] = to_action(shot, mode)
            except (socket.error, OSError) as e:
                return out, "The Solo's shot manager stopped answering (%s)." % e
            finally:
                s.close()
        return out, "" if len(out) == len(CLICK_KEYS) else "The Solo's shot manager did not answer."

    def _holds(self):
        maps = self.controller.fetch_config().get("mappings") or {}
        return dict((k, to_action(maps[e]["shot"], maps[e]["mode"], maps[e]["func"]))
                    for k, e in HOLD_KEYS.items() if e in maps)

    def buttons_get(self):
        """-> ({"A_CLICK": "m5", "A_SHORT": ...}, error text or "")."""
        out, err = self._clicks()
        out.update(self._holds())
        return out, err

    def buttons_set(self, values):
        """Write A / B actions. -> (ok, all actions as read back, message)."""
        for k, v in values.items():
            allowed = CLICK_OPTIONS if k in CLICK_KEYS else HOLD_OPTIONS if k in HOLD_KEYS else []
            if v not in [o[0] for o in allowed]:
                return False, {}, "Unknown button action: %s %s" % (k, v)
        clicks = dict((k, v) for k, v in values.items() if k in CLICK_KEYS)
        holds = dict((k, v) for k, v in values.items() if k in HOLD_KEYS)
        errs = []
        if holds:
            cfg = self.controller.fetch_config()
            maps = cfg.get("mappings") or {}
            for k, v in holds.items():
                shot, mode, func = from_action(v)
                maps[HOLD_KEYS[k]] = {"shot": shot, "mode": mode, "func": func}
            r = self.controller.save_config(mappings=maps, time_offset=cfg.get("timeOffsetHrs", "None"))
            if not r.get("success"):
                errs.append(r.get("error") or "The hold actions were not saved.")
        got, err = self._clicks(clicks or None)
        if clicks:
            bad = [k for k in clicks if got.get(k) != clicks[k]]
            if err or bad:
                errs.append(err or "The Solo kept its old click action.")
        got.update(self._holds())
        return not errs, got, " ".join(errs) or "Saved on the Solo."


_controls = []


def start(cm, controller):
    """Start once; -> the Controls."""
    if not _controls:
        c = Controls(cm, controller)
        c.wheel.start()
        _controls.append(c)
    return _controls[0]


def current():
    return _controls[0] if _controls else None