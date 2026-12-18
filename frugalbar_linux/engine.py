"""Bounded polling, vendor cooldown and explicit last-known observations."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace

from .models import Snapshot


class Engine:
    def __init__(self, fetch, definitions, clock=time.time):
        self.fetch = fetch
        self.definitions = tuple(definitions)
        self.clock = clock
        self.snapshots = {key: Snapshot(key, name, state="not_configured",
                                       message="Not configured") for key, name in self.definitions}
        self.next_poll = {}
        self.next_manual = {}
        self._lock = threading.Lock()
        self.stopped = threading.Event()
        self._state = threading.RLock()
        self._revision = dict.fromkeys(self.snapshots, 0)
        # Old work may finish after a no-op edit, but never across an account change.
        self._account_revision = self._revision.copy()
        self._expected = {}
        self._deferred = {}
        self._held = dict.fromkeys(self.snapshots, 0)

    def stop(self):
        with self._state:
            self.stopped.set()

    def readings(self):
        with self._state:
            return list(self.snapshots.values())

    def due(self, manual=False, only=None):
        with self._state:
            now = self.clock()
            deadlines = self.next_manual if manual else self.next_poll
            return {key: self._revision[key] for key in self.snapshots
                    if not self.stopped.is_set() and not self._held[key]
                    and (only is None or key in only) and now >= deadlines.get(key, 0)}

    def hold(self, keys):
        """Pause scheduling while Settings establishes which identities changed."""
        with self._state:
            for key in keys:
                self._held[key] += 1

    def release(self, keys, changed, identities):
        with self._state:
            self.credentials_changed(changed)
            for key in keys:
                self._held[key] -= 1
                if key in identities and key not in changed:
                    # The first fetch may still be running, with no published identity yet.
                    self._expected[key] = identities[key]
                    self._revision[key] += 1
                    pending = self._deferred.get(key)
                    if pending and pending.credential_id != self._expected[key]:
                        del self._deferred[key]
                if not self._held[key] and key in self._deferred:
                    self._accept(self._deferred.pop(key))

    def _current(self, key, revision):
        return not self.stopped.is_set() and self._revision[key] == revision

    def _fetch(self, key, revision, discover):
        with self._state:
            if self._held[key] or not self._current(key, revision):
                return None
        return self.fetch(key, discover=discover)

    def refresh(self, *, manual=False, discover=False, due=None, on_update=lambda: None):
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if due is None:
                due = self.due(manual)
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(self._fetch, key, rev, discover): key
                           for key, rev in due.items()}
                for future in as_completed(futures):
                    if self.stopped.is_set():
                        for pending in futures:
                            pending.cancel()
                        break
                    key = futures[future]
                    if future.exception() is None:
                        snapshot = future.result()
                    else:
                        # Never show exception text: it can contain a credential or body.
                        snapshot = Snapshot(key, self.snapshots[key].name, state="error",
                                            message="Read failed. Check Settings or try again.")
                    with self._state:
                        if snapshot is None or self.stopped.is_set():
                            continue
                        if due[key] < self._account_revision[key]:
                            continue
                        if (due[key] != self._revision[key] and
                                snapshot.credential_id != self._expected[key]):
                            continue
                        if self._held[key]:
                            self._deferred[key] = snapshot
                            continue
                        self._accept(snapshot)
                    on_update()
            return bool(due)
        finally:
            self._lock.release()

    def accept(self, snapshot):
        with self._state:
            self._accept(snapshot)

    def _accept(self, snapshot):
        now = self.clock()
        previous = self.snapshots[snapshot.provider]
        if (snapshot.state not in {"measured", "not_configured"} and previous.measured_at is not None
                and snapshot.credential_id == previous.credential_id):
            snapshot = replace(snapshot, windows=previous.windows, balances=previous.balances,
                               measured_at=previous.measured_at, stale=True,
                               plan=snapshot.plan or previous.plan, source=previous.source)
        self.snapshots[snapshot.provider] = snapshot
        deadline = max(now + 120, snapshot.retry_at or 0)
        # Preserve an earlier vendor instruction across manual failures.
        if snapshot.state != "measured":
            deadline = max(deadline, self.next_poll.get(snapshot.provider, 0))
        self.next_poll[snapshot.provider] = deadline
        self.next_manual[snapshot.provider] = now + 30

    def credentials_changed(self, keys=None):
        with self._state:
            for key in self.snapshots if keys is None else keys:
                self._revision[key] += 1
                self._account_revision[key] = self._revision[key]
                self._expected.pop(key, None)
                self._deferred.pop(key, None)
                self.next_poll.pop(key, None)
                self.next_manual.pop(key, None)
                self.snapshots[key] = Snapshot(key, self.snapshots[key].name,
                                               state="not_configured", message="Not configured")
