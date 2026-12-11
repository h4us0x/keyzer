"""Device actions: binding labels -> trigger keys, and what a trigger does."""
import unittest
from unittest import mock

import conftest  # noqa: F401  -- sys.path + offscreen + warning filter
import actions
import backend
import engine


class FakeLighting:
    TARGETS = {"naga_v3_pro": {}, "tartarus": {}}

    def __init__(self, **snap):
        self.snap = {"ok": True, "dpi": [800, 800],
                     "stages": {"active": 2, "list": [400, 800, 1600]},
                     "scroll_mode": 0, "scroll_modes": [{"id": 0}, {"id": 1}],
                     "smart_reel": False, **snap}
        self.calls = []

    def settings(self, kid):
        return self.snap if kid == "naga_v3_pro" else {"ok": False, "error": "device not connected"}

    def set_setting(self, kid, key, value):
        self.calls.append((kid, key, value))
        return {"ok": True}


class TranslationTests(unittest.TestCase):
    def test_every_action_label_translates_to_a_macro_key(self):
        for item in actions.catalog():
            target, sym = engine.output(item["label"])
            self.assertEqual(target, "keyboard")
            self.assertRegex(sym, r"^KEY_MACRO\d+$")

    def test_labels_are_case_insensitive_and_trigger_keys_unique(self):
        self.assertEqual(actions.action_for("  dpi stage up "), "dpi_up")
        keys = [actions.trigger_key(a) for a in actions.ACTIONS]
        self.assertEqual(len(keys), len(set(keys)))

    def test_trigger_codes_match_evdev(self):
        try:
            from evdev import ecodes
        except ImportError:
            self.skipTest("python-evdev not installed")
        for aid, code in actions._CODE.items():
            self.assertEqual(ecodes.ecodes[actions.trigger_key(aid)], code)
            self.assertGreater(code, 255)   # above X's keycode range -> invisible to apps

    def test_plain_keys_are_not_actions(self):
        for v in ("W", "Ctrl+1", "", None, 5):
            self.assertIsNone(actions.action_for(v))


class PerformTests(unittest.TestCase):
    def test_stage_up_and_down_clamp(self):
        lt = FakeLighting()
        actions.perform("dpi_up", True, lt, {})
        self.assertEqual(lt.calls, [("naga_v3_pro", "stages", {"active": 3, "list": [400, 800, 1600]}),
                                    ("naga_v3_pro", "dpi", 1600)])
        lt = FakeLighting(stages={"active": 1, "list": [400, 800]})
        actions.perform("dpi_down", True, lt, {})
        self.assertEqual(lt.calls[0][2]["active"], 1)

    def test_cycle_wraps(self):
        lt = FakeLighting(stages={"active": 3, "list": [400, 800, 1600]})
        actions.perform("dpi_cycle", True, lt, {})
        self.assertEqual(lt.calls[-1], ("naga_v3_pro", "dpi", 400))

    def test_release_does_nothing_for_toggles(self):
        lt = FakeLighting()
        for aid in ("dpi_up", "dpi_cycle", "scroll_mode", "smart_reel"):
            actions.perform(aid, False, lt, {})
        self.assertEqual(lt.calls, [])

    def test_clutch_lowers_while_held_and_restores(self):
        lt, state = FakeLighting(), {}
        actions.perform("dpi_clutch", True, lt, state)
        actions.perform("dpi_clutch", True, lt, state)   # key repeat: no second save
        self.assertEqual(lt.calls, [("naga_v3_pro", "dpi", 400)])
        actions.perform("dpi_clutch", False, lt, state)
        self.assertEqual(lt.calls[-1], ("naga_v3_pro", "dpi", 800))
        self.assertEqual(state, {})

    def test_scroll_mode_and_smart_reel_toggle(self):
        lt = FakeLighting(scroll_mode=1)
        actions.perform("scroll_mode", True, lt, {})
        actions.perform("smart_reel", True, lt, {})
        self.assertEqual(lt.calls, [("naga_v3_pro", "scroll_mode", 0),
                                    ("naga_v3_pro", "smart_reel", True)])

    def test_messages_for_the_notification(self):
        lt = FakeLighting(stages={"active": 3, "list": [400, 800, 1600]},
                          scroll_modes=[{"id": 0, "label": "Tactile"}, {"id": 1, "label": "Free spin"}])
        self.assertEqual(actions.perform("dpi_cycle", True, lt, {}), ["DPI 400  ·  stage 1 of 3"])
        self.assertEqual(actions.perform("scroll_mode", True, lt, {}), ["Scroll wheel  ·  Free spin"])
        self.assertEqual(actions.perform("smart_reel", True, lt, {}), ["Smart Reel  ·  on"])

    def test_notify_never_raises(self):
        with mock.patch.dict("sys.modules", {"dbus": None}), \
             mock.patch.object(actions.shutil, "which", return_value=None):
            actions.notify("DPI 800", {})   # no bus, no notify-send -> silently nothing

    def test_notify_replaces_only_a_visible_bubble(self):
        sent = []

        class Iface:
            def Notify(self, app, rid, icon, text, body, acts, hints, ms):
                sent.append(int(rid))
                return 7

        fake = mock.MagicMock()
        fake.Interface.return_value = Iface()
        fake.UInt32 = int
        with mock.patch.dict("sys.modules", {"dbus": fake}), \
             mock.patch.object(actions.time, "monotonic", side_effect=[100.0, 100.5, 105.0]):
            st = {}
            for _ in range(3):
                actions.notify("DPI", st)
        self.assertEqual(sent, [0, 7, 0])   # new, replace while visible, new after expiry

    def test_unsupported_feature_is_skipped(self):
        lt = FakeLighting(stages=None, smart_reel=None, scroll_modes=None)
        for aid in ("dpi_up", "smart_reel", "scroll_mode"):
            self.assertEqual(actions.perform(aid, True, lt, {}), [])


class HotplugTests(unittest.TestCase):
    def test_razer_usb_events_only(self):
        ok = {"DEVTYPE": "usb_device", "ACTION": "remove", "PRODUCT": "1532/e7/200"}
        self.assertTrue(actions.is_razer_usb_event(ok))
        self.assertTrue(actions.is_razer_usb_event({**ok, "ACTION": "add"}))
        self.assertFalse(actions.is_razer_usb_event({**ok, "PRODUCT": "46d/c52b/1211"}))   # Logitech
        self.assertFalse(actions.is_razer_usb_event({**ok, "ACTION": "change"}))
        self.assertFalse(actions.is_razer_usb_event({**ok, "DEVTYPE": "usb_interface"}))
        self.assertFalse(actions.is_razer_usb_event({}))

    def test_heal_restarts_only_when_something_is_missing(self):
        lt = mock.Mock()
        lt.missing_targets.return_value = []
        self.assertEqual(actions.heal(lt), [])
        lt.restart_daemon.assert_not_called()
        lt.missing_targets.return_value = ["naga_v3_pro"]
        self.assertEqual(actions.heal(lt), ["naga_v3_pro"])
        lt.restart_daemon.assert_called_once_with()

    def test_connection_switch_always_restarts(self):
        lt = mock.Mock()
        lt.missing_targets.return_value = []      # daemon "has" it — but on the wrong link
        self.assertEqual(actions.heal(lt, switched=True), ["connection switched"])
        lt.restart_daemon.assert_called_once_with()
        lt.missing_targets.assert_not_called()

    def test_product_of(self):
        self.assertEqual(actions.product_of({"PRODUCT": "1532/e8/200"}), 0xE8)
        self.assertIsNone(actions.product_of({}))


class BackendHookTests(unittest.TestCase):
    def test_uses_actions_finds_nested_values(self):
        self.assertTrue(backend._uses_actions({"naga_v3_pro": {"V3_TOP": "DPI Stage Up"}}))
        self.assertTrue(backend._uses_actions({}, {"naga": {"X": "Scroll Mode"}}))
        self.assertFalse(backend._uses_actions({"naga": {"X": "Ctrl+1"}}, None))

    def test_service_unit_points_at_this_checkout(self):
        text = actions._unit_text()
        self.assertIn(str(actions.Path(actions.__file__).resolve()), text)
        self.assertIn("Restart=on-failure", text)

    def test_ensure_service_reports_missing_systemctl(self):
        with mock.patch.object(actions.shutil, "which", return_value=None):
            self.assertIn("systemctl", actions.real_ensure_service())


if __name__ == "__main__":
    unittest.main()
