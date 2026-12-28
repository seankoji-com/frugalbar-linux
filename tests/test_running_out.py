"""The tray must be right at the moment a limit runs out (playtest round 1)."""
import unittest
from dataclasses import replace

from frugalbar_linux import providers
from frugalbar_linux.models import Snapshot, Window, tray_reading

NOW = 1_800_000_000
HOUR = 3600


def claude(five, week, **kwargs):
    return Snapshot("claude", "Claude Code", (Window("5H", five, NOW + 100 * 60, 5 * HOUR),
                    Window("WK", week, NOW + 72 * HOUR, 168 * HOUR)), measured_at=NOW, **kwargs)


CODEX = Snapshot("openai", "Codex", (Window("5H", .2, NOW + HOUR, 5 * HOUR), Window("WK", .4, NOW + 90 * HOUR, 168 * HOUR)),
                 measured_at=NOW)


class SpentLimits(unittest.TestCase):
    def test_low_but_usable_keeps_the_compact_label(self):
        self.assertEqual(tray_reading([claude(.82, .41), CODEX], NOW), ("5H 18%", "Claude Code · 5H · 18% left", "warning"))

    def test_spent_service_never_advertises_its_other_window(self):
        for five, week, back in ((1, .47, "1h 40m"), (.02, 1, "3d 0h"), (1, 1, "3d 0h")):
            with self.subTest(five=five, week=week):
                title, tooltip, level = tray_reading([claude(five, week)], NOW)
                self.assertEqual((title, level), (f"Claude out · back in {back}", "critical"))
                self.assertNotIn("left", tooltip)

    def test_spent_service_is_named_beside_the_one_with_room(self):
        title, tooltip, level = tray_reading([claude(1, .47), CODEX], NOW)
        self.assertEqual((title, level), ("Claude out · Codex 60%", "critical"))
        self.assertEqual(tooltip.splitlines(), ["Claude Code · 5H · used up · back in 1h 40m", "Codex · WK · 60% left"])

    def test_several_out_reports_the_soonest_return(self):
        codex = replace(CODEX, windows=(Window("WK", None, NOW + 40 * 60, blocked=True),))
        title, tooltip, _ = tray_reading([claude(.1, 1), codex], NOW)
        self.assertEqual(title, "2 out · back in 40m")
        self.assertEqual(tooltip.splitlines()[0], "Codex · WK · blocked · back in 40m")

    def test_anything_shown_as_nothing_left_is_out(self):
        self.assertIn("out", tray_reading([claude(.996, .4)], NOW)[0])
        self.assertEqual(tray_reading([claude(.99, .4)], NOW)[0], "5H 1%")

    def test_copilot_allowances_run_out_independently(self):
        row = Snapshot("copilot", "GitHub Copilot", (Window("MO", 1, NOW + HOUR, detail="Premium"),
                       Window("MO", .3, NOW + HOUR, detail="Chat")), measured_at=NOW)
        self.assertEqual(tray_reading([row], NOW)[0], "Copilot Premium out · Copilot Chat 70%")

    def test_beside_out_the_low_service_wins_then_the_roomiest(self):
        roomy = replace(CODEX, provider="grok", name="Grok", windows=(Window("WK", .05, NOW + HOUR),))
        self.assertEqual(tray_reading([claude(1, .4), CODEX, roomy], NOW)[0], "Claude out · Grok 95%")
        low = replace(CODEX, windows=(Window("5H", .9, NOW + HOUR),))
        self.assertEqual(tray_reading([claude(1, .4), low, roomy], NOW)[0], "Claude out · Codex low 10%")
        self.assertEqual([line.split(" · ")[0] for line in tray_reading([claude(1, .4), low, roomy], NOW)[1].splitlines()],
                         ["Claude Code", "Codex", "Grok"])

    def test_measured_cause_outranks_a_blanket_blocked_flag(self):
        row = Snapshot("opencode", "OpenCode Go", (Window("5H", 1, NOW + 20 * 60, blocked=True),
                       Window("MO", .3, NOW + 400 * HOUR, blocked=True)), measured_at=NOW)
        title, tooltip, _ = tray_reading([row], NOW)
        self.assertEqual(title, "OpenCode out · back in 20m")
        self.assertEqual(tooltip, "OpenCode Go · 5H · used up · back in 20m")

    def test_blanket_blocked_flags_promise_no_return_time(self):
        row = Snapshot("opencode", "OpenCode Go", (Window("5H", .4, NOW + 20 * 60, blocked=True),
                       Window("MO", .3, NOW + 400 * HOUR, blocked=True)), measured_at=NOW)
        title, tooltip, _ = tray_reading([row], NOW)
        self.assertEqual(title, "OpenCode out")
        self.assertEqual(tooltip, "OpenCode Go · blocked · return time unclear")

    def test_old_blanket_flag_is_dropped_once_its_likely_cause_resets(self):
        for used in (1, .98):
            row = Snapshot("opencode", "OpenCode Go", (Window("5H", used, NOW + 20 * 60, blocked=True),
                           Window("MO", .3, NOW + 400 * HOUR, blocked=True)), stale=True, measured_at=NOW)
            with self.subTest(used=used):
                self.assertEqual(tray_reading([row], NOW)[0].split(" · ")[0], "OpenCode out?")
                self.assertEqual(tray_reading([row], NOW + 30 * 60)[2], "unknown")

    def test_old_blanket_flag_with_no_reset_is_dropped_after_one_full_window(self):
        for used in (1, .98):
            row = Snapshot("opencode", "OpenCode Go", (Window("5H", used, None, 5 * HOUR, blocked=True),
                           Window("MO", .3, NOW + 400 * HOUR, blocked=True)), stale=True, measured_at=NOW)
            with self.subTest(used=used):
                self.assertEqual(tray_reading([row], NOW + 4 * HOUR)[0], "OpenCode out?")
                self.assertEqual(tray_reading([row], NOW + 6 * HOUR)[2], "unknown")

    def test_copilot_counts_as_one_service_and_is_not_its_own_alternative(self):
        both = Snapshot("copilot", "GitHub Copilot", (Window("MO", 1, NOW + HOUR, detail="Premium"),
                        Window("MO", 1, NOW + HOUR, detail="Chat")), measured_at=NOW)
        self.assertEqual(tray_reading([both], NOW)[0], "Copilot out · back in 1h 0m")
        chat = replace(both, windows=(both.windows[0], Window("MO", .02, NOW + HOUR, detail="Chat")))
        self.assertEqual(tray_reading([chat, CODEX], NOW)[0], "Copilot Premium out · Codex 60%")

    def test_long_tooltip_is_capped_and_keeps_the_named_service(self):
        spent = [Snapshot(f"p{i}", f"Service {i}", (Window("5H", 1, NOW + HOUR + i),), measured_at=NOW) for i in range(6)]
        title, tooltip, _ = tray_reading([*spent, CODEX], NOW)
        self.assertEqual(title, "6 out · Codex 60%")
        self.assertEqual(tooltip.splitlines()[2:], ["Codex · WK · 60% left", "4 more in the window"])

    def test_passed_reset_does_not_promise_a_return(self):
        title, tooltip, _ = tray_reading([claude(1, .4)], NOW + 101 * 60)
        self.assertEqual(title, "Claude out")
        self.assertIn("reset passed; awaiting reading", tooltip)

    def test_passed_reset_does_not_hide_another_services_return(self):
        codex = replace(CODEX, windows=(Window("5H", 1, NOW + 131 * 60, 5 * HOUR),))
        title, tooltip, _ = tray_reading([claude(1, .4), codex], NOW + 101 * 60)
        self.assertEqual(title, "2 out · back in 30m")
        self.assertEqual(tooltip.splitlines(), ["Codex · 5H · used up · back in 30m",
                                                "Claude Code · 5H · used up · reset passed; awaiting reading"])


class UnreadableNearLimit(unittest.TestCase):
    def test_failed_read_keeps_the_warning_until_that_window_resets(self):
        rows = [claude(.96, .4, stale=True, state="error"), CODEX]
        title, tooltip, level = tray_reading(rows, NOW)
        self.assertEqual((title, level), ("Claude 4%?", "critical"))
        self.assertIn("4% left · last read ", tooltip)
        self.assertEqual(tray_reading(rows, NOW + 101 * 60), ("WK 60%", "Codex · WK · 60% left", "normal"))

    def test_spent_then_unreadable_is_still_out(self):
        self.assertEqual(tray_reading([claude(1, .4, stale=True, state="rate_limited"), CODEX], NOW)[0::2],
                         ("Claude out? · Codex 60%", "critical"))

    def test_unpublished_reset_expires_after_one_full_window(self):
        row = Snapshot("claude", "Claude Code", (Window("5H", .96, None, 5 * HOUR),), stale=True, measured_at=NOW)
        self.assertEqual(tray_reading([row], NOW + 4 * HOUR)[2], "critical")
        self.assertEqual(tray_reading([row], NOW + 5 * HOUR)[2], "unknown")

    def test_old_warning_with_no_length_or_reset_still_expires(self):
        row = Snapshot("devpass", "DevPass", (Window("MO", .97),), stale=True, measured_at=NOW)
        title, tooltip, level = tray_reading([row], NOW + 30 * 24 * HOUR)
        self.assertEqual((title, level), ("DevPass 3%?", "critical"))
        self.assertRegex(tooltip, r"last read \d\d \w{3} ")
        self.assertRegex(tray_reading([row], NOW + 24 * HOUR)[1], r"last read \w{3} \d\d:")
        self.assertEqual(tray_reading([row], NOW + 32 * 24 * HOUR)[2], "unknown")

    def test_healthy_old_reading_never_makes_a_green_tray(self):
        self.assertEqual(tray_reading([claude(.1, .2, stale=True)], NOW)[2], "unknown")


class PublishedPercentages(unittest.TestCase):
    def claude_used(self, five, week):
        windows, _, _ = providers.parse("claude", {"five_hour": {"utilization": five}, "seven_day": {"utilization": week}})
        return [w.used for w in windows]

    def test_over_one_hundred_is_exhausted_not_missing(self):
        fixtures = (("claude", {"five_hour": {"utilization": 104}}),
                    ("openai", {"rate_limit": {"primary_window": {"used_percent": 104, "limit_window_seconds": 18000}}}),
                    ("copilot", {"quota_snapshots": {"premium_interactions": {"entitlement": 300, "remaining": -12, "percent_remaining": -4}}}),
                    ("copilot", {"quota_snapshots": {"premium_interactions": {"entitlement": 300, "remaining": -12}}}))
        for provider, data in fixtures:
            with self.subTest(provider=provider):
                window = providers.parse(provider, data)[0][0]
                self.assertEqual((window.used, window.reported_percent), (1, 104))

    def test_claude_one_percent_is_not_one_hundred(self):
        self.assertEqual(self.claude_used(1, 20), [.01, .2])
        self.assertEqual(self.claude_used(1, 0), [.01, 0])
        self.assertEqual(self.claude_used(1, .4), [1, .4])  # A visible fraction: 1 means all of it.

    def test_negative_claude_and_codex_usage_stays_unreadable(self):
        self.assertEqual(self.claude_used(-3, 20), [.2])
        self.assertEqual(providers.parse("openai", {"rate_limit": {"primary_window": {"used_percent": -1}}})[0], ())


if __name__ == "__main__":
    unittest.main()
