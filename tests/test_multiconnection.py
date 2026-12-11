"""A device reachable over several connections (cable + wireless receiver).

input-remapper sees each connection as its own group (``<name>``, ``<name> 2`` …,
ordered by its per-connection unique key) while reading presets from one folder
named after the device. The same USB interface hashes differently on each
connection, so a capture taken over the cable must be re-pointed at the
receiver's node before it can fire there. These tests pin that contract with
fake evdev nodes and a stubbed daemon; no hardware or real config is touched.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import conftest  # noqa: F401  -- sys.path + offscreen + warning filter

import capture
import engine

NAME = "Razer Naga V3 Pro"
KEY_1, KEY_F13 = 2, 183


class _Node:
    """Minimal stand-in for evdev.InputDevice."""

    def __init__(self, phys, keys, product, name=NAME, path="/dev/input/eventX"):
        self.name, self.phys, self.path, self.uniq = name, phys, path, ""
        self.info = SimpleNamespace(bustype=3, vendor=0x1532, product=product)
        self._caps = {1: list(keys)}
        self.closed = False

    def capabilities(self, absinfo=False):
        return self._caps

    def close(self):
        self.closed = True


def _wired():
    return [_Node("usb-0000:c6:00.4-1.3/input1", [KEY_1, KEY_F13], 0x00E7),
            _Node("usb-0000:c6:00.4-1.3/input2", [KEY_1, KEY_F13, 30], 0x00E7)]


def _receiver():
    # same interfaces, but input1 advertises one extra key -> a different hash
    return [_Node("usb-0000:c8:00.0-3/input2", [KEY_1, KEY_F13, 30], 0x00E8),
            _Node("usb-0000:c8:00.0-3/input1", [KEY_1, KEY_F13, 99], 0x00E8)]


LAYOUT = {"usb": "1532:00e7", "usb_alt": ["1532:00e8"]}


class IfaceAndIdsTests(unittest.TestCase):
    def test_iface_of_reads_the_usb_interface(self):
        self.assertEqual(capture.iface_of(_Node("usb-x/input2", [], 1)), "input2")
        self.assertEqual(capture.iface_of(_Node("", [], 1)), "")
        self.assertEqual(capture.iface_of(SimpleNamespace(name="no phys")), "")

    def test_usb_ids_include_alternates_and_skip_garbage(self):
        ids = capture.usb_ids({"usb": "1532:00e7", "usb_alt": ["1532:00e8", "zz", "1532:00e7"]})
        self.assertEqual(ids, [(0x1532, 0x00E7), (0x1532, 0x00E8)])

    def test_find_nodes_skips_input_remappers_virtual_nodes(self):
        real = _Node("usb-a/input2", [KEY_1], 0x00E7, path="/dev/input/event1")
        forwarded = _Node("input-remapper/usb-a/input2", [KEY_1], 0x00E7, path="/dev/input/event2")
        nodes = {"/dev/input/event1": real, "/dev/input/event2": forwarded}
        with mock.patch.object(capture.evdev, "list_devices", return_value=list(nodes)), \
             mock.patch.object(capture.evdev, "InputDevice", side_effect=nodes.__getitem__):
            found = capture.find_nodes(0x1532, 0x00E7)
        self.assertEqual(found, [real])
        self.assertTrue(forwarded.closed)

    def test_capture_payload_records_iface_and_node_name(self):
        node = _Node("usb-a/input2", [KEY_1], 0x00E7)
        ev = SimpleNamespace(type=1, code=KEY_1, value=1)
        entry = capture.capture_entry([capture.classify_event(ev, node)])
        self.assertEqual(entry["iface"], "input2")
        self.assertEqual(entry["node_name"], NAME)
        self.assertEqual(entry["origin_hash"], capture.device_hash(node))


class ConnectionPlanTests(unittest.TestCase):
    def _plan(self, conns, keys):
        with mock.patch.object(capture, "connections", return_value=conns):
            return engine.connection_plan(LAYOUT, NAME, keys)

    def test_two_connections_map_to_suffixed_keys_in_order(self):
        wired, recv = _wired(), _receiver()
        plan = self._plan([wired, recv], [NAME, f"{NAME} 2"])
        self.assertEqual([k for k, _ in plan], [NAME, f"{NAME} 2"])
        self.assertIs(plan[0][1], wired)
        self.assertIs(plan[1][1], recv)

    def test_single_connection_is_still_planned(self):
        recv = _receiver()
        plan = self._plan([recv], [NAME])
        self.assertEqual([k for k, _ in plan], [NAME])

    def test_mismatch_with_daemon_keys_falls_back_and_closes(self):
        wired, recv = _wired(), _receiver()
        self.assertIsNone(self._plan([wired, recv], [NAME]))   # daemon sees only one
        self.assertTrue(all(n.closed for n in wired + recv))

    def test_no_usb_alt_means_no_plan(self):
        self.assertIsNone(engine.connection_plan({"usb": "1532:008f"}, NAME, [NAME]))

    def test_connections_sort_like_input_remapper(self):
        recv, wired = _receiver(), _wired()
        with mock.patch.object(capture, "open_nodes", return_value=(NAME, recv + wired)):
            conns = capture.connections(LAYOUT)
        self.assertEqual([c[0].info.product for c in conns], [0x00E7, 0x00E8])


class RetargetTests(unittest.TestCase):
    def test_hash_is_repointed_to_the_same_interface(self):
        wired, recv = _wired(), _receiver()
        captured = {
            "SIDE_1": {"type": 1, "code": KEY_1, "iface": "input2", "node_name": NAME,
                       "origin_hash": capture.device_hash(wired[1])},
            "LEFT_FRONT": {"type": 1, "code": KEY_F13, "iface": "input1", "node_name": NAME,
                           "origin_hash": capture.device_hash(wired[0])},
            "OLD": {"type": 1, "code": KEY_1, "origin_hash": "keep-me"},
        }
        out = engine.retarget_captures(captured, recv)
        self.assertEqual(out["SIDE_1"]["origin_hash"], capture.device_hash(recv[0]))
        self.assertEqual(out["LEFT_FRONT"]["origin_hash"], capture.device_hash(recv[1]))
        self.assertEqual(out["OLD"]["origin_hash"], "keep-me")          # no iface -> untouched
        self.assertEqual(captured["SIDE_1"]["origin_hash"], capture.device_hash(wired[1]))  # input not mutated

    def test_chords_are_retargeted_member_by_member(self):
        recv = _receiver()
        chord = [{"type": 1, "code": 29, "iface": "input2"},
                 {"type": 1, "code": KEY_1, "iface": "input2"}]
        out = engine.retarget_captures({"K": chord}, recv)
        # code 29 isn't on any node -> kept; KEY_1 found on input2
        self.assertNotIn("origin_hash", out["K"][0])
        self.assertEqual(out["K"][1]["origin_hash"], capture.device_hash(recv[0]))


class ApplyMultiConnectionTests(unittest.TestCase):
    def test_each_connection_gets_its_own_preset_and_start(self):
        wired, recv = _wired(), _receiver()
        captures = {"naga_v3_pro": {"device_name": NAME, "captured": {
            "SIDE_1": {"type": 1, "code": KEY_1, "iface": "input2", "node_name": NAME},
            "LEFT_FRONT": {"type": 1, "code": KEY_F13, "iface": "input1", "node_name": NAME},
        }}}
        binds = {"naga_v3_pro": {"SIDE_1": "Ctrl+1", "LEFT_FRONT": "F5"}}
        starts, autoloads = [], []

        def fake_control(*args):
            if args[:2] == ("--command", "start"):
                starts.append((args[3], args[5]))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}), \
             mock.patch.object(engine, "available", return_value=True), \
             mock.patch.object(engine, "service_ready", return_value=True), \
             mock.patch.object(engine, "sync_keyboard_layout",
                               return_value={"ok": True, "path": "x", "error": None}), \
             mock.patch.object(engine, "device_keys", return_value=[NAME, f"{NAME} 2"]), \
             mock.patch.object(engine, "_control", side_effect=fake_control), \
             mock.patch.object(engine, "set_autoload",
                               side_effect=lambda k, p: autoloads.append((k, p))), \
             mock.patch.object(engine, "_vocab", return_value=frozenset(
                 {"Control_L", "1", "F5"})), \
             mock.patch.object(capture, "connections", return_value=[wired, recv]):
            report = engine.apply_profile("WoW", binds, captures, autoload=True,
                                          layouts={"naga_v3_pro": LAYOUT})
            preset = engine.preset_name_for("WoW")
            folder = os.path.join(tmp, "input-remapper-2", "presets", NAME)
            with open(os.path.join(folder, f"{preset}.json")) as f:
                first = json.load(f)
            with open(os.path.join(folder, f"{preset}-00e8.json")) as f:
                second = json.load(f)

        self.assertTrue(report["naga_v3_pro"]["ok"], report)
        # named by connection (receiver = its product id), not by group order
        self.assertEqual(starts, [(NAME, preset), (f"{NAME} 2", f"{preset}-00e8")])
        self.assertEqual(autoloads, starts)
        hashes = lambda m: {x["input_combination"][0]["origin_hash"] for x in m}
        self.assertEqual(hashes(first), {capture.device_hash(n) for n in wired})
        self.assertEqual(hashes(second), {capture.device_hash(n) for n in recv})
        self.assertTrue(all(n.closed for n in wired + recv))

    def test_unplugged_connection_preset_is_refreshed_without_starting(self):
        """Edit binds while only the cable is in -> the receiver's preset file is still
        rewritten (from its remembered nodes) but never started."""
        recv = _receiver()
        captures = {"naga_v3_pro": {"device_name": NAME, "captured": {
            "SIDE_1": {"type": 1, "code": KEY_1, "iface": "input2", "node_name": NAME},
        }}}
        starts = []

        def fake_control(*args):
            if args[:2] == ("--command", "start"):
                starts.append((args[3], args[5]))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}), \
             mock.patch.object(engine, "CONNECTIONS", engine.Path(tmp) / "connections.json"), \
             mock.patch.object(engine, "available", return_value=True), \
             mock.patch.object(engine, "service_ready", return_value=True), \
             mock.patch.object(engine, "sync_keyboard_layout",
                               return_value={"ok": True, "path": "x", "error": None}), \
             mock.patch.object(engine, "_control", side_effect=fake_control), \
             mock.patch.object(engine, "set_autoload"), \
             mock.patch.object(engine, "_vocab", return_value=frozenset({"Control_L", "1", "2"})):
            run = lambda conns, keys, b: (
                mock.patch.object(capture, "connections", return_value=conns).start(),
                mock.patch.object(engine, "device_keys", return_value=keys).start(),
                engine.apply_profile("WoW", {"naga_v3_pro": {"SIDE_1": b}}, captures,
                                     autoload=True, layouts={"naga_v3_pro": LAYOUT}),
                mock.patch.stopall())
            run([recv], [NAME], "Ctrl+1")             # receiver seen once
            run([_wired()], [NAME], "Ctrl+2")         # later: only the cable, new bind
            preset = engine.preset_name_for("WoW")
            path = os.path.join(tmp, "input-remapper-2", "presets", NAME, f"{preset}-00e8.json")
            with open(path) as f:
                recv_preset = json.load(f)
        self.assertEqual(starts[-1], (NAME, preset))  # only the plugged-in cable started
        self.assertEqual(recv_preset[0]["output_symbol"], "Control_L+2")
        self.assertEqual(recv_preset[0]["input_combination"][0]["origin_hash"],
                         capture.device_hash(recv[0]))


class ReconnectTests(unittest.TestCase):
    """After a plug/unplug the helper re-points groups at the per-connection preset."""

    def _run(self, conns, keys, existing):
        starts, autoloads = [], []

        def fake_control(*args):
            starts.append((args[3], args[5]))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            folder = os.path.join(tmp, "input-remapper-2", "presets", NAME)
            os.makedirs(folder)
            base = engine.preset_name_for("WoW")
            for suffix in existing:
                open(os.path.join(folder, f"{base}{suffix}.json"), "w").write("[]")
            profiles = os.path.join(tmp, "profiles.json")
            json.dump({"live": {"naga_v3_pro": "WoW"}}, open(profiles, "w"))
            with mock.patch.object(engine, "PROFILES", engine.Path(profiles)), \
                 mock.patch.object(engine, "CONNECTIONS", engine.Path(tmp) / "connections.json"), \
                 mock.patch.object(engine, "load_captures",
                                   return_value={"naga_v3_pro": {"device_name": NAME}}), \
                 mock.patch.object(engine, "device_keys", return_value=keys), \
                 mock.patch.object(engine, "_control", side_effect=fake_control), \
                 mock.patch.object(engine, "set_autoload",
                                   side_effect=lambda k, p: autoloads.append((k, p))), \
                 mock.patch.object(capture, "connections", return_value=conns):
                done = engine.reconnect({"naga_v3_pro": LAYOUT})
        return base, starts, autoloads, done

    def test_receiver_alone_gets_the_receiver_preset(self):
        recv = _receiver()
        base, starts, autoloads, done = self._run([recv], [NAME], ["", "-00e8"])
        # the receiver is now group "<name>" — it must NOT get the cable's preset
        self.assertEqual(starts, [(NAME, f"{base}-00e8")])
        self.assertEqual(autoloads, starts)
        self.assertTrue(all(n.closed for n in recv))

    def test_both_connected(self):
        base, starts, _a, _d = self._run([_wired(), _receiver()], [NAME, f"{NAME} 2"], ["", "-00e8"])
        self.assertEqual(starts, [(NAME, base), (f"{NAME} 2", f"{base}-00e8")])

    def test_never_applied_connection_without_a_sibling_is_skipped(self):
        base, starts, _a, done = self._run([_receiver()], [NAME], [""])
        self.assertEqual((starts, done), ([], []))

    def test_first_time_cable_preset_is_derived_from_the_receiver(self):
        recv, wired = _receiver(), _wired()
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}), \
             mock.patch.object(engine, "CONNECTIONS", engine.Path(tmp) / "connections.json"):
            engine._remember_connection("naga_v3_pro", 0x00E8, recv)
            base = engine.preset_name_for("WoW")
            src = [{"input_combination": [{"type": 1, "code": KEY_1,
                                            "origin_hash": capture.device_hash(recv[0])}],
                    "target_uinput": "keyboard", "output_symbol": "Control_L+1"}]
            engine.write_preset(NAME, f"{base}-00e8", src)
            ok = engine._derive_preset("naga_v3_pro", NAME, base, LAYOUT, base, wired)
            with open(engine.preset_path(NAME, base)) as f:
                out = json.load(f)
        self.assertTrue(ok)
        # KEY_1 lives on input2: re-pointed at the cable's input2 node
        self.assertEqual(out[0]["input_combination"][0]["origin_hash"], capture.device_hash(wired[1]))

    def test_preset_for_connection(self):
        self.assertEqual(engine.preset_for_connection("p", LAYOUT, 0x00E7), "p")
        self.assertEqual(engine.preset_for_connection("p", LAYOUT, 0x00E8), "p-00e8")
        self.assertEqual(engine.preset_for_connection("p", {}, 0x00E7), "p-00e7")


if __name__ == "__main__":
    unittest.main()
