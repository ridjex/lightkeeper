"""Watching with many rows: order, the fold of old approvals, and a screen that stays put on refresh."""
from dataclasses import replace
import importlib.util
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from lightkeeper import __main__ as cli
from lightkeeper.commands import CommandInbox
from lightkeeper.ui.model import ItemRef, ItemRow, Runtime
from lightkeeper.ui.project import Observer, Projection
from tests.test_ui import NOW, fixture_screen

HAS_UI = all(importlib.util.find_spec(name) is not None for name in ("rich", "textual"))
if HAS_UI:
    from textual.widgets import DataTable
    from lightkeeper.ui.textual_app import TextualApp

HOUR = 3600


def row(number, state="waiting", hours=0.0, **fields):
    return ItemRow(ItemRef("pr", "example/widget", number, f"{number:07x}", title=f"Change {number}", author="sam"),
                   state, f"reason {number}", NOW - hours * HOUR, **fields)


def many_rows():
    """45 rows in no useful order: 31 old approvals, 4 fresh ones, 7 unfinished, 2 for the owner, 1 in review."""
    return (*(row(100 + n, "approved", 30 + n * 24) for n in range(31)),
            *(row(200 + n, "approved", 1 + n) for n in range(4)),
            *(row(300 + n, state, 2 + n) for n, state in enumerate(
                ("waiting", "comment", "changes", "waiting", "error", "silent", "waiting"))),
            row(400, "approved", 90, needs_you="dismissed"), row(401, "waiting", 3, needs_you="look here"),
            row(500, "reviewing", 5))


ON_TOP = [401, 400, 500, 300, 301, 302, 303, 304, 305, 306]  # for the owner, in review, unfinished
FRESH = [200, 201, 202, 203]
OLD = list(range(100, 131))
SUMMARY = "31 approved, waiting for merge · oldest 750h · f shows them"


def screen_with(watching):
    base = fixture_screen()
    return replace(base, watching=tuple(watching), mono_at=100, runtime=replace(
        base.runtime, gh_login=base.runtime.login, gh_confirmed=True, repos=("example/widget",)))


def make_app(watching, **fields):
    screen = replace(screen_with(watching), **fields)
    observer = Observer(Projection(), screen.runtime)
    observer.snapshot = screen
    worker = Mock(runner=Mock(cancelled=False, commands=CommandInbox(threading.Event())),
                  poll_join=Mock(return_value=False))
    return TextualApp(observer, worker, opener=Mock(), clock=lambda: 100, mono=lambda: 100)


def numbers(app):
    """The item numbers Watching shows, top to bottom; the summary row is None."""
    return [getattr(getattr(shown, "item", None), "number", None)
            for section, shown in app.rows if section == "watching"]


def select(app, section, number):
    app.cursor = next(i for i, (name, shown) in enumerate(app.rows) if name == section
                      and getattr(getattr(shown, "item", None), "number", None) == number)
    app.show_selection()


def drawn(table):
    return [table.render_line(y).text.rstrip() for y in range(table.size.height)]


class OrderTests(unittest.TestCase):
    def test_projection_order(self):
        projection = Projection()

        def feed(number, at, event, **extra):
            projection.feed(dict(kind="pr", key=["org/repo", number, "a" * 7], policy="p", event=event,
                                 at=f"2026-10-10T{at}:00Z", **extra))
        feed(1, "08:00", "applied", action="approve")
        feed(2, "09:00", "applied", action="approve")
        feed(3, "07:00", "defer", reason="checks running")
        feed(4, "07:30", "would_approve")
        feed(5, "06:00", "applied", action="comment")
        feed(6, "05:00", "nothing", reason="look")
        feed(6, "05:01", "notify", text="look here")
        feed(7, "04:00", "applied", action="approve")
        runtime = Runtime(repos=("org/repo",), phase="reviewing", current_item=ItemRef("pr", "org/repo", 7))
        self.assertEqual([r.item.number for r in projection.screen(runtime, NOW).watching], [6, 7, 4, 3, 5, 2, 1])


@unittest.skipUnless(HAS_UI, "optional UI dependencies are not installed")
class FoldTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_rows_and_summary_at_both_sizes(self):
        for size in ((120, 40), (200, 60)):
            app = make_app(many_rows())
            app.ascii = False
            async with app.run_test(size=size) as pilot:
                await pilot.pause(.3)
                self.assertEqual(numbers(app), [*ON_TOP, *FRESH, None])
                self.assertEqual(app.query_one("#watching-heading").content.plain, " WATCHING 45")
                self.assertEqual(len(app.snapshot.watching), 45)
                lines = drawn(app.query_one("#watching"))
                self.assertEqual(lines[14].strip(), f"✓  {SUMMARY}")
                self.assertEqual(app.overview.scroll_y, 0)  # the header stays on screen

    async def test_fold_key_and_enter_toggle_and_keep_the_place(self):
        app = make_app(many_rows())
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("f")
            self.assertEqual(numbers(app), [*ON_TOP, *FRESH, *OLD])
            select(app, "watching", 120)
            await pilot.press("f")
            self.assertEqual(numbers(app), [*ON_TOP, *FRESH, None])
            self.assertEqual(app.cursor, len(app.snapshot.alerts) + 14)  # on the summary that now stands for it
            await pilot.press("o", "t", "c")
            await app.workers.wait_for_complete()
            app.opener.assert_not_called()
            await pilot.press("enter")
            self.assertIs(app.screen, app.overview)
            self.assertEqual(numbers(app), [*ON_TOP, *FRESH, *OLD])
            self.assertEqual(app.selected[1].item.number, 100)
            self.assertIn("f fold", app.query_one("#footer").content.plain)
            await pilot.press("question_mark")
            self.assertIn("f folds or shows approvals older than 24 h", app.query_one("#footer").content.plain)

    async def test_only_old_settled_approvals_fold(self):
        gate = replace(row(9, "approved", 40), item=ItemRef("deployment", "example/widget", 9, "1", environment="prod",
                                                            environment_id=3))
        rows = (row(1, "approved", 24), row(2, "approved", 24.01), row(3, "approved", 40, dry_run=True),
                row(4, "comment", 40), row(5, "approved", 40, repo_dry=True), gate)
        app = make_app(rows)
        async with app.run_test(size=(120, 40)):
            self.assertEqual(numbers(app), [3, 4, 1, 9, None])
            # A folded row that starts to need the owner leaves the fold.
            app.observer.snapshot = screen_with((rows[0], replace(rows[1], needs_you="look"), *rows[2:]))
            app.refresh_snapshot()
            self.assertEqual(numbers(app), [2, 3, 4, 1, 9, None])

    async def test_summary_is_readable_in_ascii_and_narrow(self):
        app = make_app(many_rows())
        app.ascii = True
        async with app.run_test(size=(60, 40)) as pilot:
            await pilot.pause()
            line = next(line for line in drawn(app.query_one("#watching")) if "31 approved" in line)
            self.assertTrue(line.isascii())
            self.assertTrue(line.strip().startswith("+  31 approved, waiting for merge | oldest 750h"), line)

    async def test_everything_folded(self):
        app = make_app([row(n, "approved", 30 + n) for n in range(1, 4)], alerts=())
        async with app.run_test(size=(120, 40)) as pilot:
            self.assertEqual(numbers(app), [None])
            await pilot.press("enter")
            self.assertEqual(numbers(app), [1, 2, 3])
            app.observer.snapshot = replace(screen_with(()), alerts=())
            app.refresh_snapshot()
            self.assertEqual(numbers(app), [])


@unittest.skipUnless(HAS_UI, "optional UI dependencies are not installed")
class StayPutTests(unittest.IsolatedAsyncioTestCase):
    async def scrolled(self, app, pilot, number, offset):
        """All 45 rows shown, the cursor on one item and the table scrolled to `offset`."""
        app.folded = False
        app.observer.snapshot = screen_with(many_rows())
        app.refresh_snapshot()
        select(app, "watching", number)
        await pilot.pause(.4)
        table = app.query_one("#watching")
        table.scroll_to(y=offset, animate=False)
        await pilot.pause(.1)
        self.assertEqual(table.scroll_y, offset)
        return table

    async def test_refresh_keeps_item_and_both_scroll_offsets(self):
        rows = many_rows()
        changed = replace(rows[25], state="changes", since=NOW)
        # The cursor may be outside the part the owner scrolled to; a refresh does not pull the view back.
        for number, offset in ((120, 10), (110, 2), (101, 13)):
            app = make_app(rows)
            async with app.run_test(size=(120, 30)) as pilot:
                table = await self.scrolled(app, pilot, number, offset)
                page = app.overview.scroll_y
                for name, refreshed in (("added above", (row(999), *rows)),
                                        ("changed and added", (row(999), *rows[:25], changed, *rows[26:])),
                                        ("removed above", [r for r in rows if r.item.number not in (200, 300)]),
                                        ("back again", rows)):
                    with self.subTest(number=number, offset=offset, name=name):
                        app.observer.snapshot = screen_with(refreshed)
                        app.refresh_snapshot()
                        await pilot.pause(.3)
                        self.assertEqual(app.selected[1].item.number, number)
                        self.assertEqual(table.get_row_at(table.cursor_row)[2].plain.strip(), f"widget#{number}")
                        self.assertEqual(table.scroll_y, offset)
                        self.assertEqual(app.overview.scroll_y, page)

    async def test_vanished_item_moves_to_the_nearest_row(self):
        app = make_app(many_rows())
        async with app.run_test(size=(120, 30)) as pilot:
            await self.scrolled(app, pilot, 110, 10)
            # A row above arrives in the same refresh, so the old index would be another item.
            app.observer.snapshot = screen_with((row(999), *(r for r in many_rows() if r.item.number != 110)))
            app.refresh_snapshot()
            self.assertEqual(app.selected[1].item.number, 111)
            # The last row of Watching falls back inside Watching, not to History.
            select(app, "watching", 130)
            app.observer.snapshot = screen_with(r for r in many_rows() if r.item.number not in (110, 130))
            app.refresh_snapshot()
            self.assertEqual((app.selected[0], app.selected[1].item.number), ("watching", 129))

    async def test_history_stays_put(self):
        base = fixture_screen().history[0]
        history = tuple(replace(base, item=replace(base.item, number=n), at=NOW - n) for n in range(1, 60))
        app = make_app(many_rows(), history=history)
        async with app.run_test(size=(120, 40)) as pilot:
            select(app, "history", 30)
            await pilot.pause(.4)
            table = app.query_one("#history")
            table.scroll_to(y=12, animate=False)
            await pilot.pause(.1)
            new = replace(base, item=replace(base.item, number=900), at=NOW)
            app.observer.snapshot = replace(screen_with(many_rows()), history=(new, *history))
            app.refresh_snapshot()
            await pilot.pause(.3)
            self.assertEqual((app.selected[0], app.selected[1].item.number), ("history", 30))
            self.assertEqual(table.scroll_y, 12)

    async def test_unchanged_tables_are_not_rebuilt_but_their_clocks_run(self):
        app = make_app((row(1, hours=.001), *many_rows()))
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            app._refresh_timer.stop()
            watching, history = app.query_one("#watching"), app.query_one("#history")
            index = str(numbers(app).index(1))
            self.assertEqual(watching.get_row(index)[-1].plain.strip(), "3s")
            with patch.object(watching, "clear", wraps=watching.clear) as rebuilt, \
                 patch.object(history, "clear", wraps=history.clear) as history_rebuilt:
                screen = app.observer.snapshot
                app.observer.snapshot = replace(screen, wall_now=screen.wall_now + 5, mono_at=105)
                app.clock = lambda: 105
                app.refresh_snapshot()
                rebuilt.assert_not_called()
                history_rebuilt.assert_not_called()
                self.assertEqual(watching.get_row(index)[-1].plain.strip(), "8s")
                app.observer.snapshot = replace(app.observer.snapshot, watching=(row(2), *screen.watching))
                app.refresh_snapshot()
                rebuilt.assert_called_once()
                history_rebuilt.assert_not_called()


@unittest.skipUnless(HAS_UI, "optional UI dependencies are not installed")
class AccessCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_ascii_access_result_converts_only_the_separator(self):
        gh = Mock(json=Mock(return_value={"archived": False, "default_branch": "main·x"}))
        result = cli.check_repo(gh, "example/widget")
        self.assertEqual(result, "access ok · default branch main·x")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "settings.toml").write_text('[identity]\nlogin="reviewer"\n[repos."example/widget"]\n')
            (root / "rules.md").write_text("Synthetic rules\n")
            for ascii, expected in ((True, "access ok | default branch main·x"), (False, result)):
                app = make_app(())
                app.ascii = ascii
                observer = app.observer
                observer.runtime = replace(observer.runtime, config_dir=str(root))
                observer("repo_check", repo="example/widget", text=result)
                observer("command_done", id="check", outcome="done", text=result)
                async with app.run_test(size=(160, 40)) as pilot:
                    await pilot.pause()
                    self.assertIn(expected, app.query_one("#footer").content.plain)
                    await pilot.press("2")
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    cells = app.screen.query_one(DataTable).get_row("example/widget")
                    self.assertEqual(cells[-1].plain, expected)
                    await pilot.press("3")
                    await app.workers.wait_for_complete()
                    self.assertIn(expected, app.screen.query_one("#agent-footer").content.plain)


if __name__ == "__main__":
    unittest.main()
