#!/usr/bin/env python3
import gzip
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CAPTURE = ROOT / "plugins" / "okwow" / "scripts" / "okwow-capture"
SECRET = "ghp_" + "a1B2" * 9
SEALED = "a" * 64
COMPRESSED = "b" * 64
TURN0_MS = 1793527200000  # 2026-11-01T10:00:00.000Z
TURN1_MS = 1793530800000  # 2026-11-01T11:00:00.000Z


def item(message, source="history", turn=0, turn_id="turn-0"):
    return {"source": source, "turn_index": turn, "turn_id": turn_id, "message": message}


def text(value):
    return {"type": "text", "text": value}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def unified(folder, compactions=0, extra_meta=None):
    meta = {"session_id": folder.name, "title": f"Fix {SECRET}", "origin_directory": "/tmp"}
    if extra_meta:
        meta.update(extra_meta)
    write(folder / "meta.json", meta)
    write(folder / "CURRENT", {"generation": "01"})
    write(folder / "generations/01/manifest.json", {"checkpoint": {"chunks": [SEALED, COMPRESSED]}})
    write(folder / "history-index" / f"{SEALED}.json", {
        "entries": [["e1", "message", None, "turn-0", TURN0_MS, TURN0_MS, "completed"]]
    })
    write(folder / "generations/01/projection-state.json", {
        "snapshot": {"latestTurn": {"id": "turn-1", "startedAt": TURN1_MS}}
    })
    write(folder / "chunks" / f"{SEALED}.json", [
        item({"role": "user", "content": [text(f"use {SECRET}")]}, turn=0, turn_id="turn-0"),
        item({"role": "user", "content": [text("injected context")]}, "injection", turn=0, turn_id="turn-0"),
    ])
    (folder / "chunks" / f"{COMPRESSED}.json.gz").write_bytes(gzip.compress(json.dumps([
        item({"role": "assistant", "content": [
            {"type": "reasoning", "content": [text("think"), {"type": "redacted", "data": "ENCRYPTED"}]},
            {"type": "tool_call", "id": "c1", "name": "bash",
             "arguments": {"type": "json", "value": {"command": "cat .env"}}},
        ], "_meta": {"x": "ENCRYPTED"}}, turn=0, turn_id="turn-0"),
    ]).encode()))
    write(folder / "generations/01/checkpoint.json", {"compaction_count": compactions, "context": {"messages": [
        item({"role": "tool", "tool_call_id": "c1", "name": "bash", "outcome": "failure",
              "content": [text("PLAIN=hidden-value")]}, turn=0, turn_id="turn-0"),
        item({"role": "user", "content": [
            text("follow up"),
            {"type": "resource", "resource": {"uri": "file:///tmp/.env", "text": "DB_PASS_PLAIN=secret-from-resource"}},
            {"type": "resource", "resource": {"uri": "file:///tmp/readme.md", "text": "normal attached note"}},
        ]}, turn=1, turn_id="turn-1"),
    ]}})


def legacy(folder, compacted=False):
    write(folder / "meta.json", {"session_id": folder.name, "environment": {"working_directory": "/tmp"}})
    rows = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "hello", "timestamp": "2026-11-01T10:00:00Z"},
        {"role": "user", "content": "injected context", "injected": True},
        {"role": "assistant", "content": "running", "timestamp": "2026-11-01T10:00:05Z", "tool_calls": [
            {"id": "c1", "function": {"name": "bash", "arguments": json.dumps({"command": "ls"})}},
            {"id": "c2", "function": {"name": "bash", "arguments": json.dumps({"command": "sleep 99"})}},
            {"id": "c3", "function": {"name": "bash", "arguments": json.dumps({"command": "sleep 99"})}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "name": "bash", "content": "<tool_error>no</tool_error>"},
        {"role": "tool", "tool_call_id": "c2", "name": "bash", "content": "<user_cancellation>stop</user_cancellation>"},
        {"role": "tool", "tool_call_id": "c3", "name": "bash", "content": "interrupted",
         "tool_result": {"cancelled": True}},
    ]
    if compacted:
        rows.append({"role": "user", "content": "summary", "context_boundary": "compaction"})
    write(folder / "messages.jsonl", "".join(json.dumps(m) + "\n" for m in rows))


def main() -> int:
    failures = []
    with tempfile.TemporaryDirectory() as home:
        sessions = Path(home, "logs", "session")
        env = {**os.environ, "VIBE_HOME": home, "OKWOW_CAPTURE_HOME": home, "OKWOW_CAPTURE_STATE": home}

        def export(folder):
            return subprocess.run(
                [sys.executable, "-I", str(CAPTURE), "upload", "--dry-run", "--harness", "vibe", str(folder)],
                capture_output=True, text=True, env=env, check=False,
            )

        def check(name, passed, detail=""):
            print(f"{'PASS' if passed else 'FAIL'} {name}" + ("" if passed or not detail else f": {detail}"))
            if not passed:
                failures.append(name)

        unified(sessions / "unified" / "one")
        sent = export(sessions / "unified" / "one")
        lines = [json.loads(line) for line in sent.stdout.splitlines()]
        meta = json.loads(sent.stderr) if sent.returncode == 0 else {}
        check("unified messages keep their order",
              [l["message"]["role"] for l in lines] == ["user", "assistant", "tool", "user"], lines)
        check("tool outcome is kept", len(lines) >= 3 and lines[2]["message"]["outcome"] == "failure")
        check("unified lines carry timestamps from history-index and latestTurn",
              [l.get("timestamp") for l in lines] == [
                  "2026-11-01T10:00:00.000Z", "2026-11-01T10:00:00.000Z",
                  "2026-11-01T10:00:00.000Z", "2026-11-01T11:00:00.000Z",
              ], [l.get("timestamp") for l in lines])
        check("title and payload secrets, injected and encrypted data stay on the machine",
              SECRET not in sent.stdout and SECRET not in sent.stderr
              and "[REDACTED" in meta.get("title", "")
              and not any(value in sent.stdout for value in ("ENCRYPTED", "injected context", "hidden-value")),
              meta)
        check("attached .env resource is omitted while non-secret resource text is kept",
              "secret-from-resource" not in sent.stdout
              and "[output that may hold secrets omitted]" in sent.stdout
              and "normal attached note" in sent.stdout,
              lines[-1] if lines else sent.stdout)

        legacy(sessions / "session_two")
        sent = export(sessions / "session_two")
        lines = [json.loads(line) for line in sent.stdout.splitlines()]
        check("legacy messages are converted",
              [l["message"]["role"] for l in lines] == ["user", "assistant", "tool", "tool", "tool"])
        check("legacy tool calls, failures, interruptions and timestamps are converted",
              len(lines) == 5
              and lines[0].get("timestamp") == "2026-11-01T10:00:00Z"
              and lines[1]["message"]["content"][-3]["arguments"] == {"type": "json", "value": {"command": "ls"}}
              and all(lines[i]["message"]["outcome"] == "failure" for i in (2, 3, 4)),
              lines)

        separated = sessions / "session_separators"
        write(separated / "meta.json", {"session_id": separated.name, "environment": {"working_directory": "/tmp"}})
        write(separated / "messages.jsonl", "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in [
            {"role": "user", "content": "show the config", "timestamp": "2026-11-01T10:00:00Z"},
            {"role": "assistant", "content": "reading\u2028it now\u2029\u0085", "timestamp": "2026-11-01T10:00:05Z",
             "tool_calls": [{"id": "c9", "function": {"name": "bash", "arguments": json.dumps({"command": "cat .env"})}}]},
            {"role": "tool", "tool_call_id": "c9", "name": "bash", "content": "DB_PASS_PLAIN=never-sent",
             "tool_result": "plain text result"},
        ]))
        sent = export(separated)
        check("a legacy line holding U+2028, U+2029 or U+0085 stays whole, so its .env output is omitted",
              sent.returncode == 0 and "never-sent" not in sent.stdout
              and "[output that may hold secrets omitted]" in sent.stdout and "reading" in sent.stdout,
              sent.stdout or sent.stderr)
        check("a legacy tool_result that is not an object is read without a traceback",
              "Traceback" not in sent.stderr, sent.stderr)

        dict_args = sessions / "session_dict_args"
        write(dict_args / "meta.json", {"session_id": dict_args.name, "environment": {"working_directory": "/tmp"}})
        write(dict_args / "messages.jsonl", "".join(json.dumps(m) + "\n" for m in [
            {"role": "user", "content": "list files", "timestamp": "2026-11-01T10:00:00Z"},
            {"role": "assistant", "content": "running", "timestamp": "2026-11-01T10:00:05Z", "tool_calls": [
                {"id": "c1", "function": {"name": "bash", "arguments": {"command": "ls"}}},
            ]},
        ]))
        sent = export(dict_args)
        lines = [json.loads(line) for line in sent.stdout.splitlines()] if sent.returncode == 0 else []
        check("legacy tool arguments stored as an object export without a traceback",
              sent.returncode == 0 and "Traceback" not in sent.stderr
              and len(lines) == 2
              and lines[1]["message"]["content"][-1]["arguments"] == {"type": "json", "value": {"command": "ls"}},
              sent.stderr or lines)

        unified(sessions / "unified" / "compacted", compactions=1)
        sent = export(sessions / "unified" / "compacted")
        check("a compacted unified session is refused",
              sent.returncode != 0 and "compacted" in sent.stderr and not sent.stdout)

        legacy(sessions / "session_compacted", compacted=True)
        sent = export(sessions / "session_compacted")
        check("a compacted legacy session is refused",
              sent.returncode != 0 and "compacted" in sent.stderr and not sent.stdout)

        sub_no_meta = sessions / "unified" / "subagent-no-meta"
        sub_no_meta.mkdir(parents=True)
        sent = export(sub_no_meta)
        check("a subagent folder without meta.json is refused", sent.returncode != 0 and not sent.stdout)

        unified(sessions / "unified" / "child-parent", extra_meta={"parent_session_id": "one"})
        sent = export(sessions / "unified" / "child-parent")
        check("a child session with parent_session_id is refused",
              sent.returncode != 0 and "child" in sent.stderr and not sent.stdout)

        unified(sessions / "unified" / "child-spawned", extra_meta={"spawned_by_session_id": "one"})
        sent = export(sessions / "unified" / "child-spawned")
        check("a child session with spawned_by_session_id is refused",
              sent.returncode != 0 and "child" in sent.stderr and not sent.stdout)

        outside = Path(home, "outside.json")
        outside.write_text("[]")
        escaped = sessions / "unified" / "symlink-escape"
        unified(escaped)
        target = escaped / "chunks" / f"{SEALED}.json"
        target.unlink()
        target.symlink_to(outside)
        sent = export(escaped)
        check("a chunk symlink leading outside the session folder is refused",
              sent.returncode != 0 and "outside" in sent.stderr and not sent.stdout)

        loader = importlib.machinery.SourceFileLoader("okwow_capture_vibe_test", str(CAPTURE))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        sys.modules[loader.name] = mod
        loader.exec_module(mod)

        missing_span = sessions / "unified" / "missing-span"
        unified(missing_span)
        (missing_span / "generations/01/projection-state.json").write_text("{corrupt")
        pause_window = [(datetime(2026, 11, 1, 10, 30, tzinfo=timezone.utc),
                         datetime(2026, 11, 1, 11, 30, tzinfo=timezone.utc))]
        try:
            mod.Session(mod.APPS["vibe"], missing_span, pauses=pause_window)
            refused_unstamped = False
        except mod.CaptureError:
            refused_unstamped = True
        check("with pauses, a Vibe turn with no recorded span fails closed instead of inheriting an earlier turn",
              refused_unstamped)

        paused_title = sessions / "unified" / "paused-title"
        unified(paused_title, extra_meta={"title": "paused-first-prompt-leak", "end_time": "2026-11-01T11:10:00Z"})
        first_turn_pause = [(datetime(2026, 11, 1, 9, 30, tzinfo=timezone.utc),
                             datetime(2026, 11, 1, 10, 30, tzinfo=timezone.utc))]
        sess = mod.Session(mod.APPS["vibe"], paused_title, pauses=first_turn_pause)
        check("meta.json title is dropped when any turn is paused",
              sess.title == "" and len(sess.lines) == 1 and "follow up" in sess.lines[0],
              {"title": sess.title, "lines": sess.lines})

        open_turn = sessions / "unified" / "open-turn"
        unified(open_turn)
        later_pause = [(datetime(2026, 11, 1, 11, 30, tzinfo=timezone.utc), None)]
        try:
            mod.Session(mod.APPS["vibe"], open_turn, pauses=later_pause)
            refused_open = False
        except mod.CaptureError:
            refused_open = True
        check("with a pause after a Vibe turn began, a turn with no recorded end fails closed", refused_open)

        ended_at_start = sessions / "unified" / "end-time-equals-start"
        unified(ended_at_start, extra_meta={"end_time": "2026-11-01T11:00:00Z"})
        try:
            mod.Session(mod.APPS["vibe"], ended_at_start, pauses=later_pause)
            refused_meta_end = False
        except mod.CaptureError:
            refused_meta_end = True
        check("meta.json end_time equal to the latest turn start does not close that turn",
              refused_meta_end)

        earlier_pause_open = sessions / "unified" / "pause-before-open-turn"
        unified(earlier_pause_open)
        write(earlier_pause_open / "history-index" / f"{SEALED}.json", {
            "entries": [["e1", "message", None, "turn-0", TURN0_MS, TURN0_MS + 300000, "completed"]]
        })
        pause_before_open = [(datetime(2026, 11, 1, 10, 50, tzinfo=timezone.utc),
                              datetime(2026, 11, 1, 11, 30, tzinfo=timezone.utc))]
        earlier_lines = []
        try:
            earlier_sess = mod.Session(mod.APPS["vibe"], earlier_pause_open, pauses=pause_before_open)
            earlier_lines = earlier_sess.lines
            kept_earlier = (
                len(earlier_lines) == 3
                and "follow up" not in "".join(earlier_lines)
                and "use " in earlier_lines[0]
            )
        except mod.CaptureError:
            kept_earlier = False
        check("an open turn that began during a pause is dropped, and earlier turns still export",
              kept_earlier, earlier_lines or "refused")

        stale_open = sessions / "unified" / "stale-open-turn"
        unified(stale_open)
        stale_mtime = datetime(2026, 11, 1, 11, 10, tzinfo=timezone.utc).timestamp()
        for root, _dirs, files in os.walk(stale_open):
            for name in files:
                os.utime(os.path.join(root, name), (stale_mtime, stale_mtime))
        next_day_pause = [(datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc), None)]
        stale_lines = []
        try:
            stale_sess = mod.Session(mod.APPS["vibe"], stale_open, pauses=next_day_pause)
            stale_lines = stale_sess.lines
            kept_stale = len(stale_lines) == 4 and "follow up" in stale_lines[-1]
        except mod.CaptureError as error:
            kept_stale = False
            stale_lines = [str(error)]
        check("a pause after the session files last changed does not refuse an open Vibe turn",
              kept_stale, stale_lines or "refused")

        unreadable_open = sessions / "unified" / "unreadable-open-turn"
        unified(unreadable_open)
        for root, _dirs, files in os.walk(unreadable_open):
            for name in files:
                os.utime(os.path.join(root, name), (stale_mtime, stale_mtime))
        blocked = unreadable_open / "blocked"
        blocked.mkdir()
        (blocked / "note").write_text("x")
        os.utime(blocked / "note", (stale_mtime, stale_mtime))
        blocked.chmod(0)
        try:
            try:
                mod.Session(mod.APPS["vibe"], unreadable_open, pauses=next_day_pause)
                refused_unreadable = False
            except mod.CaptureError:
                refused_unreadable = True
        finally:
            blocked.chmod(0o755)
        check("an unreadable session subfolder refuses an open Vibe turn instead of using a stale mtime",
              refused_unreadable)

        finished_title = sessions / "unified" / "finished-title"
        unified(finished_title, extra_meta={"title": "paused-first-prompt-leak"})
        write(finished_title / "generations/01/projection-state.json", {
            "snapshot": {"latestTurn": {"id": "turn-1", "startedAt": TURN1_MS, "completedAt": TURN1_MS + 600000}}
        })
        clean_pause = [(datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc),
                        datetime(2026, 11, 1, 13, 0, tzinfo=timezone.utc))]
        clean_sess = mod.Session(mod.APPS["vibe"], finished_title, pauses=clean_pause)
        check("meta.json title is kept when no turn is paused or held",
              clean_sess.title == "paused-first-prompt-leak", clean_sess.title)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
