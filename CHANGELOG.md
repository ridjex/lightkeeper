# Changelog

All notable changes to lightkeeper. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.2.7] — 2026-12-03

### Changed

- The backlog is closed: `docs/backlog.md` lists what was closed without a change and why each known limit is
  accepted. `docs/decisions.md` is newest first again and marks superseded entries; `docs/release.md` includes
  the changelog step.
- Watching shows what needs you first, then the item being reviewed, then unfinished items, then approved ones;
  the newest state change comes first in each group. Needs-you alerts follow the same order.
- Approved pull requests whose state has not changed for 24 hours fold into one row at the bottom of Watching.
  `f` (or `Enter` on that row) shows them; `f` folds them again.

### Fixed

- Saving a settings form writes only the keys you changed: keys you never wrote keep following the defaults
  of the installed version, and other tables are left untouched.
- When GitHub rate-limits one item, the rest of that check is skipped and the next one backs off.
- A deployment gate is not approved when one of its jobs failed while the model was assessing it.
- Model text cannot mention people through an unpaired backtick, `_@name_` or a finding's link, and cannot
  assemble an HTML comment across adjacent template fields. A link keeps working (`@` becomes `%40`).
- Model text cannot forge a line in `run.log` or `--plain` output; `--status` output is safe for a terminal.
- A quota pause is capped at eight days; a bogus far-future reset no longer pauses reviews until restart.
- Repository names `org/.` and `org/..` are rejected.
- The screen no longer jumps on a refresh: Watching and History keep their scroll position, and the cursor stays
  on the same item, or moves to the nearest row when that item is gone.
- A repository access check shows its separator in ASCII too when the screen is in ASCII mode.
- `LIGHTKEEPER_ASCII=1` (and a non-UTF-8 terminal) shows only ASCII in the tool's own text: separators, key
  hints, repeat counts and the mark on a cut line. Text written by people or the model is shown unchanged.

## [0.2.6] — 2026-12-03

### Changed

- The rules template asks the model to say in `watch` when a hand-written file could not be read, and not to
  hold an approval for a point someone else already raised unless it can see the defect itself. An existing
  `rules.md` is not rewritten.

### Fixed

- A repository written in settings with different letter case than on GitHub is no longer skipped silently,
  for pull requests and for deployment gates.
- A failed read just before posting (a GitHub blip, a `gh` account switch) no longer settles the item as an
  error for good: it is retried, reusing the model's answer. Only a rejected post settles as an error.
- Quarantine really needs three "no access" answers in a row: another error in between, or a successful
  repository check from the screen, resets the count.
- A rules change made while a write was still unconfirmed re-opens that head once the write is found.
- macOS notification text no longer travels as a command-line argument; a line starting with `-` broke it.
- Check, job and environment names cannot start a section in the model's prompt.
- While the model is paused, deployment logs are no longer downloaded on every check.
- A checks run that gets stuck again after any outcome raises its alert again.
- The "checks still running after 3 h" alert clears as soon as the wait ends, whatever the outcome and also
  in dry-run; a dry-run alert no longer names its pull request twice.
- The "your automated review was dismissed" alert stays until you approve the pull request, it closes or a new head arrives.
- The PR detail footer shows only the results of commands you issued from that view; before, it could show
  another pull request's "approved by you".
- The hints offer `A` (approve as owner) only where the approval would be accepted.
- README, AGENTS and the design notes match 0.2.5: a file without a patch is not an approval floor, and
  quarantine follows three "no access" answers in a row.

## [0.2.5] — 2026-11-25

### Changed

- A file GitHub lists without a patch (generated, binary or too large) no longer refuses an approval in code;
  the model judges the change from the rest. The rules template says the same.

### Fixed

- A repository that answers "not found" once is retried on the next check instead of being quarantined until
  restart; quarantine follows only three such answers in a row.

## [0.2.4] — 2026-11-19

### Fixed

- `A` (approve as owner) works on a head whose earlier approval GitHub shows as dismissed, for example
  after the base branch of a stacked pull request changed. Before, it answered "already approved by you".
- The "checks still running after 3 h" alert clears once a review of that head is posted, and a later
  re-run of the checks that gets stuck raises it again.

## [0.2.3] — 2026-11-17

### Changed

- Only a failed check that GitHub **requires** for the pull request refuses an approval in code. A failed
  optional check is now judged by your rules: the packaged rules approve only when its log shows the
  check itself is broken, and withhold approval when the change is at fault or the log proves neither.
  In a repository that requires no checks, no failed check is a code floor any more. An existing
  `rules.md` is never rewritten by an update: it still says "a failed check is never approved" until you
  edit it (compare with the packaged template). Outcomes on open pull requests are judged again once.

### Fixed

- A check GitHub reports as required only in the required-check lookup, and not yet in the check list,
  now counts as pending instead of being missed.
- A failed check wrongly treated as required while the required-check lookup was failing no longer
  leaves the pull request settled without an approval after the lookup recovers.

## [0.2.2] — 2026-11-17

### Fixed

- A pull request requested only through a team you belong to is now reviewed. Since 0.1.13 such requests
  were found by the search and then deferred as "no longer requested", because eligibility looked only at
  personally requested reviewers.

## [0.2.1] — 2026-11-11

### Fixed

- A removed file whose patch GitHub omits (binary or large) no longer refuses an approval: the removal is
  the whole change and its path is listed. Added or modified files without a patch still refuse it.

## [0.2.0] — 2026-11-11

### Changed

- Every pull request and deployment gate is reviewed whatever its size, using complete material in a private
  workspace and read-only file tools. Whole-section pointers replace the former 400 KB skip.
- Open non-final outcomes are judged again once after the update; final approvals remain final.
- The default model timeout is 900 seconds. Turn/budget limits and timeouts after tool use settle as unclear
  with an alert and notification, instead of repeatedly spending on the same input.

### Added

- `[agent] budget_usd` sets a positive per-review spending limit (default 5.0).
- Private read/denial/turn/cost traces, an approval floor for denied file-tool calls, and opened-file counts
  in PR detail. Incomplete PR file lists now reach the model and block only approvals.

## [0.1.14] — 2026-11-10

### Changed

- A deployment gate the model leaves to you (`ignore`) now raises an alert with the model's reason, a
  `needs you` state and a desktop notification. Before, it was a plain `yours` row that was easy to miss.

## [0.1.13] — 2026-11-10

### Changed

- Deployment reviews show the model the changes since the last successful run of the same workflow on the
  same branch: what the gated job will apply. Pending gates are judged again once with that context.
- Pull requests are discovered when your review is requested personally **or through a team you belong to**
  (including `CODEOWNERS` groups). Before, team requests were never seen.

## [0.1.12] — 2026-11-09

### Fixed

- Deployment gates are found again: GitHub's approval notifications carry no run URL, so every one was
  dropped and no gate was ever judged. A notification now wakes a listing of the repository's waiting runs.

## [0.1.11] — 2026-11-09

### Fixed

- An unknown pull request write whose review is still absent from GitHub ten minutes later is recorded as
  `lost` and its alert clears, instead of staying "left to you" forever.
- An added or removed empty file counts as visible: the approve floor no longer refuses pull requests that add
  an empty `__init__.py`. Binary and oversized files still need a human.

## [0.1.10] — 2026-11-03

### Fixed

- Keep the visible idle picture smooth when keyboard focus moves to another pane or app; terminal
  backpressure still skips frames and reduces the rate. Screen traces include focus and picture visibility.

### Changed

- Repaint idle picture rows without repeated layout or Rich wrapping, and avoid updates to unchanged
  table cells, header and footer. Reduce raster span and sample overhead without changing the picture.
- Add an opt-in full-screen performance benchmark including Textual composition and terminal serialization.

## [0.1.9] — 2026-10-23

### Changed

- Count each check once per workflow and job name, using its latest run (an active re-run beats a finished one);
  superseded cancelled runs no longer block approval. The light poll reads check names too, so both paths agree.

### Added

- User-level `[alerts] reviews` setting (default false) to opt into model notification alerts; model notes
  remain in the journal and PR detail, while code-raised conditions always alert.

## [0.1.8] — 2026-10-21

### Changed

- Wait only for checks GitHub requires for the pull request; optional checks are labelled in model
  context and PR detail. Failed checks of any kind still block automatic approval. Declared required
  contexts wait even before they report.
  Each full fetch with a PR node ID adds one GraphQL required-check query; lookup failures fall back to
  waiting for every check, as before, with one line in run.log per repository, pull request and head.

## [0.1.7] — 2026-10-21

### Changed

- Needs-you items lead Alerts, show a bold reverse header badge and a `needs you` state in Watching
  and PR detail; the nighttime lighthouse beam turns amber while an item needs attention.
- Floor-refusal notifications say what to inspect and how to decide; missing patches name the file
  and point to owner approval in PR detail. Automatic approval floors remain unchanged.

### Added

- Enter on a needs-you alert opens its PR detail, with existing owner approval (`A`) and GitHub (`o`)
  actions; `o` also opens GitHub directly from the alert.
- `n` toggles the amber needs-you beam in the offline idle preview.

## [0.1.6] — 2026-10-15

### Changed

- Idle frames adapt from 10 through 5, 2 and 1 fps when the terminal falls behind, skipping late frames
  and recovering gradually without slowing scene time. Unfocused screens remain at 1 fps.

### Added

- Effective screen rate and skipped-frame count on the Agent screen and expanded Overview help.
- Opt-in `LIGHTKEEPER_SCREEN_TRACE=1` five-second `screen-trace` JSON lines in `run.log`: frames, skips, timer
  lateness, writer backlog and callback durations.

## [0.1.5] — 2026-10-15

### Changed

- GitHub identity lookups retry twice with short timeouts; transient failures show the last known login
  as unconfirmed and alert only after three failed checks in a row. Writes still require a fresh matching
  login, and an account mismatch stops and alerts immediately.

## [0.1.4] — 2026-10-15

### Changed

- Every posted comment is labelled `Automated review for @<login> (lightkeeper)` by default
  (`[comment] disclose = true`); set it to `false` to post without the label. Users who never wrote the
  key get the label from this version on.

## [0.1.3] — 2026-10-15

### Changed

- The rules template is a pure prompt again: the notes to the person and the choice of posture moved to
  README "Writing rules" and to the `--init` output.
- The settings template keeps `[agent]`, `[comment]` and `[screen]` headers live, so uncommenting one key works.

## [0.1.2] — 2026-10-15

### Changed

- The settings template written by `--init` sets only `login`, the repository and `post`; every other key is
  commented out with its default, so omitted keys follow the installed version's defaults and written keys stay
  the user's across updates.
- The rules template opens with a choice of posture: approve by default, or comment by default with
  approval left to a human.

## [0.1.1] — 2026-10-15

### Fixed

- Focused one-row checkboxes no longer collapse into a dark block.
- Launching an external editor from a worker thread no longer corrupts the terminal.

### Added

- Built-in editor for settings, rules, templates and repository notes, with validated saving and
  `Ctrl-E` access to `$EDITOR`.

## [0.1.0] — 2026-10-14

First public release.

- Reviews pull requests where you are a requested reviewer, by your `rules.md`, through your `gh` and `claude`
  logins; every repository starts in dry-run; approvals are bound to the reviewed commit.
- Deployment gate approvals from your GitHub notifications.
- Textual screen with Overview, PR detail, Repositories and Agent; an explicit menu with every setting;
  the lighthouse idle picture, on by default.
- `lightkeeper --init`, `--once`, `--dry-run`, `--status`, `--check-repo`, `--preview-idle`, `--version`.
- Update reminder from GitHub releases, once a day, `[screen] updates = false` turns it off.
- Homebrew tap and pipx installation.
