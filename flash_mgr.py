#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
3DR Solo Firmware Flashing Engine - v1.0.4
Uses the exact built-in scripts from the Open Solo installation packages:
  - preinstall.sh  : Clears staging dirs, prepares /tmp/updates and /firmware
  - postinstall.sh : setPermissions -> packageValid -> prepCopter -> installArduCopter
  Controller iMX6 is staged via SSH using the same sololink_config method.
Compatible with Python 2.7 and Python 3.x. No external dependencies.
"""

import os
import re
import compat
import sys
import time
import glob
import json
import shutil
import zipfile
import signal
import hashlib
import tempfile
import subprocess
import threading

try:
    import Queue as queue_mod      # Python 2.7
except ImportError:
    import queue as queue_mod



if sys.version_info[0] >= 3:
    import zipfile
else:
    import zipfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# On Solo, /log has multi-GB persistent storage while / (rootfs) is tiny.
if os.path.isdir("/log/firmware"):
    FIRMWARE_DIR = "/log/firmware"
else:
    FIRMWARE_DIR = os.path.join(BASE_DIR, "firmware")
BIN_DIR      = os.path.join(BASE_DIR, "bin")
TMP_UPDATES_DIR = "/tmp/updates" if os.path.isdir("/tmp") else os.path.join(BASE_DIR, "firmware_files", "tmp_updates")

# Controller tarball (unpacked, pre-staged in firmware directory)
CTRL_TAR      = os.path.join(FIRMWARE_DIR, "3dr-controller.tar.gz")
CTRL_TAR_MD5  = os.path.join(FIRMWARE_DIR, "3dr-controller.tar.gz.md5")

# ---------------------------------------------------------------------------
# Persistent firmware store and Full Install staging
#
# The Solo's update is applied by the initramfs inside the KERNEL image (uImage),
# not by anything in the squashfs. On boot, if /log/updates/UPDATE exists it
# md5-checks the single *.tar.gz in /log/updates, reformats LATEST (mmcblk0p2) and
# unpacks it there. If /log/updates/RESETSETTINGS also exists it then DELETES AND
# RE-CREATES partitions 3 (RWFS, the settings overlay) and 4 (LOG = /log) and
# mkfs's both -- which erases /log/firmware. The hardware factory reset does the
# same and boots the factory GOLDEN partition (mmcblk0p1), which updates never touch.
#
# So a Full Install here stages ONLY the UPDATE flag (never RESETSETTINGS) and
# resets settings itself by emptying the RWFS overlay (/mnt/rootfs.rw) right
# before the reboot. Result: same clean install as RESETSETTINGS, but /log -- and
# the packages in /log/firmware -- survive every Full Install.
# ---------------------------------------------------------------------------
PERSISTENT_FW_DIR = "/log/firmware"
SOLO_TAR_NAME     = "3dr-solo.tar.gz"
CTRL_TAR_NAME     = "3dr-controller.tar.gz"
LOG_UPDATES_DIR   = "/log/updates"
COPTER_RW_MOUNT   = "/mnt/rootfs.rw"
COPTER_RW_DEVICE  = "/dev/mmcblk0p3"
LOG_DEVICE        = "/dev/mmcblk0p4"
INSTALL_LOG       = "/log/solowebutility_install.log"


def find_package(name):
    """Return the persistent copy of a firmware package (never a staging copy)."""
    for d in [PERSISTENT_FW_DIR, FIRMWARE_DIR, os.path.join(BASE_DIR, "firmware")]:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.path.getsize(p) > 1000000:
            return p
    return None


def _mount_source(mount_point):
    """Device mounted at mount_point according to /proc/mounts, or None."""
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == mount_point:
                    return parts[0]
    except Exception:
        pass
    return None


def _free_bytes(path):
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except Exception:
        return -1


CONTROLLER_IP = "10.1.1.1"
SOLO_IP       = "10.1.1.10"
SSH_USER      = "root"
SSH_OPTS      = "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=15"

# pixhawk.py: prefer system-installed /usr/bin/pixhawk.py, fall back to bundled
PIXHAWK_BINS = ["/usr/bin/pixhawk.py", os.path.join(BIN_DIR, "pixhawk.py")]

# A Solo that was never updated still runs 3DR's original software: it has no Open Solo
# /usr/bin/pixhawk.py, and flashing the Cube from there left the uploader asking it to reboot
# forever. Full Install on such a Solo does not flash the Cube; it parks the firmware in /log
# (which survives the update). The first time the utility starts on Open Solo it hands the firmware
# to Open Solo's boot-time flash and restarts the Solo (see OPEN_SOLO_FW_DIR below).
OPEN_SOLO_PIXHAWK        = "/usr/bin/pixhawk.py"
PENDING_CUBE_DIR         = os.path.join(PERSISTENT_FW_DIR, "pending_cube")
PENDING_CUBE_APJ         = os.path.join(PENDING_CUBE_DIR, "arducopter.apj")
PENDING_CUBE_INFO        = os.path.join(PENDING_CUBE_DIR, "pending.json")
PENDING_CUBE_LOCK        = os.path.join(PENDING_CUBE_DIR, "running")
PENDING_CUBE_MAX_TRIES   = 3      # hand-overs to Open Solo's boot-time flash; then Cube Only
PENDING_CUBE_START_DELAY = 45     # seconds after the utility starts, so boot can settle
PENDING_CUBE_LOCK_STALE  = 900    # a lock older than this was left by a crash or power loss
# pixhawk.py --load gives its uploader 2 minutes; this is the hard limit for the whole step.
CUBE_FLASH_TIMEOUT       = 360
CUBE_FLASH_EXIT_GRACE    = 10     # seconds to wait for output after pixhawk.py itself exits

# The parked update is not flashed live: like Solex and SidePilot, the utility puts it in Open Solo's
# /firmware and restarts the Solo, and Open Solo's own "pixhawk.py -i" flashes it at boot. On success
# pixhawk.py moves it to /firmware/loaded; on failure it deletes it.
OPEN_SOLO_FW_DIR         = "/firmware"
OPEN_SOLO_FW_APJ         = os.path.join(OPEN_SOLO_FW_DIR, "arducopter.apj")
OPEN_SOLO_LOADED_APJ     = os.path.join(OPEN_SOLO_FW_DIR, "loaded", "arducopter.apj")
CUBE_BOOTLOADER_TOOL     = os.path.join(BIN_DIR, "cube_bootloader.py")
CUBE_UPDATE_LOG          = "/log/solowebutility_cube_update.log"
CUBE_UPDATE_LOG_MAX      = 512 * 1024   # bytes; the older half is dropped beyond this

# Download logs (Firmware page): files put in the zip, newest LOG_BUNDLE_TAIL bytes of each
LOG_BUNDLE_FILES = [
    CUBE_UPDATE_LOG,
    "/log/solowebutility.log",
    "/log/solowebutility_install.log",
    "/log/3dr-solo.log", "/log/3dr-solo.log.1",
    "/log/3dr-telem.log",
    os.path.join(PERSISTENT_FW_DIR, "pending_cube", "pending.json"),
]
LOG_BUNDLE_TAIL = 2 * 1024 * 1024


def _fmt_size(n):
    if n >= 1048576:
        return "%.1f MB" % (n / 1048576.0)
    if n >= 1024:
        return "%.0f KB" % (n / 1024.0)
    return "%d B" % n


def parse_apj_version(filename):
    """
    Extract semantic version tuple from APJ filename.
    Examples:
      'arducopter_CubeSolo_4.7.2.apj' -> (4, 7, 1)
      'arducopter_CubeGreen_4.7.2.apj' -> (4, 7, 1)
      'arducopter_CubeSolo_4.7.2.apj' -> (4, 7, 2)
      'arducoptercubesolo-4.7.2.apj' -> (4, 7, 2)
    """
    m = re.search(r'(\d+(?:\.\d+)+)', filename)
    if m:
        parts = []
        for p in m.group(1).split('.'):
            if p.isdigit():
                parts.append(int(p))
        if parts:
            return tuple(parts)
    return (0, 0, 0)


def normalize_cube_type(cube_type):
    """
    Normalize any user or frontend cube representation to either 'CubeSolo' or 'CubeGreen'.
    Handles: 'solo', 'black', 'CubeSolo', 'Solo Cube (Black)', 'cubesolo', 'green', 'CubeGreen', etc.
    """
    if not cube_type:
        return "CubeSolo"
    s = str(cube_type).strip().lower()
    if "green" in s:
        return "CubeGreen"
    return "CubeSolo"


def get_latest_apj(cube_type="solo", search_dirs=None, log_fn=None):
    """
    Scan firmware directories for all .apj files matching the selected Cube type,
    parse semantic version numbers from filenames, log all found candidates,
    and automatically select the highest/latest semantic version.
    Cube types:
      - 'solo' / 'black' / 'cubesolo' / 'CubeSolo' -> CubeSolo
      - 'green' / 'cubegreen' / 'CubeGreen' -> CubeGreen
    """
    def _log(msg, lvl="INFO"):
        if log_fn:
            try:
                log_fn(msg, lvl)
            except TypeError:
                log_fn(msg)

    norm_cube = normalize_cube_type(cube_type)
    is_green = (norm_cube == "CubeGreen")

    if search_dirs is None:
        candidate_dirs = [
            "/log/firmware",
            "/log/updates",
            "/usr/bin/SoloWebUtility2/firmware",
            "/log/SoloWebUtility2/firmware",
            "/home/root/SoloWebUtility2/firmware",
            FIRMWARE_DIR,
            os.path.join(BASE_DIR, "firmware"),
            "/firmware",
            "/tmp/updates",
            TMP_UPDATES_DIR
        ]
        search_dirs = []
        for d in candidate_dirs:
            if d and d not in search_dirs:
                search_dirs.append(d)

    candidates = []
    seen_paths = set()

    for d in search_dirs:
        if not d or not os.path.isdir(d):
            continue
        try:
            for fn in sorted(os.listdir(d)):
                if not fn.lower().endswith(".apj"):
                    continue
                fn_lower = fn.lower()
                # Exclude destination filename arducopter.apj to avoid circular references
                if fn_lower == "arducopter.apj":
                    continue
                # Exclude legacy unversioned duplicates
                if fn_lower in ("arducopter_solo.apj", "arducopter_green.apj"):
                    continue

                if is_green:
                    if "green" not in fn_lower:
                        continue
                else:
                    if "green" in fn_lower:
                        continue
                    if not any(token in fn_lower for token in ("solo", "black", "cubesolo")):
                        continue

                fp = os.path.join(d, fn)
                ver = parse_apj_version(fn)
                if ver != (0, 0, 0) and not firmware_version_allowed(ver):
                    continue   # older than 4.7.3: never flashed (ArduPilot warned about 4.7.0-4.7.2)
                if os.path.isfile(fp) and os.path.getsize(fp) > 100000:
                    real_fp = os.path.realpath(fp) if hasattr(os.path, 'realpath') else fp
                    if real_fp in seen_paths:
                        continue
                    seen_paths.add(real_fp)
                    # (version_tuple, file_size, file_path, filename)
                    candidates.append((ver, os.path.getsize(fp), fp, fn))
        except Exception:
            pass

    if candidates:
        # Sort by version tuple descending, then file size descending
        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        cand_descriptions = []
        for c in candidates:
            ver_str = ".".join(str(p) for p in c[0]) if c[0] != (0, 0, 0) else "unversioned"
            cand_descriptions.append("%s (v%s, %s)" % (c[3], ver_str, _fmt_size(c[1])))
        _log("[*] Discovered %d %s firmware candidate(s):\n%s" % (
            len(candidates), norm_cube, "\n".join("      - " + cd for cd in cand_descriptions)
        ), "INFO")
        best = candidates[0]
        best_ver_str = ".".join(str(p) for p in best[0]) if best[0] != (0, 0, 0) else "unversioned"
        _log("[✓] Automatically selected highest version: %s (v%s, %s)" % (
            best[3], best_ver_str, _fmt_size(best[1])
        ), "SUCCESS")
        return best[2]

    # Fallback to standard versioned filename conventions
    for d in search_dirs:
        if not d or not os.path.isdir(d):
            continue
        named = "arducopter_CubeGreen_4.7.3.apj" if is_green else "arducopter_CubeSolo_4.7.3.apj"
        p = os.path.join(d, named)
        if os.path.isfile(p) and os.path.getsize(p) > 100000:
            _log("[*] Fallback selected standard firmware: %s" % named, "INFO")
            return p

    return None


find_apj_file = get_latest_apj


# ---------------------------------------------------------------------------
# Firmware choices: the latest build (default), up to 3 previous versions and custom uploads.
# Nothing older than 4.7.3 is ever kept or offered: ArduPilot's developers warned about the
# vibration failsafe in 4.7.0-4.7.2 (fixed in 4.7.3), so 4.7.3 is the oldest allowed build.
# ---------------------------------------------------------------------------
PREVIOUS_DIRNAME = "previous"   # <firmware>/previous: older stock builds kept for reverting
CUSTOM_DIRNAME = "custom"       # .apj files uploaded from the browser
# <firmware>/protected: builds shipped with the utility that are always offered (as custom choices)
# and never deleted -- not by the previous-version clean-up, not by the 5-upload limit.
# arducopter_CubeSolo_4.7.3_SIYI-resolution.apj and arducopter_CubeGreen_4.7.3_SIYI-resolution.apj keep the
# SIYI recording-resolution builds reloadable. The stock-named 4.7.3 files in <firmware> are byte-identical
# copies of them (installers and Open Solo's first-boot flash look for the stock names); the Firmware tab
# shows such a pair once (see _file_md5 / list_firmware_choices).
PROTECTED_DIRNAME = "protected"
MIN_KEPT_VERSION = (4, 7, 3)    # oldest ArduCopter build that may be kept or offered
MAX_PREVIOUS_CHOICES = 3        # previous versions kept per Cube for reverting
MAX_CUSTOM_FILES = 5
MAX_APJ_BYTES = 4 * 1024 * 1024

_STOCK_PREFIXES = {
    "CubeSolo": ("arducopter_cubesolo_", "arducoptercubesolo-"),
    "CubeGreen": ("arducopter_cubegreen_", "arducoptercubegreen-solo-", "arducoptercubegreen-"),
}
_STOCK_VERSION_RE = re.compile(r"^(\d+(?:\.\d+)+)\.apj$")


def _version3(v):
    v = tuple(v or ())
    return (v + (0, 0, 0))[:3] if len(v) < 3 else v


def firmware_version_allowed(ver):
    """True if this ArduCopter version may be kept / offered (4.7.3 or newer)."""
    return _version3(ver) >= MIN_KEPT_VERSION


def stock_build_version(fn, cube_type):
    """Version tuple if `fn` is a stock build name of this Cube (arducopter_CubeSolo_4.7.3.apj), else None.
    Names with anything after the version (..._4.7.3_SIYI-resolution.apj) are not stock builds."""
    norm = normalize_cube_type(cube_type)
    fl = os.path.basename(fn).lower()
    for p in _STOCK_PREFIXES[norm]:
        if fl.startswith(p):
            m = _STOCK_VERSION_RE.match(fl[len(p):])
            if m:
                return _version3(tuple(int(x) for x in m.group(1).split(".")))
    return None


# Files under these names that the utility has shipped before (MD5 with LF line endings). Only these
# are replaced in /log/firmware when the utility brings a newer one; a build the user made is kept.
SHIPPED_APJ_MD5 = {
    "arducopter_CubeSolo_4.7.3.apj": (
        "56934b05a0b99fbed75e3769e460d926", "107bc49951ecf26703b17c3736d2a232",
        "2fb3325c49dc7e5b4b6c542c2c32f723", "8331c212e00e14cba732b52b5cf61920",
        "266dd3228df6c9cf1d4789e7b98c83aa", "8ab24aed0aad92e0e1bb5cc7f6711e9d"),
    "arducopter_CubeGreen_4.7.3.apj": (
        "79b1c6534b0da4bc3549faaebbd9680d", "43d7f94da6d7203c9c52497481792703",
        "a420b62e053c826ef4a498ed039dbcc7", "bd5b28157adf0a584da7c0ab556de327",
        "2cdaa3d0792120702e23c03ddfe0ed93"),
}
SHIPPED_PARAM_FILES = ("Solo.param", "SoloGreen.param")
BUNDLED_PARAMS_RECORD = ".bundled_params.json"      # in /log/firmware: MD5 of the shipped files put there


def _lf_md5(path):
    """MD5 of a text file (.param, .apj) with LF line endings, or None if it cannot be read."""
    try:
        with open(path, "rb") as f:
            return hashlib.md5(f.read().replace(b"\r\n", b"\n")).hexdigest()
    except (IOError, OSError):
        return None


def _replace_file(src, dst):
    """Copy src over dst so that dst is never half-written."""
    tmp = dst + ".new"
    shutil.copyfile(src, tmp)
    if os.name == "nt" and os.path.exists(dst):
        os.remove(dst)
    os.rename(tmp, dst)


def refresh_firmware_store(bundled_dir=None, store_dir=None, log=None):
    """Bring the files in /log/firmware up to date with the ones shipped in this version.

    /log/firmware survives a Full Install and is searched first, so without this an old Solo.param
    or SoloGreen.param there would keep being built into new Cube firmware after an update.
      - Solo.param / SoloGreen.param: replaced once for every new shipped file (the old one is kept
        as <name>.old), so a file the user edits afterwards stays until the next new one;
      - the 4.7.3 .apj files, also in protected/: replaced only if they are older shipped copies.
    Returns the names replaced or added."""
    bundled_dir = bundled_dir or os.path.join(BASE_DIR, "firmware")
    store_dir = store_dir or PERSISTENT_FW_DIR
    log = log or (lambda m: None)
    changed = []
    if not os.path.isdir(bundled_dir) or not os.path.isdir(store_dir) or \
            os.path.realpath(bundled_dir) == os.path.realpath(store_dir):
        return changed          # not on the Solo, or the app's firmware folder is /log/firmware itself

    record_path = os.path.join(store_dir, BUNDLED_PARAMS_RECORD)
    record = {}
    try:
        with open(record_path) as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            record = loaded
    except Exception:
        pass
    new_record = dict(record)
    for name in SHIPPED_PARAM_FILES:
        src, dst = os.path.join(bundled_dir, name), os.path.join(store_dir, name)
        want = _lf_md5(src)
        if want is None:
            continue
        have = _lf_md5(dst)
        if have != want and (have is None or record.get(name) != want):
            try:
                if have is not None:
                    _replace_file(dst, dst + ".old")
                _replace_file(src, dst)
            except (IOError, OSError) as e:
                log("could not replace %s: %s" % (dst, e))
                continue
            changed.append(name)
        new_record[name] = want
    if new_record != record:
        try:
            with open(record_path, "w") as f:
                json.dump(new_record, f, indent=2, sort_keys=True)
        except (IOError, OSError) as e:
            log("could not write %s: %s" % (record_path, e))

    for name, old_md5s in SHIPPED_APJ_MD5.items():
        for rel in (name, os.path.join(PROTECTED_DIRNAME, name.replace(".apj", "_SIYI-resolution.apj"))):
            src, dst = os.path.join(bundled_dir, rel), os.path.join(store_dir, rel)
            if os.path.isfile(src) and _lf_md5(dst) in old_md5s and _lf_md5(src) not in old_md5s:
                try:
                    _replace_file(src, dst)
                    changed.append(rel.replace(os.sep, "/"))
                except (IOError, OSError) as e:
                    log("could not replace %s: %s" % (dst, e))
    if changed:
        log("updated in %s: %s" % (store_dir, ", ".join(changed)))
    return changed


def _file_md5(path):
    try:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def _ver_text(v):
    return ".".join(str(p) for p in v)


def tidy_firmware_dir(firmware_dir, cube_type, current=None):
    """Keep <firmware_dir> tidy for one Cube after a build is added:
       - the current build (`current`, or the newest stock build in the folder) stays where it is;
       - older stock builds (4.7.3 or newer) move to <firmware_dir>/previous;
       - previous/ keeps only the MAX_PREVIOUS_CHOICES newest versions below the current one;
       - stock builds older than 4.7.3 are deleted wherever they are.
       protected/ and custom/ are never touched. Returns (archived, removed) file names."""
    archived, removed = [], []
    if not firmware_dir or not os.path.isdir(firmware_dir):
        return archived, removed
    prev_dir = os.path.join(firmware_dir, PREVIOUS_DIRNAME)

    def _rm(path, label):
        try:
            os.remove(path)
            removed.append(label)
        except Exception:
            pass

    top = []
    for fn in os.listdir(firmware_dir):
        v = stock_build_version(fn, cube_type)
        if v is not None and os.path.isfile(os.path.join(firmware_dir, fn)):
            top.append((v, fn))
    if current is not None:
        current = _version3(current)
    elif top:
        current = max(v for v, _fn in top)

    for v, fn in top:
        src = os.path.join(firmware_dir, fn)
        if not firmware_version_allowed(v):
            _rm(src, fn)
        elif current is not None and v < current:
            try:
                if not os.path.isdir(prev_dir):
                    os.makedirs(prev_dir)
                dst = os.path.join(prev_dir, fn)
                if os.path.exists(dst):
                    os.remove(dst)
                shutil.move(src, dst)
                archived.append(fn)
            except Exception:
                pass

    if os.path.isdir(prev_dir):
        kept = []
        for fn in os.listdir(prev_dir):
            fp = os.path.join(prev_dir, fn)
            v = stock_build_version(fn, cube_type)
            if v is None or not os.path.isfile(fp):
                continue
            if not firmware_version_allowed(v) or (current is not None and v >= current):
                _rm(fp, PREVIOUS_DIRNAME + "/" + fn)
            else:
                kept.append((v, fn))
        kept.sort(reverse=True)
        seen = set()
        n = 0
        for v, fn in kept:
            if v in seen or n >= MAX_PREVIOUS_CHOICES:
                _rm(os.path.join(prev_dir, fn), PREVIOUS_DIRNAME + "/" + fn)
                continue
            seen.add(v)
            n += 1
    return archived, removed


def _firmware_roots():
    """Folders holding staged / baked-in .apj files (each may have previous/ and protected/ subfolders)."""
    roots = []
    for d in ("/log/firmware", "/usr/bin/SoloWebUtility2/firmware", FIRMWARE_DIR,
              os.path.join(BASE_DIR, "firmware")):
        if d not in roots:
            roots.append(d)
    return roots


def _custom_dir():
    return os.path.join(PERSISTENT_FW_DIR if os.path.isdir(PERSISTENT_FW_DIR) else FIRMWARE_DIR, CUSTOM_DIRNAME)


def _apj_matches_cube(fn, is_green):
    fl = fn.lower()
    if is_green:
        return "green" in fl
    return "green" not in fl and any(t in fl for t in ("solo", "black", "cubesolo"))


def _choice(kind, path, version=None, extra=None):
    d = {"kind": kind, "path": path, "file": os.path.basename(path),
         "size": os.path.getsize(path) if os.path.isfile(path) else 0}
    if version:
        d["version"] = ".".join(str(p) for p in version)
    if extra:
        d.update(extra)
    return d


def list_firmware_choices(cube_type="solo"):
    """What the flash page can offer for this Cube:
       latest   -> exactly what a normal install flashes (get_latest_apj)
       previous -> up to 3 older stock builds of this Cube (4.7.3 or newer), newest first
       custom   -> protected builds + .apj files uploaded from the browser (any board; uploader.py checks the board)"""
    norm = normalize_cube_type(cube_type)
    is_green = (norm == "CubeGreen")
    try:
        tidy_firmware_dir(FIRMWARE_DIR, norm)   # writable folder only; baked copies are read as they are
    except Exception:
        pass
    latest_path = get_latest_apj(cube_type)
    latest_ver = parse_apj_version(os.path.basename(latest_path)) if latest_path else (0, 0, 0)

    previous = []
    if latest_path:
        found = {}
        latest_real = os.path.realpath(latest_path)
        for root in _firmware_roots():
            for d in (root, os.path.join(root, PREVIOUS_DIRNAME)):
                if not os.path.isdir(d):
                    continue
                for fn in sorted(os.listdir(d)):
                    fp = os.path.join(d, fn)
                    v = stock_build_version(fn, norm)
                    if v is None or not firmware_version_allowed(v) or v >= _version3(latest_ver):
                        continue
                    if not os.path.isfile(fp) or os.path.getsize(fp) <= 100000:
                        continue
                    if os.path.realpath(fp) == latest_real or v in found:
                        continue
                    found[v] = fp
        for v in sorted(found, reverse=True)[:MAX_PREVIOUS_CHOICES]:
            previous.append(_choice("previous", found[v], v))

    custom = []
    cdir = _custom_dir()
    if os.path.isdir(cdir):
        files = [os.path.join(cdir, fn) for fn in os.listdir(cdir) if fn.lower().endswith(".apj")]
        files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for fp in files:
            info = {}
            try:
                info = describe_apj(fp)
            except Exception:
                pass
            custom.append(_choice("custom", fp, None, {"board_id": info.get("board_id"),
                                                       "summary": info.get("summary", "")}))

    protected = []
    seen = set(os.path.basename(c["path"]).lower() for c in custom)
    for root in _firmware_roots():
        pdir = os.path.join(root, PROTECTED_DIRNAME)
        if not os.path.isdir(pdir):
            continue
        for fn in sorted(os.listdir(pdir)):
            fp = os.path.join(pdir, fn)
            if not fn.lower().endswith(".apj") or fn.lower() in seen or not os.path.isfile(fp):
                continue
            if not _apj_matches_cube(fn, is_green):
                continue
            seen.add(fn.lower())
            info = {}
            try:
                info = describe_apj(fp)
            except Exception:
                pass
            protected.append(_choice("custom", fp, parse_apj_version(fn),
                                     {"board_id": info.get("board_id"), "summary": info.get("summary", ""),
                                      "protected": True}))

    # A protected build that is byte-identical to the latest or a previous stock build is listed once,
    # under the stock entry (which then says it is the protected build, e.g. SIYI recording resolution).
    latest = _choice("latest", latest_path, latest_ver) if latest_path else None
    stock = ([latest] if latest else []) + previous
    if protected and stock:
        sums = {}
        for c in stock:
            sums.setdefault(_file_md5(c["path"]), c)
        unique = []
        for p in protected:
            twin = sums.get(_file_md5(p["path"]))
            if twin is not None and twin.get("same_as") is None:
                twin["same_as"] = p["file"]
                if "siyi" in p["file"].lower():
                    twin["features"] = "SIYI recording resolution"
                continue
            unique.append(p)
        protected = unique
    custom = protected + custom

    return {
        "cube": norm,
        "latest": latest,
        "previous": previous,
        "custom": custom,
    }


def describe_apj(path_or_text):
    """Validate an ArduPilot .apj (JSON with a base64 'image') and return its key fields.
    Raises ValueError with a readable reason if it is not a usable firmware file."""
    import json
    if isinstance(path_or_text, (bytes, str)) and len(path_or_text) < 4096 and os.path.isfile(path_or_text):
        with open(path_or_text, "rb") as f:
            text = f.read()
    else:
        text = path_or_text
    if len(text) > MAX_APJ_BYTES:
        raise ValueError("file is larger than %d MB" % (MAX_APJ_BYTES // (1024 * 1024)))
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    try:
        j = json.loads(text)
    except Exception:
        raise ValueError("not an ArduPilot .apj file (it is not JSON)")
    if not isinstance(j, dict) or not j.get("image") or "board_id" not in j:
        raise ValueError("not an ArduPilot .apj file (no firmware image / board_id)")
    try:
        board_id = int(j.get("board_id"))
    except Exception:
        raise ValueError("invalid board_id in .apj")
    return {"board_id": board_id,
            "image_size": j.get("image_size"),
            "summary": (j.get("summary") or j.get("description") or "")[:80],
            "git_identity": j.get("git_identity", "")}


def save_custom_apj(filename, content):
    """Store a browser-uploaded .apj in <firmware>/custom (keeps the newest 5).
    Returns the choice dict. Raises ValueError if the file is not a valid .apj."""
    info = describe_apj(content)
    base = os.path.basename((filename or "").replace("\\", "/")) or "custom.apj"
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    if not base.lower().endswith(".apj"):
        base += ".apj"
    if base.lower() in ("arducopter.apj", "arducopter_solo.apj", "arducopter_green.apj"):
        base = "custom_" + base
    cdir = _custom_dir()
    if not os.path.isdir(cdir):
        os.makedirs(cdir)
    dst = os.path.join(cdir, base)
    tmp = dst + ".part"
    data = content.encode("utf-8") if not isinstance(content, bytes) else content
    with open(tmp, "wb") as f:
        f.write(data)
    if os.path.exists(dst):
        os.remove(dst)
    os.rename(tmp, dst)
    files = [os.path.join(cdir, fn) for fn in os.listdir(cdir) if fn.lower().endswith(".apj")]
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    for old in files[MAX_CUSTOM_FILES:]:
        if old != dst:
            try:
                os.remove(old)
            except Exception:
                pass
    return _choice("custom", dst, None, {"board_id": info["board_id"], "summary": info["summary"]})


def resolve_firmware_choice(cube_type, path):
    """Return `path` only if it is one of the files list_firmware_choices() offers
    for this Cube (so the browser cannot point the flasher at an arbitrary file)."""
    if not path:
        return None
    choices = list_firmware_choices(cube_type)
    allowed = [c["path"] for c in choices["previous"] + choices["custom"]]
    if choices["latest"]:
        allowed.append(choices["latest"]["path"])
    real = os.path.realpath(path)
    for a in allowed:
        if os.path.realpath(a) == real:
            return a
    raise ValueError("%s is not an available firmware file for this Cube" % os.path.basename(path))


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def _safe_copy_file(src, dst):
    """
    Safely copy src to dst, skipping if src and dst are the same file
    to prevent shutil.Error: '... and ... are the same file'.
    """
    if not src or not os.path.exists(src):
        return False
    try:
        src_abs = os.path.abspath(src)
        dst_abs = os.path.abspath(dst)
        if src_abs == dst_abs:
            return True
        if os.path.exists(dst):
            if hasattr(os.path, "samefile"):
                try:
                    if os.path.samefile(src, dst):
                        return True
                except Exception:
                    pass
        dst_dir = os.path.dirname(dst)
        if dst_dir and not os.path.exists(dst_dir):
            try:
                compat.makedirs(dst_dir)
            except Exception:
                pass
        shutil.copyfile(src, dst)
        return True
    except Exception:
        try:
            _run_local("cp -f '%s' '%s' 2>/dev/null || true" % (src, dst))
            return os.path.exists(dst)
        except Exception:
            return False

def _run_local(cmd):
    """Run a shell command locally. Returns (rc, output_str)."""
    cwd_dir = TMP_UPDATES_DIR if os.path.exists(TMP_UPDATES_DIR) else None
    p = subprocess.Popen(
        cmd, shell=True, cwd=cwd_dir,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    out, _ = p.communicate()
    if sys.version_info[0] >= 3:
        out = out.decode("utf-8", "ignore")
    return p.returncode, out


# PTY and select for automatic interactive password input on Linux
try:
    import pty
    import select
except ImportError:
    pty = None
    select = None

SOLO_ROOT_PASSWORD = "TjSDBkAu"


def _controller_ssh_helper():
    """modules/controller_ssh.py (shared with Update Controller and the controller log viewer installer)."""
    d = os.path.join(BASE_DIR, "modules")
    if d not in sys.path:
        sys.path.insert(0, d)
    import controller_ssh
    return controller_ssh


def _run_with_ssh_auth(cmd, host="10.1.1.1", password=SOLO_ROOT_PASSWORD, timeout=600, _retry=True):
    """
    Run an ssh or scp command. If public key authentication works, it connects immediately.
    If the remote host asks for the password, it is answered once. OpenSSH asks on its controlling
    terminal, so the command runs under pty.fork(), which makes the pty exactly that (a pty that is
    only wired to stdin/stdout never gets the prompt when the utility runs as a service).
    When the Controller refuses the Solo's key (it was erased by a settings reset), the key is put back
    once, so the next transfers log in with it.
    """
    cwd_dir = TMP_UPDATES_DIR if os.path.exists(TMP_UPDATES_DIR) else None
    if pty is None or select is None:
        return _run_local(cmd)
    pid, master = pty.fork()
    if pid == 0:
        try:
            if cwd_dir:
                os.chdir(cwd_dir)
            os.execv("/bin/sh", ["sh", "-c", cmd])
        finally:
            os._exit(127)
    output = []
    start = time.time()
    prompts = 0
    status = None
    try:
        while True:
            if time.time() - start > timeout:
                try:
                    os.kill(pid, 9)
                except Exception:
                    pass
                break
            r, _, _ = select.select([master], [], [], 0.5)
            if not r:
                continue
            try:
                data = os.read(master, 2048)
            except OSError:
                break
            if not data:
                break
            output.append(data)
            tail = b"".join(output)[-120:].lower().rstrip()
            if tail.endswith(b"password:") and prompts == 0:
                prompts = 1
                os.write(master, (password + "\n").encode("utf-8"))
        try:
            _, status = os.waitpid(pid, 0)
        except OSError:
            status = None
    finally:
        try:
            os.close(master)
        except OSError:
            pass
    raw = b"".join(output).replace(b"\r", b"")
    out_str = raw.decode("utf-8", "ignore") if sys.version_info[0] >= 3 else raw
    if status is None:
        rc = 255
    elif os.WIFEXITED(status):
        rc = os.WEXITSTATUS(status)
    else:
        rc = -os.WTERMSIG(status)
    if _retry and host == CONTROLLER_IP and (prompts or "permission denied" in out_str.lower()):
        # the key was refused: restore it (once per process), so later transfers need no password
        try:
            _controller_ssh_helper().ensure_authorized()
        except Exception:
            pass
    return rc, out_str


def _ssh(cmd, host, saved_ssid=None, log_callback=None):
    """Run a command on a remote host (or locally if localhost/SOLO_IP)."""
    if not host or host in (SOLO_IP, "127.0.0.1", "localhost"):
        return _run_local(cmd)
    ssh_cmd = 'ssh %s %s@%s "%s"' % (SSH_OPTS, SSH_USER, host, cmd.replace('"', '\\"'))
    return _run_with_ssh_auth(ssh_cmd, host=host)


def _scp_to(local_path, remote_host, remote_path, saved_ssid=None, log_callback=None, progress_callback=None):
    """SCP a local file to a remote host (or copy locally if localhost/SOLO_IP)."""
    if not remote_host or remote_host in (SOLO_IP, "127.0.0.1", "localhost"):
        dst_dir = os.path.dirname(remote_path)
        if dst_dir and not os.path.exists(dst_dir):
            compat.makedirs(dst_dir)
        shutil.copyfile(local_path, remote_path)
        if progress_callback:
            try:
                progress_callback(100)
            except Exception:
                pass
        return 0, "Transfer successful"
    scp_cmd = 'scp %s "%s" %s@%s:"%s"' % (
        SSH_OPTS, local_path, SSH_USER, remote_host, remote_path
    )
    return _run_with_ssh_auth(scp_cmd, host=remote_host, timeout=900)


def _check_image_contents(path, prefix, log=None):
    """Raise IOError unless the package holds uImage, u-boot.imx and a <prefix>*.squashfs image
    (catches a Solo image saved as the controller package, or the reverse)."""
    import tarfile
    try:
        tf = tarfile.open(path, "r:gz")
        try:
            names = [os.path.basename(n) for n in tf.getnames()]
        finally:
            tf.close()
    except Exception as e:
        raise IOError("%s is not a readable firmware package (%s). Nothing was changed." % (path, e))
    ok = ("uImage" in names and "u-boot.imx" in names and
          any(n.startswith(prefix) and n.endswith(".squashfs") for n in names))
    if not ok:
        raise IOError("%s does not contain the expected %s*.squashfs firmware image (found: %s). "
                      "Nothing was changed." % (path, prefix, ", ".join(names)))
    if log:
        log("[✓] %s contains the %s image." % (os.path.basename(path), prefix.rstrip("-")), "SUCCESS")


def _read_md5_hash(md5_path):
    """Return the hex digest from a .md5 file (tolerates CRLF), or '' if unreadable."""
    try:
        with open(md5_path, "rb") as f:
            parts = f.read().decode("ascii", "ignore").strip().split()
        return parts[0].lower() if parts else ""
    except Exception:
        return ""


def _write_md5_file(md5_path, digest, filename):
    """Write '<digest>  <filename>' with a Unix LF ending. The Solo/Artoo initramfs
    updater runs BusyBox md5sum -c, which keeps a trailing CR as part of the filename,
    so a CRLF .md5 (written on Windows) makes the update fail silently."""
    with open(md5_path, "wb") as f:
        f.write(("%s  %s\n" % (digest, filename)).encode("ascii"))


def _get_file_md5(filepath):
    h = hashlib.md5()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def release_mavlink_connections():
    """Release/pause any active MAVLink sockets in the web server before flashing."""
    try:
        import cockpit_mgr
        if hasattr(cockpit_mgr, "mav_client") and cockpit_mgr.mav_client:
            cockpit_mgr.mav_client.paused = True
            if cockpit_mgr.mav_client.sock:
                try:
                    cockpit_mgr.mav_client.sock.close()
                except Exception:
                    pass
                cockpit_mgr.mav_client.sock = None
    except Exception:
        pass
    try:
        from modules import telemetry
        if hasattr(telemetry, "mav_client") and telemetry.mav_client:
            telemetry.mav_client.paused = True
            if telemetry.mav_client.sock:
                try:
                    telemetry.mav_client.sock.close()
                except Exception:
                    pass
                telemetry.mav_client.sock = None
    except Exception:
        pass


def bake_web_utility_into_tar(tar_path, app_base_dir=None, log_func=None):
    """
    Inject SoloWebUtility2 application files and /etc/rc.local startup entry
    into 3dr-solo.tar.gz, then regenerate the .md5 checksum file.
    """
    import tarfile
    try:
        import StringIO
        from StringIO import StringIO
    except ImportError:
        from io import BytesIO as StringIO

    if not os.path.isfile(tar_path):
        if log_func:
            log_func("[!] Cannot bake into tarball: %s does not exist" % tar_path, "WARNING")
        return False

    if app_base_dir is None:
        app_base_dir = os.path.dirname(os.path.abspath(__file__))

    if log_func:
        log_func("[*] Baking SoloWebUtility2 into %s..." % os.path.basename(tar_path), "INFO")

    tmp_dir = os.path.dirname(tar_path)
    tmp_path = os.path.join(tmp_dir, "3dr-solo-baked.tar.gz.tmp")
    if os.path.exists(tmp_path):
        try:
            os.remove(tmp_path)
        except Exception:
            pass

    TOP_FILES = [
        "app.py", "webcore.py", "compat.py", "param_fetch.py",
        "auth.py", "change_password.py", "presets.py", "param_mgr.py", "wifi_mgr.py",
        "flash_mgr.py", "pair_mgr.py", "calib_mgr.py", "controller_mgr.py",
        "cockpit_mgr.py", "osd_menu.py", "version_mgr.py", "arducopter_builder.py", "version.json"
    ]
    TREE_DIRS = ["modules", "templates", "static", "bin"]
    SKIP_EXTS = (".pyc", ".pyo", ".apk", ".idsig")
    SKIP_DIRS = ("__pycache__", ".git", "firmware", "firmware_files", "cache_staging", "tmp_updates", "build", "dist", "docs")

    rc_local_content = (
        "#!/bin/sh -e\n"
        "#\n"
        "# rc.local\n"
        "#\n"
        "# This script is executed at the end of each multiuser runlevel.\n"
        "# Make sure that the script will \"exit 0\" on success or any other\n"
        "# value on error.\n"
        "\n"
        "# Start 3DR Solo Web Utility on port 80\n"
        "if [ -x /etc/init.d/solowebutility ]; then\n"
        "    /etc/init.d/solowebutility start || true\n"
        "elif [ -f /log/SoloWebUtility2/solo_web_app.py ]; then\n"
        "    cd /log/SoloWebUtility2 && nohup /usr/bin/python /log/SoloWebUtility2/solo_web_app.py 80 </dev/null >/tmp/solo_web.log 2>&1 &\n"
        "elif [ -f /log/SoloWebUtility2/app.py ]; then\n"
        "    cd /log/SoloWebUtility2 && nohup /usr/bin/python /log/SoloWebUtility2/app.py 80 </dev/null >/tmp/solo_web.log 2>&1 &\n"
        "elif [ -f /usr/bin/SoloWebUtility2/solo_web_app.py ]; then\n"
        "    cd /usr/bin/SoloWebUtility2 && nohup /usr/bin/python /usr/bin/SoloWebUtility2/solo_web_app.py 80 </dev/null >/tmp/solo_web.log 2>&1 &\n"
        "elif [ -f /usr/bin/SoloWebUtility2/app.py ]; then\n"
        "    cd /usr/bin/SoloWebUtility2 && nohup /usr/bin/python /usr/bin/SoloWebUtility2/app.py 80 </dev/null >/tmp/solo_web.log 2>&1 &\n"
        "fi\n"
        "\n"
        "exit 0\n"
    )

    try:
        with tarfile.open(tar_path, "r:gz") as tin:
            members = tin.getmembers()
            with tarfile.open(tmp_path, "w:gz") as tout:
                # Copy existing members (skip any existing rc.local or SoloWebUtility2 files to avoid duplicates)
                for m in members:
                    if m.name in ("etc/rc.local", "./etc/rc.local") or "SoloWebUtility" in m.name:
                        continue
                    if m.isreg():
                        tout.addfile(m, tin.extractfile(m))
                    else:
                        tout.addfile(m)

                # Add etc/rc.local
                ti_rc = tarfile.TarInfo(name="etc/rc.local")
                ti_rc.size = len(rc_local_content)
                ti_rc.mode = 0o755
                ti_rc.mtime = int(time.time())
                rc_bytes = rc_local_content.encode("utf-8") if sys.version_info[0] >= 3 else rc_local_content
                tout.addfile(ti_rc, StringIO(rc_bytes))

                # Add SoloWebUtility2 application files under usr/bin/SoloWebUtility2/
                injected_count = 0
                for fn in TOP_FILES:
                    fp = os.path.join(app_base_dir, fn)
                    if os.path.isfile(fp):
                        arcname = "usr/bin/SoloWebUtility2/%s" % fn
                        tout.add(fp, arcname=arcname)
                        injected_count += 1

                for td in TREE_DIRS:
                    dir_path = os.path.join(app_base_dir, td)
                    if os.path.isdir(dir_path):
                        for root, d_list, f_list in os.walk(dir_path):
                            d_list[:] = [d for d in d_list if d not in SKIP_DIRS]
                            for fn in f_list:
                                if fn.endswith(SKIP_EXTS):
                                    continue
                                fp = os.path.join(root, fn)
                                rel = os.path.relpath(fp, app_base_dir).replace("\\", "/")
                                arcname = "usr/bin/SoloWebUtility2/%s" % rel
                                tout.add(fp, arcname=arcname)
                                injected_count += 1

        # Replace original tarball with baked version
        if os.path.exists(tar_path):
            try:
                os.remove(tar_path)
            except Exception:
                pass
        os.rename(tmp_path, tar_path)

        # Regenerate MD5
        md5_calc = hashlib.md5()
        with open(tar_path, "rb") as f:
            while True:
                buf = f.read(65536)
                if not buf:
                    break
                md5_calc.update(buf)
        digest = md5_calc.hexdigest()
        md5_file = tar_path + ".md5"
        base_name = os.path.basename(tar_path)
        with open(md5_file, "w") as f:
            f.write("%s  %s\n" % (digest, base_name))

        if log_func:
            log_func("[OK] Baked SoloWebUtility2 (%d files) into %s (MD5: %s)." % (
                injected_count, base_name, digest[:8]
            ), "SUCCESS")
        return True
    except Exception as ex:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        if log_func:
            log_func("[!] Failed baking SoloWebUtility2 into tarball: %s" % str(ex), "WARNING")
        return False


# ---------------------------------------------------------------------------
# FlashManager
# ---------------------------------------------------------------------------

# 3DR's original /usr/bin/pixhawk.py only looks for the Cube under this name. An ArduPilot Cube
# shows up as /dev/serial/by-id/usb-ArduPilot_CubeSolo_...-if00, so that script never finds it
# (create_usb_serial() returns None and --load dies with a TypeError). Open Solo's looks for usb*.
STOCK_3DR_USB_PATTERN    = "/dev/serial/by-id/usb-3D_Robotics*"


def solo_has_open_solo():
    """True when the Solo runs Open Solo. A never-updated Solo has a /usr/bin/pixhawk.py too, but
    it is 3DR's original, which looks for the Cube only as usb-3D_Robotics* and cannot flash an
    ArduPilot Cube; that one does not count."""
    if not os.path.isfile(OPEN_SOLO_PIXHAWK):
        return False
    try:
        with open(OPEN_SOLO_PIXHAWK, "rb") as f:
            src = f.read()
    except (IOError, OSError):
        return True
    m = re.search(br'^dev_pattern_usb\s*=\s*["\']([^"\']*)["\']', src, re.M)
    if m and m.group(1) == STOCK_3DR_USB_PATTERN.encode("ascii"):
        return False
    return True


def read_pending_cube_flash():
    """The parked Cube update left by Full Install, as a dict, or None."""
    try:
        with open(PENDING_CUBE_INFO) as f:
            info = json.load(f)
    except Exception:
        return None
    if not isinstance(info, dict) or not os.path.isfile(PENDING_CUBE_APJ):
        return None
    return info


def _write_pending_cube_info(info):
    compat.makedirs(PENDING_CUBE_DIR)
    tmp = PENDING_CUBE_INFO + ".new"
    with open(tmp, "w") as f:
        json.dump(info, f, indent=2, sort_keys=True)
    os.rename(tmp, PENDING_CUBE_INFO)


def clear_pending_cube_flash():
    shutil.rmtree(PENDING_CUBE_DIR, ignore_errors=True)


def _take_pending_lock():
    """Only one copy of the utility may run the parked Cube update. True if this one got it."""
    try:
        if os.path.isdir(PENDING_CUBE_LOCK) and time.time() - os.path.getmtime(PENDING_CUBE_LOCK) > PENDING_CUBE_LOCK_STALE:
            os.rmdir(PENDING_CUBE_LOCK)
    except OSError:
        pass
    try:
        os.mkdir(PENDING_CUBE_LOCK)
        return True
    except OSError:
        return False


def _release_pending_lock():
    try:
        os.rmdir(PENDING_CUBE_LOCK)
    except OSError:
        pass


def _other_pixhawk_running():
    """True while another pixhawk.py (e.g. Open Solo's boot-time 'pixhawk.py -i') is running."""
    me = os.getpid()
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit() and int(p) != me]
    except OSError:
        return False
    for pid in pids:
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                cmd = f.read()
        except Exception:
            continue
        if b"pixhawk.py" in cmd:
            return True
    return False


def _md5_or_none(path):
    try:
        return _get_file_md5(path) if os.path.isfile(path) else None
    except Exception:
        return None


def append_cube_update_log(line):
    """One line into /log/solowebutility_cube_update.log (kept under CUBE_UPDATE_LOG_MAX)."""
    try:
        if os.path.isfile(CUBE_UPDATE_LOG) and os.path.getsize(CUBE_UPDATE_LOG) > CUBE_UPDATE_LOG_MAX:
            with open(CUBE_UPDATE_LOG, "rb") as f:
                f.seek(-CUBE_UPDATE_LOG_MAX // 2, 2)
                keep = f.read()
            with open(CUBE_UPDATE_LOG, "wb") as f:
                f.write(keep)
        if not isinstance(line, bytes):
            line = line.encode("utf-8", "replace")
        with open(CUBE_UPDATE_LOG, "ab") as f:
            f.write(line + b"\n")
    except Exception:
        pass


def _reboot_solo():
    """Restart the Solo (i.MX6) in 5 s; the Cube keeps running."""
    os.system("sync")
    subprocess.Popen("sleep 5 && reboot", shell=True)


def release_cube_bootloader(log=None):
    """Run bin/cube_bootloader.py: if the Cube was left in its bootloader, start its firmware.
    Returns its result word (running / released / still-in-bootloader / no-usb / busy / error)."""
    log = log or (lambda m: None)
    if not os.path.isfile(CUBE_BOOTLOADER_TOOL):
        return "error"
    try:
        proc = subprocess.Popen([sys.executable or "python", CUBE_BOOTLOADER_TOOL],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = proc.communicate()[0]
    except Exception as ex:
        log("    cube_bootloader.py: %s" % ex)
        return "error"
    if not isinstance(out, str):
        out = out.decode("utf-8", "replace")
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    for l in lines[:-1]:
        log("    %s" % l)
    return lines[-1] if lines else "error"


def _read_tail(path, limit):
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - limit))
        data = f.read()
    if size > limit:
        data = ("[... first %d bytes left out ...]\n" % (size - limit)).encode("ascii") + data
    return data


def _cmd_output(cmd):
    try:
        p = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = p.communicate()[0]
        return out if isinstance(out, bytes) else out.encode("utf-8", "replace")
    except Exception as ex:
        return ("(%s)" % ex).encode("utf-8", "replace")


def build_log_bundle(files=None, version=None):
    """(filename, zip bytes) with the utility, install, Cube update and Open Solo logs plus a short
    summary of the Solo, for the Firmware page's Download logs button."""
    import io as _io
    files = LOG_BUNDLE_FILES if files is None else files
    stamp = time.strftime("%Y%m%d-%H%M%S")
    buf = _io.BytesIO()
    zf = zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED)
    summary = []
    summary.append("Solo Web Utility %s logs, %s" % (version or "?", time.strftime("%Y-%m-%d %H:%M:%S")))
    summary.append("Open Solo /usr/bin/pixhawk.py: %s" % ("yes" if solo_has_open_solo() else "no (3DR software)"))
    for name, cmd in (("Solo version (/VERSION)", "cat /VERSION 2>/dev/null"),
                      ("Cube version (/PIX_VERSION)", "cat /PIX_VERSION 2>/dev/null"),
                      ("/firmware", "ls -la /firmware /firmware/loaded 2>&1"),
                      ("/log/firmware", "ls -la /log/firmware /log/firmware/pending_cube 2>&1"),
                      ("/log/updates", "ls -la /log/updates 2>&1"),
                      ("USB devices", "ls -la /dev/serial/by-id 2>&1"),
                      ("uptime", "uptime 2>&1"),
                      ("disk", "df -h 2>&1")):
        summary.append("")
        summary.append("== %s" % name)
        summary.append(_cmd_output(cmd).decode("utf-8", "replace").rstrip())
    zf.writestr("summary.txt", ("\n".join(summary) + "\n").encode("utf-8"))
    for p in files:
        if os.path.isfile(p):
            try:
                zf.writestr(p.strip("/").replace("/", "_"), _read_tail(p, LOG_BUNDLE_TAIL))
            except Exception as ex:
                zf.writestr(p.strip("/").replace("/", "_") + ".error.txt", str(ex))
    zf.close()
    return ("solo_logs_%s.zip" % stamp, buf.getvalue())


def _stop_process_group(proc):
    """Stop proc and everything it started (it runs in its own process group)."""
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        try:
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, sig)
            else:
                proc.kill()
        except Exception:
            pass
        for _ in range(30):
            if proc.poll() is not None:
                break
            time.sleep(0.1)


class FlashManager(object):
    def __init__(self):
        self.is_flashing  = False
        self.progress     = 0
        self.current_stage = "Idle"
        self.log_buffer   = []
        self.status       = "ready"   # ready | running | success | error
        self.lock         = threading.Lock()

    # -----------------------------------------------------------------------
    # Logging
    # -----------------------------------------------------------------------
    def log(self, message, level="INFO"):
        ts    = time.strftime("%H:%M:%S")
        entry = {"time": ts, "level": level, "message": message}
        with self.lock:
            self.log_buffer.append(entry)
            if len(self.log_buffer) > 600:
                self.log_buffer = self.log_buffer[-600:]
        print("[%s] [%s] %s" % (ts, level, message))
        if getattr(self, "_cube_log_on", False):
            append_cube_update_log("%s [%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), level, message))

    # -----------------------------------------------------------------------
    # State access
    # -----------------------------------------------------------------------
    def get_state(self):
        with self.lock:
            return {
                "is_flashing":   self.is_flashing,
                "progress":      self.progress,
                "current_stage": self.current_stage,
                "status":        self.status,
                "logs":          list(self.log_buffer)
            }

    def reset_state(self):
        with self.lock:
            self.is_flashing  = False
            self.progress     = 0
            self.current_stage = "Idle"
            self.status       = "ready"
            self.log_buffer   = []

    def _set(self, stage=None, progress=None):
        with self.lock:
            if stage    is not None: self.current_stage = stage
            if progress is not None: self.progress      = progress

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------
    def start_flash(self, cube_type="solo", install_mode="full", firmware_path=None):
        try:
            import cockpit_mgr
            if cockpit_mgr.is_vehicle_armed():
                return False, "SAFETY INTERLOCK: Cannot install firmware while vehicle is ARMED!"
        except Exception:
            pass
        if self.is_flashing:
            return False, "Flashing already in progress."
        try:
            chosen = resolve_firmware_choice(cube_type, firmware_path)
        except ValueError as e:
            return False, "Firmware selection rejected: %s" % e
        self.reset_state()
        self.is_flashing = True
        self.status      = "running"
        self._apj_override = chosen     # None = newest version (normal behaviour)
        t = threading.Thread(target=self._pipeline, args=(cube_type, install_mode))
        t.daemon = True
        t.start()
        return True, "Firmware installation pipeline started."

    # -----------------------------------------------------------------------
    # Internal command runner
    # -----------------------------------------------------------------------
    def _run(self, cmd, host=None, label=""):
        """Run command locally or remotely; log all output; return rc."""
        location = " @%s" % host if host else ""
        self.log("[CMD%s] %s" % (location, cmd), "INFO")
        if host:
            saved_ssid = getattr(self, "saved_ssid", None)
            rc, out = _ssh(cmd, host, saved_ssid=saved_ssid, log_callback=self.log)
        else:
            rc, out = _run_local(cmd)
        for line in out.splitlines():
            l = line.strip()
            if l:
                self.log("    %s" % l, "INFO")
        if rc != 0:
            self.log("[!] Command returned rc=%d" % rc, "WARNING")
        return rc

    def _check_package(self, name):
        """Locate a package in /log/firmware, check it against its .md5, return (path, md5)."""
        path = find_package(name)
        if not path:
            raise IOError("Full Install needs %s in %s, but it is missing. Run the Solo Web Utility "
                          "installer again (Windows .exe or Android app) to copy the firmware packages "
                          "to the Solo, then retry. Nothing was changed." % (name, PERSISTENT_FW_DIR))
        digest = _get_file_md5(path)
        md5_path = path + ".md5"
        expected = _read_md5_hash(md5_path) if os.path.exists(md5_path) else ""
        if expected and expected != digest:
            raise IOError("%s is corrupt (MD5 %s, expected %s). Run the Solo Web Utility installer again "
                          "(Windows .exe or Android app) to replace it. Nothing was changed." % (path, digest, expected))
        if not expected:
            try:
                _write_md5_file(md5_path, digest, name)
            except Exception:
                pass
        self.log("[✓] %s  %s  (%s)" % (digest, path, _fmt_size(os.path.getsize(path))), "SUCCESS")
        return path, digest

    def _full_install_preflight(self):
        self.log("[*] Full Install pre-flight checks...", "INFO")
        self._solo_src, self._solo_md5 = self._check_package(SOLO_TAR_NAME)
        self._ctrl_src, self._ctrl_md5 = self._check_package(CTRL_TAR_NAME)
        _check_image_contents(self._solo_src, "3dr-solo-", self.log)
        _check_image_contents(self._ctrl_src, "3dr-controller-", self.log)

        # The settings reset empties the RWFS overlay; refuse to run on an unexpected layout.
        rw_dev = _mount_source(COPTER_RW_MOUNT)
        if rw_dev != COPTER_RW_DEVICE:
            raise IOError("Settings overlay %s is not mounted from %s (found: %s). Aborting before any change." % (
                COPTER_RW_MOUNT, COPTER_RW_DEVICE, rw_dev))
        log_dev = _mount_source("/log")
        if log_dev != LOG_DEVICE:
            raise IOError("/log is not mounted from %s (found: %s). Aborting before any change." % (LOG_DEVICE, log_dev))

        need = os.path.getsize(self._solo_src) + 20 * 1024 * 1024
        if os.path.realpath(self._solo_src).startswith(LOG_UPDATES_DIR + "/"):
            need = 0
        free = _free_bytes("/log")
        if 0 <= free < need:
            raise IOError("/log has %s free, %s needed to stage the copter update." % (_fmt_size(free), _fmt_size(need)))
        self.log("[✓] Pre-flight OK: packages verified, overlay %s on %s, /log on %s (%s free)." % (
            COPTER_RW_MOUNT, COPTER_RW_DEVICE, LOG_DEVICE, _fmt_size(free)), "SUCCESS")

    def _open_solo_after_install(self, install_mode):
        """Open Solo version that will run once this job is done: the one in the copter package for a
        Full Install, the running one (/VERSION) for Cube Only. None if it cannot be read."""
        import version_mgr
        if install_mode == "full":
            self.log("[*] Reading the Open Solo version in %s..." % SOLO_TAR_NAME, "INFO")
            ver = version_mgr.read_image_open_solo_version(self._solo_src)
            where = "in %s" % SOLO_TAR_NAME
        else:
            ver = version_mgr.read_open_solo_version()
            where = "on this Solo"
        if ver is None:
            self.log("[!] The Open Solo version %s could not be read: treating it as older than 4.1.0 "
                     "(MAVLink 1)." % where, "WARNING")
        else:
            self.log("[*] Open Solo version %s: %s" % (where, version_mgr.format_open_solo_version(ver)), "INFO")
        return ver

    def _stage_copter_update(self):
        """COPY (never move) the copter package from /log/firmware into a clean /log/updates.
        Does not arm the update -- see _arm_copter_update_and_reboot()."""
        self.log("[*] Staging copter update: COPY %s -> %s/%s" % (self._solo_src, LOG_UPDATES_DIR, SOLO_TAR_NAME), "INFO")
        if not os.path.isdir(LOG_UPDATES_DIR):
            compat.makedirs(LOG_UPDATES_DIR)
        # The initramfs installs the LAST *.tar.gz it finds in /log/updates, so leave exactly one.
        for name in os.listdir(LOG_UPDATES_DIR):
            p = os.path.join(LOG_UPDATES_DIR, name)
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
            except Exception as e:
                raise IOError("Could not clean %s (%s)" % (p, e))
        dst = os.path.join(LOG_UPDATES_DIR, SOLO_TAR_NAME)
        shutil.copyfile(self._solo_src, dst)
        staged_md5 = _get_file_md5(dst)
        if staged_md5 != self._solo_md5:
            raise IOError("Staged copy %s has MD5 %s, expected %s" % (dst, staged_md5, self._solo_md5))
        _write_md5_file(dst + ".md5", staged_md5, SOLO_TAR_NAME)
        self.log("[✓] Staged %s (%s), LF checksum written: %s  %s" % (
            dst, _fmt_size(os.path.getsize(dst)), staged_md5, SOLO_TAR_NAME), "SUCCESS")
        for name in (SOLO_TAR_NAME, CTRL_TAR_NAME):
            if not find_package(name) or not os.path.realpath(find_package(name)).startswith(PERSISTENT_FW_DIR + "/"):
                self.log("[!] Note: %s is not in %s (it will not be available for the next Full Install)." % (name, PERSISTENT_FW_DIR), "WARNING")

    def _ctrl_cmd(self, cmd, what):
        """Run cmd on the controller; return (rc, output). '$' and '`' are escaped so they are
        evaluated on the controller, not by the Solo's local shell."""
        safe = cmd.replace("\\", "\\\\").replace("$", "\\$").replace("`", "\\`")
        self.log("[CMD @%s] %s" % (CONTROLLER_IP, cmd), "INFO")
        rc, out = _ssh(safe, CONTROLLER_IP, saved_ssid=getattr(self, "saved_ssid", None), log_callback=self.log)
        if rc != 0:
            self.log("[!] Controller command failed (%s), rc=%s" % (what, rc), "WARNING")
            for line in out.splitlines()[-5:]:
                if line.strip():
                    self.log("    %s" % line.strip(), "INFO")
        return rc, out

    def _stage_controller_update(self):
        """Stage 3dr-controller.tar.gz on the controller and arm it -- only after it is verified there.
        Raises IOError (nothing armed on the controller or the copter) on any failure."""
        size = os.path.getsize(self._ctrl_src)
        md5 = self._ctrl_md5 or _get_file_md5(self._ctrl_src)
        dst = "/log/updates/" + CTRL_TAR_NAME
        not_armed = " Nothing was armed on the Controller or the Solo; fix this and run Full Install again."

        self._set("Stage 3/3 — Staging Controller Update", 72)
        self.log("\n[STAGE 3] Staging the Controller update (%s)..." % CONTROLLER_IP, "STAGE")

        # 1. Reachable? Clear any earlier staging (old packages, half-copies, flags).
        rc, out = self._ctrl_cmd(
            "mkdir -p /log/updates && rm -f /log/updates/UPDATE /log/updates/RESETSETTINGS "
            "/log/updates/FACTORYRESET /log/updates/UPDATEFAILED /log/updates/*.tar.gz /log/updates/*.md5 "
            "/log/updates/*.part /tmp/updates/3dr-controller.tar.gz* && echo CLEAN_OK",
            "prepare /log/updates")
        if rc != 0 or "CLEAN_OK" not in out:
            raise IOError("Could not reach or prepare the Controller (%s) over SSH (rc=%s)." % (CONTROLLER_IP, rc) + not_armed)

        # 2. Enough room in the controller's /log?
        rc, out = self._ctrl_cmd("echo FREEKB=$(df -k /log | awk 'NR>1 {print $(NF-2)}' | tail -n 1)", "check free space")
        m = re.search(r"FREEKB=(\d+)", out)
        if rc != 0 or not m:
            raise IOError("Could not read the Controller's free space in /log." + not_armed)
        free = int(m.group(1)) * 1024
        if free < size + 10 * 1024 * 1024:
            raise IOError("The Controller has %s free in /log, but %s is needed for its update." % (
                _fmt_size(free), _fmt_size(size + 10 * 1024 * 1024)) + not_armed)
        self.log("[✓] Controller reachable, %s free in /log." % _fmt_size(free), "SUCCESS")

        # 3. Copy straight into /log/updates (a .part name until verified).
        self._set(progress=76)
        self.log("[*] Copying %s (%s) to the Controller..." % (CTRL_TAR_NAME, _fmt_size(size)), "INFO")
        rc, out = _scp_to(self._ctrl_src, CONTROLLER_IP, dst + ".part",
                          saved_ssid=getattr(self, "saved_ssid", None), log_callback=self.log)
        if rc != 0:
            for line in out.splitlines()[-5:]:
                if line.strip():
                    self.log("    %s" % line.strip(), "INFO")
            self._ctrl_cmd("rm -f %s.part" % dst, "remove partial copy")
            raise IOError("Copying %s to the Controller failed (rc=%s)." % (CTRL_TAR_NAME, rc) + not_armed)

        # 4. Verify size and MD5 on the controller itself, then give it its real name + LF .md5.
        self._set(progress=84)
        rc, out = self._ctrl_cmd(
            "sync; echo SIZE=$(wc -c < %(d)s.part) MD5=$(md5sum %(d)s.part | cut -d ' ' -f 1)" % {"d": dst},
            "verify copy")
        ms = re.search(r"SIZE=\s*(\d+)", out)
        mm = re.search(r"MD5=([0-9a-f]{32})", out)
        got_size = int(ms.group(1)) if ms else -1
        got_md5 = mm.group(1) if mm else "?"
        if got_size != size or got_md5 != md5:
            self._ctrl_cmd("rm -f %s.part" % dst, "remove bad copy")
            raise IOError("The copy on the Controller does not match (size %s / MD5 %s, expected %s / %s)." % (
                got_size, got_md5, size, md5) + not_armed)
        rc, out = self._ctrl_cmd(
            "mv %(d)s.part %(d)s && echo '%(m)s  %(n)s' > %(d)s.md5 && sync && "
            "ls /log/updates/*.tar.gz | wc -l | sed 's/^ */TARS=/'" % {"d": dst, "m": md5, "n": CTRL_TAR_NAME},
            "finalize copy")
        mt = re.search(r"TARS=(\d+)", out)
        if rc != 0 or not mt or mt.group(1) != "1":
            raise IOError("Could not finish staging the Controller update (expected exactly one package in "
                          "/log/updates)." + not_armed)
        self.log("[✓] Controller package verified on the Controller (MD5 %s)." % md5, "SUCCESS")

        # 5. Arm (UPDATE + RESETSETTINGS) and confirm the flags exist.
        self._set(progress=90)
        rc, out = self._ctrl_cmd(
            "touch /log/updates/UPDATE /log/updates/RESETSETTINGS && sync && "
            "[ -f /log/updates/UPDATE ] && [ -f /log/updates/RESETSETTINGS ] && echo ARMED_OK",
            "arm controller update")
        if rc != 0 or "ARMED_OK" not in out:
            self._ctrl_cmd("rm -f /log/updates/UPDATE /log/updates/RESETSETTINGS", "disarm")
            raise IOError("Could not arm the Controller update." + not_armed)
        self.log("[✓] Controller update armed (UPDATE + RESETSETTINGS).", "SUCCESS")

    def _arm_copter_update_and_reboot(self):
        """Arm the copter update with UPDATE only (never RESETSETTINGS, which would reformat /log),
        then -- in a detached shell -- empty the settings overlay and reboot.
        The initramfs then reflashes LATEST from /log/updates; /log/firmware is untouched."""
        for flag in ("RESETSETTINGS", "FACTORYRESET", "UPDATEFAILED"):
            try:
                os.remove(os.path.join(LOG_UPDATES_DIR, flag))
            except OSError:
                pass
        if not os.path.isfile(os.path.join(LOG_UPDATES_DIR, SOLO_TAR_NAME + ".md5")):
            raise IOError("Copter update is not staged in %s" % LOG_UPDATES_DIR)
        open(os.path.join(LOG_UPDATES_DIR, "UPDATE"), "w").close()
        self.log("[✓] Copter update armed: %s/UPDATE (no RESETSETTINGS -- /log/firmware is preserved)." % LOG_UPDATES_DIR, "SUCCESS")

        script = (
            "exec >>%(log)s 2>&1; echo \"=== Full Install reboot $(date) ===\"; "
            "sleep 3; sync; "
            "if grep -q '^%(dev)s %(rw)s ' /proc/mounts; then "
            "  cd %(rw)s && for f in * .[!.]* ..?*; do "
            "    [ -e \"$f\" ] || [ -L \"$f\" ] || continue; "
            "    [ \"$f\" = lost+found ] && continue; "
            "    rm -rf \"$f\"; "
            "  done; cd /; echo 'settings overlay emptied'; "
            "else echo 'overlay not mounted as expected - NOT emptied'; fi; "
            "ls -l %(fw)s %(upd)s; sync; reboot"
        ) % {"log": INSTALL_LOG, "dev": COPTER_RW_DEVICE, "rw": COPTER_RW_MOUNT,
             "fw": PERSISTENT_FW_DIR, "upd": LOG_UPDATES_DIR}
        self.log("[*] Settings reset: emptying %s (on %s) and rebooting in 3 s; log in %s" % (
            COPTER_RW_MOUNT, COPTER_RW_DEVICE, INSTALL_LOG), "INFO")
        devnull = open(os.devnull, "w")
        subprocess.Popen(["nohup", "sh", "-c", script], cwd="/", stdout=devnull, stderr=devnull,
                         stdin=devnull, close_fds=True)

    def _find_pixhawk(self):
        if solo_has_open_solo():
            return OPEN_SOLO_PIXHAWK
        return PIXHAWK_BINS[-1]  # bundled; never 3DR's original /usr/bin/pixhawk.py

    def _run_pixhawk_load(self, pixhawk_bin, timeout=None):
        """Run '<pixhawk.py> --load /firmware/arducopter.apj' in its own process group, log its
        output, and return its exit code. If it is still running after `timeout` seconds, or its
        uploader is still running CUBE_FLASH_EXIT_GRACE seconds after pixhawk.py itself exited,
        the whole group is stopped, so a Cube that never enters its bootloader cannot hang the
        install. Returns None when pixhawk.py had to be stopped."""
        timeout = CUBE_FLASH_TIMEOUT if timeout is None else timeout
        cmd = "%s --load /firmware/arducopter.apj" % pixhawk_bin
        self.log("[*] %s" % cmd, "INFO")
        kw = {}
        if hasattr(os, "setsid"):
            kw["preexec_fn"] = os.setsid
        proc = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
        lines = queue_mod.Queue()

        def _reader():
            try:
                for raw in iter(proc.stdout.readline, b""):
                    lines.put(raw)
            except Exception:
                pass
            lines.put(None)
        t = threading.Thread(target=_reader)
        t.daemon = True
        t.start()

        deadline = time.time() + timeout
        exited_at = None
        stopped = False
        while True:
            try:
                raw = lines.get(timeout=0.5)
            except queue_mod.Empty:
                raw = b""
            if raw is None:
                break
            if raw:
                if not isinstance(raw, str):
                    raw = raw.decode("utf-8", "replace")
                l = raw.rstrip()
                if l:
                    self.log("    %s" % l, "INFO")
            now = time.time()
            if exited_at is None and proc.poll() is not None:
                exited_at = now
            if exited_at is None and now > deadline:
                self.log("[!] pixhawk.py did not finish within %d minutes; stopping it." % (timeout // 60), "ERROR")
                _stop_process_group(proc)
                stopped = True
                break
            if exited_at is not None and now - exited_at > CUBE_FLASH_EXIT_GRACE:
                self.log("[!] The uploader was still running after pixhawk.py finished; stopping it.", "WARNING")
                _stop_process_group(proc)
                break
        if proc.poll() is None:
            _stop_process_group(proc)
        return None if stopped else proc.poll()

    def _defer_cube_flash(self, apj_src, cube_type):
        """Full Install on a Solo still on 3DR's software: park the Cube firmware in /log for the
        first start on Open Solo instead of flashing it now."""
        self.log("[*] This Solo still runs 3DR's original software, so the Cube is not updated now: it is "
                 "updated after Open Solo is installed.", "WARNING")
        self.log("    After it restarts on Open Solo, the Solo restarts once more and Open Solo updates the Cube "
                 "at boot, the way Solex does.", "INFO")
        compat.makedirs(PENDING_CUBE_DIR)
        _release_pending_lock()
        tmp = PENDING_CUBE_APJ + ".new"
        shutil.copyfile(apj_src, tmp)
        md5 = _get_file_md5(apj_src)
        if _get_file_md5(tmp) != md5:
            raise IOError("Copy of %s in %s is corrupt" % (apj_src, PENDING_CUBE_DIR))
        os.rename(tmp, PENDING_CUBE_APJ)
        _write_pending_cube_info({
            "cube_type": cube_type,
            "firmware": os.path.basename(apj_src),
            "md5": md5,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tries": 0,
            "stage": "parked",
        })
        self._cube_deferred = True
        self.log("[✓] %s parked in %s for the automatic Cube update." % (os.path.basename(apj_src), PENDING_CUBE_DIR), "SUCCESS")

    # -----------------------------------------------------------------------
    # Parked Cube update (second half of a Full Install on a never-updated Solo)
    # -----------------------------------------------------------------------
    def start_pending_cube_flash(self, delay=None):
        """Called once when the utility starts. If Full Install parked a Cube update and the Solo
        now runs Open Solo, flash it in the background after `delay` seconds. Returns True if started."""
        info = read_pending_cube_flash()
        if not info or not solo_has_open_solo():
            return False
        delay = PENDING_CUBE_START_DELAY if delay is None else delay
        t = threading.Thread(target=self._pending_cube_worker, args=(info, delay))
        t.daemon = True
        t.start()
        return True

    def _pending_cube_worker(self, info, delay):
        time.sleep(delay)
        if info.get("gave_up"):
            print("[flash] parked Cube update failed %s times; run Cube Only from the Firmware page."
                  % info.get("tries"))
            return
        if not _take_pending_lock():
            print("[flash] parked Cube update is already handled by another copy of the utility")
            return
        self._cube_log_on = True
        try:
            if _get_file_md5(PENDING_CUBE_APJ) != info.get("md5"):
                self.log("[!] Parked Cube firmware %s is corrupt; removed. Run Cube Only." % PENDING_CUBE_APJ, "ERROR")
                clear_pending_cube_flash()
                return
            for _ in range(60):                      # up to 5 minutes
                busy = self.is_flashing or _other_pixhawk_running()
                if not busy:
                    try:
                        import cockpit_mgr
                        busy = cockpit_mgr.is_vehicle_armed()
                    except Exception:
                        pass
                if not busy:
                    break
                time.sleep(5)
            else:
                print("[flash] parked Cube update postponed: Solo busy (flashing, pixhawk.py or armed)")
                return
            fw = info.get("firmware", "arducopter.apj")
            md5 = info.get("md5")
            if info.get("stage") == "handed_off":
                if _md5_or_none(OPEN_SOLO_LOADED_APJ) == md5:
                    clear_pending_cube_flash()
                    self.log("[✓] Open Solo loaded %s onto the Cube at boot. The Cube update is finished: "
                             "now calibrate (IMU and compass)." % fw, "SUCCESS")
                    return
                if _md5_or_none(OPEN_SOLO_FW_APJ) == md5:
                    self.log("[!] The Cube update is still waiting in %s. Power-cycle the Solo (battery out "
                             "and back in) to finish it." % OPEN_SOLO_FW_DIR, "WARNING")
                    return
                # pixhawk.py deletes the file when the flash fails, and leaves the Cube in its bootloader
                rel = release_cube_bootloader(lambda m: self.log(m, "INFO"))
                self.log("[!] Open Solo could not load %s onto the Cube at boot (Cube now: %s)." % (fw, rel), "ERROR")
                if int(info.get("tries", 0) or 0) >= PENDING_CUBE_MAX_TRIES:
                    info["gave_up"] = True
                    _write_pending_cube_info(info)
                    self.log("[!] The Cube update failed %s times. Run Cube Only from the Firmware page, and use "
                             "Download logs there if it fails." % info.get("tries"), "ERROR")
                    return
                self._handoff_cube_to_open_solo(info)
                self.log("[*] Power-cycle the Solo (battery out and back in) to try again (attempt %d of %d)."
                         % (info["tries"], PENDING_CUBE_MAX_TRIES), "WARNING")
                return
            # first start on Open Solo after Full Install
            self._handoff_cube_to_open_solo(info)
            self.log("[AUTO] Finishing Full Install: the Solo restarts now and Open Solo loads %s onto the Cube "
                     "at boot. The arm lights cycle colors for a few minutes, then the Cube plays its startup "
                     "tune. If they are still cycling after 10 minutes, power-cycle the Solo." % fw, "HEADER")
            _reboot_solo()
        except Exception as ex:
            self.log("[!] Automatic Cube update: %s" % ex, "ERROR")
        finally:
            self._cube_log_on = False
            _release_pending_lock()

    def _handoff_cube_to_open_solo(self, info):
        """Put the parked firmware where Open Solo's boot-time 'pixhawk.py -i' loads it from."""
        compat.makedirs(OPEN_SOLO_FW_DIR)
        for old in glob.glob(os.path.join(OPEN_SOLO_FW_DIR, "*.apj")) + glob.glob(os.path.join(OPEN_SOLO_FW_DIR, "*.px4")):
            os.remove(old)
        if os.path.isfile(OPEN_SOLO_LOADED_APJ):
            os.remove(OPEN_SOLO_LOADED_APJ)          # so an old copy cannot look like success
        tmp = OPEN_SOLO_FW_APJ + ".new"              # not *.apj: pixhawk.py must not pick it up half-written
        shutil.copyfile(PENDING_CUBE_APJ, tmp)
        if _get_file_md5(tmp) != info.get("md5"):
            os.remove(tmp)
            raise IOError("copy of the Cube firmware in %s is corrupt" % OPEN_SOLO_FW_DIR)
        os.rename(tmp, OPEN_SOLO_FW_APJ)
        os.system("sync")
        info["stage"] = "handed_off"
        info["tries"] = int(info.get("tries", 0) or 0) + 1
        info["handed_off"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write_pending_cube_info(info)
        self.log("[✓] %s placed in %s for Open Solo's boot-time Cube update (attempt %d of %d)." % (
            info.get("firmware", "arducopter.apj"), OPEN_SOLO_FW_APJ, info["tries"], PENDING_CUBE_MAX_TRIES), "SUCCESS")

    # -----------------------------------------------------------------------
    # Main pipeline
    # -----------------------------------------------------------------------
    def _pipeline(self, cube_type, install_mode):
        self._cube_deferred = False
        self._cube_log_on = False
        work_dir = None
        cube_flashed_ahead = False      # Cube already on MAVLink 2 defaults, Solo not yet on 4.1.0
        try:
            self.saved_ssid = None
            self.modified_profiles = []

            norm_cube = normalize_cube_type(cube_type)
            self.log("=" * 60, "HEADER")
            self.log("🛸 3DR SOLO OPEN SOLO LATEST STABLE FIRMWARE INSTALLER", "HEADER")
            self.log("Cube: %s (%s) | Mode: %s" % (
                "Proficnc Green Cube" if norm_cube == "CubeGreen" else "3DR Solo Cube (Black)",
                norm_cube,
                "Full Install" if install_mode == "full" else "Cube Only"
            ), "INFO")
            self.log("=" * 60, "HEADER")

            # ================================================================
            # STAGE 1: Prepare Staging Directories & Select Latest Firmware
            # ================================================================
            self._set("Stage 1/3 — Preparing Installation", 5)
            self.log("\n[STAGE 1] Preparing installation environment...", "STAGE")

            # Ensure rootfs is mounted read-write and directories exist
            _run_local("mount -o remount,rw / 2>/dev/null || true")
            _run_local("mkdir -p /firmware /tmp/updates /log/updates")
            for d in ["/firmware", "/tmp/updates", "/log/updates", TMP_UPDATES_DIR]:
                if not os.path.exists(d):
                    try:
                        compat.makedirs(d)
                    except Exception:
                        pass

            # Scan firmware directory for latest versioned APJ (or use the user's choice)
            apj_override = getattr(self, "_apj_override", None)
            if apj_override:
                apj_selected = apj_override
                if getattr(self, "_pending_run", False):
                    self.log("[*] Using the firmware parked by Full Install: %s" % apj_override, "INFO")
                else:
                    self.log("[*] Using the firmware chosen in the browser: %s" % apj_override, "WARNING")
            else:
                apj_selected = get_latest_apj(cube_type, log_fn=self.log)
            if not apj_selected or not os.path.isfile(apj_selected):
                checked_dirs = [d for d in [
                    "/log/firmware",
                    "/log/updates",
                    "/usr/bin/SoloWebUtility2/firmware",
                    "/log/SoloWebUtility2/firmware",
                    "/home/root/SoloWebUtility2/firmware",
                    FIRMWARE_DIR,
                    os.path.join(BASE_DIR, "firmware"),
                    "/firmware",
                    "/tmp/updates",
                    TMP_UPDATES_DIR
                ] if os.path.isdir(d)]
                self.log("[!] Searched existing directories: %s" % (", ".join(checked_dirs) if checked_dirs else "none"), "ERROR")
                raise IOError("No matching ArduCopter firmware (.apj) found for %s (%s)" % (cube_type, norm_cube))

            self.log("[*] Selected latest ArduCopter firmware: %s" % os.path.basename(apj_selected), "INFO")
            _safe_copy_file(apj_selected, os.path.join(TMP_UPDATES_DIR, "arducopter.apj"))

            # Full Install pre-flight: everything is checked BEFORE anything is flashed.
            # Full Install always reinstalls Cube + Copter + Controller; it never
            # degrades to a partial install.
            self._solo_src = None
            self._ctrl_src = None
            self._solo_md5 = None
            if install_mode == "full":
                self._full_install_preflight()
            self._set(progress=20)
            self.log("[✓] Staging environment ready.", "SUCCESS")

            # ================================================================
            # STAGE 2: Flash Cube Autopilot
            # ================================================================
            self._set("Stage 2/3 — Flashing Cube Autopilot", 22)
            self.log("\n[STAGE 2] Flashing ArduCopter firmware to Cube...", "STAGE")

            # Ensure / is remounted read-write and staging directories exist
            _run_local("mount -o remount,rw / 2>/dev/null || true")
            _run_local("mkdir -p /firmware /tmp/updates /log/updates")

            # Locate APJ file across all staged and repository locations
            apj_src = apj_override or find_apj_file(cube_type, log_fn=self.log)
            if not apj_src or not os.path.isfile(apj_src):
                raise IOError("Could not locate ArduCopter firmware (.apj) for cube type: %s (%s)" % (cube_type, norm_cube))

            self.log("[*] Selected ArduCopter firmware binary: %s" % os.path.basename(apj_src), "INFO")

            if install_mode == "full":
                self.log("    Copter package MD5 (verified in pre-flight): %s" % self._solo_md5, "INFO")

            # Open Solo before 4.1.0 only understands MAVLink 1: flash a copy with those defaults
            import arducopter_builder
            import version_mgr
            open_solo_after = self._open_solo_after_install(install_mode)
            work_dir = tempfile.mkdtemp(prefix="swu_cube_")
            apj_chosen = apj_src
            apj_src = arducopter_builder.prepare_apj_for_open_solo(apj_src, open_solo_after, work_dir, log_fn=self.log)
            mavlink2_after = version_mgr.mavlink_protocol_for(open_solo_after) == 2

            if install_mode == "full" and not solo_has_open_solo():
                self._defer_cube_flash(apj_src, cube_type)
                self._set(progress=70)
            else:
                self._cube_log_on = True
                append_cube_update_log("")
                append_cube_update_log("==== %s Cube flash (%s): %s" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"), install_mode, os.path.basename(apj_src)))
                # a) Release/close active MAVLink connection before flashing so /dev/ttyS1 is not locked
                self.log("[*] Releasing active MAVLink telemetry connections...", "INFO")
                release_mavlink_connections()

                # Run sololink_config --update-prepare pixhawk FIRST so /dev/ttyS1 is not locked
                # Note: on 3DR Solo, sololink_config --update-prepare pixhawk wipes /firmware/*
                self.log("[*] sololink_config --update-prepare pixhawk...", "INFO")
                self._run("sololink_config --update-prepare pixhawk 2>/dev/null || true")

                # b) Copy selected .apj to /firmware/arducopter.apj AFTER sololink_config --update-prepare completes
                _run_local("mkdir -p /firmware /tmp/updates")
                self.log("[*] Staging ArduCopter firmware to /firmware/arducopter.apj...", "INFO")
                _safe_copy_file(apj_src, "/tmp/updates/arducopter.apj")
                _safe_copy_file(apj_src, "/firmware/arducopter.apj")
                _run_local("chmod 644 /firmware/arducopter.apj 2>/dev/null || true")

                # Verify os.path.exists('/firmware/arducopter.apj') is True AFTER update-prepare
                if not os.path.exists("/firmware/arducopter.apj") or not os.path.isfile("/firmware/arducopter.apj") or os.path.getsize("/firmware/arducopter.apj") < 100000:
                    raise IOError("Failed to stage /firmware/arducopter.apj: file missing or empty after sololink_config update-prepare")

                self.log("[✓] Verified /firmware/arducopter.apj is present (%d bytes)." % os.path.getsize("/firmware/arducopter.apj"), "SUCCESS")

                self._set(progress=25)

                # c) pixhawk.py --load /firmware/arducopter.apj and verify exit code 0: Open Solo's
                #    /usr/bin/pixhawk.py, else the bundled one (3DR's original cannot find an ArduPilot Cube)
                pixhawk_bin = self._find_pixhawk()
                _run_local("chmod a+x %s /usr/bin/uploader.py 2>/dev/null || true" % pixhawk_bin)
                if pixhawk_bin != OPEN_SOLO_PIXHAWK:
                    self.log("[*] This Solo still runs 3DR's original software: flashing with the bundled pixhawk.py.", "INFO")

                # The Cube's version is unknown from here until it reports again (header shows "checking")
                try:
                    import cockpit_mgr
                    cockpit_mgr.invalidate_cube_version()
                except Exception:
                    pass
                # pixhawk.py exits 0 even when the flash fails. What it does with the file tells:
                # moved to /firmware/loaded = loaded, deleted = failed.
                apj_md5 = _md5_or_none("/firmware/arducopter.apj")
                try:
                    if os.path.isfile(OPEN_SOLO_LOADED_APJ):
                        os.remove(OPEN_SOLO_LOADED_APJ)
                except OSError:
                    pass
                try:
                    rc_load = self._run_pixhawk_load(pixhawk_bin)
                except Exception as ex_load:
                    rc_load = -1
                    self.log("[!] Exception running pixhawk.py: %s" % str(ex_load), "WARNING")
                not_loaded = rc_load == 0 and _md5_or_none(OPEN_SOLO_LOADED_APJ) != apj_md5
                if not_loaded:
                    self.log("[!] pixhawk.py finished but did not load the firmware (it removed "
                             "/firmware/arducopter.apj instead of moving it to /firmware/loaded).", "ERROR")

                if rc_load != 0 or not_loaded:
                    rel = release_cube_bootloader(lambda m: self.log(m, "INFO"))
                    self.log("[*] Cube after the failed flash: %s" % rel, "WARNING")
                    if rel == "released":
                        hint = ("The Cube was in its bootloader and has been restarted on its previous "
                                "firmware. Try again, or power-cycle the Solo (battery out and back in) first.")
                    elif rel == "still-in-bootloader":
                        hint = ("The Cube has no working firmware right now (arm lights cycling colors): "
                                "run Cube Only again.")
                    else:
                        hint = ("The Cube did not take the update. Power-cycle the Solo (battery out and back in) "
                                "and try again.")
                    if not solo_has_open_solo():
                        hint += (" This Solo still runs 3DR's original software: use Full Install, which "
                                 "updates the Cube after the Solo is on Open Solo.")
                    if rc_load is None:
                        raise RuntimeError("pixhawk.py was stopped after %d minutes. %s" % (CUBE_FLASH_TIMEOUT // 60, hint))
                    if not_loaded:
                        raise RuntimeError("The Cube firmware was not loaded. %s" % hint)
                    raise RuntimeError("pixhawk.py failed to flash Cube autopilot (exit code %d). %s" % (rc_load, hint))
                # Do NOT run rm -f /firmware/*.apj! pixhawk.py handles moving it to /firmware/loaded/

                self._set(progress=70)
                self.log("[✓] Cube Autopilot flash complete. Cube reboots automatically.", "SUCCESS")
                cube_flashed_ahead = (install_mode == "full" and mavlink2_after
                                      and version_mgr.solo_mavlink_protocol() != 2)

            # Cube-only mode ends here
            if install_mode == "cube_only":
                self._set("Complete — Cube Flashed", 100)
                self.status = "success"
                self.log("\n" + "=" * 60, "HEADER")
                self.log("🎉 CUBE AUTOPILOT UPDATE COMPLETE!", "SUCCESS")
                self.log("The firmware's parameter values are defaults: values already saved on the Cube did not change.", "INFO")
                self.log("Run IMU and Compass calibration via your Solo App.", "INFO")
                self.log("=" * 60, "HEADER")
                self.is_flashing = False
                return

            # Stage the copter update (copy from /log/firmware; armed only at the very end)
            self._stage_copter_update()

            # ================================================================
            # STAGE 3: Stage Controller iMX6 update (via SSH to 10.1.1.1)
            # ================================================================
            # Copies the package straight into the controller's /log/updates, verifies size and
            # MD5 ON the controller, and only then arms UPDATE + RESETSETTINGS. Any failure
            # raises before anything is armed on either unit.
            self._stage_controller_update()
            controller_staged = True

            # Establish RUN_PAIR_ONCE marker file confirmation flag
            self.log("[Wi-Fi] Staging one-time post-update pairing trigger...", "INFO")
            self._run("mkdir -p /log/updates && touch /log/updates/RUN_PAIR_ONCE")

            try:
                from modules.telemetry import set_copter_boot_in_progress, set_live_copter_status
                set_copter_boot_in_progress(True)
                set_live_copter_status(False)
            except Exception:
                pass

            # Reboot the controller first (it applies its own UPDATE + RESETSETTINGS;
            # nothing on the controller needs to persist).
            self.log("\n[AUTO-REBOOT] Triggering controller reboot at 10.1.1.1...", "HEADER")
            self._ctrl_cmd("nohup sh -c 'sleep 2 && reboot' >/dev/null 2>&1 &", "reboot controller")
            self.log("[✓] Controller reboot triggered. Its screen should show the update in progress.", "SUCCESS")

            if not controller_staged:
                raise IOError("Controller update was not staged; Full Install aborted before arming the copter.")

            # Last step: arm the copter update, reset copter settings (overlay), reboot.
            self.log("\n[AUTO-REBOOT] Arming copter update and rebooting...", "HEADER")
            self._arm_copter_update_and_reboot()

            # ================================================================
            # Finalize staging and notify web layer
            # ================================================================
            self._set("Rebooting — Applying Updates", 100)
            self.status = "success"
            self.is_flashing = False
            self.log("\n" + "=" * 60, "HEADER")
            if self._cube_deferred:
                self.log("🎉 FULL OPEN SOLO INSTALLATION STAGED: Copter + Controller rebooting to install; the Cube updates after the Solo restarts.", "SUCCESS")
            else:
                self.log("🎉 FULL OPEN SOLO INSTALLATION STAGED: Cube flashed, Copter + Controller rebooting to install.", "SUCCESS")
            self.log("Firmware packages stay in %s for the next Full Install." % PERSISTENT_FW_DIR, "INFO")
            if mavlink2_after:
                self.log("On its first start, Open Solo %s loads the ArduCopter from its own image onto the Cube and "
                         "resets the Cube's parameters to the defaults. Calibrate (IMU and compass) after that."
                         % version_mgr.format_open_solo_version(open_solo_after), "WARNING")
                if apj_override and not self._cube_deferred:
                    self.log("That also replaces the firmware you chose (%s): run Cube Only with it after the "
                             "update." % os.path.basename(apj_chosen), "WARNING")
            self.log("Wait ~6 minutes for reboot to finish.", "INFO")
            self.log("Then hold the Pair button on the bottom of the Solo for 5 seconds. The SoloLink Wi-Fi network must also be connected to continue.", "INFO")
            if self._cube_deferred:
                self.log("Leave the Solo powered on: after it restarts on Open Solo it restarts once more and updates "
                         "its Cube (the arm lights cycle colors for a few minutes, then the Cube plays its startup "
                         "tune). If pairing does not work yet, wait for that and try again. If the lights are still "
                         "cycling after 10 minutes, power-cycle the Solo. Calibrate only after the Cube update.", "WARNING")
            self.log("=" * 60, "HEADER")

        except Exception as e:
            self.status = "error"
            self._set(stage="Error: %s" % str(e))
            self.log("[CRITICAL ERROR] %s" % str(e), "ERROR")
            if self._cube_deferred:
                clear_pending_cube_flash()
                self._cube_deferred = False
            if cube_flashed_ahead:
                self.log("[!] The Cube already has the MAVLink 2 defaults for the new Open Solo, but the Solo still runs "
                         "the old one. Run Full Install again, or run Cube Only to go back to MAVLink 1.", "WARNING")
        finally:
            self.is_flashing = False
            self._cube_log_on = False
            if work_dir:
                shutil.rmtree(work_dir, ignore_errors=True)


# Singleton
flash_engine = FlashManager()
