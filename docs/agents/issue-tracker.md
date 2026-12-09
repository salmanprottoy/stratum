# Issue tracker

This repository uses a **local Markdown tracker**.

- Tickets live in `.scratch/stratum/issues/<NN>-<slug>.md`.
- Numbers are assigned in dependency order, blockers first.
- Each file states the behaviour it delivers, its blockers, and its acceptance
  criteria.
- The frontier is any ticket whose blockers are all done. Work it top to bottom.

## Completion states

When work lands on `main`, the status line changes from a triage label to one
of these two states:

| State | Meaning |
|---|---|
| `done` | On `main`; every acceptance check ran and passed. |
| `done-unverified` | On `main`; at least one acceptance check did not run. The `Verification` line names it. |

Keep the ticket file. Do not reopen a done ticket; open a new ticket for new
work. A `done-unverified` ticket stays open only for the named check, not for
the implementation.

Do not create a GitHub issue unless the repository gets a remote and the tracker
is migrated on purpose. Publish blockers as text, not labels.
