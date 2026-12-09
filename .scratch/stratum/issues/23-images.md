# 23: Container images

**What to build:** A distroless non-root Go image and a slim non-root Python image build from the repository root.

**Blocked by:** 17

**Status:** ready-for-agent

- [ ] Both images run as non-root and start the three workloads.
- [ ] The acceptance test failed first, then passed; `make check` is green.
