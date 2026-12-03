"""Textual Overview over immutable snapshots; the runner alone owns work and writes."""
from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import datetime
import logging
import os
import queue
import subprocess
import sys
import time
import webbrowser
from uuid import uuid4

from rich.console import Console
from rich.segment import Segment
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.widgets import DataTable, Input, Static

from ..commands import Command
from .idle import Look
from .idle_widget import IdlePanel
from .project import label, settled_approval, watching_order
from .platform import clipboard as system_clipboard, open_folder
from .detail import ConfirmOwnerApprove, PRDetail, offers_owner_approve
from .agent import AgentPanel
from .screen_trace import ScreenTrace
from .editor import Editor
from .repos import Repositories, RepoForm, read_settings, error_text
from .menu import Menu, ScreenForm
from .rich_view import (access_text, age, countdown, fit, footer_text, glyph, header_group, header_parts, idle_panel,
                        multiline, print_summary, row_data, symbols, text)

# An approval that nobody merged for a day is no longer news: it folds until its state changes.
FOLD_AFTER_S = 24 * 3600


@dataclass(frozen=True)
class FoldRow:
    """The summary row that stands in for the old approvals."""
    rows: tuple
    state = "approved"
    needs_you = None


def fold_old_approvals(rows, wall_now):
    """`rows` with the old approved pull requests replaced by one FoldRow at the end."""
    shown, old = [], []
    for row in rows:
        fold = (row.item.kind == "pr" and settled_approval(row) and not row.needs_you
                and wall_now - row.since > FOLD_AFTER_S)
        (old if fold else shown).append(row)
    return [*shown, FoldRow(tuple(old))] if old else shown


class OverviewTable(DataTable, inherit_bindings=False):
    """Navigation belongs to the app's single cursor, not individual tables."""

    def on_click(self, event):
        event.prevent_default()
        event.stop()

    summary = None  # the text of the last row when it is a FoldRow

    def refill(self, widths, rows, row_height=1, summary=None):
        """Replace every row. The scroll offset stays: clear() resets it, and its cursor watcher would
        scroll to the cursor later, so the cursor moves without watchers."""
        x, y = self.scroll_x, self.scroll_y
        self.set_reactive(DataTable.cursor_coordinate, Coordinate(0, 0))
        self.clear(columns=True)
        self.summary = summary
        for index, width in enumerate(widths):
            self.add_column(text(), key=str(index), width=width)
        for index, cells in enumerate(rows):
            self.add_row(*cells, key=str(index), height=row_height)
        self.scroll_to(x, y, animate=False, force=True, immediate=True)

    def place_cursor(self, row):
        """Move the cursor without scrolling to it."""
        if row != self.cursor_row:
            self.set_reactive(DataTable.cursor_coordinate, Coordinate(row, 0))
            self.refresh()

    def render_line(self, y):
        strip = super().render_line(y)
        if self.summary is None or y + self.scroll_offset.y != self.row_count - 1:
            return strip
        # A DataTable cell cannot span columns, so the text is drawn over them, from the item column on.
        start = sum(column.get_render_width(self) for column in self.ordered_columns[:2]) + self.cell_padding
        width = max(0, strip.cell_length - start)
        shown = fit(text(self.summary), width, self.app.ascii)
        shown.pad_right(width - shown.cell_len)
        style = next((segment.style for segment in strip.crop(start, start + 1)), None)
        return Strip.join([strip.crop(0, start), Strip([Segment(shown.plain, style)], width)])


class TextualApp(App):
    CSS = """
    Screen { layout: vertical; }
    #alerts-heading, #watching-heading, #history-heading { height: 1; }
    #footer { height: auto; dock: bottom; background: $surface; }
    .modal-navigation { dock: bottom; height: auto; background: $surface; }
    #header { height: 2; }
    DataTable { height: 1fr; min-height: 1; scrollbar-size: 1 1; }
    #alerts, #watching { height: auto; }
    #watching, #watching-block { min-height: 12; }
    #watching-block { height: auto; }
    #idle, #idle-above { height: auto; display: none; }
    """
    BINDINGS = [
        Binding("m", "menu", "Menu", priority=True),
        Binding("up", "move(-1)", "Previous", priority=True),
        Binding("down", "move(1)", "Next", priority=True),
        Binding("tab", "section", "Next section", priority=True),
        Binding("f", "fold", "Fold old approvals", priority=True),
        Binding("n", "needs_you", "Needs you", priority=True),
        Binding("enter", "open_detail", "Open", priority=True),
        Binding("o", "open_url", "GitHub", priority=True),
        Binding("r", "wake", "Check now", priority=True),
        Binding("t", "alert_action", "Retry alert", priority=True),
        Binding("c", "copy_fix", "Copy fix", priority=True),
        Binding("q", "quit", "Quit", priority=True),
        Binding("ctrl+c", "interrupt", "Quit", priority=True),
        Binding("question_mark", "help", "Help", priority=True),
        Binding("1", "screen(1)", "Overview", priority=True),
        Binding("2", "screen(2)", "Repositories", priority=True),
        Binding("3", "screen(3)", "Agent", priority=True),
        Binding("L", "logs", "State folder", priority=True),
    ]
    SECTIONS = ("alerts", "watching", "history")
    IDLE_INTERVALS = (1 / 10, 1 / 5, 1 / 2, 1)

    def __init__(self, observer, worker, *, opener=None, clock=None, mono=time.monotonic,
                 clipboard=None, folder_opener=open_folder):
        super().__init__()
        self.observer, self.worker = observer, worker
        self.opener = opener if opener is not None else webbrowser.open
        self.folder_opener = folder_opener
        self.copy_command = clipboard if clipboard is not None else self._copy_command
        self.clock = clock if clock is not None else lambda: time.monotonic()
        self.mono = mono
        self.ascii = (os.environ.get("LIGHTKEEPER_ASCII") == "1"
                      or (getattr(sys.stdout, "encoding", "") or "").lower().replace("-", "") != "utf8")
        self._render_failed = False
        self._last_snapshot = None
        self._row_width = None
        self._header_key = None
        self._footer_key = None
        self._idle_layout = None
        self._idle_compact_key = None
        self._idle_visible = False
        self._idle_step = 0
        self._idle_blurred = False
        self._idle_on_time = 0
        self._idle_skipped = 0
        self._idle_rearmed = False
        self._idle_interval = self.IDLE_INTERVALS[0]
        self._idle_due = self.mono() + self._idle_interval
        self._screen_trace = ScreenTrace() if os.environ.get("LIGHTKEEPER_SCREEN_TRACE") == "1" else None
        self.rows = []  # (section, row); index is the one cursor across all three sections
        self.cursor = 0
        self.help_visible = False
        self.message = ""
        self.expanded_alerts = set()
        self.folded = True  # for this session only
        self._table_keys = {}  # section -> what its table was last filled from
        self._disk_jobs = deque()
        self._disk_busy = False
        self._screen_settings = None
        self._screen_revision = 0
        self._screen_source = None
        self._screen_snapshot = None

    @property
    def snapshot(self):
        snapshot = self.observer.snapshot
        if self._screen_settings is not None:
            if snapshot.runtime.screen_revision != self._screen_revision:
                self._screen_settings = None
                self._screen_source = self._screen_snapshot = None
            else:
                if snapshot is not self._screen_source:
                    self._screen_source = snapshot
                    self._screen_snapshot = replace(snapshot, runtime=replace(
                        snapshot.runtime, **asdict(self._screen_settings)))
                return self._screen_snapshot
        return snapshot

    def apply_screen_settings(self, settings):
        # Preview the saved display values until the runner adopts them at its next boundary.
        # The observer and review authority remain owned by the runner thread.
        self._screen_settings = settings
        self._screen_revision = self.observer.snapshot.runtime.screen_revision
        self._screen_source = self._screen_snapshot = None
        self._last_snapshot = None
        self._idle_compact_key = None
        self.refresh_snapshot()

    def action_menu(self):
        if isinstance(self.screen, Menu):
            self.screen.action_cancel()
        else:
            self.push_screen(Menu(), self.menu_selected)

    def dialog_open(self):
        """A form or confirmation is somewhere in the stack; navigation would discard it."""
        return any(isinstance(screen, ModalScreen) and not isinstance(screen, Menu) for screen in self.screen_stack)

    def menu_selected(self, key):
        if key in ("overview", "repositories", "agent", "settings.toml", "rules.md", "template.md") and self.dialog_open():
            self.show_message("Close the current dialog before navigating")
            return
        if key in ("overview", "repositories", "agent"):
            self.action_screen(("overview", "repositories", "agent").index(key) + 1)
        elif key in ("wake", "check_updates"):
            self.send_command(key)
            self.show_message(self.message or "check queued")
        elif key == "screen_settings":
            directory = self.snapshot.runtime.config_dir
            if not directory:
                self.show_message("config directory unavailable")
                return
            def loaded(result, error):
                if error:
                    self.show_message(error_text(error))
                else:
                    self.push_screen(ScreenForm(*result), lambda message: self.show_message(message) if message else None)
            self.run_disk(lambda: read_settings(directory), loaded)
        elif key in ("settings.toml", "rules.md", "template.md"):
            self.action_screen(3)
            self.call_after_refresh(self.screen.action_edit, key)
        elif key == "help":
            self.action_help()
        elif key == "quit":
            self.action_quit()

    def run_disk(self, operation, completed):
        """One app-owned worker queue for settings reads, saves and editor sessions."""
        self._disk_jobs.append((operation, completed))
        self._start_disk()

    def _start_disk(self):
        if self._disk_busy or not self._disk_jobs:
            return
        operation, completed = self._disk_jobs.popleft()
        self._disk_busy = True

        def work():
            try:
                result, error = operation(), None
            except Exception as exc:
                result, error = None, exc
            self.call_from_thread(finish, result, error)

        def finish(result, error):
            try:
                completed(result, error)
            finally:
                self._disk_busy = False
                self._start_disk()

        self.run_worker(work, thread=True, exclusive=True, group="settings-disk")

    def compose(self) -> ComposeResult:
        yield Static(text(), markup=False, id="header")
        for section in self.SECTIONS:
            if section == "watching":
                yield IdlePanel(text(), markup=False, id="idle-above")
            yield Static(text(), markup=False, id=f"{section}-heading")
            # DataTable has no markup switch: supplying only Text cells/labels bypasses markup.
            table = OverviewTable(id=section, show_header=False, show_row_labels=False,
                                  cursor_type="row", cursor_foreground_priority="renderable")
            if section == "watching":
                with Vertical(id="watching-block"):
                    yield table
                    yield IdlePanel(text(), markup=False, id="idle")
            else:
                yield table
        yield Static(text(), markup=False, id="footer")

    def on_mount(self):
        self.overview = self.screen
        self._idle_timer = self.set_interval(self._idle_interval, self.animate_idle, pause=True)
        self.screen_change_signal.subscribe(self, self.idle_screen_changed, immediate=True)
        self._refresh_timer = self.set_interval(0.25, self.refresh_snapshot)
        if self._screen_trace is not None:
            self._trace_timer = self.set_interval(5, self.write_screen_trace)
        self.refresh_snapshot()

    def on_unmount(self):
        self._idle_visible = False
        for name in ("_refresh_timer", "_idle_timer", "_trace_timer"):
            timer = getattr(self, name, None)
            if timer is not None:
                timer.stop()

    def idle_screen_changed(self, screen):
        try:
            self.refresh_idle(self.snapshot, self.clock(),
                              self.size.width - self.overview.scrollbar_size_vertical, force=True)
        except Exception:
            self.render_error()

    def idle_rate(self, interval, *, reset=False):
        if interval == self._idle_interval and not reset:
            return
        self._idle_interval = interval
        self._idle_due = self.mono() + interval
        self._idle_rearmed = True    # a new timer's grid starts when its task first runs
        if not self.is_running:
            return
        if hasattr(self, "_idle_timer"):
            self._idle_timer.stop()
            self._idle_timer = self.set_interval(interval, self.animate_idle, pause=not self._idle_visible)

    def on_app_blur(self, event: events.AppBlur):
        self._idle_blurred = True

    def on_app_focus(self, event: events.AppFocus):
        self._idle_blurred = False

    def screen_rate(self):
        result = f"Screen: {1 / self._idle_interval:g} fps"
        if self._idle_step:
            result += ", terminal behind"
        if self._idle_skipped:
            result += f" ({self._idle_skipped} frame{'s' if self._idle_skipped != 1 else ''} skipped)"
        if self._idle_blurred:
            result += symbols(" · unfocused", self.ascii)
        return result

    def write_screen_trace(self):
        if self._screen_trace is not None:
            self._screen_trace.write(self._idle_interval, self.size,
                                     focused=not self._idle_blurred, visible=self._idle_visible)

    def writer_backlog(self):
        """Terminal writes still queued by Textual's writer thread; None without one (headless, tests)."""
        queue = getattr(getattr(self._driver, "_writer_thread", None), "_queue", None)
        return queue.qsize() if queue is not None else None

    def animate_idle(self):
        started = self.mono()
        try:
            if not self._idle_visible:
                return
            if self._idle_rearmed:
                self._idle_rearmed = False
                self._idle_due = started
            late = started - self._idle_due
            backlog = self.writer_backlog()
            trace = self._screen_trace
            if trace is not None:
                trace.max_lateness = max(trace.max_lateness, late)
                trace.backlog = max(trace.backlog, backlog or 0)
            # A frame is three queued writes (sync start, frame, sync end): a deeper backlog means the previous
            # frame has not reached the terminal yet. A timer a whole interval late means the loop itself is
            # being held up (a blocked write, a swapping machine); either way this frame is not drawn.
            behind = (backlog or 0) > 3 or late > self._idle_interval
            if behind:
                self._idle_skipped += 1
                if trace is not None:
                    trace.skipped += 1
                self._idle_on_time = 0
                self._idle_step = min(self._idle_step + 1, len(self.IDLE_INTERVALS) - 1)
                # Re-arm even at the slowest rate: never catch up with a burst of old frames.
                self.idle_rate(self.IDLE_INTERVALS[self._idle_step], reset=True)
                return
            self._idle_due += self._idle_interval
            self._idle_on_time += 1
            if self._idle_on_time == 30:  # Recover slowly so a busy terminal can drain.
                self._idle_on_time = 0
                self._idle_step = max(0, self._idle_step - 1)
                self.idle_rate(self.IDLE_INTERVALS[self._idle_step])
            self.refresh_idle(self.snapshot, self.clock(),
                              self.size.width - self.overview.scrollbar_size_vertical, force=True)
        except Exception:
            self.render_error()
        finally:
            if self._screen_trace is not None:
                self._screen_trace.duration("animate_idle", self.mono() - started)

    def action_interrupt(self):
        # Ctrl-C is a reflex in editors; unsaved text must not vanish with the app.
        editors = [screen for screen in self.screen_stack if isinstance(screen, Editor)]
        if editors and editors[-1].dirty:
            editors[-1].show_message("unsaved changes: Ctrl-S saves, Esc discards")
            return
        self.action_quit()

    def check_action(self, action, parameters):
        if any(isinstance(screen, Editor) for screen in self.screen_stack):
            # Text (including q and ?) belongs to the editor; Ctrl-C still quits.
            return action == "interrupt"
        if action == "interrupt":
            action = "quit"
        if action == "help":
            return True
        if action == "menu":
            return not isinstance(self.focused, Input)
        return (not isinstance(self.focused, Input)
                and (action == "quit" or
                     (action in ("screen", "logs") and (not isinstance(self.screen, ModalScreen)
                                                        or (isinstance(self.screen, Menu) and not self.dialog_open()))) or
                     self.screen is getattr(self, "overview", None)))

    @property
    def selected(self):
        return self.rows[self.cursor] if self.rows else None

    @staticmethod
    def row_identity(entry):
        section, row = entry
        if section == "alerts":
            return section, row.key
        if isinstance(row, FoldRow):
            return section, "fold"
        # Distinguish repeated history entries, while a Watching head change keeps selection.
        return (section, row.item.identity, row.item.head, row.at) if section == "history" else (
            section, row.item.identity)

    def rebuild_rows(self, screen, now, width):
        watching = sorted(screen.watching, key=watching_order)
        shown = fold_old_approvals(watching, screen.wall_now) if self.folded else watching
        groups = (screen.alerts, shown, screen.history)
        rows = [(section, row) for section, group in zip(self.SECTIONS, groups) for row in group]
        self.cursor = self.follow_selection(rows)
        self.rows = rows
        totals = (len(screen.alerts), len(watching), len(screen.history))
        for section, group, total in zip(self.SECTIONS, groups, totals):
            table = self.query_one(f"#{section}", OverviewTable)
            heading = self.query_one(f"#{section}-heading", Static)
            heading.display = table.display = bool(group) or section != "alerts"
            if section == "watching" and not group:
                table.display = False
            key = self.table_key(section, group, screen, now, width)
            if key == self._table_keys.get(section):
                continue
            self._table_keys.pop(section, None)  # after an error below the next refresh starts over
            heading.update(text(f" {section.upper()} {total}", "bold"))
            self.fill_table(table, section, group, screen, now, width)
            self._table_keys[section] = key
        self.refresh_idle(screen, now, width, force=True)
        self.refresh_timed_cells(screen, now)
        self.show_selection(focus=not isinstance(self.focused, Input), scroll=False)

    def follow_selection(self, rows):
        """The index in `rows` of the selected item, or of the nearest row that is still there."""
        if not self.selected:
            return 0
        selected_section, selected = self.selected
        position = {self.row_identity(entry): index for index, entry in reversed(list(enumerate(rows)))}
        wanted = [self.row_identity(self.selected)]
        if isinstance(selected, FoldRow):  # unfolded: continue on the first row it stood for
            wanted.append(("watching", selected.rows[0].item.identity))
        for section, row in rows:
            if isinstance(row, FoldRow) and any(wanted[0] == ("watching", r.item.identity) for r in row.rows):
                wanted.append((section, "fold"))
        # Nearest: the same section first, then by distance, and the next row before the previous one.
        near = sorted(range(len(self.rows)), key=lambda i: (self.rows[i][0] != selected_section,
                                                            abs(i - self.cursor), i < self.cursor))
        wanted += [self.row_identity(self.rows[i]) for i in near]
        return next((position[identity] for identity in wanted if identity in position),
                    min(self.cursor, max(0, len(rows) - 1)))

    def table_key(self, section, group, screen, now, width):
        """Everything the table shows, except the clocks that refresh_timed_cells keeps current."""
        if section == "alerts":
            lines = [self.alert_text(alert, screen, now, width) for alert in group]
            return width, tuple((alert.key, line.plain, line.style) for alert, line in zip(group, lines))
        # History shows the time of today's rows and the weekday of older ones.
        day = datetime.fromtimestamp(screen.wall_now).date() if section == "history" else None
        return (width, self.ascii, screen.runtime.repos, day,
                tuple(self.fold_text(row, screen) if isinstance(row, FoldRow) else row for row in group))

    def fold_text(self, fold, screen):
        oldest = age(screen.wall_now - min(row.since for row in fold.rows))
        return symbols(f"{len(fold.rows)} approved, waiting for merge · oldest {oldest} · f shows them", self.ascii)

    def fill_table(self, table, section, group, screen, now, width):
        if section == "watching" and not group:
            table.refill([], [])
            return
        if section == "alerts":
            table.refill([max(1, width - 3)], [[self.alert_text(row, screen, now, width)] for row in group],
                         row_height=None)
            return
        if not group:
            table.refill([max(1, width - 3)], [[text("no reviews yet today", "dim")]])
            return
        fold = group[-1] if isinstance(group[-1], FoldRow) else None
        items = group[:-1] if fold else group
        widths, cells = row_data(screen, items, now, width, self.ascii, section == "history")
        # DataTable needs concrete widths; why takes the remaining space, as in Rich.
        widths = [max(1, width - 1 - sum(w or 0 for w in widths) - 2 * len(widths))
                  if w is None else w for w in widths]
        for row_cells in cells:
            for index, (cell, cell_width) in enumerate(zip(row_cells, widths)):
                fit(cell, cell_width, self.ascii)
                if index == (0 if section == "history" else len(widths) - 1):
                    cell.pad_left(max(0, cell_width - cell.cell_len))
        summary = self.fold_text(fold, screen) if fold else None
        if fold:
            cells.append([text(" "), glyph(fold.state, now, self.ascii), text(summary, "dim"),
                          *(text() for _ in widths[3:])])
        table.refill(widths, cells, summary=summary)

    def refresh_idle(self, screen, now, width, *, force=False):
        panels = self.overview.query("#idle, #idle-above")
        if not panels:  # Children unmount before the app's own Unmount event.
            self._idle_timer.pause()
            self._idle_visible = False
            return
        above = self.overview.query_one("#idle-above", Static)
        inside = self.overview.query_one("#idle", Static)
        always = screen.runtime.idle == "always"
        panel = above if always else inside
        # Header, both headings, one History row, footer, and the Watching minimum.
        used = 5 + max(2, self.overview.query_one("#footer").size.height)
        used += max(12, sum(section == "watching" for section, _ in self.rows))
        if screen.alerts:
            used += 1 + sum(len(self.alert_text(alert, screen, now).plain.splitlines())
                            for alert in screen.alerts)
        free_rows = self.size.height - used
        if always:
            show = free_rows >= 3  # Needs rows of its own above Watching.
        else:
            # Quiet draws inside Watching's reserved 12 rows, which exist either way, so the
            # full picture always fits there; 14 is idle_panel's full-picture threshold.
            show = not screen.watching
            free_rows = 14
        above.display = show and always
        inside.display = show and not always
        self.overview.query_one("#watching").display = bool(screen.watching) or always
        visible = panel.display and self.screen is self.overview
        if visible != self._idle_visible:
            self._idle_visible = visible
            self._idle_on_time = 0
            if visible:
                self.idle_rate(self._idle_interval, reset=True)
            else:
                self._idle_timer.pause()
            force = True
        if not visible:
            self._idle_compact_key = None
            return
        layout = (width, free_rows, always)
        needs_you = any(r.needs_you for r in screen.watching)
        compact_key = (layout, int(now), screen.runtime.tempo, screen.runtime.clock, screen.runtime.moon,
                       screen.runtime.events, needs_you) if width < 60 or free_rows < 14 else None
        if compact_key is not None and compact_key == self._idle_compact_key and not self._render_failed:
            return
        if force or layout != self._idle_layout or self._render_failed or compact_key is not None:
            panel.update(idle_panel(screen, now, width, self.ascii,
                                    free_rows=free_rows, no_color=self.no_color,
                                    look=Look(tempo=screen.runtime.tempo, daytime=screen.runtime.clock,
                                              moon=screen.runtime.moon, events=screen.runtime.events,
                                              needs_you=needs_you)),
                         layout=layout != self._idle_layout)
            if self._screen_trace is not None:
                self._screen_trace.rendered += 1
            self._idle_layout = layout
            self._idle_compact_key = compact_key

    def needs_you_hint(self, alert, screen):
        """What the keys do for this item: a gate has a run page but no PR detail and no owner approval."""
        row = next((r for r in screen.watching if f"needs_you:{r.item.identity}" == alert.key), None)
        if row is not None and row.item.kind != "pr":
            return symbols("Enter opens its run · o opens GitHub", self.ascii)
        approve = "A approves as owner in detail · " if row and offers_owner_approve(screen, row.item) else ""
        return symbols(f"Enter opens it · {approve}o opens GitHub", self.ascii)

    def alert_text(self, alert, screen, now, width=None):
        message, dot = alert.text, symbols(" · ", self.ascii)
        if alert.level == "needs_you":
            message += dot + self.needs_you_hint(alert, screen)
        if alert.key == "reviewer_paused" and screen.runtime.reviewer_paused_until:
            message += f"; resumes in {countdown(screen.runtime.reviewer_paused_until - now)}"
        if alert.key in self.expanded_alerts:
            action = self.alert_command(alert)
            attempt = next(((at, result) for key, at, result in screen.runtime.alert_attempts if key == alert.key), None)
            last = f"{age(now - attempt[0])} ago{dot}{attempt[1]}" if attempt else "not attempted"
            since = now - alert.since
            scope, hint = alert.scope, action[2] if action else "none"
            if alert.level == "needs_you":
                since = screen.wall_now - alert.since
                if screen.mono_at is not None:
                    since += max(0, now - screen.mono_at)
                scope, hint = alert.repo, self.needs_you_hint(alert, screen)
            message += (f"\n  cause: {alert.text}\n  scope: {scope}{dot}since {age(since)} ago"
                        f"\n  last attempt and result: {last}\n  action: {hint}")
            fix = self.fix_command(alert)
            if fix:
                message += f"{dot}c copy: {fix}"
            if alert.key == "unknown_write":
                affected = ", ".join(f"{i.repo}#{i.number} @{i.head[:7]}" for i in screen.unknown_items)
                message += f"\n  affected: {affected or 'none'}{dot}reconciled automatically when GitHub confirms; otherwise left to you"
        mark = symbols("◆" if alert.level == "needs_you" else "▲", self.ascii)
        style = "bold yellow" if alert.level == "needs_you" else "red" if alert.level == "error" else "yellow"
        if alert.key in self.expanded_alerts:
            return multiline(f" {mark} {message}", style)
        line = text(f" {mark} {message}", style)
        # The table cuts a long row by itself, but marks the cut with a non-ASCII ellipsis.
        return fit(line, max(1, width - 3), True) if self.ascii and width is not None else line

    @staticmethod
    def alert_command(alert):
        if alert.key in ("engine_identity", "reviewer_paused"):
            return "probe_engine", None, "t engine probe"
        if alert.key == "gh_identity":
            return "wake", None, "t gh re-check"
        if alert.key.startswith("quarantined") and alert.repo:
            return "check_repo", (alert.repo,), "t repository re-check"
        return None

    def fix_command(self, alert):
        identity = self.snapshot.runtime.engine_identity
        if alert.fix_command:
            return alert.fix_command
        if alert.key in ("engine_identity", "reviewer_paused") and identity:
            return identity.fix_command or ""
        return ""

    def refresh_timed_cells(self, screen, now):
        since_snapshot = max(0, now - screen.mono_at) if screen.mono_at is not None else 0
        width = self.size.width - self.overview.scrollbar_size_vertical
        self.refresh_idle(screen, now, width)
        indices = dict.fromkeys(self.SECTIONS, 0)
        for section, row in self.rows:
            key = str(indices[section])
            indices[section] += 1
            if isinstance(row, FoldRow) or (section == "history" and row.state != "reviewing"):
                continue
            table = self.query_one(f"#{section}", DataTable)
            if section == "alerts":
                self.update_cell(table, key, "0", self.alert_text(row, screen, now, width))
                continue
            if row.state == "reviewing":
                self.update_cell(table, key, "1", glyph(row.state, now, self.ascii))
            if section == "watching":
                seconds = (now - screen.runtime.phase_since if row.state == "reviewing" else
                           screen.wall_now - row.since + since_snapshot)
                column = table.ordered_columns[-1]
                cell = text(age(seconds), "dim")
                fit(cell, column.width, self.ascii)
                cell.pad_left(max(0, column.width - cell.cell_len))
                self.update_cell(table, key, column.key, cell)

    @staticmethod
    def update_cell(table, row, column, value):
        # Rich Text equality ignores the base style, so compare it too.
        current = table.get_cell(row, column)
        if current != value or current.style != value.style:
            table.update_cell(row, column, value)

    def show_selection(self, *, focus=True, scroll=True):
        for section in self.SECTIONS:
            table = self.query_one(f"#{section}", OverviewTable)
            active = bool(self.selected and self.selected[0] == section)
            table.show_cursor = active
            if active:
                index = sum(entry[0] == section for entry in self.rows[:self.cursor])
                if scroll:
                    table.move_cursor(row=index)
                else:
                    table.place_cursor(index)
                if focus:
                    table.focus(scroll_visible=scroll)

    def refresh_snapshot(self):
        if self._screen_trace is None:
            return self._refresh_snapshot()
        started = self.mono()
        try:
            return self._refresh_snapshot()
        finally:
            self._screen_trace.duration("refresh_snapshot", self.mono() - started)

    def _refresh_snapshot(self):
        if not self.is_running:
            return
        overview = getattr(self, "overview", None)
        header = overview.query("#header").first(Static) if overview and overview.query("#header") else None
        if header is None:
            return
        try:
            if self.screen is not overview:
                for screen in self.screen_stack:
                    if not screen.is_mounted:
                        continue
                    if isinstance(screen, PRDetail):
                        screen.refresh_detail()
                    elif isinstance(screen, ConfirmOwnerApprove):
                        screen.refresh_confirmation()
                    elif isinstance(screen, (Repositories, RepoForm, AgentPanel, ScreenForm)):
                        screen.refresh_panel()
                self._render_failed = False
                if self.worker.poll_join():
                    self.exit(self.worker.exit_code, return_code=self.worker.exit_code)
                return
            snapshot = self.snapshot
            screen = snapshot
            if self.worker.runner.cancelled and screen.runtime.phase == "writing":
                screen = replace(screen, runtime=replace(screen.runtime, phase="finishing"))
            now, width = self.clock(), self.size.width - overview.scrollbar_size_vertical
            queued = self.queued_text(screen)
            # Rendering the four header texts is cheap; the widget update is not, so only a changed text updates it.
            header_key = (width, *header_parts(screen, now, width, self.ascii, queued))
            if header_key != self._header_key or self._render_failed:
                header.update(header_group(header_key[1:], width, self.ascii), layout=False)
                self._header_key = header_key
            # Account for the Overview scrollbar when the fixed blocks exceed the height.
            if snapshot is not self._last_snapshot or width != self._row_width:
                self.rebuild_rows(screen, now, width)
                self._last_snapshot, self._row_width = snapshot, width
            else:
                self.refresh_timed_cells(screen, now)
            self.update_footer(screen)
            self._render_failed = False
        except Exception:
            self.render_error()
        if self.worker.poll_join():
            self.exit(self.worker.exit_code, return_code=self.worker.exit_code)

    def render_error(self):
        if not self._render_failed:
            logging.getLogger("lightkeeper").exception("render error")
        self._render_failed = True
        try:
            self.overview.query_one("#footer", Static).update(text("render error (see run.log)", "red"))
        except Exception:
            pass  # Teardown may have removed the footer too.

    def queued_text(self, screen):
        if self.worker.runner.commands.empty():
            return ""
        item = screen.runtime.current_item
        return "queued" + (", after " + label(item, screen.runtime.repos) if item else "")

    def update_footer(self, screen=None):
        screen = screen or self.snapshot
        hints = ("↑↓ move · Tab section · n needs you · Enter detail/run/alert · o GitHub · r check now · f fold"
                 + (f" · f folds or shows approvals older than {FOLD_AFTER_S // 3600} h · t retry · c copy fix"
                    f" · {self.screen_rate()}" if self.help_visible else ""))
        last = access_text(screen.runtime.last_command.text, self.ascii) if screen.runtime.last_command else ""
        message = symbols(" · ", self.ascii).join(v for v in (self.message, last) if v)
        key = (hints, message)
        if key != self._footer_key or self._render_failed:
            self.query_one("#footer", Static).update(footer_text(1, hints, message, self.ascii))
            self._footer_key = key

    def action_move(self, delta):
        self.cursor = max(0, min(self.cursor + delta, len(self.rows) - 1))
        self.show_selection()

    def action_section(self):
        current = self.SECTIONS.index(self.selected[0]) if self.selected else -1
        for offset in range(1, 4):
            section = self.SECTIONS[(current + offset) % 3]
            for i, entry in enumerate(self.rows):
                if entry[0] == section:
                    self.cursor = i
                    self.show_selection()
                    return

    def action_fold(self):
        self.folded = not self.folded
        self._last_snapshot = None
        self.refresh_snapshot()
        self.show_selection()

    def action_needs_you(self):
        for offset in range(1, len(self.rows) + 1):
            index = (self.cursor + offset) % len(self.rows)
            section, row = self.rows[index]
            if section == "watching" and row.needs_you:
                self.cursor = index
                self.show_selection()
                return

    def action_open_url(self):
        row = self.selected_item()
        if row:
            url = row.item.url
            self.run_worker(lambda: self.open_url_in_thread(url), thread=True)

    def selected_item(self):
        if not self.selected:
            return None
        section, row = self.selected
        if section != "alerts":
            return None if isinstance(row, FoldRow) else row
        if row.level == "needs_you":
            return next((r for r in self.snapshot.watching if f"needs_you:{r.item.identity}" == row.key), None)

    def open_url_in_thread(self, url):
        try:
            opened = self.opener(url)
        except Exception:
            opened = False
        if opened is False:
            self.call_from_thread(self.open_url_failed)

    def open_url_failed(self):
        self.message = "Could not open GitHub URL"
        if isinstance(self.screen, PRDetail):
            self.screen.message = self.message
            self.screen.refresh_detail()
        elif self.screen is self.overview:
            self.update_footer()

    def open_folder_in_thread(self, path):
        try:
            self.folder_opener(path)
        except (OSError, subprocess.SubprocessError):
            self.call_from_thread(self.show_message, f"Could not open session folder: {path}")

    def _copy_command(self, value):
        return system_clipboard(value, self.copy_to_clipboard)

    def show_message(self, message):
        self.message = message
        if isinstance(self.screen, PRDetail):
            self.screen.message = message
            self.screen.refresh_detail()
        elif isinstance(self.screen, (Repositories, RepoForm, AgentPanel, ScreenForm)):
            self.screen.message = message
            self.screen.refresh_panel()
        elif self.screen is self.overview:
            self.update_footer()
        elif isinstance(self.screen, ModalScreen):
            for footer in self.screen.query(".modal-navigation"):
                footer.update(footer_text(0, "Esc back", message, self.ascii))

    def action_open_detail(self):
        if not self.selected:
            return
        if isinstance(self.selected[1], FoldRow):
            self.action_fold()
            return
        row = self.selected_item()
        if row and row.item.kind != "pr":
            self.action_open_url()
        elif row:
            self.push_screen(PRDetail(row))
        else:
            self.expanded_alerts.symmetric_difference_update({self.selected[1].key})
            self._last_snapshot = None
            self.refresh_snapshot()

    def action_alert_action(self):
        if self.selected and self.selected[0] == "alerts":
            action = self.alert_command(self.selected[1])
            if action:
                self.send_command(action[0], action[1])

    def action_copy_fix(self):
        if self.selected and self.selected[0] == "alerts":
            command = self.fix_command(self.selected[1])
            if command:
                def copy():
                    try:
                        copied = self.copy_command(command)
                        message = command if copied is False else "Fix command copied"
                    except (OSError, subprocess.SubprocessError):
                        message = f"Could not copy: {command}"
                    self.call_from_thread(self.show_message, message)
                self.run_worker(copy, thread=True)

    def action_help(self):
        if self.screen is not self.overview:
            bindings = self.screen.BINDINGS
            help_text = " · ".join(f"{binding.key} {binding.description}" for binding in bindings
                                   if isinstance(binding, Binding))
            self.notify(symbols(help_text + " · ? help", self.ascii), title="Help", timeout=10)
            return
        self.message = ""
        self.help_visible = not self.help_visible
        self.update_footer()

    def action_screen(self, number):
        while self.screen is not self.overview:
            self.pop_screen()
        if number == 2:
            self.push_screen(Repositories())
        elif number == 3:
            self.push_screen(AgentPanel())

    def action_logs(self):
        path = self.snapshot.runtime.state_dir
        if path:
            self.run_worker(lambda: self.open_folder_in_thread(path), thread=True)

    def action_quit(self):
        self.worker.request_stop()
        self.refresh_snapshot()

    def action_wake(self):
        self.send_command("wake")
        self.refresh_snapshot()

    def send_command(self, kind, key=None, head="", note=""):
        command = Command(uuid4().hex, kind, key, head, note)
        queued = False
        try:
            if kind == "check_repo":
                command_id = self.worker.runner.commands.put_check(command)
                self.message = ""
                return command_id
            queued = self.worker.runner.commands.put(command)
            self.message = "" if queued else "already queued"
        except queue.Full:
            self.message = "command inbox full"
        for screen in self.screen_stack:
            if isinstance(screen, PRDetail):
                screen.message = self.message
        return command.id if queued else None

    def print_summary(self):
        print_summary(self.snapshot, Console(markup=False, highlight=False), self.ascii)
