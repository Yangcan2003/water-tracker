"""Run with python3 -B -m unittest discover -s tests -p test_ios_renew.py."""
import contextlib
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import ios_renew as renew


class RenewTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.state = dict(url="old/", udid="phone", device="device", expires=100, pendingLaunch=False)
        (folder / "cache").mkdir()
        stack.enter_context(patch.multiple(renew, DATA=folder, STATE=folder / "state.json",
                                          CACHE=folder / "cache", PROFILES=[folder / "profiles"]))
        stack.enter_context(patch.object(renew.time, "time", return_value=100))
        self.latest = stack.enter_context(patch.object(renew, "latest", return_value="main"))
        self.build = stack.enter_context(patch.object(renew, "build", return_value=("App.app", 600000)))
        self.phone = stack.enter_context(patch.object(renew, "device_call", side_effect=self.call))
        stack.enter_context(patch.object(renew, "install_lock", contextlib.nullcontext))
        self.url = "old/"
        self.locked = False
        self.trusted = True
        self.installs = 0

    def call(self, state, *args, **kw):
        if args[:2] == ("info", "apps"):
            return {"apps": [{"url": self.url, "bundleIdentifier": renew.APP, "builtByDeveloper": True}]}
        if args[:2] == ("info", "lockState"):
            return {"passcodeRequired": self.locked}
        if args[:2] == ("install", "app"):
            self.installs += 1
            self.url = "new/"
            return {"installedApplications": [{"installationURL": self.url, "bundleID": renew.APP}]}
        if args[:2] == ("process", "launch"):
            if not self.trusted:
                raise renew.Retry("trust")
            return {"process": {"executable": self.url + "App"}}
        self.fail(args)

    def test_early_check_is_local_only(self):
        self.state["expires"] += renew.WINDOW + 1
        renew.check(self.state)
        self.latest.assert_not_called()
        self.phone.assert_not_called()

    def test_offline_or_locked_then_unlock(self):
        self.state["expires"] += renew.WINDOW
        self.latest.side_effect = renew.Retry("offline")
        with self.assertRaises(renew.Retry):
            renew.check(self.state)
        self.latest.side_effect = None
        self.locked = True
        with self.assertRaises(renew.Retry):
            renew.check(self.state)
        self.assertEqual(self.installs, 0)
        self.locked = False
        renew.check(self.state)
        self.assertEqual(self.installs, 1)
        self.assertFalse(self.state["pendingLaunch"])

    def test_recheck_main_and_phone_before_install(self):
        self.latest.side_effect = ["first", "second", "second"]
        with self.assertRaisesRegex(renew.Retry, "main"):
            renew.check(self.state)
        self.url = "other/"
        with self.assertRaisesRegex(renew.Retry, "变更"):
            renew.check(self.state)
        self.assertEqual(self.installs, 0)

    def test_trust_retry_does_not_reinstall(self):
        self.trusted = False
        with self.assertRaisesRegex(renew.Retry, "trust"):
            renew.check(self.state)
        saved = renew.json.loads(renew.STATE.read_text())
        self.assertTrue(saved["pendingLaunch"])
        self.trusted = True
        renew.check(saved)
        self.assertEqual(self.installs, 1)
        self.build.assert_called_once()
        self.assertFalse(saved["pendingLaunch"])

    def test_backup_restored_even_after_failed_build(self):
        directory = renew.PROFILES[0]
        directory.mkdir()
        old, other, newer = [directory / (s + ".mobileprovision") for s in ("old", "other", "new")]
        for path in (old, other, newer):
            path.write_text("preserve")

        def profile(path):
            return dict(LocalProvision=True, IsXcodeManaged=True, ProvisionedDevices=["phone"],
                        Entitlements={"application-identifier": "unrelated" if path == other else
                                      renew.TEAM + "." + renew.APP},
                        ExpirationDate=dt.datetime.utcfromtimestamp(600000 if path == newer else 100))

        with patch.object(renew, "profile", side_effect=profile):
            with self.assertRaisesRegex(renew.Retry, "build"):
                with renew.refresh_profiles(self.state):
                    self.assertFalse(old.exists())
                    self.assertTrue(other.exists() and newer.exists())
                    raise renew.Retry("build")
        self.assertEqual(old.read_text(), "preserve")

    def test_same_expiry_cannot_trigger_install(self):
        self.build.return_value = ("App.app", self.state["expires"])
        with self.assertRaisesRegex(renew.Retry, "有效期"):
            renew.check(self.state)
        self.assertEqual(self.installs, 0)
