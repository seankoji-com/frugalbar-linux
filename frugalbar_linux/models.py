"""Published observations. Missing readings never imply unused quota."""

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import math
import time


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


@dataclass(frozen=True)
class _Pool:
    """Windows that must all have room before this allowance can be used."""
    name: str
    short: str
    windows: tuple[Window, ...]
    read_at: float | None  # Set only for a last-known reading.

    @property
    def spent(self) -> tuple[Window, ...]:
        return tuple(w for w in self.windows if w.blocked or w.used is not None and w.used >= SPENT)

    @property
    def tightest(self) -> Window:
        return max(self.windows, key=lambda w: w.used or 0)

    @property
    def holding(self) -> Window:
        """The spent window that keeps it out longest. An unknown reset wins.

        A vendor can flag every window blocked while one is the cause, so a window
        that is measurably used up outranks one that only carries the flag.
        """
        used_up = [w for w in self.spent if w.used is not None and w.used >= SPENT]
        return max(used_up or self.spent, key=lambda w: w.resets_at or math.inf)


def _still_pressing(snapshot: Snapshot, window: Window, now: float) -> bool:
    """A failed read refunds nothing: known pressure stands until the window resets."""
    if urgency(window, now) == "normal":
        return False
    end = window.resets_at
    if end is None and window.duration and snapshot.measured_at:
        end = snapshot.measured_at + window.duration
    return end is None or end > now


def _pools(snapshot: Snapshot, now: float) -> list[_Pool]:
    windows = tuple(w for w in snapshot.windows if (w.used is not None or w.blocked)
                    and (not snapshot.stale or _still_pressing(snapshot, w, now)))
    short = SHORT_NAMES.get(snapshot.provider, snapshot.name)
    read_at = snapshot.measured_at if snapshot.stale else None
    if snapshot.provider == "copilot":  # Premium and chat run out independently.
        return [_Pool(f"{snapshot.name} {w.detail}".strip(), f"{short} {w.detail}".strip(), (w,), read_at)
                for w in windows]
    return [_Pool(snapshot.name, short, windows, read_at)] if windows else []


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
        day = "%a " if now - pool.read_at > 43200 else ""
        return time.strftime(f" · last read {day}%H:%M", time.localtime(pool.read_at))

    out = sorted((p for p in pools if p.spent), key=lambda p: p.holding.resets_at or math.inf)
    room = sorted((p for p in pools if not p.spent), key=lambda p: p.tightest.used, reverse=True)
    lines = []
    for pool in out:
        window = pool.holding
        waiting = window.resets_at is not None and window.resets_at > now
        back = countdown(window.resets_at, now)
        back = "back in " + back if waiting else back[0].lower() + back[1:]
        state = "used up" if window.used is not None and window.used >= SPENT else "blocked"
        lines.append(f"{pool.name} · {window.label} · {state} · {back}{last_read(pool)}")

    def room_line(pool):
        window = pool.tightest
        return f"{pool.name} · {window.label} · {(1 - window.used) * 100:.0f}% left{last_read(pool)}"

    # Warn about the next one running low. With none low, beside an "out" the
    # useful name is the one to switch to, so show the most room instead.
    low = [p for p in room if urgency(p.tightest, now) != "normal"]
    best = low[0] if low else room[-1] if out and room else room[0] if room else None
    if best:
        lines.append(room_line(best))
    lines += [room_line(p) for p in low if p is not best]
    if len(lines) > TOOLTIP_LINES:
        kept = lines[:TOOLTIP_LINES - 1]
        if best and room_line(best) not in kept:
            kept[-1] = room_line(best)
        lines = [*kept, f"{len(lines) - len(kept)} more out or running low"]
    left = f"{(1 - best.tightest.used) * 100:.0f}%" + ("?" if best.read_at is not None else "") if best else ""
    if not out:
        title = f"{best.short if best.read_at is not None else best.tightest.label} {left}"
    else:
        title = f"{out[0].short} out" if len(out) == 1 else f"{len(out)} out"
        soonest = out[0].holding.resets_at
        if best:
            title += f" · {best.short} {left}"
        elif soonest is not None and soonest > now:
            title += " · back in " + countdown(soonest, now)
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
