#!/usr/bin/env python3

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CAPTURE = ROOT / "plugins" / "okwow" / "scripts" / "okwow-capture"
NOW = time.time()
HOUR = 3600


def claude_line(session_id: str, kind: str, text: str) -> str:
    return json.dumps({"type": kind, "sessionId": session_id, "cwd": "/repo", "timestamp": "2026-11-01T10:00:00Z",
                       "message": {"role": kind, "content": text}}) + "\n"


def main() -> int:
    failures = []
    with tempfile.TemporaryDirectory() as home:
        projects = Path(home, ".claude", "projects", "-repo")
        projects.mkdir(parents=True)
        codex = Path(home, ".codex", "sessions", "2026", "11", "01")
        codex.mkdir(parents=True)
        records = {}

        def claude(name: str, age: float = 2 * HOUR, prompt: bool = True, session_id: str = "") -> Path:
            path = projects / f"{name}.jsonl"
            first = claude_line(session_id or name, "user", f"secret prompt {name}") if prompt else ""
            path.write_text(first + claude_line(session_id or name, "assistant", f"secret answer {name}"))
            os.utime(path, (NOW - age, NOW - age))
            return path

        def record(path: Path, **fields) -> None:
            records[f"claude:{path.stem}"] = {"harness": "claude", "path": str(path), "seen_at": NOW, **fields}

        def receipt(path: Path, covered: int, duplicate: bool = False) -> dict:
            return {"version": "4", "duplicate": duplicate, "at": NOW - HOUR, "eligible_at": NOW - HOUR - 30,
                    "answer_at": NOW - HOUR - 120, "bytes": 1000, "source_bytes": covered}

        start = {"folder": "/repo"}
        path = claude("complete")
        record(path, start=start, chat="chat:1", receipt=receipt(path, path.stat().st_size))
        path = claude("written-after-sending")
        record(path, start=start, chat="chat:2", receipt=receipt(path, 10, duplicate=True))
        path = claude("still-being-written", age=60)
        record(path, start=start, chat="chat:3", receipt=receipt(path, 10))
        claude("missed-hook")
        record(claude("paused"), start=start, skipped="skip", skip_reason="paused")
        record(claude("unapproved"), start=start, skipped="skip", skip_reason="unapproved")
        path = claude("mixed-partial")
        record(path, start=start, chat="chat:6", held_reason="mixed_project",
               receipt=receipt(path, path.stat().st_size))
        record(claude("skipped-before-reasons"), start=start, skipped="skip")
        sub_dir = projects / "complete" / "subagents"
        sub_dir.mkdir(parents=True)
        sub_path = sub_dir / "agent-sub1.jsonl"
        sub_path.write_text(
            json.dumps({"type": "user", "sessionId": "complete", "agentId": "sub1", "isSidechain": True,
                        "cwd": "/repo", "timestamp": "2026-11-01T10:00:00Z",
                        "message": {"role": "user", "content": "secret subagent prompt"}}) + "\n"
        )
        os.utime(sub_path, (NOW - 2 * HOUR, NOW - 2 * HOUR))
        records["claude:complete:sub1"] = {
            "harness": "claude", "path": str(sub_path), "seen_at": NOW, "start": start,
            "skipped": "skip", "skip_reason": "unapproved",
        }
        record(claude("unknown-start"))
        record(claude("tried-and-failed"), start=start, eligible_at=NOW - HOUR)
        record(claude("retried-after-skip"), start=start, skipped="skip", skip_reason="rule", eligible_at=NOW - HOUR)
        record(claude("handled-without-receipt"), start=start, handled_at=NOW + HOUR)
        record(claude("sent-before-receipts"), start=start, chat="chat:4", handled_at=NOW)
        malformed = projects / "malformed.jsonl"
        malformed.write_text(json.dumps({"type": "user", "sessionId": "bad", "message": "not-a-dict"}) + "\n")
        os.utime(malformed, (NOW - 2 * HOUR, NOW - 2 * HOUR))
        claude("no-prompt", prompt=False)
        claude("copy-of-missed-hook", session_id="missed-hook")
        claude("last-month", age=30 * 24 * HOUR)
        records["claude:deleted"] = {"harness": "claude", "path": str(projects / "deleted.jsonl"), "start": start, "seen_at": NOW - HOUR}
        records["claude:deleted-old"] = {"harness": "claude", "path": str(projects / "deleted-old.jsonl"), "start": start, "seen_at": NOW - 30 * 24 * HOUR}
        rollout = codex / "rollout-2026-11-01T10-00-00-c1.jsonl"
        rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "c1", "cwd": "/repo"}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user",
                                                               "content": [{"type": "input_text", "text": "secret prompt c1"}]}}) + "\n")
        records["codex:c1"] = {"harness": "codex", "path": str(rollout), "start": start, "chat": "chat:5",
                               "receipt": receipt(rollout, rollout.stat().st_size)}
        state = Path(home, "state")
        state.mkdir()
        (state / "capture-state.json").write_text(json.dumps({"sessions": records}))
        env = {**os.environ, "HOME": home, "OKWOW_CAPTURE_STATE": str(state), "OKWOW_CAPTURE_HOME": str(Path(home, "config"))}
        run = subprocess.run([sys.executable, "-I", str(CAPTURE), "coverage", "--json"],
                             capture_output=True, text=True, env=env, timeout=60)
        text = subprocess.run([sys.executable, "-I", str(CAPTURE), "coverage"],
                              capture_output=True, text=True, env=env, timeout=60)
        if run.returncode or text.returncode:
            print(f"FAIL coverage exited {run.returncode}/{text.returncode}: {run.stderr}{text.stderr}")
            return 1
        report = json.loads(run.stdout)["agents"]
        claude_report, codex_report = report["Claude Code"], report["Codex"]
        expected_states = {
            "complete": 1, "late": 1, "late_pending": 1, "unseen": 2, "pending_consent": 2,
            "held_mixed_project": 1, "excluded_paused": 1, "excluded_unrecorded": 1,
            "unknown_scope": 1, "stalled": 2, "overdue": 1, "legacy": 1, "unreadable": 1,
        }
        checks = [
            ("each Claude Code session lands in the state its evidence supports",
             claude_report["states"] == expected_states, claude_report["states"]),
            ("a file with no prompt from the user is not counted as eligible",
             (claude_report["eligible"], claude_report["ineligible"]) == (16, 1), claude_report),
            ("a file last written before the window is left out", claude_report["files"] == 17, claude_report),
            ("a session found in two files is counted as a duplicate", claude_report["duplicate_ids"] == 1, claude_report),
            ("a record whose file is gone is counted", claude_report["records_without_file"] == 1, claude_report),
            ("receipts give bytes, duplicates and latency",
             (claude_report["receipts"], claude_report["duplicate_receipts"], claude_report["sent_bytes"],
              claude_report["seconds_from_answer"]["p50"], claude_report["seconds_from_eligible"]["p95"])
             == (4, 1, 4000, 120.0, 30.0), claude_report),
            ("a Codex session is counted on its own", codex_report["states"] == {"complete": 1}, codex_report),
            ("the report names no session, path or content",
             not any(word in run.stdout + text.stdout for word in ("secret", "missed-hook", "chat:", home, "/repo")),
             text.stdout),
        ]
        for name, ok, detail in checks:
            print(f"{'PASS' if ok else 'FAIL'} {name}" + ("" if ok else f": {detail}"))
            failures += [] if ok else [name]
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
