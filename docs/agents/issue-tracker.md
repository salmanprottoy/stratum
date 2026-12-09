# Issue tracker

This repository uses a **local Markdown tracker**.

- Tickets live in `.scratch/stratum/issues/<NN>-<slug>.md`.
- Numbers are assigned in dependency order, blockers first.
- Each file states the behaviour it delivers, its blockers, and its acceptance
  criteria.
- The frontier is any ticket whose blockers are all done. Work it top to bottom.

Do not create a GitHub issue unless the repository gets a remote and the tracker
is migrated on purpose. Publish blockers as text, not labels.
