"""KEYZER engine — turn a profile into a live input-remapper preset.

input-remapper is a black box: KEYZER writes its preset JSON and drives its
control CLI. It never imports input-remapper internals. The schema here is
verified against input-remapper 2.2.1:

  * a preset file is a JSON *array* of mappings at
    ``$XDG_CONFIG_HOME/input-remapper-2/presets/<device-name>/<preset>.json``
  * a mapping is ``{input_combination:[{type,code,origin_hash?,analog_threshold?}],
    target_uinput, output_symbol}``
  * applying = ``input-remapper-control --command start --device <key> --preset <name>``

The capture map (hotspot -> physical input) comes from ``capture.py``; the
binding map (hotspot -> output) comes from a KEYZER profile. This module joins
them: ``output(input)``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

import actions   # device actions (DPI / scroll wheel) -> reserved trigger keys

CONTROL = "input-remapper-control"
# Every preset KEYZER writes is namespaced with this prefix, so autoload cleanup
# can recognise — and only remove — KEYZER's own entries, never a user's.
PRESET_PREFIX = "keyzer-"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "keyzer"
CAPTURES = CONFIG_DIR / "captures.json"
PROFILES = CONFIG_DIR / "profiles.json"
# per device + connection (USB product), the input nodes last seen on it — so a
# preset for a connection that isn't plugged in right now can still be kept current
CONNECTIONS = CONFIG_DIR / "connections.json"
# Bundled, machine-portable default key map (origin_hash stripped) so a fresh
# clone works without running capture.py. The user's own capture overrides it.
DEFAULT_CAPTURES = Path(__file__).resolve().parent.parent / "captures.default.json"


def save_json(path: Path, data, *, indent: int = 2) -> None:
    """Write JSON atomically (temp file + fsync + os.replace) so neither a crash
    mid-write nor a power loss right after can corrupt the file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=indent) + "\n")
    with open(tmp, "rb") as f:   # without the fsync, delayed allocation can
        os.fsync(f.fileno())     # leave a zero-length file after power loss
    os.replace(tmp, path)


def load_json(path: Path, fallback=None):
    """Read JSON, returning ``fallback`` on a missing or corrupt file."""
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return fallback


class Untranslatable(Exception):
    """A binding value we can't express as an input-remapper output."""


# ---- output translation: friendly KEYZER labels -> input-remapper symbols ----
# Single keys are X keysyms (a, space, Escape, Control_L); mouse buttons are
# evdev names (BTN_LEFT); a chord is "A+B" (verified: NOT key(...)-wrapped).
_LABELS = {
    "esc": "Escape", "escape": "Escape", "tab": "Tab",
    "space": "space", "spacebar": "space", "enter": "Return", "return": "Return",
    "backspace": "BackSpace", "del": "Delete", "delete": "Delete",
    "shift": "Shift_L", "ctrl": "Control_L", "control": "Control_L",
    "alt": "Alt_L", "super": "Super_L", "win": "Super_L", "meta": "Super_L",
    "caps": "Caps_Lock", "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "↑": "Up", "↓": "Down", "←": "Left", "→": "Right", "bksp": "BackSpace",
    "disable": "disable", "disabled": "disable", "none": "disable",
    "lmb": "BTN_LEFT", "rmb": "BTN_RIGHT", "mmb": "BTN_MIDDLE",
    "left click": "BTN_LEFT", "right click": "BTN_RIGHT", "middle click": "BTN_MIDDLE",
    "copy": "Control_L+c", "paste": "Control_L+v", "cut": "Control_L+x",
    "undo": "Control_L+z", "redo": "Control_L+y", "save": "Control_L+s",
    "select all": "Control_L+a",
    "prev": "BTN_BACK", "next": "BTN_FORWARD", "forward": "BTN_FORWARD",
    "vol": "KEY_VOLUMEUP", "vol+": "KEY_VOLUMEUP", "vol-": "KEY_VOLUMEDOWN",
    "mute": "KEY_MUTE", "play": "KEY_PLAYPAUSE", "playpause": "KEY_PLAYPAUSE",
}
# Placeholder labels that have no single-output meaning yet -> skip with a reason.
# ("DPI +" / "DPI -" are device actions now — see actions.py.)
_DPI_REASON = "pick “DPI Stage Up” / “DPI Stage Down” — DPI is a device action"
_UNSUPPORTED = {label: _DPI_REASON for label in ("dpi1", "dpi2")}
# Punctuation/symbol chars -> X keysym names. input-remapper wants "minus", not
# "-"; the literal char is rejected, so a combo like Ctrl+- must become Control_L+minus.
_PUNCT = {
    "-": "minus", "_": "underscore", "=": "equal", "+": "plus",
    "[": "bracketleft", "]": "bracketright", "{": "braceleft", "}": "braceright",
    ";": "semicolon", ":": "colon", "'": "apostrophe", '"': "quotedbl",
    ",": "comma", ".": "period", "/": "slash", "?": "question",
    "\\": "backslash", "|": "bar", "`": "grave", "~": "asciitilde",
    "!": "exclam", "@": "at", "#": "numbersign", "$": "dollar", "%": "percent",
    "^": "asciicircum", "&": "ampersand", "*": "asterisk",
    "(": "parenleft", ")": "parenright", " ": "space",
    # German layout keys (a key, not a shifted symbol: Ö and ö are the same key)
    "ö": "odiaeresis", "Ö": "odiaeresis", "ä": "adiaeresis", "Ä": "adiaeresis",
    "ü": "udiaeresis", "Ü": "udiaeresis", "ß": "ssharp", "´": "acute",
}
# Keysyms KEYZER may emit, so validation works even where `xmodmap` is absent
# (the headless dev box); the user's session validates the full set at apply.
_KNOWN_KEYSYMS = (
    set("abcdefghijklmnopqrstuvwxyz0123456789")
    | set(_PUNCT.values())            # supplies space, minus, equal, plus, …
    | {"Tab", "Return", "Escape", "BackSpace", "Delete", "Insert",
       "Home", "End", "Prior", "Next", "Page_Up", "Page_Down",
       "Up", "Down", "Left", "Right", "Caps_Lock",
       "Shift_L", "Shift_R", "Control_L", "Control_R",
       "Alt_L", "Alt_R", "Super_L", "Super_R", "disable"}
    | {f"F{n}" for n in range(1, 13)}
)


@lru_cache(maxsize=1)
def _vocab() -> frozenset[str]:
    """The set of valid symbol names. From `--symbol-names` on a real session,
    unioned with the keysyms above so generation is testable anywhere."""
    names: set[str] = set(_KNOWN_KEYSYMS)
    if shutil.which(CONTROL):
        try:
            r = subprocess.run([CONTROL, "--symbol-names"], capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired:
            return frozenset(names)
        if r.returncode == 0:
            names |= {ln.strip() for ln in r.stdout.splitlines() if ln.strip()}
    return frozenset(names)


def _valid_token(tok: str) -> bool:
    return bool(tok) and tok in _vocab()


def _target_uinput(tokens: list[str]) -> str:
    has_btn = any(t.startswith("BTN_") for t in tokens)
    has_key = any(not t.startswith("BTN_") for t in tokens)
    if has_btn and has_key:
        return "keyboard + mouse"
    return "mouse" if has_btn else "keyboard"


def output(value: str) -> tuple[str, str]:
    """Map a KEYZER binding value to (target_uinput, output_symbol).

    Accepts friendly labels ("Copy", "LMB"), the prototype's "C+x" combos, plain
    keys ("W", "1"), or an already-valid symbol / chord. Raises Untranslatable
    for empty, unsupported-placeholder, or unknown values."""
    if not isinstance(value, str):
        raise Untranslatable("binding isn't text")
    v = value.strip()
    if not v:
        raise Untranslatable("no binding")
    if v.lower() in _UNSUPPORTED:
        raise Untranslatable(_UNSUPPORTED[v.lower()])
    aid = actions.action_for(v)
    if aid:   # device action -> its reserved trigger key, handled by actions.py's service
        return "keyboard", actions.trigger_key(aid)
    # The '+' key vs '+' the chord delimiter: a lone '+' or a trailing '++'
    # (e.g. "Ctrl++") means the plus key — splitting would yield empty tokens.
    v = re.sub(r"(^|\+)\+$", r"\1plus", v)

    combo = re.fullmatch(r"[cC]\+([A-Za-z0-9])", v)  # prototype "C+C" = Ctrl+C
    if combo:
        symbol = "Control_L+" + combo.group(1).lower()
    elif v.lower() in _LABELS:
        symbol = _LABELS[v.lower()]
    else:  # translate each token of a (possibly single-token) chord
        symbol = "+".join(_translate_token(t) for t in v.split("+"))

    tokens = symbol.split("+")
    if "" in tokens:   # a mid-chord '+' key, e.g. "W++X" — only lone/trailing work
        raise Untranslatable("stray '+' — write the + key as 'plus' (e.g. Ctrl+plus)")
    unknown = [t for t in tokens if not _valid_token(t)]
    if unknown:
        raise Untranslatable(f"unknown key(s): {', '.join(unknown)}")
    return _target_uinput(tokens), symbol


def _translate_token(tok: str) -> str:
    t = tok.strip()
    if t.lower() in _LABELS:
        return _LABELS[t.lower()]
    if t in _PUNCT:                   # "-" -> "minus", "=" -> "equal", ...
        return _PUNCT[t]
    if re.fullmatch(r"[A-Za-z]", t):  # single letter -> lowercase keysym
        return t.lower()
    return t  # digit, named keysym, or symbol — validated by the caller


# ---- preset files ----
def _ir_config_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "input-remapper-2"


def _sanitize(name: str) -> str:
    s = re.sub(r'[/\\?%*:|"<>]', "_", name)  # matches input-remapper paths.py
    # '.'/'..'/'' would escape or collapse the presets dir (a USB device can
    # advertise any name); no real device is called that, so pin them safely.
    return s if s not in ("", ".", "..") else "device"


def preset_path(device_name: str, preset: str) -> Path:
    return _ir_config_dir() / "presets" / _sanitize(device_name) / f"{preset}.json"


def preset_name_for(profile: str) -> str:
    """A namespaced, collision-free preset filename. Distinct profile names that
    slug identically ('Gaming' vs 'gaming') get distinct files via a name hash, so
    Apply never silently overwrites another profile's preset."""
    slug = re.sub(r"[^a-z0-9]+", "-", profile.lower()).strip("-") or "profile"
    digest = hashlib.sha1(profile.encode()).hexdigest()[:6]
    return f"{PRESET_PREFIX}{slug}-{digest}"


def _is_pointer(cap: dict) -> bool:
    return int(cap.get("type", 0)) == 2 and int(cap.get("code", -1)) in (0, 1, 2)


# Primary pointer buttons by evdev code. Remapping one of these AWAY for a hotspot
# that isn't that physical button silently hijacks the user's real click — a stray
# click captured during calibration would otherwise become e.g. "left-click -> F1"
# and brick the mouse. KEYZER refuses such mappings; only the button's own hotspot
# may bind it. The owner is whatever hotspot the layout marks with that "emits".
_POINTER_BUTTON_CODES = {0x110: "BTN_LEFT", 0x111: "BTN_RIGHT", 0x112: "BTN_MIDDLE"}
_LAYOUTS = Path(__file__).resolve().parent.parent / "layouts.json"


@lru_cache(maxsize=1)
def pointer_button_owners(path: Path = _LAYOUTS) -> dict:
    """``{evdev code: frozenset(hotspot ids)}`` — the hotspots that legitimately
    emit each primary pointer button, read from each layout hotspot's optional
    ``emits`` field. KEYZER's single source of truth for which control actually IS
    the left/right/middle mouse button. Keyed by code with a *set* of ids because
    more than one device can own the same button (Naga wheel + Tartarus wheel both
    emit BTN_MIDDLE)."""
    name_to_code = {name: code for code, name in _POINTER_BUTTON_CODES.items()}
    owners: dict[int, set] = {}
    # A hand-/community-edited layouts.json may be any shape — degrade to "no
    # owners" (the guard then fails open, never crashing capture or apply) rather
    # than trusting the structure. Each level is shape-checked before use.
    layouts = load_json(path, {})
    if not isinstance(layouts, dict):
        return {}
    for dev in layouts.values():
        views = dev.get("views") if isinstance(dev, dict) else None
        if not isinstance(views, dict):
            continue
        for view in views.values():
            keys = view.get("keys") if isinstance(view, dict) else None
            if not isinstance(keys, list):
                continue
            for key in keys:
                if not isinstance(key, dict):
                    continue
                emits, hid = key.get("emits"), key.get("id")
                if isinstance(emits, str) and hid:   # emits must be hashable for the lookup
                    code = name_to_code.get(emits)
                    if code is not None:
                        owners.setdefault(code, set()).add(hid)
    return {code: frozenset(ids) for code, ids in owners.items()}


# REL_HWHEEL, REL_WHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES
_SCROLL_CODES = {0x06, 0x08, 0x0B, 0x0C}


def scroll_motion_reason(etype, code) -> str | None:
    """Scrolling while calibrating must not be recorded as a key: a hotspot bound to
    wheel motion would fire on every scroll (and steal it). No layout uses wheel
    motion as a hotspot, so it is always refused."""
    if etype == 2 and code in _SCROLL_CODES:
        return "that was the scroll wheel — press the highlighted button instead"
    return None


def pointer_hijack_reason(hotspot: str, etype: int, code: int,
                          owners: dict | None = None) -> str | None:
    """A reason string if binding ``hotspot`` to a capture of ``(etype, code)``
    would remap a primary pointer button owned by a *different* hotspot — i.e.
    hijack the user's real click — else None. Pure when ``owners`` is supplied."""
    if etype != 1 or code not in _POINTER_BUTTON_CODES:   # EV_KEY presses only
        return None
    owners = pointer_button_owners() if owners is None else owners
    valid = owners.get(code)
    if valid and hotspot not in valid:
        return (f"{hotspot} captured {_POINTER_BUTTON_CODES[code]} — that's a "
                "physical mouse button, not this control. Re-capture "
                f"{hotspot} using the key it actually represents.")
    return None


def _input_config(cap: dict) -> dict:
    inp = {"type": int(cap["type"]), "code": int(cap["code"])}
    if cap.get("origin_hash"):
        inp["origin_hash"] = cap["origin_hash"]
    if cap.get("analog_threshold"):
        inp["analog_threshold"] = int(cap["analog_threshold"])
    return inp


def build_preset(binds: dict, captures: dict, combos: dict | None = None,
                 *, shift_binds: dict | None = None, shift_key: str | None = None,
                 thumb_mode: str | None = None) -> tuple[list[dict], list[str]]:
    """Join binds with captures into input-remapper mappings (+ skip warnings).

    A hotspot listed in ``combos`` (e.g. an 8-way diagonal -> its two cardinal
    switches) maps to the COMBINATION of its members' captures; input-remapper's
    longest-match then fires it instead of the members' individual mappings.

    ``thumb_mode="4way"`` drops the thumb diagonals entirely, so a diagonal is the
    natural overlap of its two cardinals (smooth blended movement) instead of a
    longest-match combination that replaces the cardinals' outputs. ``"8way"`` / None
    keeps the diagonals bindable as combos (the default, backward-compatible)."""
    combos = combos or {}
    if thumb_mode == "4way":
        # 4-way (movement): drop the diagonal combos so a diagonal is the natural overlap
        # of its two cardinals (no longest-match combo to replace them). The combo hotspots
        # ARE the diagonals — declared in the layout — so use that metadata, not the id text.
        diagonals = set(combos)
        binds = {k: v for k, v in binds.items() if k not in diagonals}
        if shift_binds:
            shift_binds = {k: v for k, v in shift_binds.items() if k not in diagonals}
        combos = {}
    mappings, warnings = [], []

    def inputs_for(hotspot):
        """The input_combination list for a hotspot (its combo members, or itself),
        or (None, reason) if a member isn't captured / is pointer movement."""
        inputs = []
        for m in (combos.get(hotspot) or [hotspot]):
            cap = captures.get(m)
            if not cap:
                return None, f"{hotspot}: {m} not captured yet — run capture.py"
            try:
                # a capture is one event (dict) or a chord of them (list, e.g. a
                # button that emits Ctrl+1); every event joins the input_combination
                # so input-remapper matches AND consumes the whole chord
                for ev in (cap if isinstance(cap, list) else [cap]):
                    if _is_pointer(ev):
                        return None, f"{hotspot}: {m} captured pointer movement — re-capture it"
                    hijack = pointer_hijack_reason(m, int(ev["type"]), int(ev["code"]))
                    if hijack:
                        return None, f"{hotspot}: {hijack}"
                    inputs.append(_input_config(ev))
            except (KeyError, TypeError, ValueError):
                # a hand-edited / partially-written captures.json row -> skip with a
                # warning instead of crashing the whole apply
                return None, f"{hotspot}: {m} capture is corrupt — re-capture it"
        return inputs, None

    for hotspot, value in binds.items():
        inputs, bad = inputs_for(hotspot)
        if bad:
            warnings.append(bad)
            continue
        try:
            target, symbol = output(value)
        except (Untranslatable, AttributeError, TypeError, ValueError) as exc:
            warnings.append(f"{hotspot} = {value!r}: {exc}")
            continue
        mappings.append({"input_combination": inputs,
                         "target_uinput": target, "output_symbol": symbol})

    # Hypershift second layer: each bind fires only while the hold key is also down —
    # a [hold, target] combination that input-remapper's longest-match picks over the
    # base single-key mapping. Same primitive as the 8-way thumb diagonals.
    if shift_binds and shift_key:
        hold_cap = captures.get(shift_key)
        hold_inputs = None
        if not hold_cap:
            warnings.append(f"shift: hold key {shift_key} not captured — run capture.py")
        else:
            try:
                events = hold_cap if isinstance(hold_cap, list) else [hold_cap]
                if any(_is_pointer(ev) for ev in events):
                    warnings.append(f"shift: hold key {shift_key} captured pointer movement — re-capture it")
                else:
                    hold_inputs = [_input_config(ev) for ev in events]
            except (KeyError, TypeError, ValueError):
                warnings.append(f"shift: hold key {shift_key} capture is corrupt — re-capture it")
        if hold_inputs is not None:
            for hotspot, value in shift_binds.items():
                if hotspot == shift_key:
                    continue   # the hold key itself can't be a shift target
                inputs, bad = inputs_for(hotspot)
                if bad:
                    warnings.append("shift " + bad)
                    continue
                try:
                    target, symbol = output(value)
                except (Untranslatable, AttributeError, TypeError, ValueError) as exc:
                    warnings.append(f"shift {hotspot} = {value!r}: {exc}")
                    continue
                mappings.append({"input_combination": [*hold_inputs, *inputs],
                                 "target_uinput": target, "output_symbol": symbol})
    return mappings, warnings


def write_preset(device_name: str, preset: str, mappings: list[dict]) -> Path:
    path = preset_path(device_name, preset)
    save_json(path, mappings, indent=4)
    return path


# ---- driving the daemon (control client; the service itself runs as root) ----
def available() -> bool:
    return shutil.which(CONTROL) is not None


def _control(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([CONTROL, *args], capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 1, "", "input-remapper timed out")


_daemon_seen_ready = False   # has the input-remapper daemon answered hello this session?


def service_ready() -> bool:
    """Is the input-remapper daemon reachable (started, on the system bus)?

    On the first unreachable->reachable transition this drops the daemon-derived
    caches (_vocab, _ir_version) so a daemon that starts AFTER the app does is
    re-queried — otherwise we'd keep validating against the bundled-only keysym set
    and never stamp config.json's version for the rest of the session."""
    global _daemon_seen_ready
    ready = available() and _control("--command", "hello").returncode == 0
    if ready and not _daemon_seen_ready:
        _daemon_seen_ready = True
        _vocab.cache_clear()
        _ir_version.cache_clear()
    return ready


def device_keys() -> list[str]:
    if not available():
        return []
    r = _control("--list-devices")
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()] if r.returncode == 0 else []


def resolve_key(device_name: str, keys: list[str] | None = None) -> str:
    """The --device group key for a preset folder name (usually identical; a
    second identical unit gets a ' 2' suffix). Only that numeric suffix may
    differ — a bare prefix match would resolve 'Razer Naga' onto the distinct
    product 'Razer Naga Pro'."""
    keys = device_keys() if keys is None else keys
    if device_name in keys:
        return device_name
    for k in keys:
        if re.fullmatch(re.escape(device_name) + r" \d+", k):
            return k
    return device_name  # fall back; the daemon may still resolve it


def connection_plan(dev_layout: dict | None, device_name: str,
                    keys: list[str]) -> list[tuple[str, list]] | None:
    """[(group key, nodes)] — one entry per live connection of a device that can
    be reached several ways (``usb_alt``: a mouse on its cable and/or its wireless
    receiver), each of which input-remapper sees as its own group. None when that
    doesn't apply (no ``usb_alt``, no evdev, nothing plugged in, or the predicted
    keys don't match the daemon's) — then the caller keeps the plain single-key
    path. Even a single live connection is returned, so a key calibrated over the
    cable is re-targeted onto the receiver's nodes when only the receiver is in use.

    input-remapper names those groups ``<name>``, ``<name> 2`` … in the order of
    its per-connection unique key; capture.connections returns them in that same
    order. The caller owns closing every node."""
    if not dev_layout or not dev_layout.get("usb_alt"):
        return None
    try:
        import capture   # needs python-evdev; absent -> no split, plain path
    except (ImportError, SystemExit):
        return None
    conns = capture.connections(dev_layout)
    if not conns:
        return None
    predicted = [device_name if i == 0 else f"{device_name} {i + 1}"
                 for i in range(len(conns))]
    if not all(k in keys for k in predicted):
        for nodes in conns:
            for d in nodes:
                d.close()
        return None
    return list(zip(predicted, conns))


def preset_for_connection(base: str, dev_layout: dict | None, product: int) -> str:
    """Preset name for one connection of a multi-connection device, keyed by the USB
    product id — NOT by input-remapper's group order, which shifts with what is
    plugged in (the receiver is "<name>" alone but "<name> 2" next to the cable).
    The layout's primary ``usb`` keeps the plain name."""
    try:
        primary = int(str((dev_layout or {}).get("usb", "")).split(":")[1], 16)
    except (IndexError, ValueError):
        primary = None
    return base if product == primary else f"{base}-{product:04x}"


def _derive_preset(dev_id: str, device_name: str, base: str, dev_layout: dict,
                   target: str, nodes: list) -> bool:
    """Write preset ``target`` for a connection that has none yet, from a sibling
    connection's preset: each origin_hash is mapped back to its node (via the
    sibling's remembered records) and re-pointed at the node on the same interface
    of ``nodes``. Returns whether a preset was written."""
    import capture
    seen = (load_json(CONNECTIONS, {}) or {}).get(dev_id) or {}
    for prod, recs in seen.items():
        try:
            src = preset_path(device_name, preset_for_connection(base, dev_layout, int(prod, 16)))
        except ValueError:
            continue
        if src.name == f"{target}.json" or not src.exists() or not isinstance(recs, list):
            continue
        by_hash = {r.get("hash"): r for r in recs if isinstance(r, dict)}
        mappings = load_json(src, None)
        if not isinstance(mappings, list):
            continue
        for m in mappings:
            for inp in m.get("input_combination") or []:
                rec = by_hash.get(inp.get("origin_hash"))
                if not rec:
                    continue
                hits = [d for d in nodes if capture.iface_of(d) == rec.get("iface")
                        and int(inp.get("code", -1)) in d.capabilities(absinfo=False).get(int(inp.get("type", -1)), [])]
                named = [d for d in hits if d.name == rec.get("name")]
                node = (named or hits or [None])[0]
                if node is not None:
                    inp["origin_hash"] = capture.device_hash(node)
        write_preset(device_name, target, mappings)
        return True
    return False


def reconnect(layouts: dict | None = None) -> list[str]:
    """After a plug/unplug: point every live multi-connection device's current
    input-remapper groups at the preset made for that connection, and start them.
    input-remapper itself only autoloads on *add*, and by group name — which may now
    belong to the other connection. Presets are the ones the last apply wrote (their
    hashes are stable per connection); a connection never applied is skipped."""
    layouts = layouts if layouts is not None else load_layouts()
    live = (load_json(PROFILES, {}) or {}).get("live") or {}
    captures = load_captures()
    keys = None
    done = []
    for dev_id, profile in live.items():
        lay = layouts.get(dev_id) or {}
        name = (captures.get(dev_id) or {}).get("device_name") or lay.get("name")
        if not lay.get("usb_alt") or not name or not isinstance(profile, str):
            continue
        if keys is None:
            keys = device_keys()
        plan = connection_plan(lay, name, keys)
        base = preset_name_for(profile)
        for key, nodes in plan or []:
            try:
                product = nodes[0].info.product
                preset = preset_for_connection(base, lay, product)
                # a connection plugged in for the first time: derive its preset from the
                # other connection's (before remembering it, so the sibling is the source)
                missing = not preset_path(name, preset).exists() and \
                    not _derive_preset(dev_id, name, base, lay, preset, nodes)
                _remember_connection(dev_id, product, nodes)
            finally:
                for d in nodes:
                    d.close()
            if missing:
                continue
            if _control("--command", "start", "--device", key, "--preset", preset).returncode == 0:
                set_autoload(key, preset)
                done.append(f"{key} -> {preset}")
    return done


class _SeenNode:
    """Stand-in for an evdev node of a connection that isn't plugged in, rebuilt from
    connections.json — just enough for retarget_captures (iface, name, caps, hash)."""

    def __init__(self, rec: dict):
        self.name = rec.get("name", "")
        self.phys = "seen/" + rec.get("iface", "")
        self._caps = {int(t): list(c) for t, c in (rec.get("caps") or {}).items()}
        self.stored_hash = rec.get("hash", "")

    def capabilities(self, absinfo=False):
        return self._caps


def _node_record(dev) -> dict:
    import capture
    caps = dev.capabilities(absinfo=False)
    return {"iface": capture.iface_of(dev), "name": dev.name, "hash": capture.device_hash(dev),
            "caps": {str(t): list(caps.get(t, [])) for t in (1, 2) if caps.get(t)}}


def _remember_connection(dev_id: str, product: int, nodes: list) -> None:
    try:
        seen = load_json(CONNECTIONS, {}) or {}
        seen.setdefault(dev_id, {})[f"{product:04x}"] = [_node_record(d) for d in nodes]
        save_json(CONNECTIONS, seen)
    except (OSError, TypeError, ValueError):
        pass   # best effort: only costs keeping an unplugged link's preset current


def retarget_captures(captured: dict, nodes: list) -> dict:
    """Copy of a device's ``captured`` map with every origin_hash re-pointed at the
    node of ``nodes`` (one connection) on the same USB interface. A capture taken
    over the cable thus also fires over the receiver, whose nodes hash differently.
    Entries without interface info (old captures, defaults) are kept as they are."""
    import capture
    def node_for(ev):
        iface, want = ev.get("iface"), ev.get("node_name")
        if not iface:
            return None
        hits = [d for d in nodes if capture.iface_of(d) == iface
                and int(ev.get("code", -1)) in d.capabilities(absinfo=False).get(int(ev.get("type", -1)), [])]
        named = [d for d in hits if d.name == want]
        return (named or hits or [None])[0]

    def fix(ev):
        if not isinstance(ev, dict):
            return ev
        node = node_for(ev)
        if node is None:
            return ev
        return {**ev, "origin_hash": getattr(node, "stored_hash", None) or capture.device_hash(node)}

    out = {}
    for hotspot, cap in (captured or {}).items():
        out[hotspot] = [fix(e) for e in cap] if isinstance(cap, list) else fix(cap)
    return out


def sync_keyboard_layout() -> dict:
    """Ensure input-remapper's ``xmodmap.json`` exists, refreshed from the current
    keymap where possible (a stale file still counts as present).

    The root daemon validates every symbolic output (``w``, ``Control_L``,
    ``minus`` …) against the key-name map in ``xmodmap.json``. With no such file,
    EVERY keysym mapping fails validation server-side and is silently dropped, so
    the keys fall through to their hardware defaults. That file is normally
    written by the input-remapper GUI — which KEYZER replaces — so KEYZER has to
    trigger the write itself.

    Rather than reproduce input-remapper's keymap parsing (a brittle coupling to
    its internals that would fail *silently wrong* on an upgrade), we let
    input-remapper do it: ``input-remapper-control --symbol-names`` runs in a
    non-service process, which populates the layout from ``xmodmap -pke`` and
    writes ``xmodmap.json`` with its own, version-matched code — to the exact
    path the daemon reads. No daemon required. Returns ``{ok, path, error}``."""
    out = _ir_config_dir() / "xmodmap.json"
    fail = lambda msg: {"ok": False, "path": str(out), "error": msg}
    if not available():
        return fail("input-remapper isn't installed")
    _control("--symbol-names")  # side effect: writes xmodmap.json when xmodmap works
    if out.exists():
        return {"ok": True, "path": str(out), "error": None}
    # The file wasn't produced — diagnose why, without reproducing the parse.
    if not shutil.which("xmodmap"):
        return fail("xmodmap isn't installed — install x11-xserver-utils so the "
                    "remapper daemon can resolve key names")
    return fail("couldn't read the keyboard layout (`xmodmap -pke` found none — "
                "is an X/XWayland session active?)")


@lru_cache(maxsize=1)
def _ir_version() -> str | None:
    """The installed input-remapper version string (e.g. '2.2.1'), for config.json's
    ``version`` stamp — or None if it can't be read. Without a version field
    input-remapper reads the config as 0.0.0 and needlessly re-runs *every*
    migration on each autoload, so we stamp it when first creating the file."""
    if not available():
        return None
    r = _control("--version")   # logs "input-remapper 2.2.1 <sha> <url>" — to stderr
    if r.returncode != 0:
        return None
    text = f"{r.stdout}\n{r.stderr}"
    m = re.search(r"input-remapper\s+(\d+\.\d+\.\d+)", text)   # anchored: skip the
    if m:                                                      # warning's "3.14"
        return m.group(1)
    m = re.search(r"\b\d+\.\d+\.\d+\b", text)                  # fallback if reworded
    return m.group(0) if m else None


def set_autoload(device_key: str, preset: str) -> None:
    """Mark a preset to auto-load at login *and on reconnect* (config.json
    ``autoload``: device key -> preset). input-remapper's login autostart and udev
    rule consume this map — writing it is the only thing that makes a profile
    survive a reboot or a replug; KEYZER's Apply otherwise injects runtime-only.

    config.json is input-remapper's own file, so write it atomically — a crash
    mid-write must not corrupt the daemon's config, only ours. Stamp the daemon's
    ``version`` when creating the file (see _ir_version) without clobbering an
    existing one."""
    cfg = _ir_config_dir() / "config.json"
    data = load_json(cfg, None)
    if not isinstance(data, dict):
        # Missing -> create fresh. Existing but unparseable -> preserve it as a
        # sidecar rather than silently clobbering input-remapper's own config.
        if cfg.exists():
            try:
                cfg.replace(cfg.with_name(cfg.name + ".corrupt"))
            except OSError:
                pass
        data = {}
    if not data.get("version") and (version := _ir_version()):
        data["version"] = version
    data.setdefault("autoload", {})[device_key] = preset
    save_json(cfg, data, indent=4)


def clear_autoload(device_key: str | None = None) -> None:
    """Remove KEYZER's autoload entries so a stopped or no-longer-kept device won't
    reload at the next login/reconnect. Only entries pointing at a KEYZER preset
    (``keyzer-…``) are touched, so a user's own input-remapper autoloads are left
    intact. ``device_key`` limits it to one device; None clears all KEYZER ones."""
    cfg = _ir_config_dir() / "config.json"
    data = load_json(cfg, None)
    if not isinstance(data, dict) or not isinstance(data.get("autoload"), dict):
        return
    autoload = data["autoload"]
    targets = [device_key] if device_key is not None else list(autoload)
    removed = False
    for key in targets:
        value = autoload.get(key)
        if isinstance(value, str) and value.startswith(PRESET_PREFIX):
            del autoload[key]
            removed = True
    if removed:
        save_json(cfg, data, indent=4)


def load_layouts(path: Path = _LAYOUTS) -> dict:
    """Parse layouts.json, exiting with a clear one-line message when the file
    is missing or corrupt. Geometry is unrecoverable, so startup can't proceed —
    but the user should see what to fix, not a JSONDecodeError traceback."""
    try:
        data = json.loads(path.read_text())
    except OSError as exc:
        raise SystemExit(f"KEYZER: can't read {path.name}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SystemExit(f"KEYZER: {path.name} isn't valid JSON ({exc}) — fix it "
                         f"or restore it (e.g. git checkout {path.name})") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"KEYZER: {path.name} must be a JSON object of devices")
    return data


def _read_captures(p: Path) -> dict:
    try:
        data = json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    return {k: v for k, v in data.items() if not k.startswith("_") and isinstance(v, dict)} \
        if isinstance(data, dict) else {}


def load_captures(path: Path | None = None) -> dict:
    """The user's captures layered over the bundled per-device defaults: a hotspot
    the user calibrated wins, every other hotspot keeps its default. (Calibrating one
    key used to make the defaults vanish for the whole device, unbinding the rest.)"""
    path = path or CAPTURES   # resolved per call, so a redirected CAPTURES applies
    merged = _read_captures(DEFAULT_CAPTURES) if DEFAULT_CAPTURES.exists() else {}
    if path.exists():
        for dev, entry in _read_captures(path).items():
            base = merged.get(dev) or {}
            captured = {**(base.get("captured") or {}), **(entry.get("captured") or {})}
            merged[dev] = {**base, **entry, "captured": captured}
    return merged


def captures_origin(path: Path | None = None) -> str:
    """Where the active capture map comes from: 'user', 'default', or 'none'."""
    path = path or CAPTURES
    if path.exists():
        return "user"
    if DEFAULT_CAPTURES.exists():
        return "default"
    return "none"


def record_capture(dev_id: str, device_name: str, hotspot: str, entry: dict,
                   *, usb: str = "", all_names: list[str] | None = None,
                   path: Path | None = None) -> None:
    """Merge one freshly-captured hotspot into the user's captures.json, creating
    the file/device entry as needed. ``entry`` is {type, code, origin_hash,
    analog_threshold?}. Atomic write; an existing valid map keeps all its other
    captured hotspots. If the file exists but is unparseable it's preserved as a
    ``.corrupt`` sidecar (not silently discarded) before a fresh one is written."""
    path = path or CAPTURES
    data = load_json(path, None)
    if not isinstance(data, dict):
        if path.exists():   # existing but corrupt — keep it instead of clobbering
            try:
                path.replace(path.with_name(path.name + ".corrupt"))
            except OSError:
                pass
        data = {}
    dev = data.get(dev_id)
    if not isinstance(dev, dict):
        dev = {}
        data[dev_id] = dev
    dev["device_name"] = device_name
    if usb:
        dev["usb"] = usb
    if all_names:
        dev["all_names"] = all_names
    if not isinstance(dev.get("captured"), dict):
        dev["captured"] = {}
    dev["captured"][hotspot] = entry
    save_json(path, data, indent=2)


def apply_profile(profile: str, binds_by_device: dict, captures: dict,
                  *, autoload: bool = False, combos: dict | None = None,
                  shift: dict | None = None, shift_keys: dict | None = None,
                  thumb_modes: dict | None = None, layouts: dict | None = None) -> dict:
    """Generate + apply a preset per device. binds_by_device: {dev: {hotspot:value}};
    captures: the captures.json dict. ``shift``/``shift_keys`` add the Hypershift
    second layer ({dev: {hotspot:value}} and {dev: hold-hotspot}). ``thumb_modes``
    ({dev: "4way"|"8way"}) selects the per-device thumb mode. Returns a per-device
    result report."""
    if not available():
        return {"_error": "input-remapper isn't installed"}
    if not service_ready():
        return {"_error": "input-remapper service isn't running "
                          "(start it, e.g. `systemctl start input-remapper`)"}

    # Refresh the key-name map the (root) daemon validates symbols against. Without
    # it every keysym mapping is dropped server-side and keys emit their defaults.
    layout = sync_keyboard_layout()
    if not layout["ok"] and not os.path.exists(layout["path"]):
        return {"_error": "Couldn't resolve key names for the remapper daemon — "
                          f"{layout['error']}. Bindings can't be applied until this "
                          "is fixed (keys would silently fall through to defaults)."}

    keys = device_keys()
    preset = preset_name_for(profile)
    layouts = load_json(_LAYOUTS, {}) if layouts is None else layouts
    report: dict = {}
    for dev_id, binds in binds_by_device.items():
        cap = captures.get(dev_id) or {}
        device_name = cap.get("device_name")
        if not device_name:
            report[dev_id] = {"ok": False, "error": "not captured — run capture.py"}
            continue
        captured = cap.get("captured") or {}
        dev_layout = layouts.get(dev_id) if isinstance(layouts, dict) else None
        plan = connection_plan(dev_layout, device_name, keys)
        if plan is None:
            # one group: the captures' own hashes, the preset name as is
            targets = [(resolve_key(device_name, keys), preset, captured)]
        else:
            # one group per connection (cable + receiver): each gets its own preset
            # file (same folder — input-remapper reads presets by group *name*) whose
            # hashes point at that connection's nodes, so nothing falls back to a
            # guessed node or collides inside one preset.
            targets = []
            present = set()
            for key, nodes in plan:
                try:
                    product = nodes[0].info.product
                    present.add(f"{product:04x}")
                    _remember_connection(dev_id, product, nodes)
                    targets.append((key, preset_for_connection(preset, dev_layout, product),
                                    retarget_captures(captured, nodes)))
                finally:
                    for d in nodes:
                        d.close()
            # connections seen before but not plugged in now: refresh their preset file
            # too (no start), so plugging them in later loads today's binds
            for prod, recs in ((load_json(CONNECTIONS, {}) or {}).get(dev_id) or {}).items():
                try:
                    product = int(prod, 16)
                except ValueError:
                    continue
                if prod not in present and isinstance(recs, list):
                    targets.append((None, preset_for_connection(preset, dev_layout, product),
                                    retarget_captures(captured, [_SeenNode(r) for r in recs])))
        args = dict(combos=(combos or {}).get(dev_id),
                    shift_binds=(shift or {}).get(dev_id),
                    shift_key=(shift_keys or {}).get(dev_id),
                    thumb_mode=(thumb_modes or {}).get(dev_id))
        results = []
        for key, name, caps in targets:
            mappings, warnings = build_preset(binds, caps, args["combos"],
                                              shift_binds=args["shift_binds"],
                                              shift_key=args["shift_key"],
                                              thumb_mode=args["thumb_mode"])
            if key is None:                    # an unplugged connection: file only
                if mappings:
                    write_preset(device_name, name, mappings)
                continue
            if not mappings:
                # The active profile leaves this device unbound — revert it to hardware
                # defaults (stop injecting + drop its autoload) so "active profile = live"
                # holds even when a device has no binds. stop is a no-op if not injected.
                stop(key)
                clear_autoload(key)
                results.append({"ok": False, "error": "no applicable binds",
                                "warnings": warnings, "device": key})
                continue
            path = write_preset(device_name, name, mappings)
            res = _control("--command", "start", "--device", key, "--preset", name)
            ok = res.returncode == 0
            if ok and autoload:
                set_autoload(key, name)
            results.append({
                "ok": ok, "count": len(mappings), "warnings": warnings,
                "device": key, "preset": str(path),
                "error": None if ok else (res.stderr or res.stdout or "apply failed").strip(),
            })
        first = results[0]
        if len(results) > 1:
            # one row per device in the UI: ok if every connection applied
            first = {**first,
                     "ok": all(r["ok"] for r in results),
                     "device": ", ".join(r["device"] for r in results),
                     "error": next((r["error"] for r in results if r.get("error")), None)}
        report[dev_id] = first
    return report


def stop(device_key: str) -> bool:
    return _control("--command", "stop", "--device", device_key).returncode == 0


def stop_all() -> bool:
    return _control("--command", "stop-all").returncode == 0
