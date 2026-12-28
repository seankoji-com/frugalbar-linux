"""Published observations. Missing readings never imply unused quota."""

import math
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation


@dataclass(frozen=True)
class Window:
    label: str
    used: float | None
    resets_at: float | None = None
    duration: float | None = None
    blocked: bool = False
    detail: str = ""
    reported_percent: float | None = None

    def __post_init__(self):
        if self.used is not None and (
            isinstance(self.used, bool) or not isinstance(self.used, (int, float))
            or not math.isfinite(self.used) or not 0 <= self.used <= 1
        ):
            raise ValueError("Invalid published fraction")
        for value in (self.resets_at, self.duration):
            if value is not None and (not isinstance(value, (int, float))
                                      or not math.isfinite(value) or value <= 0):
                raise ValueError("Invalid published time")

    def pace(self, now: float) -> float | None:
        if (self.used is None or self.used >= 1 or not self.duration
                or not self.resets_at or self.resets_at <= now):
            return None
        return min(1, max(0, 1 - (self.resets_at - now) / self.duration))


@dataclass(frozen=True)
class Balance:
    value: str
    unit: str
    kind: str = "Account credit"

    def __post_init__(self):
        try:
            if not Decimal(self.value).is_finite():
                raise ValueError("Invalid published balance")
        except InvalidOperation:
            raise ValueError("Invalid published balance") from None


@dataclass(frozen=True)
class Snapshot:
    provider: str
    name: str
    windows: tuple[Window, ...] = ()
    balances: tuple[Balance, ...] = ()
    plan: str = ""
    state: str = "measured"
    message: str = ""
    measured_at: float | None = None
    stale: bool = False
    retry_at: float | None = None
    source: str = ""
    credential_id: str = field(default="", repr=False)
    critical: bool = False


def urgency(window: Window, now: float) -> str:
    if window.blocked or window.used is not None and window.used >= .95:
        return "critical"
    if window.used is not None and window.used >= .8:
        return "warning"
    return "normal"


# At or past this a window shows as 0% left, so the tray calls it out.
SPENT = .995
TOOLTIP_LINES = 4
SHORT_NAMES = {"claude": "Claude", "openai": "Codex", "gemini": "Gemini",
               "antigravityArgon": "Argon",  # Antigravity Claude keeps its full name.
               "opencode": "OpenCode", "copilot": "Copilot"}
# Only for ageing out an old warning when the vendor published no reset.
USUAL_LENGTH = {"1H": 3600, "5H": 18000, "1D": 86400, "WK": 604800}
MONTH = 31 * 86400


@dataclass(frozen=True)
class _Pool:
    """Windows that must all have room before this allowance can be used."""
    service: str
    name: str
    short: str
    windows: tuple[Window, ...]
    read_at: float | None  # Set only for a last-known reading.

    @property
    def spent(self) -> list[Window]:
        """Windows holding it out. A vendor can flag every window blocked while
        one is the cause, so a measurably used-up window outranks the flag."""
        used_up = [w for w in self.windows if w.used is not None and w.used >= SPENT]
        return used_up or [w for w in self.windows if w.blocked]

    @property
    def tightest(self) -> Window:
        return max(self.windows, key=lambda w: w.used or 0)

    @property
    def back_at(self) -> float | None:
        """When every window holding it out has reset, if that can be known."""
        resets = [w.resets_at for w in self.spent]
        measured = any(w.used is not None and w.used >= SPENT for w in self.spent)
        # Several blocked flags with no measured cause do not say which one matters.
        return None if None in resets or len(resets) > 1 and not measured else max(resets)

    @property
    def left(self) -> str:
        return f"{(1 - self.tightest.used) * 100:.0f}%"


def _still_pressing(snapshot: Snapshot, window: Window, now: float) -> bool:
    """A failed read refunds nothing: known pressure stands until the window resets."""
    if urgency(window, now) == "normal":
        return False
    if window.resets_at is not None:
        return window.resets_at > now
    length = window.duration or USUAL_LENGTH.get(window.label, MONTH)
    return snapshot.measured_at is not None and snapshot.measured_at + length > now


def _pools(snapshot: Snapshot, now: float) -> list[_Pool]:
    windows = snapshot.windows
    flagged = [w for w in windows if w.blocked]
    if snapshot.stale and len(flagged) > 1 and any(not _still_pressing(snapshot, w, now) for w in flagged):
        # The likely cause has reset or aged out, so an old blanket flag proves nothing now.
        windows = tuple(replace(w, blocked=False) for w in windows)
    windows = tuple(w for w in windows if (w.used is not None or w.blocked)
                    and (not snapshot.stale or _still_pressing(snapshot, w, now)))
    short = SHORT_NAMES.get(snapshot.provider, snapshot.name)
    read_at = snapshot.measured_at if snapshot.stale else None
    if snapshot.provider == "copilot":  # Premium and chat run out independently.
        return [_Pool(short, f"{snapshot.name} {w.detail}".strip(), f"{short} {w.detail}".strip(), (w,), read_at)
                for w in windows]
    return [_Pool(short, snapshot.name, short, windows, read_at)] if windows else []


def tray_reading(snapshots: list[Snapshot], now: float) -> tuple[str, str, str]:
    """Name what has run out, then what is running low or, failing that, has room."""
    subscriptions = [s for s in snapshots if s.provider not in {"githubRest", "githubGraphql"}
                     and (s.stale or s.state == "measured")]
    pools = [pool for s in subscriptions for pool in _pools(s, now)]
    if not pools:
        return "FrugalBar", "No current subscription reading", "unknown"
    levels = {urgency(w, now) for pool in pools for w in pool.windows}
    level = next(tone for tone in ("critical", "warning", "normal") if tone in levels)

    def last_read(pool):
        if pool.read_at is None:
            return ""
        age = now - pool.read_at
        day = "%d %b " if age > 6 * 86400 else "%a " if age > 43200 else ""
        return time.strftime(f" · last read {day}%H:%M", time.localtime(pool.read_at))

    def room_line(pool):
        return f"{pool.name} · {pool.tightest.label} · {pool.left} left{last_read(pool)}"

    # Soonest known return first; a reset that has already passed promises nothing.
    out = sorted((p for p in pools if p.spent), key=lambda p: p.back_at if p.back_at and p.back_at > now else math.inf)
    room = sorted((p for p in pools if not p.spent), key=lambda p: p.tightest.used, reverse=True)
    lines = []
    for pool in out:
        window = max(pool.spent, key=lambda w: w.resets_at or math.inf)
        if pool.back_at is None:
            back = "return time not published" if window.resets_at is None else "return time unclear"
        elif pool.back_at <= now:
            back = "reset passed; awaiting reading"
        else:
            back = "back in " + countdown(pool.back_at, now)
        if window.used is not None and window.used >= SPENT:
            state = window.label + " · used up"
        else:  # With several flags, naming one window would be a guess.
            state = "blocked" if len(pool.spent) > 1 else window.label + " · blocked"
        lines.append(f"{pool.name} · {state} · {back}{last_read(pool)}")

    # Beside an "out", warn about a service running low, else name the one with
    # the most room to switch to, preferring services that are not themselves out.
    services_out = {p.service for p in out}
    low = [p for p in room if urgency(p.tightest, now) != "normal"]
    fine = [p for p in room if p not in low]
    roomiest = ([p for p in fine if p.service not in services_out] or fine or [None])[-1]
    best = low[0] if low else roomiest if out else room[0] if room else None
    if best:
        lines.append(room_line(best))
    if out and low and roomiest:
        lines.append(room_line(roomiest))
    lines += [room_line(p) for p in low if p is not best]
    if len(lines) > TOOLTIP_LINES:
        kept = lines[:TOOLTIP_LINES - 1]
        if best and room_line(best) not in kept:
            kept[-1] = room_line(best)
        lines = [*kept, f"{len(lines) - len(kept)} more in the window"]

    old = "?" if best and best.read_at is not None else ""
    if not out:
        return f"{best.short if old else best.tightest.label} {best.left}{old}", "\n".join(lines), level
    who = out[0].short if len(out) == 1 else out[0].service
    title = (f"{who} out" if len(services_out) == 1 else f"{len(services_out)} out") \
        + ("?" if any(p.read_at is not None for p in out) else "")
    if best:
        title += f" · {best.short} {'low ' if low else ''}{best.left}{old}"
    elif out[0].back_at is not None and out[0].back_at > now:
        title += " · back in " + countdown(out[0].back_at, now)
    return title, "\n".join(lines), level


def countdown(resets_at: float | None, now: float) -> str:
    if resets_at is None:
        return "Reset not published"
    seconds = resets_at - now
    if seconds <= 0:
        return "Reset passed; awaiting reading"
    minutes = math.ceil(seconds / 60)
    if minutes >= 1440:
        return f"{minutes // 1440}d {(minutes % 1440) // 60}h"
    if minutes >= 60:
        return f"{minutes // 60}h {minutes % 60}m"
    return f"{minutes}m"
