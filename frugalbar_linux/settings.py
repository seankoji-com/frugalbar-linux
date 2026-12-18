"""Serialize local credential edits without blocking the desktop event loop."""
from collections import deque
from contextlib import suppress

from . import config, credentials, secretstore


class Settings:
    def __init__(self, engine, history, preferences, schedule, refresh):
        self.engine = engine
        self.history = history
        self.prefs = preferences
        self.schedule = schedule
        self.refresh = refresh
        self.jobs = deque()
        self.pending = set()

    def preferences(self, discover, show, startup):
        previous = bool(self.prefs.get("discover"))
        updated = {"discover": discover, "show_unconfigured": show}
        config.save(updated)
        self.prefs.update(updated)
        if discover != previous:
            keys = credentials.CLI_PROVIDERS.intersection(self.engine.snapshots)
            self._queue(keys, lambda: self._discovery(keys, discover))
        config.set_autostart(startup)

    def _identity(self, key, discover):
        # A failed local read cannot establish that an account is unchanged.
        with suppress(Exception):
            return credentials.fingerprint(credentials.resolve(key, discover=discover, strict=True))
        return None

    def _discovery(self, keys, enabled):
        changed = set()
        identities = {}
        for row in self.engine.readings():
            if row.provider not in keys or self.engine.stopped.is_set():
                continue
            # Revocation must never open a CLI login to identify the old account.
            old = self._identity(row.provider, False) if enabled else row.credential_id
            if enabled and not self.prefs.get("discover"):
                # A later close revoked discovery while this job was queued.
                break
            if enabled and old:
                new = old  # Explicit credentials take precedence over CLI discovery.
            else:
                new = self._identity(row.provider, enabled)
            identities[row.provider] = new
            if new is None or old != new or (row.credential_id and row.credential_id != new):
                changed.add(row.provider)
        return True, changed, identities

    def store(self, provider, value, callback):
        keys = {provider}
        if provider == "gemini":
            keys.update({"antigravityClaude", "antigravityArgon"})
        keys.intersection_update(self.engine.snapshots)

        def write():
            def identities():
                return {k: self._identity(k, bool(self.prefs.get("discover"))) for k in keys
                        if not self.engine.stopped.is_set()}
            if self.engine.stopped.is_set():
                return False, set(), {}
            before = identities()
            if self.engine.stopped.is_set() or not secretstore.save_secret(provider, value):
                return False, set(), {}
            after = identities()
            if self.engine.stopped.is_set():
                return False, set(), {}
            changed = {row.provider for row in self.engine.readings() if row.provider in keys
                       and (after[row.provider] is None or before[row.provider] != after[row.provider]
                            or (row.credential_id and row.credential_id != after[row.provider]))}
            return True, changed, after

        self._queue(keys, write, callback)

    def _queue(self, keys, job, callback=None):
        self.engine.hold(keys)

        def run():
            # Never leak local credential errors or strand the queue. Discovery
            # preferences are already committed, so fail closed for those rows.
            with suppress(Exception):
                return job()
            return False, keys if callback is None else set(), {}

        def done(result):
            if self.engine.stopped.is_set():
                return
            okay, changed, identities = result
            self.engine.release(keys, changed, identities)
            for k in list(self.history):
                if k[0] in changed:
                    del self.history[k]
            self.pending.update(changed)
            try:
                if self.pending:
                    self.refresh_pending()
                if callback:
                    callback(okay)
            finally:
                self.jobs.popleft()
                if self.jobs:
                    self.schedule(self.jobs[0])

        self.jobs.append((run, done))
        if len(self.jobs) == 1:
            self.schedule(self.jobs[0])

    def refresh_pending(self):
        ready = set(self.engine.due(only=self.pending))
        if ready:
            self.refresh(ready)
