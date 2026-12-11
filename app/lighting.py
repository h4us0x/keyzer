"""KEYZER lighting — optional Razer RGB via OpenRazer, kept at arm's length.

Like the input-remapper engine, OpenRazer is a black box and an OPTIONAL
dependency: we ``import openrazer`` lazily *inside* each function so this module
imports fine when it's absent, and every public call returns ``{"ok": False,
"error": ...}`` (or ``{"_error": ...}``) instead of raising. The UI gates on
``available()`` (mirrors ``backend.deps.openrazer``) and falls back to the
in-app glow preview when lighting isn't usable.

Verified against OpenRazer master: Razer Tartarus Chroma (1532:0208), Razer
Tartarus Pro (1532:0244), and Razer Naga Pro (1532:008f) are supported. Effects
offered are filtered per device by ``device.fx.has(<effect>)`` so we never call
something the hardware can't do.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import time
from pathlib import Path

# layouts.json device id -> USB identity (+ name fallback, since the OpenRazer
# client exposes vid/pid only as private attrs).
TARGETS = {
    "tartarus_chroma": {
        "vid": 0x1532, "pid": 0x0208, "name_substr": "Tartarus Chroma"
    },
    "tartarus": {"vid": 0x1532, "pid": 0x0244, "name_substr": "Tartarus Pro"},
    "naga":     {"vid": 0x1532, "pid": 0x008F, "name_substr": "Naga Pro"},
    # cable (0x00E7) or HyperSpeed receiver (0x00E8) — whichever OpenRazer exposes
    "naga_v3_pro": {"vid": 0x1532, "pid": 0x00E7, "pids": (0x00E7, 0x00E8),
                    "name_substr": "Naga V3 Pro"},
}
# Whole-device effects we expose; the UI shows only those a device actually has.
EFFECTS = ["static", "spectrum", "breath_single", "breath_dual",
           "breath_random", "reactive", "wave", "none"]
# The Naga Pro exposes independent lighting zones under device.fx.misc.<zone>.
ZONES = ["logo", "scroll_wheel", "backlight", "left", "right"]
_ZONE_LABELS = {"logo": "Logo", "scroll_wheel": "Scroll wheel",
                "backlight": "Backlight", "left": "Left", "right": "Right"}


def available() -> bool:
    return importlib.util.find_spec("openrazer") is not None


# One cached DeviceManager, reused across calls (building it enumerates devices over
# DBus and blocks ~25s when the daemon is down). Reset on any error so a daemon
# restart — which leaves the cached proxies pointing at the old name owner — rebuilds.
# SINGLE-THREADED: only KEYZER's lighting worker thread touches this (the GUI never
# calls into this module), so no lock is needed.
_MGR = None


def _manager():
    """(DeviceManager, None) or (None, error-string) — never raises. Reuses a cached
    manager; call _reset_manager() to force a rebuild after a daemon error."""
    global _MGR
    if _MGR is not None:
        return _MGR, None
    try:
        from openrazer.client import DeviceManager
    except Exception as exc:  # not installed / import error
        return None, f"OpenRazer unavailable: {exc}"
    try:
        _MGR = DeviceManager()
    except Exception as exc:  # daemon not running / DBus unreachable
        return None, f"OpenRazer daemon not reachable: {exc}"
    return _MGR, None


def _reset_manager() -> None:
    """Drop the cached manager so the next _manager() rebuilds it (after a DBus error
    or a daemon restart left it stale)."""
    global _MGR
    _MGR = None


def _match(dev, spec) -> bool:
    vid, pid = getattr(dev, "_vid", None), getattr(dev, "_pid", None)
    if vid is not None and pid is not None:
        return vid == spec["vid"] and pid in spec.get("pids", (spec["pid"],))
    name = (getattr(dev, "name", "") or "").lower()
    if spec["name_substr"].lower() not in name:
        return False
    # "Naga Pro" is a substring of "Naga V3 Pro": a name match must not claim
    # another target's (longer, more specific) product name
    return not any(o["name_substr"].lower() in name and len(o["name_substr"]) > len(spec["name_substr"])
                   for o in TARGETS.values())


def _device(mgr, kid):
    spec = TARGETS.get(kid)
    if spec is None:
        return None
    for dev in mgr.devices:
        if _match(dev, spec):
            return dev
    return None


# ----- re-finding a device the daemon missed -----
# OpenRazer probes a wireless receiver once, at daemon start. If the mouse was asleep
# or on the cable then, switching it to the (already plugged-in) receiver later sends
# no udev event, so the daemon never sees it. When the USB id is present but the
# daemon has no such device, restart the daemon (a user service) — rate-limited, so a
# genuinely sleeping mouse can't cause a restart loop.
USB_SYSFS = Path(os.environ.get("KEYZER_USB_SYSFS", "/sys/bus/usb/devices"))
REVIVE_INTERVAL = 60.0
_last_revive = -1e9


def _usb_present(spec) -> bool:
    want = {(spec["vid"], p) for p in spec.get("pids", (spec["pid"],))}
    try:
        entries = list(USB_SYSFS.iterdir())
    except OSError:
        return False
    for d in entries:
        try:
            if (int((d / "idVendor").read_text(), 16), int((d / "idProduct").read_text(), 16)) in want:
                return True
        except (OSError, ValueError):
            continue
    return False


def restart_daemon(wait_for: str | None = None):
    """Restart the OpenRazer user daemon. With ``wait_for`` (a TARGETS id), wait up
    to ~10 s for that device to appear and return it; else return None."""
    global _last_revive
    _last_revive = time.monotonic()
    try:
        r = subprocess.run(["systemctl", "--user", "restart", "openrazer-daemon"],
                           capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    _reset_manager()
    if r.returncode != 0 or wait_for is None:
        return None
    for _ in range(20):            # the daemon needs a few seconds to init devices
        time.sleep(0.5)
        _reset_manager()
        mgr, err = _manager()
        dev = None if err else _device(mgr, wait_for)
        if dev is not None:
            return dev
    return None


def multi_connection_pids() -> set[int]:
    """USB product ids of devices reachable by cable AND receiver (TARGETS ``pids``)."""
    return {p for spec in TARGETS.values() if len(spec.get("pids", ())) > 1 for p in spec["pids"]}


def missing_targets() -> list[str]:
    """TARGETS ids plugged in over USB (cable or receiver) that the daemon doesn't
    know — what a restart would fix. Empty when OpenRazer isn't installed/running."""
    present = [kid for kid, spec in TARGETS.items() if _usb_present(spec)]
    if not present or not available():
        return []
    _reset_manager()               # a hot-plug may have left the cached proxy stale
    mgr, err = _manager()
    if err:
        return []
    return [kid for kid in present if _device(mgr, kid) is None]


def _revive(kid):
    """Restart the daemon if ``kid`` is plugged in but unknown to it (rate-limited).
    Returns the device once it shows up, else None."""
    spec = TARGETS.get(kid)
    if spec is None or time.monotonic() - _last_revive < REVIVE_INTERVAL or not _usb_present(spec):
        return None
    return restart_daemon(wait_for=kid)


def _zone_fx(dev, zone):
    """Effects object for a zone, or the whole device when zone is empty."""
    if not zone:
        return dev.fx
    misc = getattr(dev.fx, "misc", None)
    return getattr(misc, zone, None) if misc is not None else None


def _zones(dev) -> list:
    """[{name,label,effects}] for the independently-controllable zones present."""
    misc = getattr(dev.fx, "misc", None)
    if misc is None:
        return []
    out = []
    for z in ZONES:
        led = getattr(misc, z, None)
        if led is None:
            continue
        caps = [e for e in EFFECTS if led.has(e)]
        if caps:
            out.append({"name": z, "label": _ZONE_LABELS.get(z, z), "effects": caps})
    return out


def devices() -> dict:
    """{keyzer_id: {name, brightness, effects:[supported]}} for connected, lit
    devices; or {"_error": ...} if lighting isn't usable."""
    if not available():
        return {"_error": "openrazer not installed"}
    mgr, err = _manager()
    if err:
        return {"_error": err}
    out = {}
    for kid in TARGETS:
        dev = _device(mgr, kid)
        if dev is None:
            continue
        try:
            out[kid] = {
                "name": dev.name,
                "brightness": float(dev.brightness),
                "effects": [e for e in EFFECTS if dev.fx.has(e)],
                "zones": _zones(dev),
            }
        except Exception as exc:
            _reset_manager()   # device went away / proxy stale -> rebuild next call
            out[kid] = {"_error": str(exc)}
    return out


def sync_enabled() -> bool:
    """Is OpenRazer mirroring effects across all Chroma devices? (a global setting)"""
    mgr, err = _manager()
    if err or mgr is None:
        return False
    try:
        return bool(mgr.sync_effects)
    except Exception:
        _reset_manager()
        return False


def set_sync(enabled: bool) -> dict:
    """Turn cross-device effect syncing on/off (OpenRazer remembers it globally)."""
    if not available():
        return {"ok": False, "error": "openrazer not installed"}
    mgr, err = _manager()
    if err:
        return {"ok": False, "error": err}
    try:
        mgr.sync_effects = bool(enabled)
    except Exception as exc:
        _reset_manager()
        return {"ok": False, "error": str(exc)}
    return {"ok": True}


def set_brightness(kid: str, pct: float) -> dict:
    if not available():
        return {"ok": False, "error": "openrazer not installed"}
    mgr, err = _manager()
    if err:
        return {"ok": False, "error": err}
    dev = _device(mgr, kid) or _revive(kid)
    if dev is None:
        return {"ok": False, "error": "device not connected"}
    try:
        dev.brightness = max(0.0, min(100.0, float(pct)))
    except Exception as exc:
        _reset_manager()
        return {"ok": False, "error": str(exc)}
    return {"ok": True}


def set_effect(kid: str, effect: str, color=(68, 214, 44), color2=(34, 200, 255),
               *, direction: str = "left", react_ms: int = 1000, zone: str = "") -> dict:
    """Apply an effect to the whole device (zone="") or one zone. color is (r,g,b).

    Covers OpenRazer's full effect set: the extra args (color2, direction,
    react_ms) drive the dual-breath, wave, and reactive effects. The UI only
    offers an effect after fx.has() confirms the device supports it."""
    if not available():
        return {"ok": False, "error": "openrazer not installed"}
    mgr, err = _manager()
    if err:
        return {"ok": False, "error": err}
    dev = _device(mgr, kid) or _revive(kid)
    if dev is None:
        return {"ok": False, "error": "device not connected"}
    fx = _zone_fx(dev, zone)
    if fx is None:
        return {"ok": False, "error": f"{dev.name} has no '{zone}' zone"}
    if not fx.has(effect):
        return {"ok": False, "error": f"{dev.name} can't do '{effect}'" + (f" on {zone}" if zone else "")}
    try:
        from openrazer.client import constants as c
        r, g, b = (int(x) for x in color)
        r2, g2, b2 = (int(x) for x in color2)
        if effect == "static":
            fx.static(r, g, b)
        elif effect == "spectrum":
            fx.spectrum()
        elif effect == "breath_single":
            fx.breath_single(r, g, b)
        elif effect == "breath_dual":
            fx.breath_dual(r, g, b, r2, g2, b2)
        elif effect == "breath_random":
            fx.breath_random()
        elif effect == "reactive":
            speed = {500: c.REACTIVE_500MS, 1000: c.REACTIVE_1000MS,
                     1500: c.REACTIVE_1500MS, 2000: c.REACTIVE_2000MS}.get(react_ms, c.REACTIVE_1000MS)
            fx.reactive(r, g, b, speed)
        elif effect == "wave":
            fx.wave(c.WAVE_RIGHT if direction == "right" else c.WAVE_LEFT)
        elif effect == "none":
            fx.none()
        else:
            return {"ok": False, "error": f"unknown effect '{effect}'"}
    except Exception as exc:  # any daemon/DBus hiccup must never crash the UI
        _reset_manager()
        return {"ok": False, "error": str(exc)}
    return {"ok": True}


# ---- device settings (DPI, polling, scroll wheel, battery) -------------------
# Same arm's-length rules as lighting: lazy OpenRazer, never raises, and only the
# backend's lighting worker thread calls in (it owns the cached DeviceManager).
DEFAULT_POLL_RATES = [125, 500, 1000]
SCROLL_MODE_LABELS = {"tactile": "Tactile", "free_spin": "Free spin",
                      "precision_tactile": "Precise"}


def _try(fn, default=None):
    """One getter's failure (a feature the firmware rejects) must not sink the rest."""
    try:
        return fn()
    except Exception:
        return default


def settings(kid: str) -> dict:
    """Snapshot of a device's tunable hardware settings — only what it supports.

    {ok, name, dpi:[x,y], max_dpi, stages:{active, list:[int]}, poll_rate,
     poll_rates:[int], battery, charging, scroll_mode, scroll_modes:[{id,label}],
     scroll_accel, smart_reel} — a key is missing (or None) when unsupported."""
    if not available():
        return {"ok": False, "error": "openrazer not installed"}
    mgr, err = _manager()
    if err:
        return {"ok": False, "error": err}
    dev = _device(mgr, kid) or _revive(kid)
    if dev is None:
        return {"ok": False, "error": "device not connected"}
    try:
        has = dev.has
        out = {"ok": True, "name": dev.name}
        if has("dpi"):
            out["dpi"] = list(_try(lambda: dev.dpi, (0, 0)))
            out["max_dpi"] = _try(lambda: int(dev.max_dpi), 0)
        if has("dpi_stages"):
            st = _try(lambda: dev.dpi_stages)
            if st:
                active, stages = st
                out["stages"] = {"active": int(active), "list": [int(x) for x, _y in stages]}
        if has("poll_rate"):
            out["poll_rate"] = _try(lambda: int(dev.poll_rate))
            rates = _try(lambda: list(dev.supported_poll_rates)) if has("supported_poll_rates") else None
            out["poll_rates"] = rates or DEFAULT_POLL_RATES
        if has("battery"):
            out["battery"] = _try(lambda: int(dev.battery_level))
            out["charging"] = _try(lambda: bool(dev.is_charging))
        if has("scroll_mode"):
            out["scroll_mode"] = _try(lambda: int(dev.scroll_mode))
            opts = (_try(lambda: list(dev.scroll_mode_options))
                    if has("scroll_mode_options") else None) or ["tactile", "free_spin"]
            out["scroll_modes"] = [{"id": i, "label": SCROLL_MODE_LABELS.get(o, o)}
                                   for i, o in enumerate(opts)]
        if has("scroll_acceleration"):
            out["scroll_accel"] = _try(lambda: bool(dev.scroll_acceleration))
        if has("scroll_smart_reel"):
            out["smart_reel"] = _try(lambda: bool(dev.scroll_smart_reel))
        return out
    except Exception as exc:
        _reset_manager()
        return {"ok": False, "error": str(exc)}


def set_setting(kid: str, key: str, value) -> dict:
    """Change one hardware setting. key: dpi (int) · stages ({active, list}) ·
    poll_rate (int) · scroll_mode (int) · scroll_accel (bool) · smart_reel (bool)."""
    if not available():
        return {"ok": False, "error": "openrazer not installed"}
    mgr, err = _manager()
    if err:
        return {"ok": False, "error": err}
    dev = _device(mgr, kid) or _revive(kid)
    if dev is None:
        return {"ok": False, "error": "device not connected"}
    try:
        if key == "dpi":
            top = int(_try(lambda: dev.max_dpi, 0) or 0)
            v = max(100, int(value))
            if top:
                v = min(top, v)
            dev.dpi = (v, v)
        elif key == "stages":
            stages = [int(x) for x in value["list"]][:5]
            if not stages:
                return {"ok": False, "error": "need at least one DPI stage"}
            active = max(1, min(len(stages), int(value.get("active", 1))))
            dev.dpi_stages = (active, [(x, x) for x in stages])
        elif key == "poll_rate":
            dev.poll_rate = int(value)
        elif key == "scroll_mode":
            dev.scroll_mode = int(value)
        elif key == "scroll_accel":
            dev.scroll_acceleration = bool(value)
        elif key == "smart_reel":
            dev.scroll_smart_reel = bool(value)
        else:
            return {"ok": False, "error": f"unknown setting '{key}'"}
    except Exception as exc:
        _reset_manager()
        return {"ok": False, "error": str(exc)}
    return {"ok": True}
