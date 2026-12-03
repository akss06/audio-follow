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
    def build(self):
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

        done = threading.Thread(target=lambda: None)
        done.start()
        with mock.patch.object(pystray, "Icon", FakeIcon):
            af.run_tray(self.r, done)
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
        self.assertEqual([i.text for i in more.items],
                         ["Check for updates", "Open log", "Browser helper: off", "Restart"])
        self.item(more, "Restart")(self.captured["icon"])
        self.assertTrue(self.r.restarting)
        self.assertTrue(self.captured.get("stopped"))


if __name__ == "__main__":
    unittest.main()
