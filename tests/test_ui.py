"""Synthetic journal projection, bounded layouts and runner integration. No network or model calls."""
import dataclasses
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from lightkeeper.__main__ import Runner, configure_logging, live_screen_class, log, main, _terminate
from lightkeeper.github import GhError
from lightkeeper.journal import Journal
from lightkeeper.models import CICounts, Decision, Review, marker_line
from lightkeeper.ui.model import Alert, ItemRef, ItemRow, Runtime, Stats
from lightkeeper.ui.project import Observer, Projection, label
from tests.helpers import FakeGh, FakeReviewer, HEAD, make_settings, make_pr, make_run, PENDING_PROD

HAS_UI = all(importlib.util.find_spec(name) is not None for name in ("rich", "textual"))
FIXTURE = Path(__file__).parent / "fixtures/tui.jsonl"
NOW = datetime.fromisoformat("2026-10-10T10:00:00+00:00").timestamp()


class UTCDateTime(datetime):
    @classmethod
    def fromtimestamp(cls, timestamp, tz=timezone.utc):
        return super().fromtimestamp(timestamp, tz)


@patch("lightkeeper.ui.project.datetime", UTCDateTime)
def fixture_screen():
    p = Projection(log_path="state/run.log")
    for line in FIXTURE.read_text().splitlines():
        p.feed(json.loads(line))
    runtime = Runtime(phase="sleeping", phase_since=100, next_check_at=142, started_at=0,
                      login="reviewer", mode="live", model="opus", effort="medium",
                      repos=("example/widget",), last_check_at=100, last_check_ok=True,
                      alerts=(Alert("search_saturated", "warning", "search hit its result limit", 90),))
    return p.screen(runtime, NOW)


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("lightkeeper.ui.project.datetime", UTCDateTime))
        self.p = Projection()
        self.runtime = Runtime(repos=("example/widget",))
        self.rec = dict(at="2026-10-10T09:00:00Z", kind="pr", key=["example/widget", 1, "aaaaaaa"], policy="aaaaaa")

    def feed(self, event, **extra):
        self.p.feed({**self.rec, "event": event, **extra})

    def row(self):
        return self.p.screen(self.runtime, NOW).watching[0]

    def test_lost_clears_unknown_and_shows_history_without_rolling_back_head(self):
        self.feed("unknown", mode="live", action="approve")
        self.assertEqual(len(self.p.screen(self.runtime, NOW).unknown_items), 1)
        self.feed("seen", key=["example/widget", 1, "bbbbbbb"])
        self.feed("lost", source="observed", reason="write lost: GitHub never recorded it")
        screen = self.p.screen(self.runtime, NOW)
        self.assertEqual(screen.unknown_items, ())
        self.assertEqual(screen.watching[0].item.head, "bbbbbbb")
        lost = next(h for h in screen.history if h.state == "lost")
        self.assertEqual(lost.why, "write lost: GitHub never recorded it")
        self.assertEqual(dict(screen.stats.posted), {})

    def test_lost_does_not_reopen_a_closed_row(self):
        for event in ("unknown", "closed", "lost"):
            self.feed(event, source="observed", reason="write lost: GitHub never recorded it")
        screen = self.p.screen(self.runtime, NOW)
        self.assertEqual(screen.watching, ())
        self.assertEqual(screen.unknown_items, ())
        self.assertEqual(screen.history[0].state, "lost")

    def test_fixture_states_stats_history(self):
        s = fixture_screen()
        by = {r.item.number: r for r in s.watching}
        self.assertNotIn(6, by)
        self.assertEqual((by[1].state, by[1].needs_you), ("changes", "check the retry limit"))
        self.assertEqual(by[1].since, datetime.fromisoformat("2026-10-10T09:01:00+00:00").timestamp())
        self.assertEqual(by[2].state, "waiting")
        self.assertEqual(by[4].dry_run, True)
        self.assertEqual(dict(s.stats.posted), {"approve": 1, "request_changes": 1})
        self.assertEqual(dict(s.stats.dry_run), {"comment": 1})
        self.assertFalse(any(h.item.number == 3 for h in s.history))
        self.assertEqual(next(h.repeats for h in s.history if h.item.number == 1), 2)

    def test_startup_replay_matches_live_snapshot_with_one_publication(self):
        runtime = Runtime(repos=("example/widget",))
        live = Observer(Projection(), runtime, mono=lambda: 100, wall=lambda: NOW)
        batch = Observer(Projection(), runtime, mono=lambda: 100, wall=lambda: NOW)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'journal.jsonl'
            path.write_bytes(FIXTURE.read_bytes())
            expected = Journal(path, observer=live.feed).replay()
            journal = Journal(path)
            with patch.object(batch, 'publish', wraps=batch.publish) as publish:
                self.assertEqual(batch.replay(journal), expected)
                publish.assert_called_once_with()
                self.assertEqual(batch.snapshot, live.snapshot)
                journal.append(kind='pr', key=('example/widget', 9, 'new'), event='defer',
                               mode='dry-run', policy='rules', reason='pending checks')
                self.assertEqual(publish.call_count, 2)

    def test_head_notify_and_supersession(self):
        self.feed("nothing", reason="look")
        self.feed("notify", text="look here")
        self.feed("assessment", action="approve")
        self.assertEqual((self.row().state, self.row().needs_you), ("silent", "look here"))
        for event, extra in (("applied", {"action": "approve"}), ("satisfied", {}), ("ignore", {})):
            self.feed("notify", text="look here")
            self.feed(event, **extra)
            self.assertIsNone(self.row().needs_you)
        self.feed("notify", text="old head")
        self.rec["key"] = ["example/widget", 1, "bbbbbbb"]
        self.feed("seen")
        self.assertEqual((self.row().state, self.row().why, self.row().needs_you),
                         ("waiting", "new head; queued", None))
        self.feed("applied", key=["example/widget", 1, "aaaaaaa"], action="approve", source="observed")
        self.assertEqual(self.row().item.head, "bbbbbbb")
        self.feed("closed")
        self.assertFalse(self.p.screen(self.runtime, NOW).watching)

    def test_needs_you_alerts_derive_from_watching_and_sort_before_conditions(self):
        observer = Observer(self.p, self.runtime, mono=lambda: 100, wall=lambda: NOW)
        observer('condition', key='gh_identity', text='identity unavailable')
        system = observer.snapshot.alerts[0]
        observer.feed({**self.rec, 'event': 'nothing', 'reason': 'no readable patch'})
        self.assertEqual(observer.snapshot.alerts, (system,))
        observer.feed({**self.rec, 'event': 'notify', 'text': 'example/widget#1: inspect report.pdf'})
        row = observer.snapshot.watching[0]
        alert = observer.snapshot.alerts[0]
        self.assertEqual(alert, Alert(f'needs_you:{row.item.identity}', 'needs_you',
                         'widget#1 needs you: inspect report.pdf', row.needs_you_since, row.item.repo))
        self.assertEqual(observer.snapshot.alerts[1:], (system,))
        self.assertEqual(observer.runtime.alerts, (system,))
        observer.publish()
        self.assertEqual(observer.snapshot.alerts, (alert, system))
        observer.feed({**self.rec, 'key': ['example/widget', 2, 'bbbbbbb'],
                       'event': 'notify', 'text': 'inspect second item'})
        self.assertEqual([a.level for a in observer.snapshot.alerts], ['needs_you', 'needs_you', 'error'])
        self.assertEqual(len({a.key for a in observer.snapshot.alerts}), 3)
        hidden = self.p.screen(dataclasses.replace(self.runtime, repos=()), NOW)
        self.assertFalse(hidden.alerts)

    def test_needs_you_alert_clears_on_each_clearing_event(self):
        for event in ('satisfied', 'owner_approve', 'ignore', 'closed', 'applied', 'gate_gone'):
            with self.subTest(event=event):
                self.p = Projection()
                extra = dict(kind='deployment', key=['example/widget', 100, 1, 10]) if event == 'gate_gone' else {}
                self.feed('seen', **extra)
                self.feed('notify', text='inspect this', **extra)
                self.assertEqual(len(self.p.screen(self.runtime, NOW).alerts), 1)
                self.feed(event, action='approve', **extra)
                self.assertFalse(self.p.screen(self.runtime, NOW).alerts)
        self.p = Projection()
        self.feed('notify', text='inspect this')
        self.feed('seen', key=['example/widget', 1, 'new-head'])
        self.assertFalse(self.p.screen(self.runtime, NOW).alerts)

    def test_checks_wait_alert_clears_on_every_event_that_ends_the_wait(self):
        for event in ('assessment', 'applied', 'nothing', 'withheld', 'unclear',
                      'would_approve', 'would_request_changes', 'would_comment'):
            for tag, left in (('ci-wait', 0), ('', 1)):            # an alert with another cause stays
                with self.subTest(event=event, tag=tag):
                    self.p = Projection()
                    self.feed('notify', text='any wording', tag=tag)
                    self.feed(event, action='comment', reason='x')
                    self.assertEqual(len(self.p.screen(self.runtime, NOW).alerts), left)
        self.p = Projection()
        self.feed('notify', text='any wording', tag='ci-wait')
        self.feed('defer', reason='checks still running: unit')
        self.assertTrue(self.p.screen(self.runtime, NOW).alerts)

    def test_refused_approval_alert_stays_after_the_wait_ended(self):
        self.feed('notify', text='checks still running after 3 h', tag='ci-wait')
        self.feed('assessment', action='approve')
        self.feed('nothing', reason='approve refused by the floor')
        self.feed('notify', text='example/widget#1: the model wanted to approve despite x', tag='')
        self.feed('assessment', action='approve')
        self.assertEqual(self.row().needs_you, 'the model wanted to approve despite x')

    def test_dry_run_alert_names_the_item_once(self):
        self.feed('notify', text='[dry-run] example/widget#1: checks still running after 3 h', tag='ci-wait')
        self.assertEqual(self.p.screen(self.runtime, NOW).alerts[0].text,
                         'widget#1 needs you: checks still running after 3 h')

    def test_dismissed_alert_survives_the_ignore_of_the_same_tick(self):
        for event, left in (('ignore', 1), ('satisfied', 0), ('owner_approve', 0), ('closed', 0)):
            with self.subTest(event=event):
                self.p = Projection()
                self.feed('notify', text='your automated review was dismissed', tag='dismissed')
                self.feed('ignore', reason='automated review was dismissed on this head')
                self.feed(event, reason='x')
                self.assertEqual(len(self.p.screen(self.runtime, NOW).alerts), left)

    def test_since_repeats_rules_and_bounded_history(self):
        self.p = Projection(history_limit=2)
        self.feed("nothing", reason="look")
        since = self.row().since
        self.feed("nothing", reason="look", at="2026-10-10T09:05:00Z", policy="bbbbbb")
        self.assertEqual(self.row().since, since)
        self.feed("would_comment", reason="new", policy="cccccc")
        s = self.p.screen(self.runtime, NOW)
        self.assertEqual(len(s.history), 2)
        self.assertTrue(s.history[0].new_rules)
        self.assertEqual(s.history[1].repeats, 2)
        self.feed("error", reason="failed")
        self.assertEqual(len(self.p.screen(self.runtime, NOW).history), 2)

    def test_today_is_local_day_and_deduplicated(self):
        now = UTCDateTime.fromtimestamp(NOW)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        def stamp(local):
            return local.astimezone().isoformat()
        self.feed("applied", action="approve", at=stamp(midnight - timedelta(seconds=1)))
        self.feed("applied", action="comment", at=stamp(midnight))
        self.feed("applied", action="comment", at=stamp(now))
        self.feed("applied", action="request_changes", at=stamp(now), source="observed")
        self.feed("would_approve", at=stamp(now))
        s = self.p.screen(self.runtime, NOW)
        self.assertEqual(s.stats.posted, (("comment", 1),))
        self.assertEqual(s.stats.dry_run, (("approve", 1),))

    def test_gate_disappears_and_repo_labels(self):
        self.feed("seen", kind="deployment", key=["example/widget", 100, 1, 10], environment="staging")
        self.assertEqual(len(self.p.screen(self.runtime, NOW).watching), 1)
        self.feed("gate_gone", kind="deployment", key=["example/widget", 100, 1, 10])
        self.assertFalse(self.p.screen(self.runtime, NOW).watching)
        item = ItemRef("pr", "example/widget", 42)
        self.assertEqual(label(item, ("example/widget",)), "widget#42")
        self.assertEqual(label(item, ("example/widget", "other/widget")), "example/widget#42")

    def test_journal_observer_replay_and_append(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "journal.jsonl"
            path.write_text(FIXTURE.read_text())
            received = []
            j = Journal(path, observer=received.append)
            self.assertEqual(j.replay(), 13)
            j.append(kind="pr", key=["example/widget", 8, "abcdefa"], event="seen", mode="live", policy="abcdef")
            self.assertEqual(len(received), 14)

    def test_observer_snapshot_is_immutable_and_condition_lifecycle(self):
        observer = Observer(self.p, self.runtime, mono=lambda: 10, wall=lambda: NOW)
        old = observer.snapshot
        observer("condition", key="settings_error", text="invalid rules")
        self.assertFalse(old.alerts)
        self.assertEqual(observer.snapshot.alerts[0].since, 10)
        observer("condition", key="settings_error", text=None)
        self.assertFalse(observer.snapshot.alerts)
        observer("sleeping", seconds=60)
        self.assertEqual(observer.snapshot.runtime.next_check_at, 70)

    def test_conditions_are_alerts_only_without_runtime_copies(self):
        fields = {f.name for f in dataclasses.fields(Runtime)}
        self.assertFalse(fields & {"policy_error", "search_saturated", "last_error", "backoff", "policy_hash"})
        observer = Observer(self.p, self.runtime, mono=lambda: 10, wall=lambda: NOW)
        for key, level in (("search_saturated", "warning"), ("tick_failed", "error")):
            observer("condition", key=key, text="synthetic cause")
            self.assertEqual([(a.key, a.level, a.text) for a in observer.snapshot.alerts],
                             [(key, level, "synthetic cause")])
            observer("condition", key=key, text=None)
            self.assertFalse(observer.snapshot.alerts)
        observer("condition", key="reviewer_paused", text="quota", seconds=60)
        self.assertEqual(observer.snapshot.runtime.reviewer_paused_until, 70)
        observer("condition", key="reviewer_paused", text=None)
        self.assertEqual(observer.snapshot.runtime.reviewer_paused_until, 0)


@unittest.skipUnless(importlib.util.find_spec("rich"), "Rich is optional")
class RenderTests(unittest.TestCase):
    def test_needs_you_badge_styles_in_color_ascii_and_no_color(self):
        from rich.console import Console
        from lightkeeper.ui.rich_view import header_lines, stats_text
        screen = fixture_screen()
        for count in (0, 1):
            shown = dataclasses.replace(screen, watching=screen.watching if count else ())
            for ascii in (False, True):
                badge = f"{'#' if ascii else '◆'} {count} needs you"
                for no_color in (False, True):
                    console = Console(file=io.StringIO(), force_terminal=True, color_system='standard',
                                      no_color=no_color, width=200)
                    styled = stats_text(shown, ascii)
                    style = styled.get_style_at_offset(console, styled.plain.index(badge))
                    self.assertEqual(bool(style.reverse), bool(count))
                    self.assertEqual(bool(style.bold), bool(count))
                    self.assertEqual(bool(style.dim), not bool(count))
                    self.assertEqual(style.color.name, 'yellow')
                    console.print(header_lines(shown, 100, 200, ascii))
                    output = console.file.getvalue()
                    self.assertIn(badge, output)
                    if count:
                        self.assertIn('1;7' if no_color else '1;7;33', output)

    def test_needs_you_row_and_plain_alert_keep_history_verdict(self):
        from lightkeeper.ui.model import HistoryRow
        from lightkeeper.ui.rich_view import row_data
        screen = fixture_screen()
        self.assertNotIn('Enter opens it', screen.alerts[0].text)   # plain output has no keys
        row =dataclasses.replace(screen.watching[0], state='silent')
        history = HistoryRow(row.item, 'silent', 'no patch', NOW)
        screen = dataclasses.replace(screen, watching=(row,), history=(history,))
        for ascii in (False, True):
            widths, cells = row_data(screen, screen.watching, 100, 100, ascii)
            state = next(cell for cell in cells[0] if cell.plain == 'needs you')
            self.assertEqual(state.style, 'bold yellow')
            self.assertGreaterEqual(widths[cells[0].index(state)], len('needs you'))
            _, historical = row_data(screen, screen.history, 100, 100, ascii, True)
            self.assertIn('silent', [cell.plain for cell in historical[0]])

    def test_github_identity_header(self):
        screen = fixture_screen()
        for actual, expected in (("me", "gh me ✓"), ("other", "gh ✗ other"), (None, "gh …")):
            runtime = dataclasses.replace(screen.runtime, login="me", gh_login=actual, gh_confirmed=True if actual else None)
            shown = dataclasses.replace(screen, runtime=runtime)
            self.assertIn(expected, self.header_text(shown, width=140))
        runtime = dataclasses.replace(screen.runtime, login="me", gh_login="me", gh_confirmed=True)
        self.assertIn("gh me ok", self.header_text(dataclasses.replace(screen, runtime=runtime), ascii=True))

    def header_text(self, screen, width=100, ascii=False, mono=100):
        from rich.console import Console
        from lightkeeper.ui.rich_view import header_lines
        console = Console(width=width, record=True, file=io.StringIO(), color_system=None)
        console.print(header_lines(screen, mono, width, ascii))
        return console.export_text()

    def test_one_map_replaces_only_the_screens_own_symbols(self):
        from rich.text import Text
        from lightkeeper.ui.rich_view import fit, footer_text, symbols
        self.assertEqual(symbols("↑↓ move · … ×2 •", True), "Up/Down move | ... x2 -")
        self.assertEqual(symbols("↑↓ move · … ×2 •"), "↑↓ move · … ×2 •")
        for width, expected in ((9, "long text"), (8, "long ..."), (2, ".."), (0, "")):
            self.assertEqual(fit(Text("long text"), width, True).plain, expected)
        self.assertEqual(fit(Text("long text"), 8).plain, "long te…")
        footer = footer_text(1, "↑↓ move · q quit", "user wrote · and …", True).plain
        self.assertIn("user wrote · and …", footer)
        self.assertTrue(footer.replace("user wrote · and …", "").isascii())

    def test_ascii_header_at_every_phase_and_width(self):
        screen = fixture_screen()
        item = ItemRef("pr", "example/" + "long" * 20, 123456)
        for fields in (dict(phase="reviewing", current_item=item), dict(phase="finishing", current_item=item),
                       dict(phase="checking", phase_reason="new push"), dict(phase="sleeping")):
            shown = dataclasses.replace(screen, runtime=dataclasses.replace(screen.runtime, **fields))
            for width in (30, 60, 100, 160):
                output = self.header_text(shown, width, ascii=True)
                self.assertTrue(output.isascii(), output)
                self.assertTrue(all(len(line) <= width for line in output.splitlines()))

    def test_all_glyphs_are_one_cell(self):
        from rich.cells import cell_len
        from lightkeeper.ui.rich_view import STATES, SPINNER
        for g in [*(s[0] for s in STATES.values()), *(s[1] for s in STATES.values()), *SPINNER, "◆", "▲"]:
            self.assertEqual(cell_len(g), 1, g)

    def test_ci_counts_author_width_and_glyphs(self):
        from lightkeeper.ui.model import HistoryRow
        from lightkeeper.ui.rich_view import ci_text, row_data
        item = ItemRef("pr", "example/widget", 42, "abcdefa", "A sample change", author="contributor-long-name")
        rows = (ItemRow(item, "waiting", "checks running", NOW, ci=CICounts(14, 12, 1, 1)),
                ItemRow(dataclasses.replace(item, number=43, author="writer"), "waiting", "draft", NOW, ci=CICounts()),
                ItemRow(dataclasses.replace(item, number=44, author="writer"), "waiting", "draft", NOW,
                        ci=CICounts(4, 1, 1, 1, 1)))
        screen = dataclasses.replace(fixture_screen(), watching=rows,
                                     history=(HistoryRow(item, "approved", "", NOW),))
        for width in (100, 160):
            for ascii in (False, True):
                widths, cells = row_data(screen, rows, 100, width, ascii)
                self.assertEqual(widths[3], 14)                     # a long author is cut, never the CI counts
                self.assertEqual([row[-2].plain for row in cells],
                                 ["+12 o1 x1", "-", "+1 o1 x1 -1"] if ascii else ["✓12 ○1 ✗1", "–", "✓1 ○1 ✗1 –1"])
                _, historical = row_data(screen, screen.history, 100, width, ascii, True)
                self.assertEqual(item.author in [cell.plain for cell in historical[0]], width >= 140)
                if ascii:
                    self.assertTrue(all(cell.plain.isascii() for row in (*cells, *historical) for cell in row))
        styled = ci_text(CICounts(3, 1, 1, 1))
        self.assertEqual({span.style for span in styled.spans}, {"green", "yellow", "red"})
        self.assertEqual(ci_text(None).plain, "?")

    def test_wake_phase_and_author_controls_are_literal(self):
        from lightkeeper.ui.rich_view import row_data
        screen = fixture_screen()
        row = ItemRow(ItemRef("pr", "example/widget", 42, author="writer\x1b[2J"), "waiting", "draft", NOW)
        screen = dataclasses.replace(screen, runtime=dataclasses.replace(
            screen.runtime, phase="checking", phase_reason="new push on example/widget#42"))
        self.assertIn("checking now (new push on example/widget#42)", self.header_text(screen))
        _, cells = row_data(screen, (row,), 100, 100)
        self.assertIn("writer", [cell.plain for cell in cells[0]])

    def test_needs_you_badge_survives_long_statistics(self):
        screen = fixture_screen()
        rows = tuple(ItemRow(ItemRef("pr", "example/widget", n), "waiting", "wait", NOW, f"priority {n}")
                     for n in (25, 28, 29))
        screen = dataclasses.replace(screen, watching=screen.watching + rows, stats=Stats(
            dry_run=(("approve", 100), ("request_changes", 100), ("comment", 100))))
        for width in (100, 160):
            for ascii in (False, True):
                second = self.header_text(screen, width, ascii).splitlines()[1]
                self.assertIn("# 4 needs you" if ascii else "◆ 4 needs you", second)

    def test_ascii_overdue_and_long_label_keep_the_number(self):
        from lightkeeper.ui.rich_view import row_data
        s = fixture_screen()
        row = ItemRow(ItemRef("pr", "example/" + "long" * 20, 123456), "waiting", "wait", NOW, "look")
        self.assertIn("overdue", self.header_text(s, ascii=True, mono=200))
        widths, cells = row_data(s, (row,), 100, 100, True)
        label_cell = cells[0][2]
        self.assertTrue(label_cell.plain.endswith("...#123456"))
        self.assertLessEqual(label_cell.cell_len, widths[2])
        self.assertTrue(label_cell.plain.isascii())

    def test_last_check_clock_is_stable_between_frames(self):
        screen = dataclasses.replace(fixture_screen(), mono_at=100)
        first = self.header_text(screen, width=160, mono=100)
        later = self.header_text(screen, width=160, mono=130)
        self.assertEqual(first.split("last check ")[1].splitlines()[0],
                         later.split("last check ")[1].splitlines()[0])

    def test_exit_summary(self):
        from rich.console import Console
        from lightkeeper.ui.rich_view import print_summary
        console = Console(width=100, file=io.StringIO(), record=True)
        print_summary(fixture_screen(), console)
        output = console.export_text()
        self.assertIn("lightkeeper stopped", output)
        self.assertIn("needs you: widget#1", output)
        self.assertIn("alerts: widget#1 needs you:", output)
        self.assertIn("search hit its result limit", output)
        narrow = Console(width=30, file=io.StringIO(), record=True)
        print_summary(fixture_screen(), narrow, ascii=True)
        output = narrow.export_text()
        self.assertIn("...", output)
        self.assertTrue(output.isascii(), output)


@unittest.skipUnless(HAS_UI, "optional UI dependencies are not installed")
class OverviewTests(unittest.IsolatedAsyncioTestCase):
    """What the Textual app draws, line by line, after every cut Rich and Textual make."""

    def app(self, screen, ascii=False):
        import threading
        from lightkeeper.commands import CommandInbox
        from lightkeeper.ui.textual_app import TextualApp
        observer = Observer(Projection(), screen.runtime)
        observer.snapshot = screen
        worker = Mock(runner=Mock(cancelled=False, commands=CommandInbox(threading.Event())),
                      poll_join=Mock(return_value=False))
        app = TextualApp(observer, worker, opener=Mock(), clock=lambda: 100, mono=lambda: 100)
        app.ascii = ascii
        return app

    def drawn(self, app):
        from textual.widgets import DataTable, Static
        # Textual's own decorations (borders, the arrow of a select) are not the tool's text.
        return "\n".join(widget.render_line(y).text for widget in app.screen.walk_children()
                         if isinstance(widget, (Static, DataTable)) and "arrow" not in widget.classes
                         for y in range(widget.size.height))

    async def test_rows_stay_inside_the_width_in_priority_order_and_literal(self):
        from rich.cells import cell_len
        base = fixture_screen()
        extra = tuple(ItemRow(ItemRef("pr", "example/widget", n, author="contributor-long-name"), "waiting",
                              "reason " * 20, NOW - n, f"priority {n}" if n in (25, 28) else None)
                      for n in range(20, 50))
        screen = dataclasses.replace(base, watching=base.watching + extra)
        for width in (100, 160):
            app = self.app(screen)
            async with app.run_test(size=(width, 60)) as pilot:
                await pilot.pause()
                output = self.drawn(app)
                self.assertTrue(all(cell_len(line) <= width for line in output.splitlines()))
                for expected in ("◆", "check the retry limit", "priority 25", "priority 28", "contributor-l…",
                                 "▲ search hit its result limit", "[bold red]x[/]"):
                    self.assertIn(expected, output)
                self.assertNotIn("\x1b", output)
                self.assertNotIn("[2J", output)
                watching = [row for section, row in app.rows if section == "watching"]
                self.assertEqual([bool(row.needs_you) for row in watching[:4]], [True, True, True, False])
                alerts = [app.alert_text(row, screen, 100) for section, row in app.rows if section == "alerts"]
                self.assertEqual(alerts[0].style, "bold yellow")

    async def test_ascii_mode_draws_only_ascii_on_every_screen(self):
        from lightkeeper.engines.base import Identity
        from lightkeeper.settings import load_settings, settings_digest
        from lightkeeper.ui.detail import ConfirmOwnerApprove, ConfirmReopen, PRDetail
        from lightkeeper.ui.editor import Editor
        from lightkeeper.ui.menu import Menu, ScreenForm
        from lightkeeper.ui.repos import Confirm, RepoForm
        screen = fixture_screen()
        long = dataclasses.replace(screen.watching[0], why="reason " * 40, needs_you=None, item=dataclasses.replace(
            screen.watching[0].item, number=90, author="contributor-long-name", title="title " * 40))
        repeated = dataclasses.replace(screen.history[0], why="", repeats=3)
        cut = dataclasses.replace(screen.history[0], why="verdict " * 40)
        alert = Alert("unknown_write", "error", "write uncertain " * 20, 90, fix_command="fake fix")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "settings.toml").write_text('[identity]\nlogin="reviewer"\n[repos."example/widget"]\n')
            (root / "rules.md").write_text("Synthetic rules\n")
            runtime = dataclasses.replace(screen.runtime, config_dir=str(root), gh_login="reviewer", gh_confirmed=True,
                                          engine_identity=Identity(False, account="me", detail="expired"),
                                          update_version="99.0.0")
            screen = dataclasses.replace(screen, runtime=runtime, watching=(*screen.watching, long),
                                         history=(repeated, cut, *screen.history), alerts=(alert, *screen.alerts),
                                         unknown_items=(long.item,))
            for width in (45, 160):
                app = self.app(screen, ascii=True)
                async with app.run_test(size=(width, 60)) as pilot:
                    async def check(name):
                        await app.workers.wait_for_complete()
                        await pilot.pause()
                        output = self.drawn(app)
                        stray = sorted({c for c in output if not c.isascii()})
                        self.assertEqual(stray, [], f"{name} at {width}: {output}")
                        return output
                    output = await check("overview")
                    self.assertIn("...", output)
                    if width >= 100:
                        self.assertIn("(x3)", output)
                    self.assertIn("Up/Down move | Tab section", " ".join(output.split()))
                    app.refresh_timed_cells(screen, 130)
                    await check("timed cells")
                    await pilot.press("enter", "question_mark")
                    await check("expanded alert and help")
                    for key in ("2", "3"):
                        await pilot.press(key)
                        await check(f"screen {key}")
                    await pilot.press("1")
                    settings, digest = load_settings(root), settings_digest(root)
                    item = screen.watching[0].item
                    for view in (PRDetail(screen.watching[0]), Menu(), ScreenForm(settings, digest),
                                 RepoForm(settings, digest, "example/widget"), Confirm("Confirm?"),
                                 ConfirmReopen(item, Mock()), ConfirmOwnerApprove(item, runtime, "comment", "", "", Mock()),
                                 Editor(root / "rules.md", b"", "", Mock(), root)):
                        await app.push_screen(view)
                        if isinstance(view, PRDetail):
                            view.action_prompt()
                        await check(type(view).__name__)
                        app.pop_screen()

    async def test_ascii_mode_keeps_user_content(self):
        screen = fixture_screen()
        content = "naïve · a…b ×2 ↑"
        row = dataclasses.replace(screen.watching[0], why=content, needs_you=content,
                                  item=dataclasses.replace(screen.watching[0].item, title=content))
        screen = dataclasses.replace(screen, watching=(row,), alerts=(Alert("x", "warning", content, 90),), history=())
        app = self.app(screen, ascii=True)
        async with app.run_test(size=(160, 50)) as pilot:
            await pilot.pause()
            output = self.drawn(app)
            self.assertIn(content, output)
            self.assertTrue(output.replace(content, "").isascii())
            await pilot.press("n", "enter")
            await pilot.pause()
            output = self.drawn(app)
            self.assertIn(f"#{row.item.number} | {content}", output)
            self.assertTrue(output.replace(content, "").isascii())


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        from tests.helpers import isolate_cli
        isolate_cli(self, self.temp.name)
        self.journal = Journal(Path(self.temp.name) / "journal.jsonl")
        self.gh = FakeGh()
        self.gh.pr_snapshots[("org/repo", 7)] = [make_pr()]
        self.notifier = Mock()

    def runner(self, decisions, observer=None):
        return Runner(make_settings(), self.gh, self.journal, FakeReviewer(decisions), notifier=self.notifier,
                      observer=observer, live_lock_held=True)

    def test_dedupe_policy_change_and_block_warning(self):
        d = Decision("nothing", "same verdict", "ai", notify="look at this")
        r = self.runner([d, d, dataclasses.replace(d, outcome="comment", summary="Please check", why="Not approving yet: CI is pending.")])
        r.tick()
        r.refresh_settings(make_settings(rules="changed rules"))
        r.tick()
        self.assertEqual(self.notifier.call_count, 1)
        r.refresh_settings(make_settings(rules="different rules"))
        r.tick()
        self.assertEqual(self.notifier.call_count, 2)
        old = Review("me", "CHANGES_REQUESTED", "0" * 40, marker_line("opus", "abcdef", "0" * 40))
        self.gh.pr_snapshots[("org/repo", 8)] = [make_pr(number=8, reviews=(old,))]
        r.reviewer = FakeReviewer([d])
        r.process_pr("org/repo", 8)
        self.assertEqual(self.notifier.call_count, 3)
        self.assertIn("still blocks", self.notifier.call_args.args[1])
        self.assertTrue(self.journal.was_notified(("org/repo", 8, HEAD), "block-active"))

    def test_observer_phase_order_and_conditions(self):
        events = []
        r = self.runner([Decision("approve", "ok", "ai")], lambda event, **kw: events.append((event, kw)))
        r.tick()
        phases = [kw["phase"] for event, kw in events if event == "phase"]
        self.assertEqual(phases, ["checking", "checking", "reviewing", "checking", "writing"])
        self.assertEqual(events[-1][0], "tick_done")
        self.assertTrue(events[-1][1]["ok"])
        self.gh.search_review_requests = Mock(side_effect=GhError([], 1, "HTTP 429 rate limited"))
        r.tick()
        self.assertTrue(any(kw.get("key") == "tick_failed" and kw.get("text") for _, kw in events))
        r.sleeping(120, "backoff")
        self.assertEqual(events[-1], ("sleeping", {"seconds": 120, "phase": "backoff"}))

    def test_interrupted_posts_are_unknown(self):
        for exc in (KeyboardInterrupt(), SystemExit(143)):
            with self.subTest(exc=type(exc)):
                key = ("org/repo", 7, HEAD)
                self.journal = Journal(Path(self.temp.name) / (type(exc).__name__ + ".jsonl"))
                self.gh.fail_write = exc
                r = self.runner([Decision("approve", "ok", "ai")])
                with self.assertRaises(type(exc)):
                    r.tick()
                self.assertTrue(self.journal.is_unknown(key))
        self.gh.pr_snapshots.clear()
        run = make_run()
        self.gh.runs = [run]
        self.gh.pending[(run.repo, run.run_id)] = [PENDING_PROD]
        r = self.runner([Decision("approve", "ok", "ai")])
        with self.assertRaises(SystemExit):
            r.process_run(run.repo, run.run_id)
        self.assertTrue(self.journal.is_unknown((run.repo, run.run_id, run.attempt, PENDING_PROD.env_id)))

    def test_pending_gate_disappearance(self):
        self.gh.pr_snapshots.clear()
        run = make_run()
        self.gh.runs = [run]
        self.gh.notifications = [(run.repo, run.run_id, "updated")]
        self.gh.pending[(run.repo, run.run_id)] = [PENDING_PROD]
        p = Projection()
        self.journal.observer = p.feed
        r = self.runner([Decision("ignore", "manual", "ai")])
        r.tick()
        screen = p.screen(Runtime(repos=(run.repo,)), NOW)
        self.assertEqual(len(screen.watching), 1)
        self.assertEqual(screen.watching[0].needs_you, "left to you: manual")    # a gate the model leaves needs the owner
        self.assertEqual(len(screen.alerts), 1)
        r.tick()                                                                 # settled: no second notification
        self.assertEqual(self.notifier.call_count, 1)
        self.gh.pending[(run.repo, run.run_id)] = []
        r.tick()
        screen = p.screen(Runtime(repos=(run.repo,)), NOW)
        self.assertFalse(screen.watching)
        self.assertFalse(screen.alerts)

    def test_gate_can_reappear_at_same_attempt(self):
        self.gh.pr_snapshots.clear()
        run = make_run()
        self.gh.runs = [run]
        self.gh.pending[(run.repo, run.run_id)] = [PENDING_PROD]
        p = Projection()
        self.journal.observer = p.feed
        r = self.runner([Decision("ignore", "manual", "ai")])
        r.process_run(run.repo, run.run_id)
        self.gh.pending[(run.repo, run.run_id)] = []
        r.process_run(run.repo, run.run_id)
        self.gh.pending[(run.repo, run.run_id)] = [PENDING_PROD]
        r.process_run(run.repo, run.run_id)
        self.assertEqual(len(p.screen(Runtime(repos=(run.repo,)), NOW).watching), 1)
        self.assertTrue(self.journal.pending_gates())

    def test_approval_note_reaches_history(self):
        p = Projection()
        self.journal.observer = p.feed
        self.runner([Decision("approve", "safe", "ai", summary="Please adjust the description.")]).tick()
        s = p.screen(Runtime(repos=("org/repo",)), NOW)
        self.assertEqual(s.history[0].why, "Please adjust the description.")

    def test_child_stdin_is_devnull_and_log_rotation_stays_private(self):
        from lightkeeper.__main__ import macos_notify, _logger
        from lightkeeper.github import Gh
        child = Mock(return_value=subprocess.CompletedProcess([], 0, "ok", ""))
        self.assertEqual(Gh(runner=child).run(["version"]), "ok")
        self.assertEqual(child.call_args.kwargs["stdin"], subprocess.DEVNULL)
        with patch("lightkeeper.__main__.subprocess.run", child), patch("sys.platform", "darwin"):
            macos_notify("title", "text")
        self.assertEqual(child.call_args.args[0][0], "osascript")
        self.assertEqual(child.call_args.kwargs["stdin"], subprocess.DEVNULL)
        configure_logging(Path(self.temp.name))
        handler = _logger.handlers[0]
        self.assertEqual((handler.maxBytes, handler.backupCount), (5 * 1024 * 1024, 3))
        log("before rollover")
        handler.doRollover()
        log("after rollover")
        self.assertEqual((Path(self.temp.name) / "run.log.1").stat().st_mode & 0o777, 0o600)
        self.assertEqual((Path(self.temp.name) / "run.log").stat().st_mode & 0o777, 0o600)

    def test_plain_mode_and_signal(self):
        stdout = Mock()
        stdout.isatty.return_value = False
        self.assertIsNone(live_screen_class(stdout=stdout))
        stdout.isatty.return_value = True
        self.assertIsNone(live_screen_class(True, stdout))
        with patch.dict(os.environ, TERM="dumb"):
            self.assertIsNone(live_screen_class(stdout=stdout))
        with patch.dict(os.environ, TERM="xterm"), patch.dict("sys.modules", {"lightkeeper.ui.textual_app": None}):
            self.assertIsNone(live_screen_class(stdout=stdout))
        with self.assertRaises(SystemExit) as ctx:
            _terminate(signal.SIGTERM, None)
        self.assertEqual(ctx.exception.code, 143)

    def test_once_status_plain_and_private_log(self):
        path = Path(self.temp.name)
        with patch("lightkeeper.__main__.load_settings", return_value=make_settings()), \
             patch("lightkeeper.__main__.Gh", return_value=self.gh), \
             patch("lightkeeper.__main__.ClaudeReviewer", return_value=FakeReviewer([Decision("approve", "ok", "ai")])), \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(main(["--once", "--plain", "--config-dir", str(path / "config"), "--state-dir", str(path)]), 0)
            self.assertIn("would post approve", output.getvalue())
            self.assertFalse(self.gh.writes)
            self.assertEqual(main(["--status", "--config-dir", str(path / "config"), "--state-dir", str(path)]), 0)
        self.assertEqual((path / "run.log").stat().st_mode & 0o777, 0o600)
        configure_logging(path, plain=False)
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            log("file only")
            self.assertEqual(output.getvalue(), "")
        self.assertIn("file only", (path / "run.log").read_text())
        configure_logging(path, plain=True)


class RealJournalRegressions(unittest.TestCase):
    """Journal event shapes with missing or historical metadata."""

    def feed(self, *records):
        projection = Projection()
        for i, (event, extra) in enumerate(records):
            projection.feed({"kind": "pr", "key": ["org/widget", 1, "a" * 40], "event": event,
                             "at": f"2026-10-10T10:{i:02d}:00Z", "policy": extra.pop("policy", "p1"), **extra})
        return projection.screen(Runtime(repos=("org/widget",)), 1_791_626_400)

    def test_block_survives_a_silent_reevaluation(self):
        screen = self.feed(("seen", {}), ("applied", {"action": "request_changes", "reason": "secret"}),
                           ("nothing", {"reason": "my block still applies", "policy": "p2"}))
        self.assertEqual(screen.watching[0].state, "changes")
        self.assertEqual([h.state for h in screen.history], ["silent", "changes"])   # not a second posted block

    def test_needs_you_drops_the_repeated_item_name(self):
        screen = self.feed(("seen", {}), ("notify", {"text": "org/widget#1: look at the retry limit"}))
        self.assertEqual(screen.watching[0].needs_you, "look at the retry limit")

    def test_closing_is_never_marked_new_rules(self):
        screen = self.feed(("seen", {}), ("nothing", {"reason": "x"}), ("closed", {"reason": "pull request is merged", "policy": "p2"}))
        self.assertFalse(screen.history[0].new_rules)


class DocumentTests(unittest.TestCase):
    def text(self, name):
        return " ".join((Path(__file__).resolve().parents[1] / name).read_text(encoding="utf-8").split())

    def test_documents_match_the_current_behaviour(self):
        readme = self.text("README.md")
        self.assertNotIn("a file whose patch GitHub omitted", readme)
        self.assertNotIn("An empty file (identified by", readme)
        self.assertIn("Three 403/404 answers in a row", readme)
        self.assertIn("The screen writes configuration only through `save_settings` and the validated editors; "
                      "only the Runner writes state.", self.text("AGENTS.md"))
        design = self.text("docs/design.md")
        self.assertNotIn("Status: 0.1.0", design)
        self.assertIn("## What the tool is for", design)
        self.assertNotIn("Legacy answer schema", design)
        self.assertIn("readers of both marker forms remain supported", design)
        self.assertIn("In `CHANGELOG.md`, rename `[Unreleased]`", self.text("docs/release.md"))
        backlog = self.text("docs/backlog.md")
        for expected in ("## Soon Nothing open. ## Later Nothing open. ## Closed without a change",
                         "## Known limits (accepted)"):
            self.assertIn(expected, backlog)

    def test_decisions_are_newest_first_and_mark_superseded_entries(self):
        import re
        text = (Path(__file__).resolve().parents[1] / "docs/decisions.md").read_text(encoding="utf-8")
        dates = re.findall(r"^- (\d{4}-\d{2}-\d{2}) · ", text, re.MULTILINE)
        self.assertEqual(dates, sorted(dates, reverse=True))
        entries = re.split(r"^- ", text, flags=re.MULTILINE)[1:]
        marked = {title: next((e for e in entries if title in e), "").rstrip().endswith(f"{date})")
                  for title, date in (("A removed file is visible", "2026-11-25"), ("empty blob is visible", "2026-11-25"),
                                      ("Wait for required checks only", "2026-11-17"),
                                      ("The model gets no tools", "2026-11-11"))}
        self.assertTrue(all(marked.values()), marked)
