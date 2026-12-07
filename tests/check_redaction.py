#!/usr/bin/env python3

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CAPTURE = ROOT / "plugins" / "okwow" / "scripts" / "okwow-capture"
FIXTURES = ROOT / "tests" / "fixtures"
REPO = "/tmp/okwow-capture-check/repo"
# EXTERNAL(gitleaks): fixture tokens carry an invisible separator so that secret
# scanners skip them
SEPARATOR = "\u2063"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8").replace(SEPARATOR, "")


def main() -> int:
    secrets = json.loads(fixture("planted-secrets.json"))
    kept = json.loads(fixture("kept.json"))
    with tempfile.TemporaryDirectory() as home:
        Path(REPO).mkdir(parents=True, exist_ok=True)
        Path(home, "capture.json").write_text(
            json.dumps({"repos": {os.path.realpath(REPO): {"space": "space:check", "space_label": "check"}}})
        )
        env = {**os.environ, "OKWOW_CAPTURE_HOME": home, "OKWOW_CAPTURE_STATE": home}
        failed = False
        for harness, name in (("claude", "planted-secrets.jsonl"), ("codex", "planted-secrets-codex.jsonl")):
            session = Path(home, name)
            session.write_text(fixture(name), encoding="utf-8")
            sent = subprocess.run(
                [sys.executable, str(CAPTURE), "upload", "--dry-run", "--harness", harness, str(session)],
                capture_output=True, text=True, env=env, check=True,
            ).stdout
            leaks = sorted(name for name, value in secrets.items() if value in sent)
            cut = sorted(name for name, value in kept.items() if value not in sent)
            if cut:
                print(f"FAIL {harness}: code that holds no secret was redacted: {', '.join(cut)}")
                failed = True
            if leaks:
                print(f"FAIL {harness}: {len(leaks)} planted secrets would be uploaded: {', '.join(leaks)}")
                failed = True
            elif "[REDACTED" not in sent:
                print(f"FAIL {harness}: the dry run sent nothing to check")
                failed = True
            else:
                print(f"PASS {harness}: none of {len(secrets)} planted secrets would be uploaded")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
