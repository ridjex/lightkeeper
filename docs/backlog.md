# Backlog

## Soon

Nothing open.

## Later

Nothing open.

## Closed without a change

- An interrupted migration of a symlinked policy can resume from the resolved path: migration from the former name is a one-time step and it fails loudly.
- Building the initial screen state from one place: cosmetic, and the start-up risk is not worth it.
- Re-checking the comparison baseline before a gate approval: an earlier success can only widen what the model already judged.

## Known limits (accepted)

- Required checks declared only through rulesets are not discovered before they report: GitHub still blocks the merge.
- After GitHub dismisses the tool's approval a re-request does not trigger an automatic re-review: a dismissal is a veto; the owner approves with `A`.
- A review posted by another person's lightkeeper does not re-open an assessment in flight: each reviewer gives an independent opinion.
- A personal request removed within one tick while a team request remains is still reviewed: the review is still a valid opinion on an unchanged head.
- A second workflow with the same workflow and job name can hide a failed required check: an author who can add a workflow can edit the failing one.
- A workflow file name containing `#` or `?` is fetched from a malformed URL: not seen in practice.
