#!/usr/bin/env python3
import gzip
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CAPTURE = ROOT / "plugins" / "okwow" / "scripts" / "okwow-capture"
SECRET = "ghp_" + "a1B2" * 9
SEALED = "a" * 64
COMPRESSED = "b" * 64


def item(message, source="history", turn=0):
    return {"source": source, "turn_index": turn, "turn_id": "t", "message": message}


def text(value):
    return {"type": "text", "text": value}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def unified(folder, compactions=0):
    write(folder / "meta.json", {"session_id": folder.name, "title": "Check", "origin_directory": "/tmp"})
    write(folder / "CURRENT", {"generation": "01"})
    write(folder / "generations/01/manifest.json", {"checkpoint": {"chunks": [SEALED, COMPRESSED]}})
    write(folder / "chunks" / f"{SEALED}.json", [
        item({"role": "user", "content": [text(f"use {SECRET}")]}),
        item({"role": "user", "content": [text("injected context")]}, "injection"),
    ])
    (folder / "chunks" / f"{COMPRESSED}.json.gz").write_bytes(gzip.compress(json.dumps([
        item({"role": "assistant", "content": [
            {"type": "reasoning", "content": [text("think"), {"type": "redacted", "data": "ENCRYPTED"}]},
            {"type": "tool_call", "id": "c1", "name": "bash",
             "arguments": {"type": "json", "value": {"command": "cat .env"}}},
        ], "_meta": {"x": "ENCRYPTED"}}),
    ]).encode()))
    write(folder / "generations/01/checkpoint.json", {"compaction_count": compactions, "context": {"messages": [
        item({"role": "tool", "tool_call_id": "c1", "name": "bash", "outcome": "failure",
              "content": [text("PLAIN=hidden-value")]}),
    ]}})


def legacy(folder):
    write(folder / "meta.json", {"session_id": folder.name, "environment": {"working_directory": "/tmp"}})
    write(folder / "messages.jsonl", "".join(json.dumps(m) + "\n" for m in [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "hello"},
        {"role": "user", "content": "injected context", "injected": True},
        {"role": "assistant", "content": "running", "tool_calls": [
            {"id": "c1", "function": {"name": "bash", "arguments": json.dumps({"command": "ls"})}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "bash", "content": "<tool_error>no</tool_error>"},
    ]))


def main() -> int:
    failures = []
    with tempfile.TemporaryDirectory() as home:
        sessions = Path(home, "logs", "session")
        env = {**os.environ, "VIBE_HOME": home, "OKWOW_CAPTURE_HOME": home, "OKWOW_CAPTURE_STATE": home}

        def export(folder):
            return subprocess.run(
                [sys.executable, str(CAPTURE), "upload", "--dry-run", "--harness", "vibe", str(folder)],
                capture_output=True, text=True, env=env, check=False,
            )

        def check(name, passed):
            print(f"{'PASS' if passed else 'FAIL'} {name}")
            if not passed:
                failures.append(name)

        unified(sessions / "unified" / "one")
        sent = export(sessions / "unified" / "one")
        lines = [json.loads(line) for line in sent.stdout.splitlines()]
        check("unified messages keep their order", [l["message"]["role"] for l in lines] == ["user", "assistant", "tool"])
        check("tool outcome is kept", bool(lines) and lines[-1]["message"]["outcome"] == "failure")
        check("injected, encrypted and secret data stay on the machine", not any(
            value in sent.stdout for value in (SECRET, "ENCRYPTED", "injected context", "hidden-value")))

        legacy(sessions / "session_two")
        sent = export(sessions / "session_two")
        lines = [json.loads(line) for line in sent.stdout.splitlines()]
        check("legacy messages are converted", [l["message"]["role"] for l in lines] == ["user", "assistant", "tool"])
        check("legacy tool call and failure are converted", len(lines) == 3
              and lines[1]["message"]["content"][-1]["arguments"] == {"type": "json", "value": {"command": "ls"}}
              and lines[2]["message"]["outcome"] == "failure")

        unified(sessions / "unified" / "compacted", compactions=1)
        sent = export(sessions / "unified" / "compacted")
        check("a compacted session is refused", sent.returncode != 0 and "compacted" in sent.stderr and not sent.stdout)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
