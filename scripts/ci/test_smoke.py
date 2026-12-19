import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SMOKE = REPO / "scripts/smoke.sh"
DOCUMENT_ID = "00000000-0000-0000-0000-000000000001"

FAKE_CURL = """#!/usr/bin/env python3
import json
import os
import pathlib
import sys

args = sys.argv[1:]
state = pathlib.Path(os.environ["FAKE_CURL_STATE"])
with (state / "calls.log").open("a") as log:
    log.write(" ".join(args) + "\\n")


def count(name):
    path = state / name
    value = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(value))
    return value


if any("/v1/documents" in arg for arg in args) and "-X" in args and args[args.index("-X") + 1] == "POST":
    if count("post") == 1:
        print(json.dumps({"document_id": os.environ["FAKE_DOCUMENT_ID"]}))
        print("202")
    else:
        print(json.dumps({"document_id": os.environ["FAKE_DOCUMENT_ID"], "replayed": True}))
        print("200")
    raise SystemExit(0)
if any(arg.endswith("/v1/documents/" + os.environ["FAKE_DOCUMENT_ID"]) for arg in args):
    attempt = count("status")
    if os.environ.get("FAKE_STATUS_FAILED") == "1" and attempt == 2:
        print(json.dumps({"status": "FAILED"}))
        raise SystemExit(0)
    if attempt == 1:
        raise SystemExit(28)
    print(json.dumps({"status": "INDEXED"}))
    raise SystemExit(0)
if any(arg.endswith("/v1/search") for arg in args):
    print(json.dumps({"results": [{"document_id": os.environ["FAKE_DOCUMENT_ID"]}]}))
    raise SystemExit(0)
if any("/api/traces" in arg for arg in args):
    attempt = count("trace")
    if attempt == 1:
        raise SystemExit(28)
    print(json.dumps({"data": [{"spans": [
        {"operationName": "POST /v1/documents"},
        {"operationName": "outbox.publish"},
        {"operationName": "document.process"},
    ]}]}))
    raise SystemExit(0)
print("unexpected curl arguments: " + repr(args), file=sys.stderr)
raise SystemExit(2)
"""


class SmokeRetryTest(unittest.TestCase):
    def run_smoke(self, status_failed: bool = False) -> tuple[subprocess.CompletedProcess, str]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bin_dir = tmp_path / "bin"
            state = tmp_path / "state"
            bin_dir.mkdir()
            state.mkdir()
            curl = bin_dir / "curl"
            curl.write_text(FAKE_CURL)
            curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
            sleep = bin_dir / "sleep"
            sleep.write_text("#!/usr/bin/env bash\nexit 0\n")
            sleep.chmod(sleep.stat().st_mode | stat.S_IEXEC)
            env = os.environ.copy()
            env.update(
                {
                    "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "FAKE_CURL_STATE": str(state),
                    "FAKE_DOCUMENT_ID": DOCUMENT_ID,
                    "API_URL": "http://smoke.test",
                    "JAEGER_URL": "http://jaeger.test",
                    "API_KEY": "test-key",
                }
            )
            if status_failed:
                env["FAKE_STATUS_FAILED"] = "1"
            result = subprocess.run(
                ["bash", str(SMOKE)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
                timeout=30,
            )
            calls = (state / "calls.log").read_text()
        return result, calls

    def test_poll_timeouts_retry_until_success(self) -> None:
        result, calls = self.run_smoke()
        self.assertEqual(0, result.returncode, result.stderr)
        lines = calls.splitlines()
        status_calls = [line for line in lines if "/v1/documents/" + DOCUMENT_ID in line]
        trace_calls = [line for line in lines if "/api/traces" in line]
        self.assertGreaterEqual(len(status_calls), 2, calls)
        self.assertGreaterEqual(len(trace_calls), 2, calls)
        self.assertIn("smoke passed", result.stdout)

    def test_failed_document_fails_immediately_after_timeout(self) -> None:
        result, calls = self.run_smoke(status_failed=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("document FAILED", result.stdout)
        self.assertNotIn("/v1/search", calls)


if __name__ == "__main__":
    unittest.main()
