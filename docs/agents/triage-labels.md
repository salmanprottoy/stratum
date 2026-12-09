# Triage labels

Use these five strings exactly:

| Label | Meaning |
|---|---|
| `needs-triage` | New, not yet assessed. |
| `needs-info` | Waiting on the reporter or an external answer. |
| `ready-for-agent` | Clear, small, and unblocked; an agent can start. |
| `ready-for-human` | Needs a human decision, credentials or review. |
| `wontfix` | Deliberately not doing this. |

In the local tracker, the status line in each ticket carries the label while
the ticket is open. After the work lands, the status line carries `done` or
`done-unverified`; see `issue-tracker.md`.
