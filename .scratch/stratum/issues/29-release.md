# 29: Release v0.1.0

**What to build:** CONTRIBUTING, SECURITY, a clean-clone quickstart, observed benchmark numbers and the v0.1.0 tag.

**Blocked by:** All tickets above

**Status:** done

**Verification:** Source-only `v0.1.0` is published at
https://github.com/salmanprottoy/stratum/releases/tag/v0.1.0. The annotated tag
points to `838c7932d126cdbc032268b0a8980e95c52925c2`. Release commit CI
[48726987453](https://github.com/salmanprottoy/stratum/actions/runs/48726987453)
and CodeQL
[48726986348](https://github.com/salmanprottoy/stratum/actions/runs/48726986348)
passed. A clean clone of the code tree `c9539e8` passed `make up` and
`make smoke` on 2026-12-11 with alternate host ports: upload to `INDEXED`,
replay, hybrid search and one Jaeger trace. The 2026-12-09 k6 numbers are
published as a pre-release baseline, not a release measurement. No container
images were published.

- [x] A clean clone reaches INDEXED with the README quickstart; observed
      numbers are published, with the benchmark caveat.
- [x] `make check` is green.
