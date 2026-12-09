# 24: Helm chart

**What to build:** A chart for the API, relay and worker with probes, PDB, NetworkPolicy and kind/AKS values.

**Blocked by:** 23

**Status:** ready-for-agent

- [ ] `helm lint` and `helm template` pass for both value files.
- [ ] The acceptance test failed first, then passed; `make check` is green.
