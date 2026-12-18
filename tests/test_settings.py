import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from frugalbar_linux import credentials, secretstore, settings
from frugalbar_linux.engine import Engine
from frugalbar_linux.models import Snapshot


class KeyringTests(unittest.TestCase):
    def test_strict_lookup_distinguishes_failure_from_absence(self):
        with patch.object(secretstore, "available", return_value=True), patch.object(
                secretstore.subprocess, "run", return_value=Mock(returncode=1, stderr="")) as run:
            self.assertIsNone(secretstore.read_secret("claude", strict=True))
            run.return_value.stderr = "keyring locked"
            with self.assertRaises(credentials.CredentialReadError):
                secretstore.read_secret("claude", strict=True)
            run.side_effect = OSError
            with self.assertRaises(credentials.CredentialReadError):
                secretstore.read_secret("claude", strict=True)
            self.assertIsNone(secretstore.read_secret("claude"))


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.keys = {"claude": "old", "gemini": "shared", "antigravityClaude": "own"}
        self.rows = ("claude", "gemini", "antigravityClaude", "antigravityArgon", "muse")
        self.fetch = Mock()
        self.engine = Engine(self.fetch, [(k, k) for k in self.rows], clock=lambda: 100)
        self.history = {}
        self.prefs = {}
        self.work = []
        self.render = Mock()
        self.controller = settings.Settings(self.engine, self.history, self.prefs,
                                            self.work.append, self.render)
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict("os.environ", {"HOME": home.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.read = self.enter_patch("frugalbar_linux.secretstore.read_secret",
                                     lambda k, **kw: self.keys.get(k))
        self.save = self.enter_patch("frugalbar_linux.secretstore.save_secret",
                                     lambda k, v: self.keys.update({k: v}) or True)
        self.config = self.enter_patch("frugalbar_linux.settings.config", None)
        for k in self.rows:
            identity = credentials.fingerprint(credentials.resolve(k))
            self.engine.accept(Snapshot(k, k, measured_at=1, credential_id=identity))
            self.engine.accept(Snapshot(k, k, state="rate_limited", retry_at=900,
                                        credential_id=identity))
            self.history[k, "USD", identity] = [1]
        self.before = self.state()

    def enter_patch(self, name, effect):
        p = patch(name, side_effect=effect)
        self.addCleanup(p.stop)
        return p.start()

    def state(self):
        return (self.engine.readings(), dict(self.engine.next_poll),
                dict(self.engine.next_manual), dict(self.history))

    def drain(self):
        while self.work:
            job, done = self.work.pop(0)
            done(job())

    def test_close_display_and_failed_preferences(self):
        self.controller.preferences(False, False, False)
        self.controller.preferences(False, True, False)
        self.assertTrue(self.prefs["show_unconfigured"])
        self.config.save.side_effect = OSError
        with self.assertRaises(OSError):
            self.controller.preferences(True, False, True)
        self.assertFalse(self.prefs["discover"])
        self.assertFalse(self.work)
        self.assertEqual(self.before, self.state())
        self.render.assert_not_called()

    def test_failed_write_and_same_identity(self):
        for success in (False, True):
            self.save.side_effect = None
            self.save.return_value = success
            callback = Mock()
            self.controller.store("claude", "old", callback)
            self.drain()
            callback.assert_called_once_with(success)
            self.assertEqual(self.before, self.state())
        self.render.assert_not_called()

    def test_cli_scope_and_revocation_while_queued(self):
        self.assertEqual(credentials.CLI_PROVIDERS, {
            "claude", "openai", "opencode", "openrouter", "deepseek", "copilot",
            "githubRest", "githubGraphql", "commandcode", "grok", "clinepass", "kiro",
        })
        self.controller.preferences(True, False, False)
        self.controller.preferences(False, False, False)
        with patch.object(credentials, "read_json") as read:
            self.drain()
            read.assert_not_called()
        self.assertEqual(self.before, self.state())
        self.render.assert_not_called()

    def test_shared_key_and_overlapping_edits(self):
        self.controller.store("gemini", "new", Mock())
        self.controller.store("gemini", "", Mock())
        self.assertEqual(len(self.work), 1)
        self.drain()
        self.assertEqual(set(self.engine.due()), {"gemini", "antigravityArgon"})
        self.render.assert_called_once_with({"gemini", "antigravityArgon"})
        self.assertEqual({k[0] for k in self.history}, {"claude", "muse", "antigravityClaude"})
        self.assertEqual(self.engine.next_poll["antigravityClaude"], 900)
        self.assertTrue(self.engine.snapshots["antigravityClaude"].stale)

    def test_environment_override(self):
        with patch.dict("os.environ", {"FRUGALBAR_CLAUDE_TOKEN": "old"}):
            self.controller.store("claude", "ignored", Mock())
            self.drain()
        self.assertEqual(self.before, self.state())

    def test_success_after_dialog_close_and_uncertain_lookup(self):
        self.read.side_effect = credentials.CredentialReadError
        self.controller.store("claude", "new", lambda ok: None)
        self.drain()
        self.render.assert_called_once_with({"claude"})
        self.assertFalse(self.engine.snapshots["claude"].measured_at)

    def test_discovery_survives_autostart_failure(self):
        self.config.set_autostart.side_effect = OSError
        self.keys.pop("claude")
        with self.assertRaises(OSError):
            self.controller.preferences(True, False, True)
        self.assertTrue(self.prefs["discover"])
        with patch.object(credentials, "read_json", return_value={"claudeAiOauth": {"accessToken": "cli"}}):
            self.drain()
        self.assertEqual(set(self.engine.due()), {"claude"})
        self.config.set_autostart.side_effect = None
        self.engine.accept(Snapshot("claude", "claude", source="Claude Code login",
                                    credential_id="cli", measured_at=2))
        with patch.object(credentials, "read_json", side_effect=AssertionError) as read:
            self.controller.preferences(False, False, False)
            self.drain()
            read.assert_not_called()
        self.assertEqual(set(self.engine.due()), {"claude"})

    def test_failed_write_keeps_inflight_retry_after(self):
        self.save.side_effect = None
        self.save.return_value = False
        def fetch(k, **kwargs):
            self.controller.store(k, "bad", Mock())
            return Snapshot(k, k, state="rate_limited", retry_at=1200,
                            credential_id=self.engine.snapshots[k].credential_id)
        self.engine.fetch = fetch
        self.engine.clock = lambda: 901
        self.engine.refresh(due=self.engine.due(only={"claude"}))
        self.drain()
        self.assertEqual(self.engine.next_poll["claude"], 1200)
        self.assertTrue(self.engine.snapshots["claude"].stale)

    def test_delayed_dispatch_cannot_use_superseded_revision(self):
        self.engine.clock = lambda: 901
        due = self.engine.due(only={"claude"})
        self.controller.store("claude", "replacement", Mock())
        self.drain()
        self.engine.refresh(due=due)
        self.fetch.assert_not_called()
        self.engine.stop()
        self.engine.refresh(due=due)
        self.fetch.assert_not_called()

    def test_stop_during_fetch_never_publishes(self):
        def fetch(k, **kwargs):
            self.engine.stop()
            return Snapshot(k, k, measured_at=2)
        self.engine.fetch = fetch
        self.engine.clock = lambda: 901
        notify = Mock()
        self.engine.refresh(on_update=notify)
        notify.assert_not_called()
        self.assertEqual(self.before, self.state())

    def test_unchanged_pool_keeps_inflight_throttle(self):
        def fetch(k, **kwargs):
            self.controller.store("gemini", "new", Mock())
            self.drain()
            return Snapshot(k, k, state="rate_limited", retry_at=1500,
                            credential_id=self.engine.snapshots[k].credential_id)
        self.engine.fetch = fetch
        self.engine.clock = lambda: 901
        self.engine.refresh(due=self.engine.due(only={"antigravityClaude"}))
        self.assertEqual(self.engine.next_poll["antigravityClaude"], 1500)

    def test_first_throttle_during_same_key_save(self):
        for late in (False, True):
            with self.subTest(late=late):
                self.engine.credentials_changed()
                def fetch(k, late=late, **kwargs):
                    self.controller.store(k, "old", Mock())
                    if late:
                        self.drain()
                    return Snapshot(k, k, state="rate_limited", retry_at=1200,
                                    credential_id=credentials.fingerprint(credentials.resolve(k)))
                self.engine.fetch = fetch
                self.engine.refresh(due=self.engine.due(only={"claude"}))
                self.drain()
                self.assertEqual(self.engine.next_poll.get("claude"), 1200)
                self.assertEqual(self.engine.next_manual["claude"], 130)

    def test_first_result_from_different_identity_is_rejected(self):
        self.engine.credentials_changed()
        def fetch(k, **kwargs):
            self.controller.store(k, "old", Mock())
            self.drain()
            return Snapshot(k, k, measured_at=5, credential_id="other")
        self.engine.fetch = fetch
        self.engine.refresh(due=self.engine.due(only={"claude"}))
        self.assertIsNone(self.engine.snapshots["claude"].measured_at)
        self.assertNotIn("claude", self.engine.next_poll)

    def test_lookup_exception_after_write_invalidates_reading(self):
        self.read.side_effect = ["old", LookupError("private")]
        callback = Mock()
        self.controller.store("claude", "replacement", callback)
        self.drain()
        callback.assert_called_once_with(True)
        self.assertEqual(set(self.engine.due()), {"claude"})
        self.assertIsNone(self.engine.snapshots["claude"].measured_at)

    def test_job_exception_releases_queue(self):
        self.save.side_effect = [RuntimeError("private"), True]
        failed, following = Mock(), Mock()
        self.controller.store("claude", "bad", failed)
        self.controller.store("gemini", "shared", following)
        self.drain()
        failed.assert_called_once_with(False)
        following.assert_called_once_with(True)
        self.assertEqual(self.before, self.state())
        self.engine.clock = lambda: 901
        self.assertEqual(set(self.engine.due()), set(self.rows))

    def test_inflight_and_shutdown(self):
        started, release = threading.Event(), threading.Event()
        def fetch(k, **kwargs):
            started.set()
            release.wait(3)
            return Snapshot(k, k, measured_at=2)
        self.engine.fetch = fetch
        self.engine.credentials_changed()
        thread = threading.Thread(target=self.engine.refresh)
        thread.start()
        try:
            self.assertTrue(started.wait(2))
            self.controller.store("claude", "new", Mock())
            self.drain()
        finally:
            release.set()
            thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(set(self.engine.due()), {"claude"})
        self.assertEqual(self.engine.snapshots["muse"].measured_at, 2)
        self.controller.store("claude", "later", Mock())
        self.engine.stop()
        self.drain()
        self.assertEqual(self.keys["claude"], "new")
        self.assertFalse(self.engine.due())
