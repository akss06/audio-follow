"""
Tests for Audio Follow's routing logic, using fake screens, devices and apps.
Nothing here switches real audio or reads/writes your config or state files.

Run from the project folder:  python -m unittest discover -s tests -v
"""
import json
import logging
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import audio_follow as af  # noqa: E402

LAPTOP = r"MONITOR\SDC4161\{4d36e96e-e325-11ce-bfc1-08002be10318}\0000"
BENQ = r"MONITOR\BNQ78E7\{4d36e96e-e325-11ce-bfc1-08002be10318}\0001"
SPEAKERS = "{0.0.0.00000000}.{speakers}"
BENQ_SPK = "{0.0.0.00000000}.{benq}"
BUDS = "{0.0.0.00000000}.{buds}"
MIC = "{0.0.1.00000000}.{laptop-mic}"
BUDS_MIC = "{0.0.1.00000000}.{buds-mic}"


def dev(dev_id, name, bluetooth=False, base=""):
    return {"id": dev_id, "name": name, "bluetooth": bluetooth, "hands_free": False, "base": base}


OUTPUTS = [dev(SPEAKERS, "Speakers (Realtek(R) Audio)"),
           dev(BENQ_SPK, "2 - BenQ GW2480 (AMD High Definition Audio Device)"),
           dev(BUDS, "Headphones (Buds)", bluetooth=True, base="Buds")]
INPUTS = [dev(MIC, "Microphone Array (Realtek(R) Audio)"),
          dev(BUDS_MIC, "Headset (Buds)", bluetooth=True, base="Buds")]


def monitor(key, x, device):
    pnp = af._pnp_code(key)
    return {"key": key, "device": device, "label": "Generic PnP Monitor", "pnp": pnp, "members": [key],
            "width": 1920, "height": 1080, "x": x, "y": 0, "primary": x == 0}


EXTENDED = [monitor(LAPTOP, 0, r"\\.\DISPLAY1"), monitor(BENQ, -1920, r"\\.\DISPLAY2")]


class RouterTest(unittest.TestCase):
    """A Router with two paired screens and fake devices; nothing touches real files or audio."""

    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        for name, value in [
            ("save_state", lambda state: None),
            ("save_config", lambda cfg: None),
            ("is_builtin_screen", lambda pnp: pnp == "SDC4161"),
            ("monitor_name", lambda pnp: {"BNQ78E7": "BenQ GW2480"}.get(pnp, "")),
            ("list_monitors", lambda: [dict(m) for m in EXTENDED]),
        ]:
            patcher = mock.patch.object(af, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        cfg = dict(af.DEFAULT_CONFIG, monitors={
            LAPTOP: {"id": SPEAKERS, "name": "Speakers (Realtek(R) Audio)"},
            BENQ: {"id": BENQ_SPK, "name": "2 - BenQ GW2480 (AMD High Definition Audio Device)"},
        })
        with mock.patch.object(af, "load_config", return_value=cfg), \
                mock.patch.object(af, "load_state", side_effect=lambda: {"last_screen": {}}):
            self.r = af.Router()
        self.r.outputs, self.r.inputs, self.r.default_mic = list(OUTPUTS), list(INPUTS), MIC
        self.notes = []
        self.r.notify = self.notes.append
        self.refresh()

    def refresh(self):
        self.r.mon_refresh = 0
        self.r._refresh_monitors()
        self.r._update_targets()

    def target(self, key):
        out, mic = self.r.targets[key]
        return (out and out["id"], mic and mic["id"])


class Helpers(unittest.TestCase):
    def test_plain_name_drops_windows_numbering(self):
        self.assertEqual(af._plain_name("2 - BenQ GW2480 (AMD)"), af._plain_name("3 - BenQ GW2480 (AMD)"))
        self.assertEqual(af._plain_name("Speakers (Realtek)"), "speakers (realtek)")

    def test_pnp_code(self):
        self.assertEqual(af._pnp_code(BENQ), "BNQ78E7")
        self.assertEqual(af._pnp_code("nonsense"), "")


class Targets(RouterTest):
    def test_defaults_are_the_paired_speakers_and_usual_mic(self):
        self.assertEqual(self.target(LAPTOP), (SPEAKERS, MIC))
        self.assertEqual(self.target(BENQ), (BENQ_SPK, MIC))

    def test_screens_are_named_and_ordered_left_to_right(self):
        self.assertEqual([t for _, t in self.r.screens], ["BenQ GW2480", "Laptop screen"])

    def test_bluetooth_output_brings_its_own_mic(self):
        self.r.choose(LAPTOP, "output", BUDS)
        self.refresh()
        self.assertEqual(self.target(LAPTOP), (BUDS, BUDS_MIC))
        self.assertEqual(self.target(BENQ), (BENQ_SPK, MIC))

    def test_disconnected_headset_falls_back_and_comes_back(self):
        self.r.choose(LAPTOP, "output", BUDS)
        self.r.outputs = [d for d in OUTPUTS if not d["bluetooth"]]
        self.r.inputs = [d for d in INPUTS if not d["bluetooth"]]
        self.refresh()
        self.assertEqual(self.target(LAPTOP), (SPEAKERS, MIC))
        self.r.outputs, self.r.inputs = list(OUTPUTS), list(INPUTS)
        self.refresh()
        self.assertEqual(self.target(LAPTOP), (BUDS, BUDS_MIC))

    def test_explicit_mic_overrides_automatic(self):
        self.r.choose(LAPTOP, "output", BUDS)
        self.r.choose(LAPTOP, "input", MIC)
        self.refresh()
        self.assertEqual(self.target(LAPTOP), (BUDS, MIC))

    def test_picking_the_paired_speaker_clears_the_override(self):
        self.r.choose(LAPTOP, "output", BUDS)
        self.r.choose(LAPTOP, "output", SPEAKERS)
        self.assertNotIn("output", self.r.state["screens"][LAPTOP])


class Tooltip(RouterTest):
    def test_short_device_names(self):
        self.assertEqual(af.short_device_name(OUTPUTS[1]), "BenQ GW2480")
        self.assertEqual(af.short_device_name(OUTPUTS[0]), "Speakers")
        self.assertEqual(af.short_device_name(OUTPUTS[2]), "Buds")

    def test_summary_lists_screens_left_to_right(self):
        self.r.choose(LAPTOP, "output", BUDS)
        self.refresh()
        self.assertEqual(self.r.summary(), "Audio Follow\nBenQ GW2480: BenQ GW2480\nLaptop: Buds")

    def test_summary_shows_paused_and_fits_windows_limit(self):
        self.r.paused = True
        self.assertTrue(self.r.summary().startswith("Audio Follow (paused)"))
        self.r.screens = [(LAPTOP, "A very long screen name " * 10)]
        self.assertLessEqual(len(self.r.summary()), 127)


class AutoPairing(RouterTest):
    def setUp(self):
        super().setUp()
        self.r.cfg["monitors"] = {}
        self.saved = []
        patcher = mock.patch.object(af, "save_config", lambda cfg: self.saved.append(1))
        patcher.start()
        self.addCleanup(patcher.stop)

    def guess(self, mon, outputs=OUTPUTS, default=SPEAKERS):
        d = af.guess_speaker(mon, outputs, default, ["benq gw2480"])
        return d and d["id"]

    def test_monitor_gets_its_own_speakers_laptop_gets_the_usual_ones(self):
        self.assertEqual(self.guess(EXTENDED[1]), BENQ_SPK)
        self.assertEqual(self.guess(EXTENDED[0]), SPEAKERS)

    def test_bluetooth_is_never_guessed_even_as_windows_default(self):
        self.assertEqual(self.guess(EXTENDED[0], default=BUDS), SPEAKERS)

    def test_monitor_without_speakers_gets_the_usual_ones(self):
        no_benq = [d for d in OUTPUTS if d["id"] != BENQ_SPK]
        self.assertEqual(self.guess(EXTENDED[1], outputs=no_benq), SPEAKERS)

    def test_duplicated_pair_uses_the_monitors_speakers(self):
        members = sorted([LAPTOP, BENQ])
        dup = dict(EXTENDED[0], key=af.DUPLICATE + "|".join(members), pnp="", members=members)
        self.assertEqual(self.guess(dup), BENQ_SPK)

    def test_new_screens_are_paired_after_a_short_wait(self):
        clock = [1000.0]
        with mock.patch.object(af.time, "monotonic", lambda: clock[0]):
            self.refresh()
            self.assertEqual(self.r.cfg["monitors"], {})          # just appeared: wait for its speakers
            clock[0] += af.NEW_SCREEN_SECONDS + 2
            self.refresh()
        self.assertEqual(self.r.cfg["monitors"][BENQ]["id"], BENQ_SPK)
        self.assertEqual(self.r.cfg["monitors"][LAPTOP]["id"], SPEAKERS)
        self.assertTrue(self.saved)
        self.assertEqual([t for _, t in self.r.screens], ["BenQ GW2480", "Laptop screen"])

    def test_new_monitor_later_gets_a_notice_but_not_on_first_run(self):
        clock = [1000.0]
        with mock.patch.object(af.time, "monotonic", lambda: clock[0]):
            self.r.first_run = True
            self.refresh(); clock[0] += 10; self.refresh()
            self.assertEqual(self.notes, [])
            self.r.cfg["monitors"].pop(BENQ)                       # the BenQ is "new" again
            self.r.first_run = False
            self.refresh(); clock[0] += 10; self.refresh()
        self.assertEqual(len(self.notes), 1)
        self.assertIn("BenQ GW2480 speakers", self.notes[0])


class FakeResponse:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode()

    def read(self, n=-1):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def release(tag, url=None):
    return lambda req, timeout=None: FakeResponse(
        {"tag_name": tag, "html_url": url or f"{af.RELEASE_PAGES}tag/{tag}"})


class UpdateNotice(RouterTest):
    def check(self, urlopen):
        with mock.patch.object(af.urllib.request, "urlopen", urlopen), \
                mock.patch.object(af, "__version__", "1.1.0"):
            self.r.check_for_update()

    def test_versions_compare_as_numbers(self):
        self.assertGreater(af.version_tuple("v1.10.0"), af.version_tuple("1.9.9"))

    def test_newer_release_shows_in_menu_and_notifies_once(self):
        self.check(release("v1.2.0"))
        self.check(release("v1.2.0"))   # next day: still offered in the menu, but no second notification
        self.assertEqual(self.r.update["version"], "1.2.0")
        self.assertEqual(len(self.notes), 1)

    def test_same_or_older_release_is_ignored(self):
        self.check(release("v1.1.0"))
        self.check(release("v1.0.0"))
        self.assertIsNone(self.r.update)
        self.assertEqual(self.notes, [])

    def test_links_outside_this_repo_are_never_offered(self):
        self.check(release("v9.0.0", url="https://evil.example/download"))
        self.assertIsNone(self.r.update)

    def test_offline_or_broken_replies_are_quiet(self):
        def offline(req, timeout=None):
            raise OSError("no internet")
        self.check(offline)
        self.check(lambda req, timeout=None: FakeResponse({"message": "API rate limit exceeded"}))
        self.assertIsNone(self.r.update)
        self.assertEqual(self.notes, [])

    def test_switched_off_means_no_request(self):
        self.r.cfg["check_for_updates"] = False
        calls = []
        self.check(lambda req, timeout=None: calls.append(req))
        self.assertEqual(calls, [])

    def test_request_carries_no_personal_details(self):
        seen = []
        self.check(lambda req, timeout=None: seen.append(req) or FakeResponse({"tag_name": "v1.0.0", "html_url": ""}))
        self.assertEqual(seen[0].full_url, af.RELEASES_API)
        self.assertEqual(seen[0].get_header("User-agent"), "AudioFollow/1.1.0")


class Settings(unittest.TestCase):
    def test_old_settings_file_is_moved_to_appdata(self):
        import tempfile
        with tempfile.TemporaryDirectory() as old_dir, tempfile.TemporaryDirectory() as new_dir:
            legacy = os.path.join(old_dir, "audio_follow_config.json")
            with open(legacy, "w", encoding="utf-8") as f:
                json.dump({"monitors": {BENQ: {"id": BENQ_SPK, "name": "BenQ"}}}, f)
            new = os.path.join(new_dir, "audio_follow_config.json")
            with mock.patch.object(af, "LEGACY_CONFIG_PATH", legacy), \
                    mock.patch.object(af, "CONFIG_PATH", new), mock.patch.object(af, "DATA_DIR", new_dir):
                cfg = af.load_config()
            self.assertEqual(cfg["monitors"][BENQ]["id"], BENQ_SPK)
            with open(new, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["monitors"][BENQ]["id"], BENQ_SPK)
            self.assertTrue(os.path.exists(legacy))   # the old file is left alone

    def test_loaded_settings_never_change_the_defaults(self):
        with mock.patch.object(af, "CONFIG_PATH", "nope.json"), mock.patch.object(af, "LEGACY_CONFIG_PATH", "nope.json"):
            cfg = af.load_config()
        cfg["monitors"]["x"] = {}
        self.assertEqual(af.DEFAULT_CONFIG["monitors"], {})

    def in_temp_settings(self, content):
        """load_config() with a settings file holding `content`, in a throwaway folder."""
        import tempfile
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d)
        path = os.path.join(d, "audio_follow_config.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        self.addCleanup(setattr, af, "config_recovered", False)
        with mock.patch.object(af, "CONFIG_PATH", path), mock.patch.object(af, "DATA_DIR", d), \
                mock.patch.object(af, "LEGACY_CONFIG_PATH", os.path.join(d, "nope.json")):
            cfg = af.load_config()
            again = af.load_config()   # the next start (and the Router's own load) is fine
        return d, path, cfg, again

    def test_damaged_settings_dont_stop_it_starting(self):
        for content in ['{"monitors": {"x": ', "[1, 2]", '{"monitors": "oops"}']:   # cut-off save, bad edits
            with self.assertLogs("audio_follow", "WARNING"):                  # it's in the log
                d, path, cfg, again = self.in_temp_settings(content)
            self.assertEqual(cfg["monitors"], {})                          # fresh settings
            self.assertEqual(again["monitors"], {})
            self.assertTrue(af.config_recovered)                           # and it says so
            with open(os.path.join(d, "audio_follow_config.broken.json"), encoding="utf-8") as f:
                self.assertEqual(f.read(), content)                        # the old file is kept
            af.config_recovered = False

    def test_good_settings_load_normally(self):
        _, _, cfg, _ = self.in_temp_settings(json.dumps({"monitors": {BENQ: {"id": BENQ_SPK}}}))
        self.assertEqual(cfg["monitors"][BENQ]["id"], BENQ_SPK)
        self.assertFalse(af.config_recovered)

    def test_saves_are_all_or_nothing(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "settings.json")
            af._write_json(path, {"a": 1})
            with mock.patch.object(af.json, "dump", side_effect=OSError("disk full")):   # dies mid-save
                with self.assertRaises(OSError):
                    af._write_json(path, {"a": 2})
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"a": 1})                   # the last good save survives

    def test_settings_saves_take_turns(self):
        # The tray and the router can save at the same moment, and share one temporary file.
        saving, most = [], []

        def slow_write(path, data):
            saving.append(1)
            most.append(len(saving))
            time.sleep(0.05)
            saving.pop()

        with mock.patch.object(af, "_write_json", slow_write), mock.patch.object(af.os, "makedirs"):
            threads = [threading.Thread(target=af.save_config, args=({},)) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(most, [1, 1, 1, 1])

    def test_damaged_state_file_is_ignored(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            for content in ["{oops", "[]"]:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
                with mock.patch.object(af, "STATE_PATH", path):
                    self.assertEqual(af.load_state(), {"last_screen": {}})

    def test_friendly_names(self):
        self.assertEqual(af.friendly_name(OUTPUTS[1], ["benq gw2480"]), "BenQ GW2480 speakers")
        self.assertEqual(af.friendly_name(OUTPUTS[0], ["benq gw2480"]), "Speakers")
        self.assertEqual(af.friendly_name(INPUTS[1]), "Buds")


class SettingsChanges(RouterTest):
    def test_settings_dont_change_while_they_are_being_saved(self):
        r = self.r
        r.cfg["monitors"][BENQ]["id"] = "old id"                # replaced by Windows: found again by name
        before = json.dumps(r.cfg)
        changes = [lambda: r.set_slide(True), lambda: r.set_update_checks(False), lambda: r.paired_output(BENQ)]
        threads = [threading.Thread(target=c) for c in changes]
        with af._config_lock:                                   # a save is under way
            for t in threads:
                t.start()
            time.sleep(0.1)
            self.assertEqual(json.dumps(r.cfg), before)
        for t in threads:
            t.join(2)
        self.assertTrue(r.cfg["slide_sound"])
        self.assertFalse(r.cfg["check_for_updates"])
        self.assertEqual(r.cfg["monitors"][BENQ]["id"], BENQ_SPK)


class SelfHealing(RouterTest):
    def test_recreated_speaker_is_found_by_name_and_remembered(self):
        new = dev("{0.0.0.00000000}.{new-benq}", "3 - BenQ GW2480 (AMD High Definition Audio Device)")
        self.r.outputs = [d for d in OUTPUTS if d["id"] != BENQ_SPK] + [new]
        self.refresh()
        self.assertEqual(self.target(BENQ)[0], new["id"])
        self.assertEqual(self.r.cfg["monitors"][BENQ]["id"], new["id"])

    def test_two_same_named_speakers_are_not_guessed(self):
        a = dev("{a}", "3 - BenQ GW2480 (AMD High Definition Audio Device)")
        b = dev("{b}", "4 - BenQ GW2480 (AMD High Definition Audio Device)")
        self.r.outputs = [d for d in OUTPUTS if d["id"] != BENQ_SPK] + [a, b]
        self.refresh()
        self.assertIsNone(self.target(BENQ)[0])

    def test_screen_on_another_port_is_matched_by_model(self):
        moved = [dict(m, key=m["key"].replace("\\0001", "\\0002")) if m["pnp"] == "BNQ78E7" else dict(m)
                 for m in EXTENDED]
        with mock.patch.object(af, "list_monitors", lambda: [dict(m) for m in moved]):
            self.refresh()
        self.assertIn(BENQ, dict(self.r.screens))
        self.assertEqual(self.r.device_to_key[r"\\.\DISPLAY2"], BENQ)

    def test_twin_monitors_are_not_guessed(self):
        moved = [dict(m, key=m["key"].replace("\\0001", "\\0002")) if m["pnp"] == "BNQ78E7" else dict(m)
                 for m in EXTENDED]
        twin = dict(moved[1], key=BENQ.replace("\\0001", "\\0003"), device=r"\\.\DISPLAY3")
        with mock.patch.object(af, "list_monitors", lambda: [dict(m) for m in moved + [twin]]):
            self.refresh()
        self.assertNotIn(BENQ, dict(self.r.screens))


class DuplicateMode(RouterTest):
    def setUp(self):
        super().setUp()
        members = sorted([LAPTOP, BENQ])
        self.dup_key = af.DUPLICATE + "|".join(members)
        self.dup = dict(EXTENDED[0], key=self.dup_key, pnp="", members=members)

    def use_duplicate(self):
        with mock.patch.object(af, "list_monitors", lambda: [dict(self.dup)]):
            self.refresh()

    def test_duplicated_screens_are_one_screen_on_the_external_speaker(self):
        self.use_duplicate()
        self.assertEqual(self.r.screens, [(self.dup_key, "BenQ GW2480 + Laptop screen")])
        self.assertEqual(self.target(self.dup_key), (BENQ_SPK, MIC))

    def test_duplicate_picks_are_kept_apart_from_extended(self):
        self.use_duplicate()
        self.r.choose(self.dup_key, "output", SPEAKERS)
        self.refresh()   # back to extended
        self.assertEqual(self.target(BENQ), (BENQ_SPK, MIC))
        self.use_duplicate()
        self.assertEqual(self.target(self.dup_key)[0], SPEAKERS)


class NewHeadphones(RouterTest):
    """Bluetooth headphones that connect: every screen plays on them, as Windows itself would do."""
    NO_BUDS = [d for d in OUTPUTS if d["id"] != BUDS]

    def setUp(self):
        super().setUp()
        self.r.outputs, self.r.inputs = [], []                  # as at a start, before the first scan

    def scan(self, outputs):
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: list(outputs) if flow == af.E_RENDER else list(INPUTS)), \
                mock.patch.object(af, "default_device_id", lambda flow: None):
            self.r.dev_refresh = 0.0
            self.r._refresh_devices()
        self.r._headphones_connected()
        self.refresh()

    def test_every_screen_switches_to_headphones_that_connect(self):
        self.scan(self.NO_BUDS)                                 # Audio Follow starts
        self.scan(OUTPUTS)                                      # the earbuds connect
        self.assertEqual((self.target(LAPTOP)[0], self.target(BENQ)[0]), (BUDS, BUDS))
        self.assertEqual(len(self.notes), 1)

    def test_a_screen_you_change_keeps_it_until_they_next_connect(self):
        self.scan(self.NO_BUDS)
        self.scan(OUTPUTS)
        self.r.choose(BENQ, "output", BENQ_SPK)                 # you put the monitor back on its speakers
        self.scan(OUTPUTS)                                      # still connected: nothing changes
        self.assertEqual(self.target(BENQ)[0], BENQ_SPK)
        self.scan(self.NO_BUDS)                                 # they disconnect
        self.assertEqual(self.target(LAPTOP)[0], SPEAKERS)
        self.scan(OUTPUTS)                                      # and connect again
        self.assertEqual((self.target(LAPTOP)[0], self.target(BENQ)[0]), (BUDS, BUDS))
        self.assertEqual(len(self.notes), 1)                    # explained the first time only

    def test_headphones_already_connected_at_start_change_nothing(self):
        self.scan(OUTPUTS)
        self.assertEqual((self.target(LAPTOP)[0], self.target(BENQ)[0]), (SPEAKERS, BENQ_SPK))
        self.assertEqual(self.notes, [])

    def test_brand_new_install_uses_headphones_already_connected(self):
        self.r.first_run = True
        self.scan(OUTPUTS)
        self.assertEqual((self.target(LAPTOP)[0], self.target(BENQ)[0]), (BUDS, BUDS))

    def test_waits_until_the_screens_are_known(self):
        self.scan(self.NO_BUDS)
        screens, self.r.screens = self.r.screens, []
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: list(OUTPUTS) if flow == af.E_RENDER else list(INPUTS)), \
                mock.patch.object(af, "default_device_id", lambda flow: None):
            self.r.dev_refresh = 0.0
            self.r._refresh_devices()
        self.r._headphones_connected()
        self.r.screens = screens
        self.r._headphones_connected()
        self.refresh()
        self.assertEqual(self.target(LAPTOP)[0], BUDS)


class FakePolicy:
    def __init__(self):
        self.calls = []

    def reset_all_apps(self):
        self.calls.append("reset")

    def set_app_device(self, pid, device_id, flow=af.E_RENDER):
        self.calls.append(("set", pid, device_id, flow))

    def set_default_output(self, device_id):
        self.calls.append(("default", device_id))


class FailingPolicy(FakePolicy):
    def set_app_device(self, pid, device_id, flow=af.E_RENDER):
        raise OSError(-2147024809, "The parameter is incorrect")

    def set_default_output(self, device_id):
        raise OSError(-2147024809, "The parameter is incorrect")


class DefaultFollowsYou(RouterTest):
    """Windows' default output (the volume slider) is the speakers of the screen you're in."""

    def setUp(self):
        super().setUp()
        self.r.policy = FakePolicy()
        self.r.default_output = BUDS          # earbuds just connected and Windows made them the default
        self.screen = LAPTOP
        self.r._active_screen = lambda: self.screen

    def defaults(self):
        return [c[1] for c in self.r.policy.calls if c[0] == "default"]

    def test_default_is_the_screen_you_are_in(self):
        self.r._follow_default()
        self.screen = BENQ
        self.r._follow_default()
        self.assertEqual(self.defaults(), [SPEAKERS, BENQ_SPK])

    def test_only_set_when_it_changes(self):
        self.r._follow_default()
        self.r._follow_default()
        self.assertEqual(self.defaults(), [SPEAKERS])

    def test_left_alone_when_you_are_not_in_a_known_screen(self):
        self.screen = None
        self.r._follow_default()
        self.assertEqual(self.defaults(), [])

    def test_refused_default_is_warned_once_not_retried(self):
        self.r.policy = FailingPolicy()
        self.r._follow_default()
        self.r._follow_default()
        self.assertEqual(self.r.default_failed, {SPEAKERS})
        self.assertEqual(self.r.default_output, BUDS)

    def test_refused_default_is_tried_again_when_it_reconnects(self):
        def scan(outputs):
            with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: list(outputs) if flow == af.E_RENDER else list(INPUTS)), \
                    mock.patch.object(af, "default_device_id", lambda flow: BUDS):
                self.r.dev_refresh = 0.0
                self.r._refresh_devices()
            self.r._update_targets()
            self.r._follow_default()

        self.r.policy = FailingPolicy()
        scan(OUTPUTS)                                           # Windows refuses the laptop's speakers
        self.r.policy = FakePolicy()
        scan(OUTPUTS)
        self.assertEqual(self.defaults(), [])                   # still connected: not tried again
        scan([d for d in OUTPUTS if d["id"] != SPEAKERS])
        scan(OUTPUTS)
        self.assertEqual(self.defaults(), [SPEAKERS])

    def test_apps_already_on_their_speakers_get_pinned_once(self):
        # Spotify plays on the laptop speakers only because they were the default: pin it there,
        # or it would follow the default to the monitor's speakers when you click over there.
        info = {"endpoints": {SPEAKERS}, "active": {SPEAKERS}}
        self.r._route_output(7, "Spotify.exe", "Spotify.exe", OUTPUTS[0], info, 0.0)
        self.r._route_output(7, "Spotify.exe", "Spotify.exe", OUTPUTS[0], info, 1.0)
        self.assertEqual(self.r.policy.calls, [("set", 7, SPEAKERS, af.E_RENDER)])

    def test_windows_sound_menu_pick_becomes_the_screens_speakers(self):
        r = self.r
        r.expected_default, r.default_output = SPEAKERS, BUDS   # you picked the earbuds next to the slider
        r.connected_at = {SPEAKERS: 0.0, BENQ_SPK: 0.0, BUDS: 0.0}
        r._adopt_default_pick(100.0)
        self.refresh()
        self.assertEqual(self.target(LAPTOP)[0], BUDS)
        r._follow_default()
        self.assertEqual(self.defaults(), [])                   # not undone

    def test_sound_menu_pick_counts_before_we_ever_moved_the_default(self):
        # At start (or after Resume) the default can already be the right one, so we never set it.
        r = self.r
        r.default_output = SPEAKERS
        r.connected_at = {SPEAKERS: 0.0, BENQ_SPK: 0.0, BUDS: 0.0}
        r._follow_default()
        r.default_output = BUDS                                 # you picked the earbuds next to the slider
        r._adopt_default_pick(100.0)
        self.refresh()
        self.assertEqual(self.target(LAPTOP)[0], BUDS)
        r._follow_default()
        self.assertEqual(self.defaults(), [])                   # not undone

    def test_sound_menu_pick_seconds_after_start_counts(self):
        # Speakers already plugged in when Audio Follow starts didn't just connect.
        r = self.r
        clock, default = [1000.0], [SPEAKERS]
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: list(OUTPUTS) if flow == af.E_RENDER else list(INPUTS)), \
                mock.patch.object(af, "default_device_id", lambda flow: default[0] if flow == af.E_RENDER else None), \
                mock.patch.object(af.time, "monotonic", lambda: clock[0]):
            r._refresh_devices()                                # Audio Follow starts
            r._follow_default()
            clock[0], default[0] = 1006.0, BUDS                 # 6 s later you pick the earbuds next to the slider
            r.dev_refresh = 0.0
            r._refresh_devices()
        self.refresh()
        self.assertEqual(self.target(LAPTOP)[0], BUDS)
        r._follow_default()
        self.assertEqual(self.defaults(), [])                   # not undone

    def test_sound_menu_pick_before_you_click_any_window_goes_to_the_mouses_screen(self):
        # Right after a start you may open the sound menu before clicking into any window.
        r = self.r
        self.screen = None
        r._cursor_screen = lambda: BENQ
        r.expected_default, r.default_output = SPEAKERS, BUDS
        r.connected_at = {SPEAKERS: 0.0, BENQ_SPK: 0.0, BUDS: 0.0}
        r._adopt_default_pick(100.0)
        self.refresh()
        self.assertEqual(self.target(BENQ)[0], BUDS)

    def test_windows_switching_to_a_just_connected_device_is_not_your_pick(self):
        r = self.r
        r.expected_default, r.default_output = SPEAKERS, BUDS
        r.connected_at = {SPEAKERS: 0.0, BENQ_SPK: 0.0, BUDS: 95.0}
        r._adopt_default_pick(100.0)
        self.refresh()
        self.assertEqual(self.target(LAPTOP)[0], SPEAKERS)
        r._follow_default()
        self.assertEqual(self.defaults(), [SPEAKERS])           # the game stays out of your earbuds
        self.assertEqual(r.state["windows_default"], BUDS)      # but Quit leaves you on them, as Windows would

    def test_windows_falling_back_when_our_device_went_away_is_not_your_pick(self):
        r = self.r
        r.outputs = [d for d in OUTPUTS if d["id"] != SPEAKERS]
        r.expected_default, r.default_output = SPEAKERS, BENQ_SPK
        r.connected_at = {BENQ_SPK: 0.0, BUDS: 0.0}
        r._adopt_default_pick(100.0)
        self.assertNotIn("output", r.state["screens"].get(LAPTOP, {}))

    def test_quit_puts_windows_default_back(self):
        r = self.r
        r._follow_default()                                     # moves it off the earbuds
        self.assertEqual(r.state["windows_default"], BUDS)
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: list(OUTPUTS)), \
                mock.patch.object(af, "default_device_id", lambda flow: SPEAKERS):
            r._restore_default()
        self.assertEqual(self.defaults(), [SPEAKERS, BUDS])
        self.assertNotIn("windows_default", r.state)

    def test_quit_leaves_it_when_the_old_default_is_gone(self):
        r = self.r
        r._follow_default()
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: OUTPUTS[:2]), \
                mock.patch.object(af, "default_device_id", lambda flow: SPEAKERS):
            r._restore_default()
        self.assertEqual(self.defaults(), [SPEAKERS])
        self.assertNotIn("windows_default", r.state)

    def test_flyouts_and_taskbar_dont_count_as_the_window_you_are_in(self):
        r = self.r
        with mock.patch.object(af.win32gui, "GetClassName", lambda h: {1: "Chrome_WidgetWin_1", 2: "Shell_TrayWnd"}.get(h, "Windows.UI.Core.CoreWindow")), \
                mock.patch.object(af.win32process, "GetWindowThreadProcessId", lambda h: (0, 100 + h)), \
                mock.patch.object(af, "process_name", lambda pid: {101: "chrome.exe", 103: "ShellHost.exe"}[pid]):
            r._note_foreground(1)   # Chrome
            r._note_foreground(2)   # taskbar
            r._note_foreground(3)   # the quick settings flyout
        self.assertEqual(r.last_app_window, 1)


class Switching(RouterTest):
    def test_device_gone_mid_switch_is_quiet_and_rechecks(self):
        self.r.policy = FailingPolicy()
        self.r.dev_refresh = 99.0
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: []):
            ok = self.r._route(1, "Spotify.exe", OUTPUTS[1])
        self.assertFalse(ok)
        self.assertEqual(self.r.dev_refresh, 0.0)
        self.assertEqual(self.notes, [])

    def test_real_failure_notifies_once(self):
        self.r.policy = FailingPolicy()
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: list(OUTPUTS)):
            self.r._route(1, "Spotify.exe", OUTPUTS[1])
            self.r._route(1, "Spotify.exe", OUTPUTS[1])
        self.assertEqual(len(self.notes), 1)

    def test_missing_speaker_notifies_after_grace_period_only_when_connected(self):
        clock = [1000.0]
        with mock.patch.object(af.time, "monotonic", lambda: clock[0]):
            self.r._speaker_missing(BENQ, "Spotify.exe")
            clock[0] += 10
            self.r._speaker_missing(BENQ, "Spotify.exe")
            self.assertEqual(self.notes, [])
            clock[0] += 25
            self.r._speaker_missing(BENQ, "Spotify.exe")
            self.r._speaker_missing(BENQ, "Spotify.exe")
            self.assertEqual(len(self.notes), 1)
            self.notes.clear()
            self.r.screens = [s for s in self.r.screens if s[0] != BENQ]   # unplugged
            self.r.missing_since.clear()
            self.r.missing_notified.clear()
            self.r._speaker_missing(BENQ, "Spotify.exe")
            clock[0] += 100
            self.r._speaker_missing(BENQ, "Spotify.exe")
        self.assertEqual(self.notes, [])


class PauseQuitRestart(RouterTest):
    def run_router(self):
        self.r.tick = lambda: self.ticks.append(1)
        self.r.cfg["poll_seconds"] = 0.02
        self.ticks = []
        policy = FakePolicy()
        t = threading.Thread(target=self.r.run)
        with mock.patch.object(af, "PolicyConfig", lambda: policy), \
                mock.patch.object(af, "list_sessions", lambda flow=af.E_RENDER: {}):
            t.start()
            time.sleep(0.15)
            return t, policy

    def stop(self, t):
        self.r.stop_event.set()
        self.r.wake.set()
        t.join(3)

    def test_pause_resets_and_stops_switching_resume_continues(self):
        t, policy = self.run_router()
        self.r.set_paused(True)
        time.sleep(0.15)
        n = len(self.ticks)
        time.sleep(0.15)
        self.assertEqual(len(self.ticks), n)
        self.assertEqual(policy.calls.count("reset"), 1)
        self.r.set_paused(False)
        time.sleep(0.15)
        self.assertGreater(len(self.ticks), n)
        self.stop(t)

    def test_quit_resets_but_restart_does_not(self):
        t, policy = self.run_router()
        self.stop(t)
        self.assertEqual(policy.calls.count("reset"), 1)
        self.r.stop_event.clear()
        self.r.restarting = True
        t, policy = self.run_router()
        self.stop(t)
        self.assertEqual(policy.calls.count("reset"), 0)

    def test_quit_waits_for_engine_cleanup_before_resetting_audio(self) -> None:
        worker, policy = self.run_router()
        engine = mock.Mock(done=threading.Event(), restored=set())
        self.r.slide_stopping = (engine, "spotify.exe")
        self.r.stop_event.set()
        self.r.wake.set()
        try:
            worker.join(0.05)
            self.assertTrue(worker.is_alive())
            self.assertNotIn("reset", policy.calls)
        finally:
            engine.done.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertIn("reset", policy.calls)


    def test_a_hung_engine_cannot_freeze_pause_or_quit(self) -> None:
        engine = mock.Mock(done=threading.Event(), restored=set())   # told to stop, but never finishes
        with mock.patch.object(af, "SLIDE_STOP_SECONDS", 0.05):
            worker, policy = self.run_router()
            self.r.slide = {"engine": engine, "exe": "spotify.exe", "name": "Spotify.exe"}
            self.r.state["slide_journal"] = {"spotify.exe|x": [1.0, 1.0]}
            self.r.set_paused(True)
            time.sleep(0.3)
            self.assertEqual(policy.calls.count("reset"), 1)
            self.assertIs(self.r.slide_stopping[0], engine)          # kept until it finishes...
            self.assertTrue(self.r.state["slide_journal"])           # ...and so are the levels to put back
            self.stop(worker)
        self.assertFalse(worker.is_alive())
        self.assertEqual(policy.calls.count("reset"), 2)


class ExtensionListener(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.store = af.AudibleStore()
        self.server = af.start_extension_listener(self.store, 0)   # any free port
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, origin):
        body = json.dumps({"browser": "Test", "windows": [{"windowId": 1, "activeTitle": "YouTube"}]}).encode()
        headers = {"Content-Type": "text/plain", **({"Origin": origin} if origin else {})}
        url = f"http://127.0.0.1:{self.server.server_address[1]}/audible"
        try:
            return urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers)).status
        except urllib.error.HTTPError as e:
            return e.code

    def test_web_pages_and_unlabelled_requests_are_rejected(self):
        self.assertEqual(self.post("https://evil.example"), 403)
        self.assertEqual(self.post(None), 403)
        self.assertEqual(self.store.windows, {})

    def test_extension_reports_are_accepted(self):
        self.assertEqual(self.post("chrome-extension://abcdefghijklmnop"), 204)
        self.assertEqual(len(self.store.windows), 1)


class BrowserReports(RouterTest):
    def setUp(self):
        super().setUp()
        self.r.store = af.AudibleStore()
        self.chrome = [(10, "chrome.exe"), (9, "chrome.exe")]
        self.wins = {9: [af.Win(hwnd=500, area=100, minimised=False, title="YouTube - Google Chrome")]}

    def report(self, browser, title):
        self.r.store.update({"browser": browser, "windows": [{"windowId": 1, "activeTitle": title}]})

    def test_report_names_are_matched_to_their_browser(self):
        self.assertTrue(af.report_from("Google Chrome", {"chrome.exe"}))
        self.assertFalse(af.report_from("Microsoft Edge", {"chrome.exe"}))
        self.assertTrue(af.report_from("Some New Browser", {"chrome.exe"}))   # unknown: don't rule it out

    def test_another_browsers_report_doesnt_steer_chrome(self):
        self.report("Microsoft Edge", "YouTube")
        self.assertIsNone(self.r._browser_window(self.chrome, self.wins))
        self.report("Google Chrome", "YouTube")
        self.assertEqual(self.r._browser_window(self.chrome, self.wins), 500)

    def test_helper_status(self):
        self.assertEqual(self.r.helper_status(), "Browser helper: not connected")
        self.report("Google Chrome", "")
        self.assertEqual(self.r.helper_status(), "Browser helper: connected (Google Chrome)")
        self.r.store.updated["Google Chrome"] -= af.EXTENSION_MAX_AGE + 1   # stopped checking in
        self.assertEqual(self.r.helper_status(), "Browser helper: not connected")
        self.r.store = None
        self.assertEqual(self.r.helper_status(), "Browser helper: off")


class Forgetting(RouterTest):
    def test_closed_apps_are_forgotten_even_when_nothing_plays(self):
        # Windows reuses process ids: a new app mustn't inherit a closed app's records.
        r = self.r
        r.chains[7] = [(7, "Spotify.exe")]
        r.pinned[7] = SPEAKERS
        r.routed_in[7] = MIC
        r.failures[(7, af.E_RENDER)] = (BENQ_SPK, 3, 0.0)
        with mock.patch.object(af, "list_sessions", lambda flow=af.E_RENDER: {}), \
                mock.patch.object(r, "_refresh_devices", lambda: None), \
                mock.patch.object(r, "_refresh_monitors", lambda: None):
            r.tick()
        self.assertEqual((r.chains, r.pinned, r.routed_in, r.failures), ({}, {}, {}, {}))


class OwnProgram(RouterTest):
    def test_other_copies_of_our_program_are_left_alone(self):
        # Windows keeps the speaker per program file: moving another pythonw.exe would move us too.
        r = self.r
        seen = []
        sessions = {7: {"endpoints": {SPEAKERS}, "active": {SPEAKERS}, "sessions": []},
                    8: {"endpoints": {SPEAKERS}, "active": {SPEAKERS}, "sessions": []}}
        with mock.patch.object(af, "list_sessions", lambda flow=af.E_RENDER: sessions), \
                mock.patch.object(af, "same_program_as_us", lambda pid: pid == 8), \
                mock.patch.object(af, "windows_by_pid", lambda: {}), \
                mock.patch.object(af.win32gui, "GetForegroundWindow", lambda: 0), \
                mock.patch.object(r, "_screen_for", lambda pid, wins, fg: seen.append(pid)), \
                mock.patch.object(r, "_refresh_devices", lambda: None), \
                mock.patch.object(r, "_refresh_monitors", lambda: None):
            r.tick()
        self.assertEqual(seen, [7])


class MenuRebuild(RouterTest):
    def test_menu_is_rebuilt_when_headphones_connect(self):
        # Known headphones don't change any screen's speakers, but must still show up in the menu.
        r = self.r
        rebuilt = []
        r.on_change = lambda: rebuilt.append(1)
        r.outputs = [d for d in OUTPUTS if d["id"] != BUDS]
        with mock.patch.object(af, "list_sessions", lambda flow=af.E_RENDER: {}), \
                mock.patch.object(r, "_refresh_devices", lambda: None), \
                mock.patch.object(r, "_refresh_monitors", lambda: None):
            r.tick()
            r.tick()
            self.assertEqual(len(rebuilt), 1)
            r.outputs = list(OUTPUTS)                           # the earbuds connect
            r.tick()
        self.assertEqual(len(rebuilt), 2)


    def test_menu_is_rebuilt_when_a_speaker_is_renamed(self):
        r = self.r
        rebuilt = []
        r.on_change = lambda: rebuilt.append(1)
        with mock.patch.object(af, "list_sessions", lambda flow=af.E_RENDER: {}), \
                mock.patch.object(r, "_refresh_devices", lambda: None), \
                mock.patch.object(r, "_refresh_monitors", lambda: None):
            r.tick()
            r.outputs = OUTPUTS[:2] + [dict(OUTPUTS[2], name="Gym (Buds)")]   # not any screen's speakers right now
            r.tick()
        self.assertEqual(len(rebuilt), 2)


class DeviceNames(unittest.TestCase):
    def test_a_renamed_speaker_shows_its_new_name(self):
        name, reads = ["Speakers (Realtek)"], []

        def read(d, dev_id):
            reads.append(dev_id)
            return dev(dev_id, "Speakers (Realtek)" if len(reads) == 1 else "Desk (Realtek)")

        with mock.patch.object(af, "_active_endpoints", lambda flow: [mock.Mock(GetId=lambda: SPEAKERS)]), \
                mock.patch.object(af, "device_name", lambda d: name[0]), \
                mock.patch.object(af, "_read_device", read), mock.patch.dict(af._device_info, clear=True):
            old = af.list_devices()[0]
            af.list_devices()
            self.assertEqual(len(reads), 1)                     # the slow full read is done once...
            name[0] = None
            af.list_devices()
            self.assertEqual(len(reads), 1)                     # (a name that can't be read isn't a rename)
            name[0] = "Desk (Realtek)"
            self.assertEqual(af.list_devices()[0]["name"], "Desk (Realtek)")   # ...and again on a rename
            self.assertEqual(old["name"], "Speakers (Realtek)")   # a new entry, so the change is noticed
            af.list_devices()
            self.assertEqual(len(reads), 2)


class Retries(RouterTest):
    """A switch that fails (often an app still starting) is tried again a few times."""

    def setUp(self):
        super().setUp()
        self.tries = []
        test = self

        class Flaky(FakePolicy):
            fail = True

            def set_app_device(self, pid, device_id, flow=af.E_RENDER):
                test.tries.append((device_id, flow))
                if self.fail:
                    raise OSError(-2147024809, "The parameter is incorrect")
        self.r.policy = Flaky()
        self.r.debounce = False
        self.info = {"endpoints": {SPEAKERS}, "active": {SPEAKERS}}

    def route(self, now):
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: list(OUTPUTS) + list(INPUTS)):
            self.r._route_output(7, "Spotify.exe", "Spotify.exe", OUTPUTS[1], self.info, now)

    def test_output_retried_a_few_times_then_tells_you_once(self):
        for now in (0.0, 1.0, 3.5, 5.0, 7.0, 20.0, 40.0):
            self.route(now)
        self.assertEqual(len(self.tries), 3)       # at 0, 3.5 and 7 s; then it gives up
        self.assertEqual(len(self.notes), 1)       # only after the last try

    def test_a_retry_that_works_stops_retrying(self):
        self.route(0.0)
        self.r.policy.fail = False
        self.route(3.5)
        self.info = {"endpoints": {BENQ_SPK}, "active": {BENQ_SPK}}   # it moved
        self.route(10.0)
        self.assertEqual(len(self.tries), 2)
        self.assertEqual(self.notes, [])
        self.assertEqual(self.r.pinned[7], BENQ_SPK)

    def refresh_devices(self, outputs):
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: list(outputs) if flow == af.E_RENDER else list(INPUTS)), \
                mock.patch.object(af, "default_device_id", lambda flow: None):
            self.r.dev_refresh = 0.0
            self.r._refresh_devices()

    def test_a_reconnected_speaker_gets_fresh_tries(self):
        self.refresh_devices(OUTPUTS)
        for now in (0.0, 3.5, 7.0, 20.0):
            self.route(now)                                # BenQ speakers fail: 3 tries, then it gives up
        self.assertEqual(len(self.tries), 3)
        self.refresh_devices([d for d in OUTPUTS if d["id"] != BENQ_SPK])   # they disconnect...
        self.refresh_devices(OUTPUTS)                                       # ...and come back
        self.r.policy.fail = False
        self.route(30.0)
        self.assertEqual(len(self.tries), 4)
        self.assertEqual(self.r.pinned[7], BENQ_SPK)

    def mic(self, device, now):
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: list(OUTPUTS) + list(INPUTS)):
            self.r._route_mic(7, "Zoom.exe", device, now)

    def mic_tries(self, device_id):
        return len([t for t in self.tries if t == (device_id, af.E_CAPTURE)])

    def test_mic_failure_fallback_and_recovery(self):
        laptop_mic, headset = INPUTS
        self.r.policy.fail = False
        self.mic(laptop_mic, 0.0)                         # A works
        self.r.policy.fail = True
        for now in (10.0, 13.5, 17.0, 30.0):
            self.mic(headset, now)                        # B fails: 3 tries, then it gives up
        self.assertEqual(self.mic_tries(BUDS_MIC), 3)
        self.mic(laptop_mic, 40.0)                        # back on A (it's still there: nothing to do)
        self.r.policy.fail = False
        self.mic(headset, 50.0)                           # B again, now working: gets a fresh try
        self.assertEqual(self.mic_tries(BUDS_MIC), 4)
        self.assertEqual(self.r.routed_in[7], BUDS_MIC)

    def test_a_reconnected_device_gets_fresh_tries(self):
        laptop_mic, headset = INPUTS
        for now in (0.0, 3.5, 7.0):
            self.mic(headset, now)
        self.r.outputs, self.r.inputs = list(OUTPUTS), [laptop_mic]       # headset disconnects...
        with mock.patch.object(af, "list_devices", lambda flow=af.E_RENDER: list(OUTPUTS) if flow == af.E_RENDER else list(INPUTS)), \
                mock.patch.object(af, "default_device_id", lambda flow: None):
            self.r.dev_refresh = 0.0
            self.r._refresh_devices()                                     # ...and comes back
        self.r.policy.fail = False
        self.mic(headset, 8.0)
        self.assertEqual(self.mic_tries(BUDS_MIC), 4)


class TrayMenu(RouterTest):
    def build(self, worker=None):
        import pystray
        captured = {}

        class FakeIcon:
            def __init__(self, name, image, title, menu):
                captured["menu"], captured["icon"] = menu, self

            def run(self, setup=None):
                if setup:
                    setup(self)   # pystray calls this once the icon exists

            def update_menu(self):
                pass

            def notify(self, message, title=None):
                captured.setdefault("notices", []).append(message)

            def stop(self):
                captured["stopped"] = True

        if worker is None:
            worker = threading.Thread(target=lambda: None)
            worker.start()
        with mock.patch.object(pystray, "Icon", FakeIcon):
            af.run_tray(self.r, worker)
        self.captured = captured
        return captured["menu"]

    @staticmethod
    def item(menu, text):
        return next(i for i in menu.items if i.text.startswith(text))

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(af, "starts_with_windows", lambda: True)   # no real shortcut lookups
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_quit_does_not_wait_forever_for_the_router(self):
        hung = threading.Event()
        self.addCleanup(hung.set)
        worker = threading.Thread(target=hung.wait, daemon=True)
        worker.start()
        started = time.monotonic()
        with mock.patch.object(af, "QUIT_SECONDS", 0.05):
            self.build(worker)
        self.assertLess(time.monotonic() - started, 2)

    def test_top_level_layout(self):
        texts = [i.text for i in self.build().items]
        self.assertEqual(texts, ["BenQ GW2480", "Laptop screen", "- - - -", "Start with Windows",
                                 "Paused", "More", "Quit"])

    def test_update_item_appears_at_the_top_only_when_there_is_one(self):
        self.assertFalse(self.build().items[0].text.startswith("Update"))
        self.r.update = {"version": "1.2.0", "url": af.RELEASE_PAGES + "tag/v1.2.0"}
        menu = self.build()
        self.assertEqual(menu.items[0].text, "Update available (1.2.0)")
        opened = []
        with mock.patch.object(af.webbrowser, "open", opened.append):
            menu.items[0](self.captured["icon"])
        self.assertEqual(opened, [af.RELEASE_PAGES + "tag/v1.2.0"])

    def test_check_for_updates_checkbox(self):
        menu = self.build()
        box = self.item(self.item(menu, "More").submenu, "Check for updates")
        self.assertTrue(box.checked)
        with mock.patch.object(af, "save_config", lambda cfg: None):
            box(self.captured["icon"])
        self.assertFalse(self.r.cfg["check_for_updates"])
        self.assertFalse(box.checked)

    def test_welcome_message_only_on_first_run(self):
        self.build()
        self.assertNotIn("notices", self.captured)
        self.r.first_run = True
        self.build()
        self.assertEqual(len(self.captured["notices"]), 1)
        self.assertIn("Right-click", self.captured["notices"][0])

    def test_screen_submenu_uses_plain_words(self):
        texts = [i.text for i in self.item(self.build(), "BenQ").submenu.items]
        self.assertEqual(texts, ["Speakers", "Microphone"])

    def test_start_with_windows_checkbox_toggles_the_startup_shortcut(self):
        menu = self.build()
        calls = []
        with mock.patch.object(af, "set_start_with_windows", calls.append):
            self.item(menu, "Start with Windows")(self.captured["icon"])
        self.assertEqual(calls, [False])

    def test_tooltip_is_updated_with_the_menu(self):
        self.build()
        self.r.on_change()
        self.assertEqual(self.captured["icon"].title, self.r.summary())

    def test_speakers_submenu_uses_friendly_names_and_ticks_the_one_in_use(self):
        menu = self.build()
        speakers = self.item(self.item(menu, "Laptop").submenu, "Speakers").submenu
        self.assertEqual([i.text for i in speakers.items], ["Speakers", "BenQ GW2480 speakers", "Buds"])
        self.assertEqual([i.text for i in speakers.items if i.checked], ["Speakers"])

    def test_more_holds_the_rare_items_and_restart_works(self):
        menu = self.build()
        more = self.item(menu, "More").submenu
        self.assertEqual([i.text for i in more.items if i.visible],
                         ["Check for updates", "Slide sound while dragging", "Open log",
                          "Browser helper: off", "Restart"])
        slide = self.item(more, "Slide sound while dragging")
        self.assertFalse(slide.checked)                         # off until you turn it on
        with mock.patch.object(af, "save_config", lambda cfg: None):
            slide(self.captured["icon"])
        self.assertTrue(self.r.cfg["slide_sound"])
        self.assertTrue(self.item(more, "Line up speakers").visible)   # offered once sliding is on
        lean = self.item(more, "Left/right follows the window")
        self.assertTrue(lean.visible)
        self.assertFalse(lean.checked)                          # its own switch, off until you turn it on
        with mock.patch.object(af, "save_config", lambda cfg: None):
            lean(self.captured["icon"])
        self.assertTrue(self.r.cfg["slide_pan"])
        self.assertTrue(self.r.cfg["slide_sound"])              # sliding itself is unchanged
        self.item(more, "Restart")(self.captured["icon"])
        self.assertTrue(self.r.restarting)
        self.assertTrue(self.captured.get("stopped"))


LAPTOP_RECT, BENQ_RECT = (0, 0, 1920, 1080), (-1920, -60, 0, 1020)   # BenQ on the left, real pixels
SCREEN_RECTS = {LAPTOP: LAPTOP_RECT, BENQ: BENQ_RECT}


def window_at(share_on_benq, width=1000):
    """A window straddling the edge with this share of it on the BenQ."""
    left = -share_on_benq * width
    return (left, 100, left + width, 700)


def window_centred(x, width=1000):
    return (x - width / 2, 100, x + width / 2, 700)


class DeskMix(unittest.TestCase):
    """How a dragged window's sound is spread over the speakers (pure maths, no Windows)."""
    OUT = {LAPTOP: SPEAKERS, BENQ: BENQ_SPK}

    def mix(self, rect, outputs=None, lined_up=True):
        return {d: (round(x, 3), round(g, 3)) for d, (x, g) in
                af.desk_mix(rect, SCREEN_RECTS, outputs or self.OUT, lined_up).items()}

    def test_on_one_screen_it_plays_in_plain_stereo(self):
        self.assertEqual(self.mix(window_centred(600))[SPEAKERS], (0.0, 1.0))
        self.assertEqual(self.mix(window_centred(1440))[SPEAKERS], (0.0, 1.0))
        self.assertEqual(self.mix(window_centred(960))[BENQ_SPK][1], 0.0)    # the other screen is silent

    def test_left_right_follows_the_window_on_one_screen_when_turned_on(self):
        mix = af.desk_mix(window_centred(600), SCREEN_RECTS, self.OUT, True, pan=True)
        self.assertEqual(round(mix[SPEAKERS][0], 3), -0.375)

    def test_panning_grows_only_while_it_straddles_the_edge(self):
        pans = [abs(self.mix(window_at(share))[SPEAKERS][0]) for share in (0.0, 0.1, 0.3, 0.5)]
        self.assertEqual(pans[0], 0.0)
        self.assertEqual(pans, sorted(pans))                      # more the nearer halfway
        self.assertEqual(pans[-1], 1.0)

    def test_across_the_edge_both_play_by_how_much_of_the_window_each_has(self):
        m = self.mix(window_at(0.3))
        self.assertAlmostEqual(m[SPEAKERS][1] ** 2 + m[BENQ_SPK][1] ** 2, 1.0, places=2)   # even loudness
        self.assertAlmostEqual(m[BENQ_SPK][1] ** 2, 0.3, places=2)
        half = self.mix(window_at(0.5))
        self.assertEqual(half[SPEAKERS], (-1.0, 0.707))       # laptop's left speaker...
        self.assertEqual(half[BENQ_SPK], (1.0, 0.707))        # ...and the BenQ's right, side by side

    def test_speakers_not_lined_up_hand_over_quickly(self):
        self.assertEqual(self.mix(window_at(0.3), lined_up=False)[BENQ_SPK][1], 0.0)
        self.assertEqual(self.mix(window_at(0.7), lined_up=False)[SPEAKERS][1], 0.0)
        self.assertEqual(self.mix(window_at(0.5), lined_up=False)[SPEAKERS][1], 0.707)

    def test_three_screens_always_leave_one_playing(self):
        third = "MONITOR\\THIRD"
        screens = dict(SCREEN_RECTS, **{third: (1920, 0, 3840, 1080)})
        outputs = dict(self.OUT, **{third: BUDS})
        for lined_up in (False, True):
            for left in range(-1900, 1900, 50):
                for width in (500, 2500, 4500, 5600):
                    mix = af.desk_mix((left, 100, left + width, 700), screens, outputs, lined_up)
                    loudness = sum(g * g for _x, g in mix.values())     # equal power: 1 is full
                    self.assertGreaterEqual(loudness, 0.5, (left, width, lined_up))
        # Spread over all three with none holding half of it: the one holding most plays.
        wide = af.desk_mix((-1300, 100, 3200, 700), screens, outputs, False)
        self.assertEqual(round(wide[SPEAKERS][1], 3), 1.0)

    def test_shared_speakers_are_never_panned(self):
        same = {LAPTOP: SPEAKERS, BENQ: SPEAKERS}
        self.assertEqual(self.mix(window_centred(0), same), {SPEAKERS: (0.0, 1.0)})
        self.assertEqual(self.mix(window_centred(-1440), same), {SPEAKERS: (0.0, 1.0)})   # one set: no panning


class PanStereo(unittest.TestCase):
    def test_a_side_never_gets_louder_than_the_original(self):
        loud = af.np.full((480, 2), 0.99, af.np.float32)
        for x in (-1.0, -0.5, 0.0, 0.5, 1.0):
            self.assertLessEqual(float(af.np.abs(af.pan_stereo(loud, x, x, 1.0, 1.0)).max()), 0.99 + 1e-6)

    def test_panning_moves_the_other_side_over_instead_of_losing_it(self):
        right_only = af.np.zeros((480, 2), af.np.float32)
        right_only[:, 1] = 0.5
        out = af.pan_stereo(right_only, -1.0, -1.0, 1.0, 1.0)     # fully left
        self.assertAlmostEqual(float(out[:, 0].max()), 0.25)       # it's still there, now on the left
        self.assertEqual(float(out[:, 1].max()), 0.0)

    def test_changes_ramp_across_the_chunk(self):
        out = af.pan_stereo(af.np.ones((480, 2), af.np.float32) * 0.5, 0.0, 0.0, 0.0, 1.0)
        steps = af.np.diff(out[:, 0])
        self.assertLess(float(steps.max()), 0.002)                 # no jump: a smooth ramp


class LevelSteps(unittest.TestCase):
    """Where the app's level steps land, what we undo on our copy, and what it fades against."""

    def test_the_later_asked_step_wins_where_two_land_together(self):
        steps = af.LevelSteps()
        steps.add(100, (0.75, 0.75))
        steps.add(100, (0.5, 0.25))
        self.assertEqual(steps.level(af.np.array([99, 100, 500])).tolist(), [[1.0, 1.0], [0.5, 0.25], [0.5, 0.25]])

    def test_leaning_turns_the_far_side_down_to_half_at_most(self):
        self.assertEqual(af.app_shares(1.0, 0.0), (1.0, 1.0))
        self.assertEqual(af.app_shares(1.0, -1.0), (1.0, 0.5))
        self.assertEqual(af.app_shares(1.0, 1.0), (0.5, 1.0))
        self.assertEqual(af.app_shares(0.0, -1.0), (af.ENGINE_DUCK, af.ENGINE_DUCK))

    def test_the_app_steps_to_the_nearest_level(self):
        self.assertEqual(af.app_share(1.0), 1.0)
        self.assertEqual(af.app_share(0.52), 0.5)
        self.assertEqual(af.app_share(0.0), af.ENGINE_DUCK)

    def test_a_step_is_found_where_the_sound_jumps(self):
        t = af.np.arange(512) / af.ENGINE_RATE
        tone = af.np.sin(2 * af.np.pi * 300 * t)[:, None].repeat(2, 1) * 0.5
        stepped = tone.copy()
        stepped[64:] *= 0.5
        self.assertTrue(af.step_here(stepped, 64, 0.5))
        self.assertFalse(af.step_here(tone, 64, 0.5))           # no jump there: it lands later
        earlier = tone.copy()
        earlier[64:] *= 0.875                                   # the jump there is the step before, late
        self.assertFalse(af.step_here(earlier, 64, 0.75, other=0.875))

    def test_the_drop_to_silent_must_show_in_the_sound(self):
        music = af.np.full((256, 2), 0.3)
        self.assertTrue(af.step_landed(music, music * af.ENGINE_DUCK / af.ENGINE_DUCK))
        self.assertFalse(af.step_landed(music, music * 0.125 / af.ENGINE_DUCK))   # not yet: would be a burst
        self.assertTrue(af.step_landed(music * 0, music * 1e-7))                   # silence can't burst


class ClickArrivals(unittest.TestCase):
    def test_finds_each_speakers_click(self):
        rate, asked = af.ENGINE_RATE, 5_000_000_000
        sig = af.np.random.default_rng(1).normal(0, 0.002, rate * 2).astype(af.np.float32)
        for due, late_ms, loud in ((0.25, 58.0, 0.3), (0.75, 21.0, 0.1)):
            i = int((due + late_ms / 1000) * rate)
            sig[i:i + 240] += af.CLICK * loud
        stereo = af.np.stack([sig, sig], 1)
        packets = [(asked + int(k * 1e9 / rate), stereo[k:k + 480]) for k in range(0, len(stereo), 480)]
        found = af.click_arrivals(packets, asked, {"laptop": 0.25, "benq": 0.75})
        self.assertAlmostEqual(found["laptop"], 58.0, delta=0.1)
        self.assertAlmostEqual(found["benq"], 21.0, delta=0.1)

    def test_an_unclear_click_is_left_out(self):
        rate, asked = af.ENGINE_RATE, 0
        noise = af.np.random.default_rng(2).normal(0, 0.05, (rate, 2)).astype(af.np.float32)
        packets = [(int(k * 1e9 / rate), noise[k:k + 480]) for k in range(0, rate, 480)]
        self.assertEqual(af.click_arrivals(packets, asked, {"laptop": 0.25}), {})


class FakeVol:
    """An app's left/right levels on one speaker, recording every change (and in what order)."""

    def __init__(self, dev, log, levels=(1.0, 1.0)):
        self.dev, self.log, self.levels = dev, log, list(levels)

    def GetChannelCount(self):
        return len(self.levels)

    def GetChannelVolume(self, i):
        return self.levels[i]

    def SetChannelVolume(self, i, level, _context):
        self.levels[i] = level
        self.log.append(("level", self.dev, i, level))


CHUNK, DC = 512, 0.5


class FakeApp:
    """
    An app playing a steady level (so every sample shows its level), as the engine captures it. As
    measured on Windows: a level asked for right after a captured chunk lands ENGINE_STEP_CHUNKS
    chunks + ENGINE_STEP_OFFSET samples after it, as one jump. `late`: levels that land a chunk
    later; `never`: levels that never land.
    """

    def __init__(self, late=(), never=(), stop_after=None, on_chunk=None):
        self.vol = FakeVol(SPEAKERS, [])
        self.vol.SetChannelVolume = self.set_level
        self.steps, self.asked, self.sides, self.captured = [], [], [], 0
        self.late, self.never, self.stop_after, self.on_chunk = late, never, stop_after, on_chunk
        self.out = FakeOut()
        self.engine = None

    def set_level(self, i, level, _context):
        self.vol.levels[i] = level
        self.sides.append((i, level))
        if i == 0:
            self.asked.append(level)
        if level not in self.never:
            late = CHUNK if level in self.late else 0
            self.steps.append((self.captured + af.ENGINE_STEP_CHUNKS * CHUNK + af.ENGINE_STEP_OFFSET + late, level, i))

    def level(self, n):
        out = af.np.ones((len(n), 2))
        for at, level, side in self.steps:
            out[n >= at, side] = level
        return out

    def pairs(self):
        """Every (left, right) asked for, in order."""
        return [(self.sides[k][1], self.sides[k + 1][1]) for k in range(0, len(self.sides) - 1, 2)]

    def wait(self, _ms):
        pass

    def read(self):
        if self.stop_after is not None and self.captured >= self.stop_after * CHUNK:
            self.engine.stop()
            return []
        self.captured += CHUNK
        if self.on_chunk:
            self.on_chunk(self)
        x = (DC * self.level(af.np.arange(self.captured - CHUNK, self.captured))).astype(af.np.float32)
        return [(time.perf_counter_ns() - int(CHUNK * 1e9 / af.ENGINE_RATE), x)]


class FakeOut:
    """Our stream to the other screen's speakers: keeps what we push."""

    def __init__(self):
        self.pushed, self.pending = [], af.np.zeros((0, 2), af.np.float32)

    def queued(self):
        return len(self.pending)

    def push_sound(self, frames):
        self.pushed.append(frames[:, 0].copy())

    def steady(self, _playing):
        pass

    def fade_out(self):
        pass

    def pump(self, _playing=False):
        pass

    def copy(self):
        return af.np.concatenate(self.pushed) if self.pushed else af.np.zeros(0)


HOME, AWAY = {SPEAKERS: (0.0, 1.0), BENQ_SPK: (0.0, 0.0)}, {SPEAKERS: (0.0, 0.0), BENQ_SPK: (0.0, 1.0)}


class EngineLoop(unittest.TestCase):
    """The engine's loop against a simulated app: the app keeps its own speakers, ours plays on the
    other screen's (BENQ_SPK)."""

    def run_loop(self, app, mix=lambda chunk: HOME, hand_back_at=None):
        engine = af.SlideEngine(7, {SPEAKERS: [1.0, 1.0]}, {BENQ_SPK: 0.0}, home=SPEAKERS)
        engine.mix = mix(0)
        engine.tracked = {SPEAKERS: {"stream": app.vol}}
        app.engine = engine
        chained = app.on_chunk

        def each_chunk(a):
            engine.mix = mix(a.captured // CHUNK)
            if hand_back_at is not None and a.captured == hand_back_at * CHUNK:
                engine.hand_back()
            if chained:
                chained(a)

        app.on_chunk = each_chunk
        with mock.patch.object(af, "app_channels", lambda pid: {SPEAKERS: {"stream": app.vol}}):
            engine._loop(app, {BENQ_SPK: app.out})
            engine._restore_all()          # as _run does when the loop ends
        return engine, app.out.copy() / DC

    def assert_smooth(self, copy):
        self.assertLess(float(af.np.abs(af.np.diff(copy)).max()), 0.02, "ours jumps (a click)")

    def test_on_its_own_screen_nothing_changes(self):
        app = FakeApp(stop_after=40)
        engine, copy = self.run_loop(app)
        self.assertEqual(app.asked, [])                            # the app's level is never touched
        self.assertEqual(float(af.np.abs(copy).max()), 0.0)        # and ours is silent

    def test_moving_over_steps_the_app_down_and_ours_up(self):
        app = FakeApp(stop_after=40)
        engine, copy = self.run_loop(app, mix=lambda c: HOME if c < 10 else AWAY)
        self.assertEqual(app.asked[:len(af.ENGINE_LEVELS)], list(af.ENGINE_LEVELS))   # small steps, in order
        self.assertLessEqual(float(copy.max()), 1.0001)            # its level undone exactly: no burst...
        self.assert_smooth(copy)                                   # ...and no steps in ours
        self.assertAlmostEqual(float(copy[-1]), 1.0, places=3)
        self.assertIsNotNone(engine.stats["took_over_ms"])

    def test_steps_that_land_a_chunk_late_are_followed(self):
        app = FakeApp(late=af.ENGINE_LEVELS[3:], stop_after=40)    # Windows' delay grew mid-way
        engine, copy = self.run_loop(app, mix=lambda c: HOME if c < 10 else AWAY)
        self.assertIsNone(engine.fell_back)
        self.assertLessEqual(float(copy.max()), 1.0001)
        self.assert_smooth(copy)

    def test_every_step_landing_late_is_followed(self):
        app = FakeApp(late=af.ENGINE_LEVELS, stop_after=40)       # each lands where the next was expected
        engine, copy = self.run_loop(app, mix=lambda c: HOME if c < 10 else AWAY)
        self.assertIsNone(engine.fell_back)
        self.assertLessEqual(float(copy.max()), 1.0001)
        self.assert_smooth(copy)

    def test_every_other_step_late_merges_with_the_next_and_is_followed(self):
        app = FakeApp(late=af.ENGINE_LEVELS[::2], stop_after=40)
        engine, copy = self.run_loop(app, mix=lambda c: HOME if c < 10 else AWAY)
        self.assertIsNone(engine.fell_back)
        self.assertLessEqual(float(copy.max()), 1.0001)
        self.assert_smooth(copy)

    def test_a_drop_to_silent_that_never_lands_gives_up_without_a_burst(self):
        app = FakeApp(never=(af.ENGINE_DUCK,), stop_after=120)
        engine, copy = self.run_loop(app, mix=lambda c: HOME if c < 10 else AWAY)
        self.assertTrue(engine.fell_back)
        self.assertLessEqual(float(copy.max()), 1.0001)            # never boosted
        self.assertLess(app.captured, 120 * CHUNK)                 # it finished by itself
        self.assertEqual(app.vol.levels, [1.0, 1.0])               # the app is back

    def test_dropped_back_on_its_own_screen_the_app_steps_back_up(self):
        app = FakeApp(stop_after=200)
        engine, copy = self.run_loop(app, mix=lambda c: AWAY if 10 <= c < 40 else HOME, hand_back_at=45)
        self.assertEqual(app.asked[:16], list(af.ENGINE_LEVELS) + list(reversed(af.ENGINE_RAMP)) + [1.0])
        self.assertLess(app.captured, 100 * CHUNK)                 # it finished by itself
        self.assertEqual(app.vol.levels, [1.0, 1.0])
        self.assert_smooth(copy)
        self.assertLess(abs(float(copy[-1])), 0.001)               # ours faded out

    def test_after_a_move_the_app_back_at_full_ends_ours_at_once(self):
        def reopened(a):
            if a.captured == 30 * CHUNK:
                a.engine.watch_until = time.monotonic() + 10       # dropped on the other screen's speakers...
            if a.captured == 32 * CHUNK:
                a.steps += [(a.captured, 1.0, 0), (a.captured, 1.0, 1)]   # ...where it reopens at full by itself
        app = FakeApp(stop_after=200, on_chunk=reopened)
        engine, copy = self.run_loop(app, mix=lambda c: HOME if c < 10 else AWAY, hand_back_at=34)
        self.assertTrue(engine.stats.get("back_at_full"))
        self.assertLess(app.captured, 40 * CHUNK)                  # ours stopped straight away
        self.assertLessEqual(float(copy.max()), 1.0001)

    def test_left_right_leans_the_apps_own_sound_without_losing_a_side(self):
        app = FakeApp(stop_after=40)
        engine, copy = self.run_loop(app, mix=lambda c: {SPEAKERS: (-1.0, 1.0), BENQ_SPK: (0.0, 0.0)})
        self.assertEqual(app.pairs()[:4], [(1.0, 0.875), (1.0, 0.75), (1.0, 0.625), (1.0, 0.5)])   # small steps
        self.assertEqual(len(app.pairs()), 4)                      # then holds: the far side at half, not off
        self.assertEqual(float(af.np.abs(copy).max()), 0.0)        # all the app's own sound

    def test_both_sides_go_silent_together(self):
        app = FakeApp(stop_after=60)
        lean_then_away = lambda c: ({SPEAKERS: (-1.0, 1.0), BENQ_SPK: (0.0, 0.0)} if c < 10
                                    else {SPEAKERS: (-1.0, 0.0), BENQ_SPK: (0.0, 1.0)})
        engine, copy = self.run_loop(app, mix=lean_then_away)
        duck = af.ENGINE_DUCK
        self.assertIn((duck, duck), app.pairs())
        self.assertFalse([p for p in app.pairs() if duck in p and p != (duck, duck)])
        self.assertLessEqual(float(copy.max()), 1.0001)            # each side's level undone: no burst
        self.assert_smooth(copy)

    def test_full_volume_after_taking_over_is_never_boosted_and_gives_up(self):
        def back_up(a):
            if a.captured == 30 * CHUNK:
                a.steps += [(a.captured, 1.0, 0), (a.captured, 1.0, 1)]   # the app's level came back by itself
        app = FakeApp(stop_after=120, on_chunk=back_up)
        engine, copy = self.run_loop(app, mix=lambda c: HOME if c < 10 else AWAY)
        self.assertTrue(engine.fell_back)
        self.assertGreater(engine.stats["skipped"], 0)
        self.assertLessEqual(float(copy.max()), 1.0001)


class StubbornVol(FakeVol):
    """A level that doesn't take (the app or Windows refuses it)."""

    def SetChannelVolume(self, i, level, _context):
        self.log.append(("refused", self.dev, i, level))


class EngineSessions(unittest.TestCase):
    """Every sound stream an app has gets turned down, and back, without touching your own changes."""

    def setUp(self):
        self.log, self.found, self.saved = [], {}, []
        patcher = mock.patch.object(af, "app_channels", lambda pid: {d: dict(s) for d, s in self.found.items()})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.engine = af.SlideEngine(7, {SPEAKERS: [1.0, 1.0]}, {SPEAKERS: 0.0},
                                     remember=lambda d, lv: self.saved.append((d, lv)) or True)
        self.engine.share = (af.ENGINE_DUCK, af.ENGINE_DUCK)   # mid-slide: the app is down

    def stream(self, dev=SPEAKERS, levels=(1.0, 1.0), kind=FakeVol):
        return kind(dev, self.log, levels)

    def test_every_stream_on_a_speaker_is_turned_down_and_put_back(self):
        a, b = self.stream(), self.stream()
        self.found = {SPEAKERS: {"a": a, "b": b}}
        self.assertTrue(self.engine._find_sessions())
        self.assertEqual((a.levels, b.levels), ([af.ENGINE_DUCK] * 2, [af.ENGINE_DUCK] * 2))
        self.engine._restore_all()
        self.assertEqual((a.levels, b.levels), ([1.0, 1.0], [1.0, 1.0]))
        self.assertEqual(self.engine.restored, {SPEAKERS})

    def test_a_reopened_stream_is_turned_down_and_put_back_too(self):
        self.found = {SPEAKERS: {"a": self.stream()}}
        self.engine._find_sessions()
        new = self.stream()                                          # the app reopened its stream
        carried = self.stream(levels=[af.ENGINE_DUCK] * 2)          # or Windows kept our level for it
        self.found = {SPEAKERS: {"b": new, "c": carried}}           # the old one is gone
        self.assertTrue(self.engine._find_sessions())
        self.assertEqual(new.levels, [af.ENGINE_DUCK] * 2)
        self.engine._restore_all()
        self.assertEqual((new.levels, carried.levels), ([1.0, 1.0], [1.0, 1.0]))

    def test_levels_you_change_are_left_alone(self):
        a, b, other = self.stream(), self.stream(), self.stream(levels=(0.4, 0.4))
        self.found = {SPEAKERS: {"a": a, "b": b, "other": other}}
        self.engine._find_sessions()
        self.assertEqual(other.levels, [0.4, 0.4])                  # set differently before: not ours
        a.levels = [0.7, 0.7]                                       # you changed it mid-slide
        self.engine._restore_all()
        self.assertEqual((a.levels, b.levels, other.levels), ([0.7, 0.7], [1.0, 1.0], [0.4, 0.4]))

    def test_a_level_that_wont_stay_down_means_no_takeover(self):
        self.found = {SPEAKERS: {"a": self.stream(kind=StubbornVol)}}
        self.assertFalse(self.engine._find_sessions())

    def test_a_new_speaker_is_only_turned_down_once_its_levels_are_saved(self):
        self.engine.remember = lambda d, lv: False                  # the save failed
        buds = self.stream(BUDS)
        self.found = {BUDS: {"a": buds}}
        self.assertFalse(self.engine._find_sessions())
        self.assertEqual(buds.levels, [1.0, 1.0])
        self.assertNotIn(BUDS, self.engine.tracked)

    def test_partial_channel_failure_is_restored(self) -> None:
        class PartialFailure(FakeVol):
            def SetChannelVolume(self, i, level, context):
                if i == 1 and level < 0.01:
                    raise OSError("second channel failed")
                super().SetChannelVolume(i, level, context)

        stream = self.stream(kind=PartialFailure)
        self.found = {SPEAKERS: {"a": stream}}
        self.assertFalse(self.engine._find_sessions())
        self.engine._restore_all()
        self.assertEqual(stream.levels, [1.0, 1.0])

    def test_refused_restore_keeps_recovery_record(self) -> None:
        stream = self.stream(kind=StubbornVol, levels=[af.ENGINE_DUCK] * 2)
        self.found = {SPEAKERS: {"a": stream}}
        self.engine._find_sessions()
        self.engine._restore_all()
        self.assertNotIn(SPEAKERS, self.engine.restored)

    def test_new_stream_with_different_levels_requires_fallback(self) -> None:
        self.found = {SPEAKERS: {"a": self.stream()}}
        self.assertTrue(self.engine._find_sessions())
        other = self.stream(levels=[0.4, 0.4])
        self.found[SPEAKERS]["b"] = other
        self.assertFalse(self.engine._find_sessions())
        self.assertEqual(other.levels, [0.4, 0.4])

    def test_user_change_to_tracked_stream_requires_fallback(self) -> None:
        stream = self.stream()
        self.found = {SPEAKERS: {"a": stream}}
        self.assertTrue(self.engine._find_sessions())
        stream.levels = [0.6, 0.6]
        self.assertFalse(self.engine._find_sessions())
        self.engine._restore_all()
        self.assertEqual(stream.levels, [0.6, 0.6])

    def test_stop_during_session_discovery_changes_nothing(self) -> None:
        stream = self.stream()

        def found(pid):
            self.engine.stop()
            return {SPEAKERS: {"a": stream}}

        with mock.patch.object(af, "app_channels", found):
            self.assertFalse(self.engine._find_sessions())
        self.assertEqual(stream.levels, [1.0, 1.0])

    def test_stopped_while_starting_changes_nothing(self):
        a = self.stream()
        self.found = {SPEAKERS: {"a": a}}
        engine = self.engine

        def capture(pid):
            engine.stop()                                           # Pause while Windows starts the capture
            return mock.Mock()

        with mock.patch.object(af, "_Capture", capture), \
                mock.patch.object(af, "_Playback", lambda dev, depth: mock.Mock(dropouts=0, filled=0, trimmed=0, peak=0.0)), \
                mock.patch.object(af, "_pro_audio_priority", lambda: None):
            engine.start()
            self.assertTrue(engine.done.wait(2))
        self.assertEqual(self.log, [])                              # never turned down
        self.assertEqual(engine.restored, {SPEAKERS})              # so nothing is left to put back

    def test_capture_not_ready_never_reduces_the_original(self) -> None:
        stream = self.stream()
        self.found = {SPEAKERS: {"a": stream}}
        elapsed = [0.0]
        cap = mock.Mock(read=lambda: [])
        cap.wait = lambda ms: elapsed.__setitem__(0, elapsed[0] + ms / 1000)
        out = mock.Mock(dropouts=0, filled=0, trimmed=0, peak=0.0)
        with mock.patch.object(af, "_Capture", return_value=cap), \
                mock.patch.object(af, "_Playback", return_value=out), \
                mock.patch.object(af, "_pro_audio_priority"), \
                mock.patch.object(af.time, "monotonic", lambda: elapsed[0]):
            self.engine._run()
        self.assertEqual(self.log, [])
        self.assertTrue(self.engine.fell_back)
        self.assertTrue(self.engine.done.is_set())


class PlaybackQueue(unittest.TestCase):
    """A speaker's queue keeps a steady delay, without touching silence queued on purpose."""

    def playback(self, padding):
        p = object.__new__(af._Playback)
        p.client = mock.Mock(GetCurrentPadding=lambda: padding)
        p.depth, p.pending, p.filled, p.trimmed = 1440, af.np.zeros((0, 2), af.np.float32), 0, 0
        return p

    def test_timed_silence_is_never_trimmed(self):
        p = self.playback(1440)
        p.push(af.np.zeros((24000, 2), af.np.float32))      # half a second before a line-up click
        p.steady(False)
        self.assertEqual(len(p.pending), 24000)

    def test_while_playing_a_queue_that_ran_long_is_trimmed_back(self):
        p = self.playback(1440)
        p.push(af.np.ones((4000, 2), af.np.float32))
        p.steady(True)
        self.assertEqual(p.queued(), 1440)
        self.assertEqual(p.trimmed, 1)

    def test_trimming_crossfades_instead_of_jumping_between_samples(self) -> None:
        p = self.playback(0)
        sound = af.np.full((4000, 2), 0.5, af.np.float32)
        sound[2560:] = -0.5
        p.push(sound)
        p.steady(True)
        self.assertEqual(p.queued(), p.depth)
        self.assertEqual(float(p.pending[0, 0]), 0.5)
        self.assertEqual(float(p.pending[-1, 0]), -0.5)
        self.assertLess(float(af.np.abs(af.np.diff(p.pending[:, 0])).max()), 0.003)

    def test_before_playing_it_is_kept_full(self):
        p = self.playback(400)
        p.steady(False)
        self.assertEqual(p.queued(), 1440)
        self.assertEqual(p.filled, 0)                       # silence before our sound isn't a gap


class PlaybackHoldsBack(unittest.TestCase):
    """A speaker gets 15 ms at a time; the rest is held so it can still be faded."""

    def playback(self, padding):
        p = object.__new__(af._Playback)
        self.buf = (af.ctypes.c_ubyte * (48000 * 8))()
        p.client = mock.Mock(GetCurrentPadding=lambda: padding)
        p.out = mock.Mock(GetBuffer=lambda n: af.ctypes.cast(self.buf, af.ctypes.POINTER(af.ctypes.c_ubyte)))
        p.size, p.depth, p.started = 48000, af.ENGINE_QUEUE, True
        p.pending, p.after_gap, p.peak = af.np.zeros((0, 2), af.np.float32), False, 0.0
        p.dropouts = p.filled = p.trimmed = 0
        return p

    def test_only_15_ms_goes_to_the_speaker(self):
        p = self.playback(padding=240)
        p.push_sound(af.np.ones((2000, 2), af.np.float32) * 0.5)
        p.pump(True)
        p.out.ReleaseBuffer.assert_called_once_with(af.ENGINE_WRITE_AHEAD - 240, 0)
        self.assertEqual(len(p.pending), 2000 - (af.ENGINE_WRITE_AHEAD - 240))

    def test_a_stall_fades_out_and_the_sound_after_it_fades_in(self):
        p = self.playback(padding=0)
        p.push_sound(af.np.ones((200, 2), af.np.float32) * 0.5)   # far below depth: the app went quiet
        p.steady(True)
        self.assertEqual((p.filled, p.after_gap), (1, True))
        self.assertAlmostEqual(float(p.pending[199, 0]), 0.0, places=3)   # what was left fades out
        p.pending = af.np.zeros((0, 2), af.np.float32)
        p.push_sound(af.np.ones((960, 2), af.np.float32) * 0.5)
        self.assertEqual(float(p.pending[0, 0]), 0.0)                      # and the next sound fades in
        self.assertEqual(float(p.pending[-1, 0]), 0.5)


class FakeEngine:
    """Stands in for SlideEngine in Router tests: records what the router asks of it."""
    made = []

    def __init__(self, pid, levels, delays, home=None, remember=None):
        self.pid, self.levels, self.delays, self.remember, self.home = pid, levels, delays, remember, home
        self.mix, self.restored, self.watch_until, self.fell_back = {}, set(), 0.0, None
        self.stats = {"took_over_ms": 30.0, "dropouts": 0, "gaps_filled": 0, "trimmed": 0, "skipped": 0,
                      "loudest": {}}
        self.done = threading.Event()
        self.calls = []
        FakeEngine.made.append(self)

    def start(self):
        self.calls.append("start")

    def hand_back(self):
        self.calls.append("hand_back")

    def stop(self):
        self.calls.append("stop")
        self.restored = set(self.levels)
        self.done.set()


class SlideSound(RouterTest):
    """Dragging a playing window with "Slide sound while dragging" on: the router's side."""
    HWND = 4242

    def setUp(self):
        super().setUp()
        r = self.r
        FakeEngine.made = []
        self.order = []
        r.policy = FakePolicy()
        r.policy.calls = self.order
        self.vols = {SPEAKERS: FakeVol(SPEAKERS, self.order), BENQ_SPK: FakeVol(BENQ_SPK, self.order)}
        self.active = {SPEAKERS}
        self.rect = window_centred(960)
        self.clock = [1000.0]
        self.saved, self.saves_work = [], True
        r.cfg["slide_sound"] = True
        r.window_of = {7: self.HWND}
        r.chains[7] = [(7, "Spotify.exe")]
        for name, value in [
            ("list_sessions", lambda flow=af.E_RENDER: {7: {"endpoints": set(self.vols), "active": set(self.active),
                                                            "sessions": []}}),
            ("app_channels", lambda pid: {d: {"stream": v} for d, v in self.vols.items()}),
            ("process_name", lambda pid: "Spotify.exe"),
            ("physical_rects", lambda hwnd: (self.rect, {r"\\.\DISPLAY1": LAPTOP_RECT, r"\\.\DISPLAY2": BENQ_RECT})),
            ("SlideEngine", FakeEngine),
            ("ENGINE_SUPPORTED", True),
            ("save_state", lambda st: self.saved.append((dict(st.get("slide_journal", {})),
                                                         list(FakeEngine.made))) or self.saves_work),
        ]:
            patcher = mock.patch.object(af, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(af.time, "monotonic", lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    def grab(self):
        self.r.drag_hwnd, self.r.dragging, self.r.drag_started = self.HWND, True, self.clock[0]

    def step(self, seconds=af.SLIDE_FRAME_SECONDS):
        self.clock[0] += seconds
        return self.r._slide_step()

    def engine(self):
        return FakeEngine.made[-1]

    def test_off_by_default(self):
        self.r.cfg = dict(af.DEFAULT_CONFIG, monitors=self.r.cfg["monitors"])
        self.grab()
        self.assertFalse(self.step())
        self.assertEqual(FakeEngine.made, [])

    def test_levels_are_written_down_before_the_engine_starts(self):
        self.grab()
        self.assertTrue(self.step())
        journal, engines_then = self.saved[0]
        self.assertEqual(engines_then, [])                           # written before the engine existed
        self.assertEqual(journal, {f"spotify.exe|{SPEAKERS}": [1.0, 1.0], f"spotify.exe|{BENQ_SPK}": [1.0, 1.0]})
        self.assertEqual(self.engine().calls, ["start"])
        self.assertEqual(self.engine().home, SPEAKERS)                # the app keeps its own speakers...
        self.assertEqual(self.engine().delays, {BENQ_SPK: 0.0})      # ...ours plays on the other screen's

    def test_ours_is_never_held_back_to_match_the_apps_own_speakers(self):
        self.r.cfg["speaker_latency_ms"] = {SPEAKERS: 59.0, BENQ_SPK: 21.0}
        self.grab()
        self.step()
        self.assertEqual(self.engine().delays, {BENQ_SPK: 0.0})     # it's already behind the app's own

    def test_the_mix_follows_the_window_smoothly(self):
        self.grab()
        self.step()
        gains = []
        for share in [i / 30 for i in range(31)]:                    # across onto the BenQ
            self.rect = window_at(share)
            self.step()
            gains.append(self.engine().mix[BENQ_SPK][1])
        self.assertEqual(gains, sorted(gains))                       # the BenQ only ever gets louder
        self.assertLess(max(b - a for a, b in zip(gains, gains[1:])), 0.25)

    def test_drop_on_the_other_screen_moves_the_app_then_hands_back(self):
        self.grab()
        self.step()
        self.rect = window_at(0.9)
        self.step()
        self.r.dragging = False
        self.assertTrue(self.step())
        self.assertEqual([c for c in self.order if c[0] == "set"], [("set", 7, BENQ_SPK, af.E_RENDER)])
        self.assertEqual((self.r.routed[7][0], self.r.pinned[7]), (BENQ_SPK, BENQ_SPK))
        self.assertGreater(self.engine().watch_until, self.clock[0])  # turns it down on the BenQ straight away
        self.step(af.ENGINE_HANDBACK_SECONDS / 2)
        self.assertNotIn("hand_back", self.engine().calls)           # still easing to even there
        self.step(af.ENGINE_HANDBACK_SECONDS)
        self.assertIn("hand_back", self.engine().calls)
        mix = self.engine().mix
        self.assertAlmostEqual(mix[BENQ_SPK][1], 1.0, places=2)
        self.assertAlmostEqual(mix[BENQ_SPK][0], 0.0, places=2)
        self.engine().restored = {SPEAKERS, BENQ_SPK}
        self.engine().done.set()
        self.assertFalse(self.step())                                # finished: the usual check runs again
        self.assertIsNone(self.r.slide)
        self.assertEqual(self.r.state["slide_journal"], {})

    def test_drop_on_the_same_screen_does_not_move_the_app(self):
        self.grab()
        self.step()
        self.r.dragging = False
        self.step()
        self.assertNotIn("set", [c[0] for c in self.order])

    def test_pause_mid_drag_stops_the_engine_and_forgets_what_it_put_back(self):
        self.grab()
        self.step()
        self.r._reset_all_apps()
        self.assertIn("stop", self.engine().calls)
        self.assertIsNone(self.r.slide)
        self.assertEqual(self.r.state["slide_journal"], {})

    def test_what_the_engine_could_not_put_back_is_put_back_later(self):
        self.grab()
        self.step()
        self.engine().restored = set()                              # e.g. the app closed mid-drag
        self.engine().done.set()
        self.step()
        self.r.dragging = False
        self.step()
        self.assertTrue(self.r.state["slide_journal"])
        self.vols[SPEAKERS].levels = [af.ENGINE_DUCK] * 2           # it's back, still turned down
        self.r._restore_slide_journal(force=True)
        self.assertEqual(self.vols[SPEAKERS].levels, [1.0, 1.0])
        self.assertEqual(self.r.state["slide_journal"], {})

    def test_no_slide_if_its_levels_cannot_be_saved(self):
        self.saves_work = False
        self.grab()
        self.step()
        self.assertEqual(FakeEngine.made, [])
        self.assertEqual(self.r.state["slide_journal"], {})        # nothing claimed that isn't on disk
        self.assertEqual(self.order, [])                            # and no level touched

    def test_an_engine_still_stopping_is_kept_until_it_has_finished(self):
        self.grab()
        self.step()
        engine = self.engine()
        engine.stop = lambda: engine.calls.append("stop")          # still starting: it doesn't finish yet
        self.r._slide_end()                                         # e.g. Pause (waits 1 s for it)
        self.assertIsNone(self.r.slide)
        self.assertIs(self.r.slide_stopping[0], engine)
        self.vols[SPEAKERS].levels = [af.ENGINE_DUCK] * 2           # it's mid-way through its changes
        self.r._restore_slide_journal(force=True)
        self.assertEqual(self.vols[SPEAKERS].levels, [af.ENGINE_DUCK] * 2)   # not fought over meanwhile
        self.assertTrue(self.r.state["slide_journal"])              # and its notes are kept
        self.grab()
        self.assertFalse(self.step())                               # no second engine on the same app
        self.assertEqual(len(FakeEngine.made), 1)
        self.vols[SPEAKERS].levels = [1.0, 1.0]                     # it put everything back, then finished
        engine.restored = {SPEAKERS, BENQ_SPK}
        engine.done.set()
        self.r._restore_slide_journal(force=True)
        self.assertIsNone(self.r.slide_stopping)
        self.assertEqual(self.r.state["slide_journal"], {})

    def test_after_the_engine_gives_up_the_drag_switches_on_drop_as_usual(self):
        self.grab()
        self.step()
        engine = self.engine()
        engine.fell_back, engine.restored = "couldn't tell that the app went down", {SPEAKERS, BENQ_SPK}
        engine.done.set()
        self.assertFalse(self.step())
        self.assertFalse(self.step())
        self.assertEqual(len(FakeEngine.made), 1)                   # not restarted over and over
        self.r.dragging = False
        self.assertFalse(self.step())
        self.assertIsNone(self.r.slide)                             # the usual check takes the drop

    def test_journal_never_overwrites_levels_you_changed(self):
        self.r.state["slide_journal"] = {f"spotify.exe|{SPEAKERS}": [1.0, 1.0]}
        self.vols[SPEAKERS].levels = [0.8, 0.8]
        self.r._restore_slide_journal(force=True)
        self.assertEqual(self.vols[SPEAKERS].levels, [0.8, 0.8])
        self.assertEqual(self.r.state["slide_journal"], {})

    def test_journal_restores_a_partially_changed_pair(self) -> None:
        self.r.state["slide_journal"] = {f"spotify.exe|{SPEAKERS}": [1.0, 1.0]}
        self.vols[SPEAKERS].levels = [af.ENGINE_DUCK, 1.0]
        self.r._restore_slide_journal(force=True)
        self.assertEqual(self.vols[SPEAKERS].levels, [1.0, 1.0])
        self.assertEqual(self.r.state["slide_journal"], {})

    def test_an_app_that_is_not_running_keeps_its_entry_until_it_plays(self):
        self.r.state["slide_journal"] = {f"game.exe|{SPEAKERS}": [1.0, 1.0]}
        self.r._restore_slide_journal(force=True)
        self.assertIn(f"game.exe|{SPEAKERS}", self.r.state["slide_journal"])

    def test_your_own_balance_is_left_alone(self):
        self.vols[SPEAKERS].levels = [1.0, 0.6]
        self.grab()
        self.assertFalse(self.step())
        self.assertEqual(FakeEngine.made, [])

    def test_a_silent_window_is_left_alone(self):
        self.active = set()
        self.grab()
        self.assertFalse(self.step())
        self.r.dragging = False
        self.assertFalse(self.step())
        self.assertIsNone(self.r.slide)
        self.assertEqual(FakeEngine.made, [])

    def test_windows_10_has_no_engine(self):
        with mock.patch.object(af, "ENGINE_SUPPORTED", False):
            self.grab()
            self.assertFalse(self.step())
        self.assertEqual(FakeEngine.made, [])


if __name__ == "__main__":
    unittest.main()
