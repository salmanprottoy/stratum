# 24: Helm chart

**What to build:** A chart for the API, relay and worker with probes, PDB, NetworkPolicy and kind/AKS values.

**Blocked by:** 23

**Status:** done

**Verification:** `helm lint` and `helm template` pass for the kind and AKS value files. The chart was not installed in a cluster.

- [x] `helm lint` and `helm template` pass for both value files. — verified; no cluster install.
- [x] `make check` is green.
