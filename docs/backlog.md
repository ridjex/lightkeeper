# Backlog

## Soon

- Saving any settings form writes every key and freezes defaults (patch only the changed table, keep explicit keys).
- A rate limit on one item does not slow full checks.
- @mention neutralisation misses an unpaired backtick and finding paths.
- Comment delimiters can be assembled across adjacent placeholders in a custom template.
- The core log cleaner keeps newlines, C1 controls and bidi overrides.
- A quota reset time parsed from error text has no upper bound.
- A deployment gate is approved without re-reading sibling jobs and the comparison baseline.
- ASCII mode still prints "·", "…" and "×".
- An interrupted migration of a symlinked policy resumes from the resolved path and can pick another profile.
- `check_repo` accepts `org/..`.

## Later

- Delete test-only `rich_view.render` and `rows_table`.
- Delete the v1 answer parsers and schemas and `Journal.deferred_keys`.
- Delete unused `Runtime` fields and the dead `satisfied` branch in `_settle_deploy`.
- Build the initial `Runtime` from `refresh_settings`.
- `_save_rendered` should use `write_private`.
- The inline diff separator should be `path:` as on disk.
- Test suite speed (inject the sleeper in `tests/test_updates.py`, one real keypress per direction in `tests/test_ux.py`).
- Refresh `docs/decisions.md` ordering and mark superseded entries.
- `docs/release.md` should mention the changelog.

## Known limits (not planned)

- Required checks declared only through rulesets are not discovered before they report.
- After GitHub dismisses the tool's approval a re-request does not trigger an automatic re-review.
- A review posted by another person's lightkeeper does not re-open an assessment in flight (by design: each reviewer gives an independent opinion).
- A personal request removed within one tick while a team request remains is still reviewed.
- A second workflow with the same workflow and job name can hide a failed required check.
- A workflow file name containing `#` or `?` is fetched from a malformed URL.
