"""KEYZER device actions — "DPI Stage Up", "Scroll Mode", … bound like any key.

input-remapper can only emit input events, and DPI / scroll mode are hardware
settings. So an action binding emits a reserved trigger key (KEY_MACRO1…) that
no application sees (its code is above X's 255-keycode ceiling), and the small
listener in this module — run as a systemd user service — watches
input-remapper's virtual keyboard for those triggers and changes the setting
through OpenRazer.

Run directly:  python3 app/actions.py      (the service's ExecStart)
"""
from __future__ import annotations

import os
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path

# id -> (binding label shown in the UI, trigger key, help text)
ACTIONS = {
    "dpi_up":     ("DPI Stage Up",   "KEY_MACRO1", "Next DPI stage (stops at the last)"),
    "dpi_down":   ("DPI Stage Down", "KEY_MACRO2", "Previous DPI stage (stops at the first)"),
    "dpi_cycle":  ("DPI Cycle",      "KEY_MACRO3", "Next DPI stage, wrapping around"),
    "dpi_clutch": ("DPI Clutch",     "KEY_MACRO4", "Hold for the lowest DPI stage (sniper)"),
    "scroll_mode": ("Scroll Mode",   "KEY_MACRO5", "Toggle tactile / free-spin wheel"),
    "smart_reel": ("Smart Reel",     "KEY_MACRO6", "Toggle automatic free-spin"),
}
# KEY_MACRO1.. evdev codes (input-event-codes.h: KEY_MACRO1 = 0x290)
_CODE = {aid: 0x290 + int(key[len("KEY_MACRO"):]) - 1 for aid, (_l, key, _h) in ACTIONS.items()}
_BY_CODE = {code: aid for aid, code in _CODE.items()}
_BY_LABEL = {label.lower(): aid for aid, (label, _k, _h) in ACTIONS.items()}
# older prototype placeholders keep working
_BY_LABEL.update({"dpi +": "dpi_up", "dpi -": "dpi_down", "dpi+": "dpi_up", "dpi-": "dpi_down"})

CLUTCH_FALLBACK_DPI = 400
RAZER_VID = "1532"
HOTPLUG_SETTLE = 4.0     # s after a plug/unplug before checking (the mouse re-pairs)
HOTPLUG_RETRY = 15.0     # one more check if the device still hadn't woken up
NOTIFY_MS = 2000   # how long a "DPI 800" bubble stays up
SERVICE = "keyzer-actions.service"
VIRTUAL_KEYBOARD = "input-remapper keyboard"


def action_for(value) -> str | None:
    """Action id a binding value names (case-insensitive label), else None."""
    return _BY_LABEL.get(value.strip().lower()) if isinstance(value, str) else None


def trigger_key(aid: str) -> str:
    return ACTIONS[aid][1]


def catalog() -> list[dict]:
    """[{id, label, help}] for the UI, in display order."""
    return [{"id": aid, "label": lab, "help": hlp} for aid, (lab, _k, hlp) in ACTIONS.items()]


# ---------------------------------------------------------------- executing ----
def _targets(lighting) -> list[str]:
    """Connected OpenRazer devices KEYZER knows (the trigger can't say which pressed it)."""
    return list(getattr(lighting, "TARGETS", {}))   # settings() skips unplugged ones


def perform(aid: str, pressed: bool, lighting, state: dict) -> list[str]:
    """Run one action on every connected device that supports it. ``state`` keeps
    the clutch's saved DPI between press and release. Returns what was changed."""
    done = []
    for kid in _targets(lighting):
        s = lighting.settings(kid)
        if not s.get("ok"):
            continue
        st = s.get("stages") or {}
        stages, active = st.get("list") or [], int(st.get("active") or 1)
        if aid in ("dpi_up", "dpi_down", "dpi_cycle") and pressed and stages:
            n = len(stages)
            new = {"dpi_up": min(n, active + 1), "dpi_down": max(1, active - 1),
                   "dpi_cycle": active % n + 1}[aid]
            lighting.set_setting(kid, "stages", {"active": new, "list": stages})
            lighting.set_setting(kid, "dpi", stages[new - 1])   # some firmware needs the push
            done.append(f"DPI {stages[new - 1]}  ·  stage {new} of {n}")
        elif aid == "dpi_clutch" and s.get("dpi"):
            if pressed and kid not in state:
                state[kid] = s["dpi"][0]
                low = min(stages) if stages else CLUTCH_FALLBACK_DPI
                lighting.set_setting(kid, "dpi", low)
                done.append(f"DPI Clutch  ·  {low}")
            elif not pressed and kid in state:
                back = state.pop(kid)
                lighting.set_setting(kid, "dpi", back)
                done.append(f"DPI {back}")
        elif aid == "scroll_mode" and pressed and s.get("scroll_modes"):
            modes = s["scroll_modes"]
            new = (int(s.get("scroll_mode") or 0) + 1) % len(modes)
            lighting.set_setting(kid, "scroll_mode", new)
            done.append(f"Scroll wheel  ·  {modes[new].get('label', new)}")
        elif aid == "smart_reel" and pressed and s.get("smart_reel") is not None:
            lighting.set_setting(kid, "smart_reel", not s["smart_reel"])
            done.append(f"Smart Reel  ·  {'off' if s['smart_reel'] else 'on'}")
    return done


# ---------------------------------------------------------------- notifying ----
def notify(text: str, state: dict) -> None:
    """Desktop notification (bottom-right on KDE). Each one replaces the previous,
    so cycling DPI quickly shows one bubble instead of a stack. Never raises."""
    try:
        import dbus
        bus = state.get("_bus") or dbus.SessionBus()
        state["_bus"] = bus
        iface = dbus.Interface(bus.get_object("org.freedesktop.Notifications",
                                              "/org/freedesktop/Notifications"),
                               "org.freedesktop.Notifications")
        hints = {"transient": dbus.Boolean(True), "urgency": dbus.Byte(0)}
        # Replace only a bubble that is still on screen: Plasma treats a replace of an
        # already-expired id as an update of a closed notification and shows nothing.
        now = time.monotonic()
        reuse = state.get("_notif", 0) if now - state.get("_notif_at", -1e9) < NOTIFY_MS / 1000 - 0.2 else 0
        state["_notif"] = int(iface.Notify("KEYZER", dbus.UInt32(reuse),
                                           "input-mouse", text, "", [], hints, NOTIFY_MS))
        state["_notif_at"] = now
    except Exception as exc:
        print(f"notification failed: {exc}", flush=True)
        state.pop("_bus", None)   # session bus gone / no notification daemon
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", "-a", "KEYZER", "-i", "input-mouse", "-t", str(NOTIFY_MS),
                            "-h", "boolean:transient:true", text],
                           capture_output=True, timeout=5)


# ---------------------------------------------------------------- hot-plug ----
def is_razer_usb_event(props) -> bool:
    """A udev usb_device add/remove of a Razer device (PRODUCT is "vid/pid/rev" in
    hex without leading zeros, e.g. "1532/e8/200")."""
    product = (props.get("PRODUCT") or "").split("/")
    return (props.get("DEVTYPE") == "usb_device" and props.get("ACTION") in ("add", "remove")
            and len(product) >= 2 and product[0].lower().zfill(4) == RAZER_VID)


def heal(lighting, switched: bool = False) -> list[str]:
    """After a plug/unplug, restart OpenRazer when it needs re-probing:

    * ``switched`` — a cable/receiver device changed connection. The daemon only picks
      the right link at start-up (cable present -> skip the receiver); plugged in at
      runtime, it trips over the shared serial and leaves the mouse out of "driver
      mode", so its buttons do DPI on-board and never reach KEYZER.
    * otherwise only if a device is on USB but unknown to the daemon.
    Returns why it restarted (empty: no restart)."""
    reasons = ["connection switched"] if switched else lighting.missing_targets()
    if reasons:
        lighting.restart_daemon()
    return reasons


def product_of(props) -> int | None:
    try:
        return int((props.get("PRODUCT") or "").split("/")[1], 16)
    except (IndexError, ValueError):
        return None


def rebind(engine) -> list[str]:
    """After a plug/unplug: re-point input-remapper at the right per-connection preset
    (it only autoloads on add, and by a group name that may now be the other link)."""
    return engine.reconnect()


def _usb_monitor():
    """Event-driven udev monitor (no polling) for USB plug/unplug and for input nodes
    coming and going (input-remapper recreates its virtual keyboard), or None."""
    try:
        import pyudev
        mon = pyudev.Monitor.from_netlink(pyudev.Context())
        mon.filter_by(subsystem="usb", device_type="usb_device")
        mon.filter_by(subsystem="input")
        mon.start()
        return mon
    except Exception:
        return None


# ---------------------------------------------------------------- listening ----
def _open_keyboards(evdev) -> dict:
    found = {}
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        if dev.name == VIRTUAL_KEYBOARD:
            found[dev.fd] = dev
        else:
            dev.close()
    return found


def run() -> None:   # pragma: no cover - needs real devices
    import evdev
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import engine
    import lighting

    state: dict = {}
    devs: dict = {}
    last_scan = 0.0
    monitor = _usb_monitor()
    # without udev events, fall back to re-scanning on a timer
    rescan_every = None if monitor else 10.0
    # also once at login: the group names input-remapper autoloaded may have shifted
    heal_at, retries, rescan = time.monotonic() + HOTPLUG_SETTLE, 0, True
    switched = False
    multi = lighting.multi_connection_pids()
    while True:
        now = time.monotonic()
        # input-remapper recreates its virtual keyboard when a preset restarts
        if rescan or (rescan_every and now - last_scan > rescan_every):
            for d in devs.values():
                d.close()
            devs, last_scan, rescan = _open_keyboards(evdev), now, False
        fds = list(devs) + ([monitor.fileno()] if monitor else [])
        waits = [] if rescan_every is None else [rescan_every]
        if heal_at is not None:
            waits.append(max(0.0, heal_at - now))
        timeout = min(waits) if waits else None      # None: sleep until an event arrives
        if fds:
            ready, _, _ = select.select(fds, [], [], timeout)
        else:
            time.sleep(3.0 if timeout is None else min(timeout, 3.0))
            ready = []
        if heal_at is not None and time.monotonic() >= heal_at:
            heal_at = None
            try:
                for line in rebind(engine):
                    print(f"remapping: {line}", flush=True)
            except Exception as exc:
                print(f"remapping after hot-plug failed: {exc}", flush=True)
            try:
                missing = heal(lighting, switched)
            except Exception as exc:
                missing = []
                print(f"hot-plug check failed: {exc}", flush=True)
            if missing:
                print(f"restarted OpenRazer: {', '.join(missing)}", flush=True)
                if retries < 1:            # mouse may still have been asleep — look once more
                    heal_at, retries = time.monotonic() + HOTPLUG_RETRY, retries + 1
            switched = False
        for fd in ready:
            if monitor and fd == monitor.fileno():
                while (udev_dev := monitor.poll(timeout=0)) is not None:
                    if udev_dev.subsystem == "input":
                        rescan = True        # a node came or went — re-find the keyboard
                    elif is_razer_usb_event(udev_dev.properties):
                        print(f"USB {udev_dev.properties.get('ACTION')}: "
                              f"{udev_dev.properties.get('PRODUCT')}", flush=True)
                        heal_at, retries = time.monotonic() + HOTPLUG_SETTLE, 0
                        switched = switched or product_of(udev_dev.properties) in multi
                continue
            try:
                events = list(devs[fd].read())
            except OSError:
                devs.clear()   # vanished — rescan
                rescan = True
                break
            for ev in events:
                if ev.type == 1 and ev.code in _BY_CODE and ev.value in (0, 1):
                    try:
                        lines = perform(_BY_CODE[ev.code], ev.value == 1, lighting, state)
                        for line in lines:
                            print(line, flush=True)
                        if lines:
                            notify("\n".join(dict.fromkeys(lines)), state)
                    except Exception as exc:   # one failed call must not kill the service
                        print(f"action failed: {exc}", flush=True)
                        lighting._reset_manager()


# ---------------------------------------------------------------- service ----
def _unit_text() -> str:
    script = Path(__file__).resolve()
    return ("[Unit]\nDescription=KEYZER helper (device actions, receiver hot-plug)\n"
            "After=graphical-session.target\n\n"
            f"[Service]\nExecStart={os.path.realpath(sys.executable)} {script}\nRestart=on-failure\nRestartSec=3\n\n"
            "[Install]\nWantedBy=default.target\n")


def ensure_service() -> str | None:
    """Install + start the user service if needed. Returns an error string or None."""
    if not shutil.which("systemctl"):
        return "systemctl not found — run app/actions.py yourself to use device actions"
    unit = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user" / SERVICE
    text = _unit_text()
    try:
        changed = not unit.exists() or unit.read_text() != text
        if changed:
            unit.parent.mkdir(parents=True, exist_ok=True)
            unit.write_text(text)
        run_ = lambda *a: subprocess.run(["systemctl", "--user", *a], capture_output=True,
                                         text=True, timeout=15)
        if changed:
            run_("daemon-reload")
        r = run_("enable", "--now", SERVICE)
        if changed and r.returncode == 0:
            run_("restart", SERVICE)
        return None if r.returncode == 0 else (r.stderr.strip() or "could not start the action service")
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)


if __name__ == "__main__":
    run()
