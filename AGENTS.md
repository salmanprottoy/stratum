# Agent notes

## Agent skills

### Issue tracker

Work is tracked as local Markdown tickets under `.scratch/stratum/issues/`,
numbered in dependency order. See `docs/agents/issue-tracker.md`.

### Triage labels

The default vocabulary is used: `needs-triage`, `needs-info`,
`ready-for-agent`, `ready-for-human`, `wontfix`. See
`docs/agents/triage-labels.md`.

### Domain docs

Single-context repository: `CONTEXT.md` at the root plus `docs/adr/`. See
`docs/agents/domain.md`.

## How to work here

- Read `CONTEXT.md` before changing domain vocabulary.
- Follow `CONTRIBUTING.md`: the test comes first and must fail.
- One ticket per branch, one vertical slice per ticket.
- Do not add a dependency that is already covered by the standard library or an
  existing package.
- `make check` is the minimum gate. `make test-integration` needs Docker.
- Commits and PR merge messages must be authored solely by the repo owner
  (`Salman Prottoy <salman.prottoy@gmail.com>`). Do not add `Co-Authored-By`,
  `Generated with`, or other AI/tool trailers.
