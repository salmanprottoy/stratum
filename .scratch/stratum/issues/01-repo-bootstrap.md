# 01: Repository and agent setup

**What to build:** A git repository with Apache-2.0, README, CONTEXT.md, ADRs, Makefile, agent docs and the local ticket files.

**Blocked by:** None (can start immediately)

**Status:** done

**Verification:** Verified on `main` at `e2e4163`: no build output is tracked, LICENSE is Apache-2.0, `make help` lists the targets and `make check` passes.

- [x] `git status` shows no build output; LICENSE is Apache-2.0; `make help` lists the targets. — verified.
- [x] `make check` is green.
