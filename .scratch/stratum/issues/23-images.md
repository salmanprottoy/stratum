# 23: Container images

**What to build:** A distroless non-root Go image and a slim non-root Python image build from the repository root.

**Blocked by:** 17

**Status:** done

**Verification:** Both images built and ran in the live stack. `docker image inspect` shows `nonroot:nonroot` for the API and `stratum` for the worker.

- [x] Both images run as non-root and start the three workloads. — verified.
- [x] `make check` is green.
