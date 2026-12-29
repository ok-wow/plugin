#!/usr/bin/env python3

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import importlib.machinery
import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugins" / "okwow"
FIXTURES = ROOT / "tests" / "fixtures"
# EXTERNAL(gitleaks): no rule matches a token split by U+2063, so a commit can carry one
SEPARATOR = "\u2063"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8").replace(SEPARATOR, "")
SPACE = {"id": "space:11111111-1111-1111-1111-111111111111", "label": "My Workspace"}
START_FIELDS = {"folder", "repository", "repository_root", "project"}


def start_error(start: Any) -> str:
    if start is None:
        return ""
    if not isinstance(start, dict) or set(start) - START_FIELDS:
        return f"unexpected start fields: {start}"
    folder, root = start.get("folder"), start.get("repository_root")
    if not isinstance(folder, str) or not folder.startswith("/") or len(folder) > 1024:
        return "folder must be an absolute path of at most 1024 characters"
    if "repository" in start and not (isinstance(start["repository"], str) and 0 < len(start["repository"]) <= 512):
        return "repository must be 1 to 512 characters"
    if root is not None and not (folder == root or folder.startswith(root.rstrip("/") + "/")):
        return "repository_root must be folder or one of its parents"
    return ""


class Fake:
    def __init__(self) -> None:
        self.decide: Callable[[Any], str] = lambda start: "send"
        self.reason = "rule"
        self.offline = False
        self.deleted = ""
        self.pauses: list[dict[str, Any]] = []
        self.space: dict[str, Any] | None = SPACE
        self.space_for: Callable[[Any], dict[str, Any] | None] = lambda start: self.space
        self.settings_url = "https://app.example/settings/authorized-apps"
        self.on_settings: Callable[[], None] = lambda: None
        self.has_settings_tool = True
        self.modes: dict[str, str] = {}
        self.index: dict[str, Any] | None = {
            "groups": 1, "truncated": False,
            "index": f'- Workspace memories in "My Workspace" (in: {SPACE["id"]}, ID: group:3): Deploys'}
        self.upload_url: Callable[[str], str] = lambda base: f"{base}/upload/1"
        self.calls: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []
        self.clients: dict[str, str] = {}
        self.tokens: dict[str, str] = {}
        self.refresh: dict[str, str] = {}
        self.renewing = threading.Lock()
        self.renewal_seconds = 0.0
        self.grants: list[tuple[str, str]] = []
        self.issued = 0
        self.codes: dict[str, dict[str, Any]] = {}
        self.redirects: dict[str, list[str]] = {}
        self.refresh_ok = True
        self.sse = False
        self.puts: list[bytes] = []
        self.put_status = 200
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def reset(self) -> None:
        self.calls.clear()
        self.requests.clear()
        self.puts.clear()

    @property
    def registrations(self) -> int:
        return len(self.clients)

    def client(self, token: str) -> str:
        return self.clients.get(self.tokens.get(token, ""), "")

    def revoke(self, name: str) -> None:
        for token in [t for t in self.tokens if self.client(t) == name]:
            del self.tokens[token]

    def tools(self) -> list[str]:
        return [c["name"] for c in self.calls]

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def reply(self, status: int, body: Any = None, headers: dict[str, str] | None = None) -> None:
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                for k, v in (headers or {"Content-Type": "application/json"}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def rpc(self, message_id: Any, result: Any, headers: dict[str, str] | None = None) -> None:
                message = {"jsonrpc": "2.0", "id": message_id, "result": result}
                if not fake.sse:
                    return self.reply(200, message, {"Content-Type": "application/json", **(headers or {})})
                data = f"event: message\ndata: {json.dumps(message)}\n\n".encode()
                self.send_response(200)
                for k, v in {"Content-Type": "text/event-stream", **(headers or {})}.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def do_GET(self) -> None:  # noqa: N802
                path = urllib.parse.urlsplit(self.path)
                if path.path == "/.well-known/oauth-protected-resource/mcp":
                    return self.reply(200, {"resource": f"{fake.base}/mcp", "authorization_servers": [fake.base]})
                if path.path == "/.well-known/oauth-authorization-server":
                    return self.reply(200, {
                        "authorization_endpoint": f"{fake.base}/authorize",
                        "token_endpoint": f"{fake.base}/token",
                        "registration_endpoint": f"{fake.base}/register",
                    })
                if path.path == "/authorize":
                    q = dict(urllib.parse.parse_qsl(path.query))
                    code = f"code-{len(fake.codes) + 1}"
                    fake.codes[code] = {"client_id": q["client_id"], "redirect_uri": q["redirect_uri"],
                                        "challenge": q["code_challenge"], "used": False}
                    target = q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": q["state"]})
                    return self.reply(302, None, {"Location": target})
                self.reply(404, {})

            def do_POST(self) -> None:  # noqa: N802
                path = urllib.parse.urlsplit(self.path).path
                raw = self.body()
                if path == "/register":
                    client_id = f"client-{fake.registrations + 1}"
                    registration = json.loads(raw)
                    fake.clients[client_id] = registration.get("client_name", "")
                    fake.redirects[client_id] = registration.get("redirect_uris", [])
                    return self.reply(201, {"client_id": client_id})
                if path == "/token":
                    fields = dict(urllib.parse.parse_qsl(raw.decode()))
                    client_id = fields.get("client_id", "")
                    grant = fields.get("grant_type", "")
                    renewal = grant == "refresh_token"
                    fake.grants.append((grant, fake.clients.get(client_id, "")))
                    if grant == "authorization_code":
                        issued = fake.codes.get(fields.get("code", ""))
                        verifier = fields.get("code_verifier", "").encode()
                        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier).digest()).rstrip(b"=").decode()
                        if (not issued or issued["used"] or issued["client_id"] != client_id
                                or issued["redirect_uri"] != fields.get("redirect_uri")
                                or issued["challenge"] != challenge):
                            return self.reply(400, {"error": "invalid_grant", "error_description": "bad code"})
                        issued["used"] = True
                    with fake.renewing:
                        spent = fields.get("refresh_token") != fake.refresh.get(client_id)
                        if renewal and (spent or not fake.refresh_ok):
                            return self.reply(400, {"error": "invalid_grant"})
                        fake.issued += 1
                        token = f"access-{client_id}-{fake.issued}"
                        fake.tokens[token] = client_id
                        refresh = fake.refresh[client_id] = f"refresh-{client_id}-{fake.issued}"
                    if renewal:
                        time.sleep(fake.renewal_seconds)
                    return self.reply(200, {"access_token": token, "refresh_token": refresh, "expires_in": 3600})
                if path != "/mcp":
                    return self.reply(404, {})
                token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                if token not in fake.tokens:
                    return self.reply(401, {})
                message = json.loads(raw)
                session = self.headers.get("Mcp-Session-Id")
                query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
                fake.requests.append({"method": message.get("method"), "token": token, "session": session,
                                      "query": query})
                if "id" not in message:
                    return self.reply(202)
                if message["method"] == "initialize":
                    return self.rpc(message["id"], {
                        "protocolVersion": message["params"].get("protocolVersion"), "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake-okwow", "version": "1"}}, {"Mcp-Session-Id": "mcp-1"})
                if session != "mcp-1":
                    return self.reply(400, {"jsonrpc": "2.0", "id": message["id"],
                                            "error": {"code": -32600, "message": "missing Mcp-Session-Id"}})
                if message["method"] == "tools/list":
                    return self.rpc(message["id"], {"tools": [{"name": "get_profile", "inputSchema": {"type": "object"}}]})
                if message["method"] == "resources/read":
                    fake.calls.append({"name": "resources/read", "arguments": message["params"], "token": token})
                    if fake.index is None or message["params"]["uri"] != "okwow://memory/index/all":
                        return self.reply(503, {})
                    index = {**fake.index, "mode": fake.modes.get(fake.tokens[token], "private")}
                    return self.rpc(message["id"], {"contents": [
                        {"uri": message["params"]["uri"], "text": json.dumps(index)}]})
                name = message["params"]["name"]
                arguments = message["params"]["arguments"]
                fake.calls.append({"name": name, "arguments": arguments, "token": token})
                if fake.offline:
                    self.close_connection = True
                    return
                self.rpc(message["id"], self.tool(name, arguments))

            def tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                def ok(data: dict[str, Any]) -> dict[str, Any]:
                    return {"content": [{"type": "text", "text": json.dumps(data)}], "structuredContent": data}

                if name == "get_profile":
                    return ok({"user": {"name": "Pat", "email": "pat@example.com"}})
                def refuse(text: str) -> dict[str, Any]:
                    return {"isError": True, "content": [{"type": "text", "text": text}]}

                start = (arguments.get("session") or {}).get("start") if name == "create_content" else arguments.get("start")
                if start_error(start):
                    return refuse(start_error(start))
                if name == "get_session_capture" and fake.has_settings_tool:
                    if set(arguments) - {"start"}:
                        return refuse(f"unexpected arguments: {sorted(arguments)}")
                    fake.on_settings()
                    action = fake.decide(start)
                    return ok({"action": action, "in": fake.space_for(start) if action == "send" else None,
                               "reason": None if action == "send" else fake.reason,
                               "settings_url": fake.settings_url, "pauses": fake.pauses})
                if name in ("prepare_upload", "create_content") and "in" in arguments:
                    return refuse("capture sent its own space")
                if name in ("prepare_upload", "create_content") and fake.decide(start) != "send":
                    return refuse("Not saved: your session capture settings skip sessions started here.")
                if name == "create_content" and set(arguments["session"]) - {"id", "label", "agent", "start"}:
                    return refuse(f"unexpected session fields: {sorted(arguments['session'])}")
                if name == "prepare_upload":
                    if fake.deleted and (arguments.get("session") or {}).get("id") == fake.deleted:
                        return refuse("This session was deleted and cannot be imported again.")
                    return ok({"upload_id": "upload:1", "upload_url": fake.upload_url(fake.base),
                               "headers": {"Content-Type": "text/plain"}})
                if name == "create_content":
                    return ok({"id": "chat:22222222-2222-2222-2222-222222222222", "duplicate": False})
                return {"isError": True, "content": [{"type": "text", "text": f"Unknown tool: {name}"}]}

            def do_PUT(self) -> None:  # noqa: N802
                fake.puts.append(self.body())
                self.reply(fake.put_status, {})

        return Handler


class Relay:
    def __init__(self, command: list[str], cwd: Path, env: dict[str, str]) -> None:
        self.process = subprocess.Popen(command, cwd=cwd, env=env, text=True, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.stdout: list[str] = []
        self.lines: queue.Queue[str] = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        for line in self.process.stdout:
            self.stdout.append(line)
            self.lines.put(line)

    def send(self, message: dict[str, Any]) -> None:
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def request(self, message_id: int, method: str, params: dict[str, Any] | None = None) -> Any:
        self.send({"jsonrpc": "2.0", "id": message_id, "method": method, **({"params": params} if params else {})})
        return self.reply()

    def reply(self) -> Any:
        try:
            line = self.lines.get(timeout=30)
        except queue.Empty:
            return None
        try:
            return json.loads(line)
        except ValueError:
            return {"not json": line}

    def close(self) -> list[str]:
        self.process.stdin.close()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self.reader.join(5)
        return self.stdout


INITIALIZE = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "check", "version": "1"}}


def round_trip(relay: Relay) -> dict[str, Any]:
    replies = {"initialize": relay.request(1, "initialize", INITIALIZE)}
    relay.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    replies["tools/list"] = relay.request(2, "tools/list")
    replies["tools/call"] = relay.request(3, "tools/call", {"name": "get_profile", "arguments": {}})
    replies["stdout"] = relay.close()
    return replies


def round_trip_error(fake: Fake, replies: dict[str, Any], agent: str) -> str:
    if (replies["initialize"] or {}).get("id") != 1 or "result" not in (replies["initialize"] or {}):
        return f"initialize: {replies['initialize']}"
    if [t["name"] for t in ((replies["tools/list"] or {}).get("result") or {}).get("tools", [])] != ["get_profile"]:
        return f"tools/list: {replies['tools/list']}"
    result = (replies["tools/call"] or {}).get("result") or {}
    if (replies["tools/call"] or {}).get("id") != 3 or (result.get("structuredContent") or {}).get("user", {}).get(
            "email") != "pat@example.com":
        return f"tools/call: {replies['tools/call']}"
    if len(replies["stdout"]) != 3:
        return f"stdout: {replies['stdout']}"
    methods = [r["method"] for r in fake.requests]
    if methods != ["initialize", "notifications/initialized", "tools/list", "tools/call"]:
        return f"requests: {methods}"
    if [r["session"] for r in fake.requests] != [None, "mcp-1", "mcp-1", "mcp-1"]:
        return f"Mcp-Session-Id: {[r['session'] for r in fake.requests]}"
    if any(r["query"] != {"toolsets": "all"} for r in fake.requests):
        return f"server URL query: {[r['query'] for r in fake.requests]}"
    if {fake.client(r["token"]) for r in fake.requests} != {agent}:
        return f"signed in as {sorted({fake.client(r['token']) for r in fake.requests})}"
    return ""


class Home:
    def __init__(self, fake: Fake) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="okwow-capture-e2e-"))
        # EXTERNAL(Gemini CLI): installs the repository whole; the other apps install
        # its plugin folder
        self.ext = self.dir / "ext"
        self.plugin = self.ext / "plugins" / "okwow"
        shutil.copytree(PLUGIN, self.plugin)
        shutil.copy(ROOT / "gemini-extension.json", self.ext)
        self.server = json.loads((self.plugin / ".mcp.json").read_text())["mcpServers"]["okwow"]
        self.url = f"{fake.base}/mcp"
        browser = self.dir / "browser"
        browser.write_text('#!/bin/sh\nexec curl -fsSL -o /dev/null "$1"\n')
        browser.chmod(0o755)
        self.env = {
            "HOME": str(self.dir),
            "PATH": os.environ["PATH"],
            "BROWSER": str(browser),
            "OKWOW_CAPTURE_KEYCHAIN": "0",
            "CLAUDE_PLUGIN_ROOT": str(self.plugin),
            "OKWOW_MCP_URL": self.url,
        }
        self.config = self.dir / ".config" / "okwow"
        self.config.mkdir(parents=True)
        self.hooks = json.loads((self.plugin / "hooks" / "hooks.json").read_text())["hooks"]
        self.projects = self.dir / ".claude" / "projects" / "-repo"
        self.projects.mkdir(parents=True)
        self.codex_sessions = self.dir / ".codex" / "sessions" / "2026" / "11" / "01"
        self.codex_sessions.mkdir(parents=True)

    def repo(self, name: str, remote: str | None) -> Path:
        path = self.dir / "code" / name
        path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        if remote:
            subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
        return path

    def worktree(self, repo: Path, name: str) -> Path:
        path = self.dir / "code" / name
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "start"], check=True)
        subprocess.run([*git, "worktree", "add", "-q", str(path)], check=True)
        return path

    def codex_session(self, session_id: str, cwd: Path) -> Path:
        lines = []
        for line in fixture("planted-secrets-codex.jsonl").splitlines():
            entry = json.loads(line)
            if entry.get("type") == "session_meta":
                entry["payload"].update({"id": session_id, "cwd": str(cwd)})
            lines.append(json.dumps(entry))
        path = self.codex_sessions / f"rollout-2026-11-01T10-00-00-{session_id}.jsonl"
        path.write_text("\n".join(lines) + "\n")
        return path

    def session(self, session_id: str, cwd: Path) -> Path:
        lines = []
        for line in fixture("planted-secrets.jsonl").splitlines():
            entry = json.loads(line)
            entry["sessionId"] = session_id
            if "cwd" in entry:
                entry["cwd"] = str(cwd)
            lines.append(json.dumps(entry))
        path = self.projects / f"{session_id}.jsonl"
        path.write_text("\n".join(lines) + "\n")
        return path

    def fire(self, event: str, session_id: str = "", path: Path | str = "", cwd: Path | str = "",
             extra_env: dict[str, str] | None = None, app: str = "claude",
             project: Path | str | None = None) -> subprocess.CompletedProcess[str]:
        command = self.hooks[event][0]["hooks"][0]["command"]
        payload = {"hook_event_name": event, "session_id": session_id, "transcript_path": str(path), "cwd": str(cwd)}
        if app == "codex":
            # EXTERNAL(Codex): hooks also get fields like these; its hook schema fixes
            # SessionEnd's reason to "other"
            # TODO: send "reason": "other", so that the fixture matches what Codex sends
            payload.update({"SessionStart": {"source": "startup", "model": "gpt-5", "permission_mode": "default"},
                            "SessionEnd": {"reason": "exit"},
                            "Stop": {"turn_id": "t1", "last_assistant_message": "done", "stop_hook_active": False},
                            }.get(event, {}))
        if app == "claude":
            app_env = {"CLAUDE_CODE_ENTRYPOINT": "cli"}
            if project != "":
                app_env["CLAUDE_PROJECT_DIR"] = str(project or cwd)
        else:
            # EXTERNAL(Codex Desktop): seen in a 0.166 plugin hook's environment, not taken
            # from its docs
            app_env = {"CLAUDE_PLUGIN_DATA": str(self.dir / "plugin-data"), "CODEX_SHELL": "1",
                       "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "Codex Desktop"}
        return subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload), text=True,
                              capture_output=True, env={**self.env, **app_env, **(extra_env or {})}, timeout=15)

    # EXTERNAL(Codex 0.139): expands no variables, runs the server in `cwd` under the
    # plugin folder, and passes only a few variables plus those in `env_vars`
    def relay(self, app: str) -> Relay:
        if app == "gemini":
            server = json.loads((self.ext / "gemini-extension.json").read_text())["mcpServers"]["okwow"]
            args = [a.replace("${extensionPath}", str(self.ext)) for a in server["args"]]
            return Relay([server["command"], *args], self.dir, self.env)
        server = self.server
        if app == "claude":
            args = [a.replace("${CLAUDE_PLUGIN_ROOT}", str(self.plugin)) for a in server["args"]]
            return Relay([server["command"], *args], self.dir,
                         {**self.env, "CLAUDE_PLUGIN_ROOT": str(self.plugin), "CLAUDE_CODE_ENTRYPOINT": "cli"})
        env = {k: self.env[k] for k in ("HOME", "PATH", *server.get("env_vars", [])) if k in self.env}
        env.update({k: self.env[k] for k in ("OKWOW_CAPTURE_KEYCHAIN", "BROWSER")})
        cwd = self.plugin / server["cwd"] if "cwd" in server else self.dir
        return Relay([server["command"], *server["args"]], cwd, env)

    def capture(self, *args: str, env: dict[str, str] | None = None,
                cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-I", str(self.plugin / "scripts" / "okwow-capture"), *args],
                              text=True, capture_output=True, env={**self.env, **(env or {})}, cwd=cwd, timeout=60)

    def start(self, *args: str, env: dict[str, str] | None = None, cwd: Path | None = None) -> Any:
        done = self.capture("start", *args, env=env, cwd=cwd)
        try:
            return json.loads(done.stdout) if done.returncode == 0 else {"exit": done.returncode, "error": done.stderr}
        except ValueError:
            return {"exit": done.returncode, "stdout": done.stdout, "stderr": done.stderr}

    def log(self) -> str:
        path = self.dir / ".local" / "state" / "okwow" / "capture.log"
        return path.read_text() if path.exists() else ""

    def state(self) -> dict[str, Any]:
        path = self.dir / ".local" / "state" / "okwow" / "capture-state.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def coverage_states(self, agent: str = "Claude Code") -> Counter[str]:
        done = self.capture("coverage", "--json")
        return Counter(json.loads(done.stdout or "{}").get("agents", {}).get(agent, {}).get("states", {}))

    def token(self, agent: str = "claude") -> Path:
        return self.config / f"capture-token-{agent}.json"

    def expire(self, agent: str = "claude") -> None:
        saved = json.loads(self.token(agent).read_text())
        self.token(agent).write_text(json.dumps({**saved, "expires_at": 0}))

    def stop(self) -> None:
        subprocess.run(["pkill", "-f", str(self.plugin)], check=False)
        shutil.rmtree(self.dir, ignore_errors=True)


def wait(predicate: Callable[[], bool], seconds: float = 20) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return predicate()


def settle(seconds: float = 3) -> None:
    time.sleep(seconds)


def call(fake: Fake, tool: str) -> dict[str, Any]:
    return next((c["arguments"] for c in fake.calls if c["name"] == tool), {})


def under(start: Any, prefix: str) -> bool:
    return isinstance(start, dict) and (start.get("repository") or "").startswith(prefix)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report")
    args = parser.parse_args()
    secrets = json.loads(fixture("planted-secrets.json"))
    fake = Fake()
    home = Home(fake)
    results: list[dict[str, Any]] = []

    def case(name: str, passed: bool, detail: Any = None) -> None:
        results.append({"case": name, "pass": bool(passed), "detail": detail})
        print(f"{'PASS' if passed else 'FAIL'} {name}" + ("" if passed else f": {detail}"))

    try:
        app = home.repo("app", "git@github.com:acme/app.git")
        mirror = home.repo("mirror", "https://someone:hunter3@github.com/acme/mirror.git")
        secret = home.repo("secret", "https://github.com/acme/secret")
        loose = home.repo("loose", None)
        plain = home.dir / "code" / "plain"
        plain.mkdir()
        real = os.path.realpath

        commands = [h["command"] for groups in home.hooks.values() for g in groups for h in g["hooks"]]
        named = [c for c in commands if re.search(r"claude|codex", c.replace("CLAUDE_PLUGIN_ROOT", ""), re.I)
                 or not c.rstrip().endswith("okwow-capture\" hook")]
        case("the hook commands name no app", commands and not named, named)

        default = home.capture("status", env={"OKWOW_MCP_URL": ""})
        case("with OKWOW_MCP_URL unset the plugin talks to production",
             "Server: https://api.okwow.ai/mcp" in default.stdout, default.stdout + default.stderr)
        override = home.capture("status")
        case("OKWOW_MCP_URL points the plugin at another okWOW server", f"Server: {home.url}" in override.stdout,
             override.stdout + override.stderr)

        home.fire("Stop", "s0", home.session("s0", app), app)
        settle(1)
        case("not signed in: a turn starts nothing and sends nothing",
             not home.token().exists() and fake.registrations == 0 and not fake.calls)
        first = home.relay("claude")
        refused = first.request(1, "initialize", INITIALIZE) or {}
        lines = first.close()
        case("before sign-in the MCP server answers with an error naming the sign-in step, and writes nothing else",
             refused.get("id") == 1 and "sign in" in (refused.get("error") or {}).get("message", "").lower()
             and len(lines) == 1, lines)
        home.fire("SessionStart", "s0", "", app)
        signed_in = wait(lambda: home.token().exists() and "get_session_capture" in fake.tools())
        case("the first session signs in through the browser on its own", signed_in, home.log())
        settle(1)
        case("the MCP server and capture open one sign-in between them, named after the app",
             list(fake.clients.values()) == ["Claude Code"], fake.clients)
        fake.reset()
        shared = round_trip(home.relay("claude"))
        case("Claude Code's okWOW tools go through the relay with Claude Code's sign-in",
             not round_trip_error(fake, shared, "Claude Code"), round_trip_error(fake, shared, "Claude Code"))
        home.expire()
        fake.grants.clear()
        relay = home.relay("claude")
        refreshed = relay.request(1, "initialize", INITIALIZE) or {}
        relay.close()
        case("an expired sign-in is refreshed, never sent stale",
             fake.grants == [("refresh_token", "Claude Code")] and "result" in refreshed,
             {"grants": fake.grants, "reply": refreshed})
        saved = json.loads(home.token().read_text())
        home.token().write_text(json.dumps({**saved, "server": "http://127.0.0.1:1/mcp"}))
        fake.reset()
        relay = home.relay("claude")
        other = relay.request(1, "initialize", INITIALIZE) or {}
        relay.close()
        home.token().write_text(json.dumps(saved))
        case("a sign-in for another server is never sent", "error" in other and not fake.requests, other)
        mode = oct(home.token().stat().st_mode & 0o777) if home.token().exists() else None
        case("the token file is private", mode == "0o600", mode)
        before = fake.registrations
        home.capture("logout", "--agent", "claude")
        home.fire("SessionStart", "s0", "", app)
        settle(2)
        relay = home.relay("claude")
        signed_out = relay.request(1, "initialize", INITIALIZE) or {}
        relay.close()
        settle(2)
        case("after declining or signing out, nothing opens sign-in again",
             fake.registrations == before and not home.token().exists() and "error" in signed_out,
             {"registrations": fake.registrations, "reply": signed_out})
        done = home.capture("login", "--agent", "claude")
        case("signing in again by hand works and names the destination",
             done.returncode == 0 and SPACE["label"] in done.stdout and home.token().exists(),
             done.stdout + done.stderr)

        fake.reset()
        path = home.session("s1", app)
        home.fire("SessionEnd", "s1", path, app)
        sent = wait(lambda: "create_content" in fake.tools())
        create = call(fake, "create_content")
        case("a session is saved on session end with no setup", sent, fake.tools())
        case("it leaves the space to okWOW's settings",
             create.get("kind") == "chat" and all("in" not in c["arguments"] for c in fake.calls), create)
        case("the app is detected as Claude Code from its session folder and environment",
             create.get("session", {}).get("agent") == "Claude Code", create.get("session"))
        expected = {"folder": real(app), "repository": "github.com/acme/app", "repository_root": real(app)}
        case("its start names the folder, the remote and the repository root",
             create.get("session", {}).get("start") == expected, create.get("session"))
        case("the same start reaches get_session_capture, prepare_upload and create_content",
             call(fake, "get_session_capture").get("start") == expected
             and call(fake, "prepare_upload").get("start") == expected, fake.calls)
        case("the repository is never sent outside start", "repository" not in create.get("session", {}),
             create.get("session"))
        body = b"".join(fake.puts).decode()
        leaks = sorted(k for k, v in secrets.items() if v in body)
        case("no planted secret is uploaded", bool(body) and not leaks, leaks)
        order = fake.tools()
        case("settings are read before anything is sent",
             order[:1] == ["get_session_capture"], order)
        done = home.capture("coverage", "--json")
        counted = json.loads(done.stdout or "{}").get("agents", {}).get("Claude Code", {})
        case("an upload leaves okWOW's receipt for coverage to count",
             counted.get("receipts", 0) >= 1 and counted.get("states", {}).get("complete", 0) >= 1
             and counted.get("sent_bytes", 0) > 0, done.stdout or done.stderr)
        fake.reset()
        titled = home.session("s1t", app)
        with titled.open("a") as f:
            f.write(json.dumps({"type": "custom-title", "sessionId": "s1t",
                                "customTitle": f"fix/api\\retry:\tlogin {secrets['aws']} {secrets['gh']}"}) + "\n")
        home.fire("SessionEnd", "s1t", titled, app)
        wait(lambda: "create_content" in fake.tools())
        title = call(fake, "create_content").get("title", "")
        case("a session title with path separators or control characters is still saved, as a plain name",
             title and not re.search(r"[\\/\x00-\x1f\x7f]", title) and all(w in title for w in ("fix", "api", "login")),
             title)
        arguments = json.dumps([c["arguments"] for c in fake.calls])
        leaks = sorted(k for k, v in secrets.items() if v in arguments)
        case("no planted secret reaches okWOW's tool arguments, the session title included",
             "[REDACTED" in title and not leaks, leaks or title)

        fake.reset()
        moved = app / "packages" / "web"
        moved.mkdir(parents=True)
        path = home.session("s1m", app)
        home.fire("Stop", "s1m", path, app, project="")
        home.fire("SessionEnd", "s1m", path, moved, project="")
        wait(lambda: "create_content" in fake.tools())
        start = call(fake, "create_content").get("session", {}).get("start") or {}
        case("a session that moves keeps the folder it started in", start.get("folder") == real(app), start)

        fake.reset()
        path = home.session("s1p", app)
        home.fire("SessionEnd", "s1p", path, moved, project=app)
        wait(lambda: "create_content" in fake.tools())
        start = call(fake, "create_content").get("session", {}).get("start") or {}
        case("the app's own start folder is used over the current folder", start.get("folder") == real(app), start)

        fake.reset()
        tree = home.worktree(app, "app-feature")
        inside = tree / "pkg"
        inside.mkdir()
        home.fire("SessionEnd", "s1w", home.session("s1w", inside), inside)
        wait(lambda: "create_content" in fake.tools())
        start = call(fake, "create_content").get("session", {}).get("start")
        case("a worktree start reports the repository and the worktree's root",
             start == {"folder": real(inside), "repository": "github.com/acme/app", "repository_root": real(tree)},
             start)

        fake.reset()
        home.fire("SessionEnd", "s2", home.session("s2", mirror), mirror)
        wait(lambda: "create_content" in fake.tools())
        start = call(fake, "create_content").get("session", {}).get("start") or {}
        case("credentials in a remote URL never reach okWOW", start.get("repository") == "github.com/acme/mirror"
             and "hunter3" not in json.dumps(fake.calls), start)

        fake.reset()
        home.fire("SessionEnd", "s3", home.session("s3", loose), loose)
        wait(lambda: "create_content" in fake.tools())
        start = call(fake, "create_content").get("session", {}).get("start")
        case("a git folder with no remote sends its folder and root, no repository",
             start == {"folder": real(loose), "repository_root": real(loose)}, start)

        fake.reset()
        home.fire("SessionEnd", "s3p", home.session("s3p", plain), plain)
        wait(lambda: "create_content" in fake.tools())
        start = call(fake, "create_content").get("session", {}).get("start")
        case("a folder outside git sends its folder only", start == {"folder": real(plain)}, start)

        legacy = home.config / "capture-token.json"
        legacy.write_text(json.dumps({"server": home.url, "client_id": "client-0", "store": "file",
                                      "access_token": "legacy-access", "refresh_token": "legacy-refresh"}))
        legacy.chmod(0o600)
        claude_token = home.token().read_text()
        fake.grants.clear()
        home.fire("SessionStart", "c0", home.codex_session("c0", app), app, app="codex")
        codex_signed_in = wait(lambda: home.token("codex").exists() and "get_session_capture" in fake.tools())
        settle(1)
        case("Codex's first session signs it in as Codex, alongside Claude Code",
             codex_signed_in and sorted(set(fake.clients.values())) == ["Claude Code", "Codex"]
             and list(fake.clients.values())[-1] == "Codex", fake.clients)
        case("Codex's sign-in leaves Claude Code's sign-in as it was",
             home.token().read_text() == claude_token and all(c != "Claude Code" for _, c in fake.grants),
             fake.grants)
        case("the shared sign-in from before is removed after an app's first sign-in, and the user told to revoke it",
             not legacy.exists() and "okWOW plugin" in home.log(), home.log()[-600:])

        fake.reset()
        home.fire("SessionEnd", "s1c", home.session("s1c", app), app)
        wait(lambda: "create_content" in fake.tools())
        home.fire("SessionEnd", "c1c", home.codex_session("c1c", app), app, app="codex")
        wait(lambda: fake.tools().count("create_content") == 2)
        signed = {c["arguments"]["session"]["id"]: fake.client(c["token"]) for c in fake.calls
                  if c["name"] == "create_content"}
        case("a Claude Code session uploads as Claude Code and a Codex session as Codex",
             signed == {"s1c": "Claude Code", "c1c": "Codex"}, signed)

        for sse in (False, True):
            fake.sse = sse
            for agent, name in (("claude", "Claude Code"), ("codex", "Codex")):
                fake.reset()
                replies = round_trip(home.relay(agent))
                case(f"the relay round-trips {name}'s tool calls as {name}"
                     f" ({'event stream' if sse else 'JSON'})",
                     not round_trip_error(fake, replies, name), round_trip_error(fake, replies, name))
        fake.sse = False

        fake.reset()
        fake.grants.clear()
        fake.revoke("Codex")
        replies = round_trip(home.relay("codex"))
        case("on a 401 the relay refreshes the app's sign-in and retries",
             not round_trip_error(fake, replies, "Codex") and fake.grants == [("refresh_token", "Codex")],
             {"grants": fake.grants, "error": round_trip_error(fake, replies, "Codex")})
        fake.refresh_ok = False
        fake.revoke("Codex")
        fake.grants.clear()
        relay = home.relay("codex")
        refused = relay.request(1, "initialize", INITIALIZE) or {}
        lines = relay.close()
        fake.refresh_ok = True
        fake.reset()
        still = round_trip(home.relay("claude"))
        case("when the refresh is refused the relay answers with an error, and Claude Code's sign-in still works",
             refused.get("id") == 1 and "error" in refused and len(lines) == 1
             and home.token().read_text() == claude_token and not round_trip_error(fake, still, "Claude Code")
             and all(c != "Claude Code" for _, c in fake.grants),
             {"reply": refused, "grants": fake.grants, "claude": round_trip_error(fake, still, "Claude Code")})
        home.capture("login", "--agent", "codex")

        home.expire()
        fake.grants.clear()
        fake.renewal_seconds = 1
        relays = [home.relay("claude") for _ in range(4)]
        try:
            for relay in relays:
                relay.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INITIALIZE})
            together = [relay.reply() or {} for relay in relays]
        finally:
            for relay in relays:
                relay.close()
            fake.renewal_seconds = 0
        case("an app's processes that find its sign-in expired together renew it once, and all go through",
             fake.grants == [("refresh_token", "Claude Code")] and all("result" in reply for reply in together),
             {"grants": fake.grants, "replies": together})

        relay = home.relay("gemini")
        refused = relay.request(1, "initialize", INITIALIZE) or {}
        lines = relay.close()
        case("Gemini CLI before its sign-in gets an error naming the sign-in step, and nothing else",
             refused.get("id") == 1 and "sign in" in (refused.get("error") or {}).get("message", "").lower()
             and len(lines) == 1, lines)
        gemini_signed_in = wait(lambda: "Gemini CLI" in fake.clients.values() and home.token("gemini").exists())
        settle(1)
        fake.reset()
        replies = round_trip(home.relay("gemini"))
        case("after signing in, Gemini CLI's tools go through as Gemini CLI",
             gemini_signed_in and not round_trip_error(fake, replies, "Gemini CLI"),
             {"clients": fake.clients, "error": round_trip_error(fake, replies, "Gemini CLI")})

        fake.reset()
        codex_path = home.codex_session("c1", app)
        home.fire("SessionStart", "c1", codex_path, moved, app="codex",
                  extra_env={"CLAUDE_PROJECT_DIR": str(secret)})
        settle(1)
        home.fire("SessionEnd", "c1", codex_path, moved, app="codex",
                  extra_env={"CLAUDE_PROJECT_DIR": str(secret)})
        sent = wait(lambda: "create_content" in fake.tools())
        session = call(fake, "create_content").get("session", {})
        case("the app is detected as Codex from its session folder", sent and session.get("agent") == "Codex",
             session)
        case("a Codex session's start comes from its session_meta",
             session.get("start") == expected, session)
        body = b"".join(fake.puts).decode()
        leaks = sorted(k for k, v in secrets.items() if v in body)
        case("no planted secret in a Codex session is uploaded", bool(body) and not leaks, leaks)

        fake.reset()
        fake.on_settings = lambda: time.sleep(1.5)
        home.fire("SessionEnd", "s1a", home.session("s1a", app), app)
        home.fire("SessionEnd", "s1b", home.session("s1b", app), app)
        both = wait(lambda: fake.tools().count("create_content") == 2, 30)
        fake.on_settings = lambda: None
        ids = sorted(c["arguments"]["session"]["id"] for c in fake.calls if c["name"] == "create_content")
        case("two sessions that end back to back are both saved", both and ids == ["s1a", "s1b"], fake.tools())

        fake.reset()
        path = home.session("s1o", app)

        def add_turn() -> None:
            entry = {"type": "user", "sessionId": "s1o", "cwd": str(app), "timestamp": "2026-11-01T11:00:00Z",
                     "message": {"role": "user", "content": "written-after-settings"}}
            with path.open("a") as f:
                f.write(json.dumps(entry) + "\n")

        fake.on_settings = add_turn
        home.fire("SessionEnd", "s1o", path, app)
        wait(lambda: "create_content" in fake.tools())
        fake.on_settings = lambda: None
        case("okWOW is asked before the session's messages are read",
             "written-after-settings" in b"".join(fake.puts).decode(), fake.tools())

        fake.reset()
        fake.decide = lambda start: "skip" if under(start, "github.com/acme/secret") else "send"
        home.fire("SessionEnd", "s4", home.session("s4", secret), secret)
        settle()
        home.fire("SessionEnd", "c4", home.codex_session("c4", secret), secret, app="codex")
        settle()
        asked = [c["arguments"].get("start", {}).get("repository") for c in fake.calls
                 if c["name"] == "get_session_capture"]
        case("a session okWOW skips is never sent",
             asked == ["github.com/acme/secret"] * 2 and "prepare_upload" not in fake.tools() and not fake.puts,
             fake.calls)
        case("a skipped session is logged as skipped, not as an error",
             home.log().count("skip claude:s4") == 1 and "skip codex:c4" in home.log()
             and "error claude:s4" not in home.log(), home.log()[-600:])

        fake.reset()
        states_before = home.coverage_states()
        fake.decide = lambda start: "skip"
        fake.reason = "paused"
        home.fire("SessionEnd", "s5", home.session("s5", app), app)
        settle()
        case("capture paused in okWOW sends nothing", not fake.puts and "create_content" not in fake.tools(),
             fake.tools())
        case("a paused skip is logged as paused, not as a rule",
             "skip claude:s5: session capture is paused in okWOW" in home.log()
             and "s5: okWOW's rule" not in home.log(), home.log()[-400:])
        fake.decide = lambda start: "send"
        fake.reason = "rule"

        fake.reset()
        fake.pauses = [{"started_at": "2026-11-01T11:00:00+00:00", "ended_at": "2026-11-01T12:00:00+00:00"}]
        def try_offline(source: Path, harness: str) -> None:
            fake.offline = True
            failed = home.capture("upload", str(source))
            fake.offline = False
            case(f"{harness} offline during pause sends no file",
                 failed.returncode != 0 and not fake.puts and fake.tools() == ["get_session_capture"])
            fake.reset()

        paused = home.projects / "s5p.jsonl"
        turns = [("2026-11-01T10:59:59.500Z", "before-the-pause"), ("2026-11-01T11:00:00.000Z", "during-the-pause"),
                 ("2026-11-01T12:00:00.000Z", "after-the-pause")]
        with paused.open("w") as f:
            for at, text in turns:
                if text == "after-the-pause":
                    f.flush()
                    try_offline(paused, "claude")
                for kind in ("user", "assistant"):
                    f.write(json.dumps({"type": kind, "sessionId": "s5p", "cwd": str(app), "timestamp": at,
                                        "message": {"role": kind, "content": f"{kind} {text}"}}) + "\n")
                if text == "before-the-pause":
                    f.write(json.dumps({"type": "custom-title", "customTitle": "title-early-in-the-pause",
                                        "sessionId": "s5p"}) + "\n")
                if text == "after-the-pause":
                    f.write(json.dumps({"type": "custom-title", "customTitle": "title-early-in-the-pause",
                                        "sessionId": "s5p"}) + "\n")
                    f.write(json.dumps({"type": "user", "sessionId": "s5p", "cwd": str(app), "isCompactSummary": True,
                                        "timestamp": "2026-11-01T12:00:02Z",
                                        "message": {"role": "user", "content": "summary-restating-the-pause"}}) + "\n")
                if text == "during-the-pause":
                    f.write(json.dumps({"type": "custom-title", "customTitle": "title-during-the-pause",
                                        "sessionId": "s5p"}) + "\n")
                    f.write(json.dumps({"type": "assistant", "sessionId": "s5p", "cwd": str(app),
                                        "timestamp": "2026-11-01T11:59:59Z",
                                        "message": {"role": "assistant", "content": [
                                            {"type": "tool_use", "id": "tu-pause-env", "name": "Read",
                                             "input": {"file_path": "/app/.env"}}]}})+ "\n")
                    f.write(json.dumps({"type": "user", "sessionId": "s5p", "cwd": str(app),
                                        "timestamp": "2026-11-01T12:00:01Z",
                                        "message": {"role": "user", "content": [
                                            {"type": "tool_result", "tool_use_id": "tu-pause-env",
                                             "content": "PLAIN_ENV_VALUE=never-upload-from-paused-call"}]}}) + "\n")
        home.fire("SessionEnd", "s5p", paused, app)
        wait(lambda: "create_content" in fake.tools())
        body = b"".join(fake.puts).decode()
        sent = json.dumps([c["arguments"] for c in fake.calls]) + body
        case("a session resumed after a pause sends what came before and after it, and nothing written inside it",
             "before-the-pause" in body and "after-the-pause" in body and "during-the-pause" not in sent,
             body[-600:])
        case("a tool result arriving after a pause for a call started during the pause is dropped",
             "never-upload-from-paused-call" not in sent, body[-600:])
        case("an untimed title set early in a pause is dropped, along with later copies of it",
             "title-early-in-the-pause" not in sent, sent[-600:])
        case("a compaction summary written after a pause is dropped",
             "summary-restating-the-pause" not in sent, body[-600:])

        fake.reset()
        codex_paused = home.codex_sessions / "rollout-c5p.jsonl"
        with codex_paused.open("w") as f:
            f.write(json.dumps({"type": "session_meta", "timestamp": "2026-11-01T11:05:00Z",
                                "payload": {"id": "c5p", "cwd": str(app), "originator": "codex-during-pause-meta"}}) + "\n")
            f.write(json.dumps({"type": "response_item", "timestamp": "2026-11-01T11:05:01Z",
                                "payload": {"type": "message", "role": "user",
                                            "content": [{"type": "input_text", "text": "codex-during-pause"}]}}) + "\n")
            f.write(json.dumps({"type": "response_item", "timestamp": "2026-11-01T11:59:59Z",
                                "payload": {"type": "function_call", "call_id": "fc-pause-env",
                                            "name": "exec_command", "arguments": json.dumps({"cmd": "cat .env"})}}) + "\n")
            f.flush()
            try_offline(codex_paused, "codex")
            f.write(json.dumps({"type": "response_item", "timestamp": "2026-11-01T12:00:01Z",
                                "payload": {"type": "function_call_output", "call_id": "fc-pause-env",
                                            "output": "CODEX_ENV_VALUE=never-upload-codex-paused-call"}}) + "\n")
            f.write(json.dumps({"type": "response_item", "timestamp": "2026-11-01T12:00:05Z",
                                "payload": {"type": "message", "role": "user",
                                            "content": [{"type": "input_text", "text": "codex-after-pause"}]}}) + "\n")
        home.fire("SessionEnd", "c5p", codex_paused, app, app="codex")
        wait(lambda: "create_content" in fake.tools())
        codex_body = b"".join(fake.puts).decode()
        codex_sent = json.dumps([c["arguments"] for c in fake.calls]) + codex_body
        case("a Codex session started during a pause still uploads post-pause turns and drops paused call outputs",
             call(fake, "create_content").get("session", {}).get("id") == "c5p"
             and "codex-after-pause" in codex_body
             and "codex-during-pause" not in codex_sent
             and "never-upload-codex-paused-call" not in codex_sent,
             codex_body[-600:])

        for harness, source, sid, allowed in (
            ("claude", paused, "s5p", "after-the-pause"),
            ("codex", codex_paused, "c5p", "codex-after-pause"),
        ):
            history = ("history", str(source), "--harness", harness, "--project", str(app),
                       "--since", "2026-11-01", "--until", "2026-11-02")
            fake.reset()
            home.capture(*history)
            case(f"{harness} history requires confirmation locally", not fake.calls and not fake.puts)
            fake.has_settings_tool = False
            offline = home.capture(*history, "--confirm")
            case(f"{harness} history cannot send without pause settings",
                 offline.returncode != 0 and not fake.puts and "get_session_capture" in fake.tools())
            fake.has_settings_tool = True
            for command in (("upload", str(source)), (*history, "--confirm")):
                fake.reset()
                result = home.capture(*command)
                wire = json.dumps([c["arguments"] for c in fake.calls]) + b"".join(fake.puts).decode()
                case(f"{harness} {command[0]} after restart omits paused metadata, calls, results and summaries",
                     result.returncode == 0 and len(fake.puts) == 1 and allowed.encode() in fake.puts[0]
                     and all(word not in wire for word in ("during-the-pause", "title-early-in-the-pause",
                             "summary-restating-the-pause", "codex-during-pause", "never-upload", "pause-env")),
                     fake.tools())
                fake.reset()
                fake.deleted = sid
                home.capture(*command)
                case(f"{harness} {command[0]} checks deletion before PUT",
                     "prepare_upload" in fake.tools() and not fake.puts and "create_content" not in fake.tools())
                fake.deleted = ""
            for option, value in (("--project", str(secret)), ("--since", "2026-11-02"), ("--until", "2026-10-31")):
                fake.reset()
                changed = list(history)
                changed[changed.index(option) + 1] = value
                home.capture(*changed, "--confirm")
                case(f"{harness} history respects {option}", not fake.puts and "prepare_upload" not in fake.tools())

        fake.reset()
        child = home.codex_sessions / "rollout-child.jsonl"
        meta, *lines = codex_paused.read_text().splitlines()
        child_meta = json.loads(meta)
        child_meta["payload"]["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}}
        child.write_text("\n".join([json.dumps(child_meta), *lines]) + "\n")
        home.capture("history", str(child), "--harness", "codex", "--project", str(app),
                     "--since", "2026-11-01", "--until", "2026-11-02", "--confirm")
        case("history holds a Codex child even when its project is approved", not fake.puts)
        child.unlink()
        private = app / "excluded-history"
        private.mkdir()
        fake.decide = lambda start: "skip" if start.get("folder") in (real(private), real(secret)) else "send"
        link = app / "outside-history"
        link.symlink_to(secret, target_is_directory=True)
        for label, fields in (("unknown", {"cwd": ""}), ("symlink", {"cwd": str(link)}),
                              ("excluded subfolder", {"cwd": str(private)}), ("mixed ids", {"sessionId": "deleted"}),
                              ("undated", {"timestamp": None}), ("child", {"isSidechain": True})):
            fake.reset()
            path = home.projects / f"held-{label}.jsonl"
            record = {"type": "user", "sessionId": path.stem, "cwd": str(app),
                      "timestamp": "2026-11-01T14:00:00Z", "message": {"role": "user", "content": "held-history"}}
            path.write_text(json.dumps(record) + "\n" + json.dumps({**record, **fields}) + "\n")
            home.capture("history", str(path), "--harness", "claude", "--project", str(app),
                         "--since", "2026-11-01", "--until", "2026-11-02", "--confirm")
            case(f"history holds {label} scope even with a permitted first turn",
                 not fake.puts and "prepare_upload" not in fake.tools())
            if label == "excluded subfolder":
                fake.reset()
                home.capture("upload", str(path))
                case("manual upload holds the turn in a denied subfolder of an approved repository",
                     len(fake.puts) == 1 and fake.puts[0].count(b"held-history") == 1)
            path.unlink()
        fake.decide = lambda start: "send"

        def claude_turns(name: str, cwd: Path, *blocks: dict[str, Any], title: str = "") -> Path:
            path = home.projects / f"{name}.jsonl"
            record = {"type": "user", "sessionId": name, "cwd": str(cwd), "timestamp": "2026-11-01T15:00:00Z",
                      "message": {"role": "user", "content": f"{name}-first-turn"}}
            lines = [record, {**record, "type": "assistant", "timestamp": "2026-11-01T15:00:02Z",
                              "message": {"role": "assistant", "content": f"{name}-first-answer"}}]
            if title:
                lines.append({"type": "custom-title", "customTitle": title, "sessionId": name})
            lines.append({**record, "timestamp": "2026-11-01T15:00:04Z",
                          "message": {"role": "user", "content": f"{name}-tool-turn"}})
            lines.append({**record, "type": "assistant", "timestamp": "2026-11-01T15:00:05Z",
                          "message": {"role": "assistant", "content": list(blocks)}})
            lines.append({**record, "timestamp": "2026-11-01T15:01:00Z",
                          "message": {"role": "user", "content": f"{name}-after-the-tools"}})
            path.write_text("".join(json.dumps(line) + "\n" for line in lines))
            return path

        def tool(name: str, **arguments: str) -> dict[str, Any]:
            return {"type": "tool_use", "id": f"tu-{len(arguments)}-{name}", "name": name, "input": arguments}

        fake.reset()
        subfolder = app / "packages" / "api"
        subfolder.mkdir(parents=True)
        fake.decide = lambda start: "send" if start.get("folder") == real(subfolder) else "skip"
        fake.reason = "unapproved"
        rooted = claude_turns("s-sub-root", subfolder, tool("Read", file_path=str(app / "README.md")))
        home.capture("upload", str(rooted))
        case("a session started in a repository subfolder sends after it reads the repository root",
             len(fake.puts) == 1 and b"s-sub-root-after-the-tools" in fake.puts[0]
             and not home.state()["sessions"].get("claude:s-sub-root", {}).get("held_reason"), fake.tools())
        fake.reason = "rule"
        fake.decide = lambda start: "send"

        fake.reset()
        elsewhere = home.repo("elsewhere", "git@github.com:acme/elsewhere.git")
        other_space = {"id": "space:33333333-3333-3333-3333-333333333333", "label": "Other team"}
        fake.space_for = lambda start: other_space if start.get("folder") == real(elsewhere) else SPACE
        crossing = claude_turns("s-other-space", app, tool("Read", file_path=str(elsewhere / "notes.md")))
        home.fire("SessionEnd", "s-other-space", crossing, app)
        wait(lambda: "create_content" in fake.tools())
        case("a turn reading a repository that okWOW files in another space is held",
             len(fake.puts) == 1 and b"s-other-space-first-turn" in fake.puts[0]
             and b"s-other-space-after-the-tools" not in fake.puts[0]
             and home.state()["sessions"].get("claude:s-other-space", {}).get("held_reason") == "mixed_project",
             fake.puts)
        fake.reset()
        home.capture("sweep", "--idle-minutes", "0", "--only", "claude:s-other-space")
        case("sweep does not send again a session held at a repository in another space",
             not fake.puts and "prepare_upload" not in fake.tools(), fake.tools())
        fake.reset()
        refused = home.capture("history", str(crossing), "--harness", "claude", "--project", str(app),
                               "--since", "2026-11-01", "--until", "2026-11-02", "--confirm")
        case("history refuses a session reaching a repository in another space and names its folder",
             not fake.puts and real(elsewhere) in refused.stderr, refused.stderr)
        fake.space_for = lambda start: fake.space

        fake.reset()
        neutral = claude_turns("s-neutral-history", app, tool("Bash", command="ls /tmp && cat /usr/share/dict/words"),
                               tool("Read", file_path="/usr/bin/python3"), title="history-title-kept")
        sent = home.capture("history", str(neutral), "--harness", "claude", "--project", str(app),
                            "--since", "2026-11-01", "--until", "2026-11-02", "--confirm")
        case("history sends a session that read /tmp and /usr, as automatic capture does",
             sent.returncode == 0 and len(fake.puts) == 1 and b"s-neutral-history-after-the-tools" in fake.puts[0],
             sent.stderr)
        case("history keeps a title set between dated turns",
             call(fake, "create_content").get("title") == "history-title-kept", call(fake, "create_content"))
        case("history logs its receipt locally",
             "history claude:s-neutral-history: uploaded as chat:" in home.log()
             and home.state()["sessions"].get("claude:s-neutral-history", {}).get("receipt", {}).get("history"),
             home.log()[-300:])

        fake.reset()
        stale = claude_turns("s-stale", app)
        month_ago = time.time() - 40 * 86400
        os.utime(stale, (month_ago, month_ago))
        old = home.capture("upload", str(stale))
        case("upload refuses a session last written more than 30 days ago and points to history",
             old.returncode != 0 and not fake.calls and "history" in old.stderr, old.stderr)

        fake.reset()
        gone = claude_turns("s-gone", app)
        fake.deleted = "s-gone"
        home.fire("SessionEnd", "s-gone", gone, app)
        wait(lambda: "skip claude:s-gone" in home.log())
        record = home.state()["sessions"].get("claude:s-gone", {})
        case("a session okWOW refuses as deleted is skipped as deleted, not failed",
             not fake.puts and record.get("skip_reason") == "deleted" and "error claude:s-gone" not in home.log()
             and home.coverage_states().get("excluded_deleted") == 1, {"record": record, "log": home.log()[-300:]})
        with gone.open("a") as f:
            f.write(json.dumps({"type": "user", "sessionId": "s-gone", "cwd": str(app),
                                "timestamp": "2026-11-01T16:00:00Z",
                                "message": {"role": "user", "content": "written after the deletion"}}) + "\n")
        fake.reset()
        home.capture("sweep", "--idle-minutes", "0", "--only", "claude:s-gone")
        case("a session deleted in okWOW is not offered to okWOW again", "prepare_upload" not in fake.tools(),
             fake.tools())
        fake.deleted = ""

        for label, cwd, sends in (("an approved subfolder", subfolder, True),
                                  ("a removed folder inside the repository", app / "removed-worktree", True),
                                  ("a folder that no longer exists elsewhere", home.dir / "gone-elsewhere", False)):
            fake.reset()
            rollout = home.codex_sessions / f"rollout-turn-context-{len(label)}.jsonl"
            rollout.write_text("".join(json.dumps(line) + "\n" for line in (
                {"type": "session_meta", "timestamp": "2026-11-01T15:00:00Z",
                 "payload": {"id": f"tc-{len(label)}", "cwd": str(app)}},
                {"type": "response_item", "timestamp": "2026-11-01T15:00:01Z",
                 "payload": {"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": "codex-before-the-move"}]}},
                {"type": "response_item", "timestamp": "2026-11-01T15:00:01Z",
                 "payload": {"type": "message", "role": "assistant",
                             "content": [{"type": "output_text", "text": "codex-answer-before-the-move"}]}},
                {"type": "response_item", "timestamp": "2026-11-01T15:00:02Z",
                 "payload": {"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": "codex-turn-that-moves"}]}},
                {"type": "turn_context", "timestamp": "2026-11-01T15:00:02Z", "payload": {"cwd": str(cwd)}},
                {"type": "response_item", "timestamp": "2026-11-01T15:00:03Z",
                 "payload": {"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": "codex-after-the-move"}]}},
            )))
            home.capture("upload", str(rollout))
            body = b"".join(fake.puts)
            case(f"a Codex turn moving to {label} {'sends' if sends else 'is held'}",
                 len(fake.puts) == 1 and b"codex-before-the-move" in body
                 and (b"codex-after-the-move" in body) == sends, body[-300:])
            rollout.unlink()

        fake.reset()
        wholly = home.projects / "s5w.jsonl"
        with wholly.open("w") as f:
            for kind in ("user", "assistant"):
                f.write(json.dumps({"type": kind, "sessionId": "s5w", "cwd": str(app), "timestamp": "2026-11-01T11:30:00Z",
                                    "message": {"role": kind, "content": f"{kind} wholly-in-the-pause"}}) + "\n")
        home.fire("SessionEnd", "s5w", wholly, app)
        wait(lambda: "skip claude:s5w" in home.log())
        case("a session written wholly inside a pause is skipped as paused, not failed",
             not fake.puts and "skip claude:s5w: written while capture was paused" in home.log()
             and "error claude:s5w" not in home.log()
             and home.state()["sessions"].get("claude:s5w", {}).get("skipped") == "skip",
             home.log()[-400:])

        fake.reset()
        after_old_pause = home.projects / "s5o.jsonl"
        after_old_pause.write_text(
            json.dumps({"type": "file-history-snapshot", "snapshot": {"timestamp": "2026-11-02T09:00:00Z"}}) + "\n"
            + json.dumps({"type": "custom-title", "customTitle": "title-after-an-old-pause", "sessionId": "s5o"}) + "\n"
            + "".join(json.dumps({"type": kind, "sessionId": "s5o", "cwd": str(app), "timestamp": at, **extra,
                                  "message": {"role": kind, "content": text}}) + "\n"
                      for kind, at, text, extra in [
                          ("user", "2026-11-02T09:00:01Z", "prompt-after-an-old-pause", {}),
                          ("assistant", "2026-11-02T09:00:05Z", "answer-after-an-old-pause", {}),
                          ("user", "2026-11-02T09:30:00Z", "summary-after-an-old-pause", {"isCompactSummary": True}),
                      ]))
        home.fire("SessionEnd", "s5o", after_old_pause, app)
        wait(lambda: "create_content" in fake.tools())
        old_body = b"".join(fake.puts).decode()
        case("leading untimed lines of a session that began after a pause ended are not treated as paused",
             "summary-after-an-old-pause" in old_body
             and call(fake, "create_content").get("title") == "title-after-an-old-pause",
             old_body[-600:])
        fake.pauses = []

        fake.reset()
        regrown = home.session("s5r", app)
        home.fire("SessionEnd", "s5r", regrown, app)
        wait(lambda: "create_content" in fake.tools())
        with regrown.open("a") as f:
            f.write(json.dumps({"type": "user", "sessionId": "s5r", "cwd": str(app), "timestamp": "2026-11-01T13:00:00Z",
                                "message": {"role": "user", "content": "written after sending"}}) + "\n")
        fake.decide = lambda start: "skip"
        fake.reset()
        home.fire("SessionEnd", "s5r", regrown, app)
        wait(lambda: "skip claude:s5r" in home.log())
        fake.decide = lambda start: "send"

        fake.reset()
        failing = home.session("s5f", app)
        home.fire("SessionEnd", "s5f", failing, app)
        wait(lambda: "create_content" in fake.tools())
        with failing.open("a") as f:
            f.write(json.dumps({"type": "user", "sessionId": "s5f", "cwd": str(app), "timestamp": "2026-11-01T13:00:00Z",
                                "message": {"role": "user", "content": "written after sending"}}) + "\n")
        fake.put_status = 500
        fake.reset()
        home.fire("SessionEnd", "s5f", failing, app)
        wait(lambda: "error claude:s5f" in home.log())
        fake.put_status = 200
        grown = home.coverage_states() - states_before
        case("coverage counts what upload recorded: paused skips, a rule skip after a receipt, a failed re-upload",
             grown["excluded_paused"] == 2 and grown["excluded_rule"] == 1 and grown["stalled"] == 1
             and not grown["late"],
             dict(grown))
        fake.reset()
        home.fire("SessionEnd", "s5f", failing, app)
        wait(lambda: "create_content" in fake.tools())

        fake.reset()
        unapproved_repo = home.repo("unapproved", "https://github.com/acme/unapproved")
        unapproved_allowed = False
        fake.decide = lambda start: "send" if (unapproved_allowed or (start and not under(start, "github.com/acme/unapproved"))) else "skip"
        fake.reason = "unapproved"
        unapproved_path = home.session("s5u", unapproved_repo)
        unapproved_path2 = home.session("s5u2", unapproved_repo)
        first_start = home.fire("SessionStart", "s5u", unapproved_path, unapproved_repo)
        second_start = home.fire("SessionStart", "s5u2", unapproved_path2, unapproved_repo)
        case("SessionStart asks once when a folder has no rule yet",
             "no rule" in first_start.stdout and second_start.stdout == "",
             {"first": first_start.stdout, "second": second_start.stdout})
        home.fire("SessionEnd", "s5u", unapproved_path, unapproved_repo)
        settle()
        cov_unapproved = json.loads(home.capture("coverage", "--json").stdout)["agents"]["Claude Code"]["states"]
        case("an unapproved folder is held locally as pending_consent and sends nothing",
             not fake.puts and "prepare_upload" not in fake.tools()
             and cov_unapproved.get("pending_consent", 0) >= 1,
             {"tools": fake.tools(), "states": cov_unapproved})
        status_unapproved = home.capture("status")
        case("status describes unapproved default as waiting for approval, not paused",
             "approve" in status_unapproved.stdout.lower() and "paused" not in status_unapproved.stdout.lower(),
             status_unapproved.stdout)
        unapproved_allowed = True
        home.capture("sweep", "--idle-minutes", "0")
        uploaded_after = wait(lambda: "create_content" in fake.tools())
        case("once approved, sweep uploads the held session without modifying the file",
             uploaded_after and any(c["name"] == "create_content" and c["arguments"].get("session", {}).get("id") == "s5u"
                                    for c in fake.calls),
             [(c["name"], c["arguments"].get("session", {}).get("id")) for c in fake.calls])
        fake.decide = lambda start: "send"
        fake.reason = "rule"

        fake.reset()
        secret_file = secret / "private.txt"
        secret_file.write_text("TOP_SECRET_PROJECT_FILE\n")
        secret_allowed = False
        fake.decide = lambda start: "send" if (secret_allowed or not under(start, "github.com/acme/secret")) else "skip"
        mixed_claude = home.projects / "s5m.jsonl"
        with mixed_claude.open("w") as f:
            f.write(json.dumps({"type": "user", "sessionId": "s5m", "cwd": str(app), "timestamp": "2026-11-01T10:00:00Z",
                                "message": {"role": "user", "content": "clean-turn-before-crossing"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "sessionId": "s5m", "cwd": str(app), "timestamp": "2026-11-01T10:00:05Z",
                                "message": {"role": "assistant", "content": "clean-answer-before-crossing"}}) + "\n")
            f.write(json.dumps({"type": "user", "sessionId": "s5m", "cwd": str(app), "timestamp": "2026-11-01T10:01:00Z",
                                "message": {"role": "user", "content": "crossing-turn-prompt"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "sessionId": "s5m", "cwd": str(app), "timestamp": "2026-11-01T10:01:05Z",
                                "message": {"role": "assistant", "content": [
                                    {"type": "tool_use", "id": "tu-mix", "name": "Read",
                                     "input": {"file_path": str(secret_file)}}]}}) + "\n")
            f.write(json.dumps({"type": "user", "sessionId": "s5m", "cwd": str(app), "timestamp": "2026-11-01T10:01:06Z",
                                "message": {"role": "user", "content": [
                                    {"type": "tool_result", "tool_use_id": "tu-mix", "content": "crossed-secret-content"}]}}) + "\n")
            f.write(json.dumps({"type": "user", "sessionId": "s5m", "cwd": str(app), "timestamp": "2026-11-01T10:02:00Z",
                                "message": {"role": "user", "content": "subsequent-turn-after-crossing"}}) + "\n")
        home.fire("SessionEnd", "s5m", mixed_claude, app)
        wait(lambda: "create_content" in fake.tools())
        mixed_body = b"".join(fake.puts).decode()
        cov_mixed = json.loads(home.capture("coverage", "--json").stdout)["agents"]["Claude Code"]["states"]
        case("a Claude turn crossing into an excluded project holds that turn and everything after it",
             "clean-turn-before-crossing" in mixed_body
             and "crossing-turn-prompt" not in mixed_body
             and "crossed-secret-content" not in mixed_body
             and "subsequent-turn-after-crossing" not in mixed_body
             and cov_mixed.get("held_mixed_project", 0) >= 1,
             {"body": mixed_body[-500:], "states": cov_mixed})

        fake.reset()
        home.capture("sweep", "--idle-minutes", "0")
        case("a held mixed-project session is not re-uploaded on sweep while the offending project is still excluded",
             not fake.puts and "prepare_upload" not in fake.tools(), fake.tools())

        fake.reset()
        notes_dir = home.dir / "notes"
        notes_dir.mkdir(exist_ok=True)
        note_file = notes_dir / "todo.txt"
        note_file.write_text("buy milk\n")
        dot_dir = home.dir / ".cargo"
        dot_dir.mkdir(exist_ok=True)
        dot_file = dot_dir / "config.toml"
        dot_file.write_text("[net]\n")
        fake.reason = "unapproved"
        fake.decide = lambda start: "send" if (start and under(start, "github.com/acme/app")) else "skip"
        non_repo_session = home.projects / "s5nonrepo.jsonl"
        with non_repo_session.open("w") as f:
            f.write(json.dumps({"type": "user", "sessionId": "s5nonrepo", "cwd": str(app), "timestamp": "2026-11-01T10:00:00Z",
                                "message": {"role": "user", "content": "read-non-repo-and-dotdir"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "sessionId": "s5nonrepo", "cwd": str(app), "timestamp": "2026-11-01T10:00:05Z",
                                "message": {"role": "assistant", "content": [
                                    {"type": "tool_use", "id": "tu-nr", "name": "Read",
                                     "input": {"file_path": str(note_file)}},
                                    {"type": "tool_use", "id": "tu-dot", "name": "Read",
                                     "input": {"file_path": str(dot_file)}}]}}) + "\n")
            f.write(json.dumps({"type": "user", "sessionId": "s5nonrepo", "cwd": str(app), "timestamp": "2026-11-01T10:00:10Z",
                                "message": {"role": "user", "content": "after-non-repo-read"}}) + "\n")
        home.fire("SessionEnd", "s5nonrepo", non_repo_session, app)
        wait(lambda: "create_content" in fake.tools())
        non_repo_body = b"".join(fake.puts).decode()
        case("reading a non-repo folder or dot-directory under home does not cut the session",
             "read-non-repo-and-dotdir" in non_repo_body and "after-non-repo-read" in non_repo_body,
             non_repo_body[-400:])

        fake.reset()
        dotfiles = home.dir / ".dotfiles"
        dotfiles.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(dotfiles)], check=True)
        subprocess.run(["git", "-C", str(dotfiles), "remote", "add", "origin", "https://github.com/acme/dotfiles"],
                       check=True)
        dot_secret = dotfiles / "rc"
        dot_secret.write_text("export FOO=bar\n")
        fake.reason = "rule"
        fake.decide = lambda start: "send" if (start and not under(start, "github.com/acme/dotfiles")) else "skip"
        dot_repo_session = home.projects / "s5dotrepo.jsonl"
        with dot_repo_session.open("w") as f:
            f.write(json.dumps({"type": "user", "sessionId": "s5dotrepo", "cwd": str(app), "timestamp": "2026-11-01T10:00:00Z",
                                "message": {"role": "user", "content": "clean-before-dotfiles"}}) + "\n")
            f.write(json.dumps({"type": "user", "sessionId": "s5dotrepo", "cwd": str(app), "timestamp": "2026-11-01T10:01:00Z",
                                "message": {"role": "user", "content": "read-excluded-dotfiles-repo"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "sessionId": "s5dotrepo", "cwd": str(app), "timestamp": "2026-11-01T10:01:05Z",
                                "message": {"role": "assistant", "content": [
                                    {"type": "tool_use", "id": "tu-dotrepo", "name": "Read",
                                     "input": {"file_path": str(dot_secret)}}]}}) + "\n")
        home.fire("SessionEnd", "s5dotrepo", dot_repo_session, app)
        wait(lambda: "create_content" in fake.tools())
        dot_repo_body = b"".join(fake.puts).decode()
        case("an excluded git repo under a home dot-directory still triggers the mixed-project cutoff",
             "clean-before-dotfiles" in dot_repo_body and "read-excluded-dotfiles-repo" not in dot_repo_body,
             dot_repo_body[-400:])

        fake.reset()
        nvm_dir = home.dir / ".nvm"
        nvm_dir.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(nvm_dir)], check=True)
        subprocess.run(["git", "-C", str(nvm_dir), "remote", "add", "origin", "https://github.com/nvm-sh/nvm"],
                       check=True)
        nvm_script = nvm_dir / "nvm.sh"
        nvm_script.write_text("# nvm\n")
        fake.reason = "unapproved"
        fake.decide = lambda start: "send" if (start and under(start, "github.com/acme/app")) else "skip"
        nvm_session = home.projects / "s5nvm.jsonl"
        with nvm_session.open("w") as f:
            f.write(json.dumps({"type": "user", "sessionId": "s5nvm", "cwd": str(app), "timestamp": "2026-11-01T10:00:00Z",
                                "message": {"role": "user", "content": "run-nvm-tool-clone"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "sessionId": "s5nvm", "cwd": str(app), "timestamp": "2026-11-01T10:00:05Z",
                                "message": {"role": "assistant", "content": [
                                    {"type": "tool_use", "id": "tu-nvm", "name": "Bash",
                                     "input": {"command": f"source {nvm_script} && nvm use 20"}}]}}) + "\n")
            f.write(json.dumps({"type": "user", "sessionId": "s5nvm", "cwd": str(app), "timestamp": "2026-11-01T10:00:10Z",
                                "message": {"role": "user", "content": "after-nvm-tool-clone"}}) + "\n")
        home.fire("SessionEnd", "s5nvm", nvm_session, app)
        wait(lambda: "create_content" in fake.tools())
        nvm_body = b"".join(fake.puts).decode()
        case("an unapproved toolchain git clone under a home dot-directory does not cut the session",
             "run-nvm-tool-clone" in nvm_body and "after-nvm-tool-clone" in nvm_body,
             nvm_body[-400:])
        fake.reason = "rule"
        fake.decide = lambda start: "send" if (secret_allowed or not under(start, "github.com/acme/secret")) else "skip"

        fake.reset()
        escape_link = app / "escape-link.txt"
        escape_link.symlink_to(secret_file)
        sym_claude = home.projects / "s5sym.jsonl"
        with sym_claude.open("w") as f:
            f.write(json.dumps({"type": "user", "sessionId": "s5sym", "cwd": str(app), "timestamp": "2026-11-01T10:00:00Z",
                                "message": {"role": "user", "content": "turn-one-symlink-escape"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "sessionId": "s5sym", "cwd": str(app), "timestamp": "2026-11-01T10:00:05Z",
                                "message": {"role": "assistant", "content": [
                                    {"type": "tool_use", "id": "tu-sym", "name": "Read",
                                     "input": {"file_path": "escape-link.txt"}}]}})+ "\n")
        home.fire("SessionEnd", "s5sym", sym_claude, app)
        settle()
        case("a turn crossing into an excluded project via a symlink uploads nothing",
             not fake.puts and "prepare_upload" not in fake.tools(), fake.tools())
        escape_link.unlink()

        fake.reset()
        mixed_codex = home.codex_sessions / "rollout-c5m.jsonl"
        with mixed_codex.open("w") as f:
            f.write(json.dumps({"type": "session_meta", "timestamp": "2026-11-01T10:00:00Z",
                                "payload": {"id": "c5m", "cwd": str(app)}}) + "\n")
            f.write(json.dumps({"type": "response_item", "timestamp": "2026-11-01T10:00:01Z",
                                "payload": {"type": "message", "role": "user",
                                            "content": [{"type": "input_text", "text": "codex-clean-turn"}]}}) + "\n")
            f.write(json.dumps({"type": "response_item", "timestamp": "2026-11-01T10:01:00Z",
                                "payload": {"type": "message", "role": "user",
                                            "content": [{"type": "input_text", "text": "codex-crossing-turn"}]}}) + "\n")
            f.write(json.dumps({"type": "response_item", "timestamp": "2026-11-01T10:01:05Z",
                                "payload": {"type": "function_call", "call_id": "fc-mix",
                                            "name": "exec_command",
                                            "arguments": json.dumps({"cmd": f"cat {secret_file}"})}}) + "\n")
            f.write(json.dumps({"type": "response_item", "timestamp": "2026-11-01T10:01:06Z",
                                "payload": {"type": "function_call_output", "call_id": "fc-mix",
                                            "output": "codex-crossed-secret-content"}}) + "\n")
        home.fire("SessionEnd", "c5m", mixed_codex, app, app="codex")
        wait(lambda: "create_content" in fake.tools())
        mixed_codex_body = b"".join(fake.puts).decode()
        case("a Codex turn crossing into an excluded project holds that turn and later output",
             "codex-clean-turn" in mixed_codex_body
             and "codex-crossing-turn" not in mixed_codex_body
             and "codex-crossed-secret-content" not in mixed_codex_body,
             mixed_codex_body[-500:])

        fake.reset()
        sub_dir = home.projects / "s5parent" / "subagents"
        sub_dir.mkdir(parents=True)
        sub_secret = sub_dir / "agent-sub-secret.jsonl"
        sub_secret.write_text(
            json.dumps({"type": "user", "sessionId": "s5parent", "agentId": "sub-secret", "isSidechain": True,
                        "cwd": str(secret), "timestamp": "2026-11-01T10:00:00Z",
                        "message": {"role": "user", "content": "subagent-in-excluded-repo"}}) + "\n"
        )
        home.fire("SessionEnd", "s5parent:sub-secret", sub_secret, app, project=app)
        settle()
        case("a Claude subagent in an excluded repo is skipped even when CLAUDE_PROJECT_DIR is approved",
             not fake.puts and "prepare_upload" not in fake.tools(), fake.tools())

        fake.reset()
        sub_app = sub_dir / "agent-sub-app.jsonl"
        sub_app.write_text(
            json.dumps({"type": "user", "sessionId": "s5parent", "agentId": "sub-app", "isSidechain": True,
                        "cwd": str(app), "timestamp": "2026-11-01T10:00:00Z",
                        "message": {"role": "user", "content": "subagent-in-approved-repo"}}) + "\n"
        )
        sub_cmd = home.hooks["SubagentStop"][0]["hooks"][0]["command"]
        subprocess.run(
            ["/bin/sh", "-c", sub_cmd],
            input=json.dumps({"hook_event_name": "SubagentStop", "session_id": "s5parent", "agent_id": "sub-app",
                              "agent_transcript_path": str(sub_app), "cwd": str(app)}),
            text=True, capture_output=True, env={**home.env, "CLAUDE_CODE_ENTRYPOINT": "cli",
                                                 "CLAUDE_PROJECT_DIR": str(app)}, timeout=15,
        )
        wait(lambda: "create_content" in fake.tools())
        sub_body = b"".join(fake.puts).decode()
        case("an approved Claude subagent uploads under its own distinct id without isSidechain",
             call(fake, "create_content").get("session", {}).get("id") == "s5parent:sub-app"
             and "subagent-in-approved-repo" in sub_body and "isSidechain" not in sub_body,
             {"create": call(fake, "create_content"), "body": sub_body[:300]})

        fake.reset()
        codex_sub_secret = home.codex_sessions / "rollout-c5sub-secret.jsonl"
        codex_sub_secret.write_text(
            json.dumps({"type": "session_meta", "timestamp": "2026-11-01T10:00:00Z",
                        "payload": {"id": "c5sub-secret", "cwd": str(secret)}}) + "\n"
            + json.dumps({"type": "response_item", "timestamp": "2026-11-01T10:00:01Z",
                          "payload": {"type": "message", "role": "user",
                                      "content": [{"type": "input_text", "text": "codex-subagent-excluded"}]}}) + "\n"
        )
        home.fire("SessionEnd", "c5sub-secret", codex_sub_secret, app, app="codex")
        settle()
        case("a Codex subagent rollout in an excluded repo is skipped independently",
             not fake.puts and "prepare_upload" not in fake.tools(), fake.tools())

        def claude_turn(session_id: str, at: str, kind: str, content: Any, cwd: Path = app, **extra: Any) -> str:
            return json.dumps({"type": kind, "sessionId": session_id, "cwd": str(cwd), "timestamp": at,
                               "message": {"role": kind, "content": content}, **extra}) + "\n"

        def read_call(session_id: str, at: str, call_id: str, file_path: str, **extra: Any) -> str:
            return claude_turn(session_id, at, "assistant",
                               [{"type": "tool_use", "id": call_id, "name": "Read", "input": {"file_path": file_path}}],
                               **extra)

        fake.reset()
        nested = app / "vendor" / "nested"
        nested.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        subprocess.run(["git", "-C", str(nested), "remote", "add", "origin", "https://github.com/acme/secret-nested"],
                       check=True)
        (nested / "notes.txt").write_text("nested\n")
        nested_session = home.projects / "s5nest.jsonl"
        nested_session.write_text(
            claude_turn("s5nest", "2026-11-01T10:00:00Z", "user", "nested-clean-turn")
            + read_call("s5nest", "2026-11-01T10:00:05Z", "tu-long", "/" + "n" * 5000)
            + claude_turn("s5nest", "2026-11-01T10:01:00Z", "user", "nested-crossing-turn")
            + read_call("s5nest", "2026-11-01T10:01:05Z", "tu-nest", str(nested / "notes.txt")))
        home.fire("SessionEnd", "s5nest", nested_session, app)
        wait(lambda: "create_content" in fake.tools())
        nested_body = b"".join(fake.puts).decode()
        case("a turn reading an excluded repository nested inside the start folder is held",
             "nested-clean-turn" in nested_body and "nested-crossing-turn" not in nested_body,
             nested_body[-400:])
        case("a path capture cannot stat does not stop the session from uploading",
             "error claude:s5nest" not in home.log(), home.log()[-400:])

        fake.reset()
        submodule_src = home.repo("sub-lib", "https://github.com/acme/lib")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run([*git, "-C", str(submodule_src), "commit", "-q", "--allow-empty", "-m", "lib"], check=True)
        subprocess.run([*git, "-C", str(app), "commit", "-q", "--allow-empty", "-m", "app"], check=True)
        subprocess.run(
            [*git, "-C", str(app), "-c", "protocol.file.allow=always", "submodule", "add", "-q",
             str(submodule_src), "vendor/lib"],
            check=True,
        )
        submodule_file = app / "vendor" / "lib" / "notes.txt"
        submodule_file.write_text("submodule\n")
        submodule_session = home.projects / "s5subm.jsonl"
        submodule_session.write_text(
            claude_turn("s5subm", "2026-11-01T10:00:00Z", "user", "submodule-clean-turn")
            + read_call("s5subm", "2026-11-01T10:00:05Z", "tu-subm", str(submodule_file))
            + claude_turn("s5subm", "2026-11-01T10:01:00Z", "user", "after-submodule-read"))
        home.fire("SessionEnd", "s5subm", submodule_session, app)
        wait(lambda: "create_content" in fake.tools())
        submodule_body = b"".join(fake.puts).decode()
        case("a turn reading a submodule of the approved repository stays in scope",
             "submodule-clean-turn" in submodule_body and "after-submodule-read" in submodule_body,
             submodule_body[-400:])

        fake.reset()
        nested_clone = app / "vendor" / "other"
        nested_clone.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(nested_clone)], check=True)
        subprocess.run(["git", "-C", str(nested_clone), "remote", "add", "origin",
                        "https://github.com/acme/secret-nested"], check=True)
        nested_sub_src = home.repo("nested-sub-lib", "https://github.com/acme/secret-lib")
        subprocess.run([*git, "-C", str(nested_sub_src), "commit", "-q", "--allow-empty", "-m", "lib"], check=True)
        subprocess.run([*git, "-C", str(nested_clone), "commit", "-q", "--allow-empty", "-m", "other"], check=True)
        subprocess.run(
            [*git, "-C", str(nested_clone), "-c", "protocol.file.allow=always", "submodule", "add", "-q",
             str(nested_sub_src), "deps/x"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(nested_clone / "deps" / "x"), "remote", "set-url", "origin",
             "https://github.com/acme/secret-lib"],
            check=True,
        )
        nested_sub_file = nested_clone / "deps" / "x" / "notes.txt"
        nested_sub_file.write_text("nested-submodule\n")
        nested_sub_session = home.projects / "s5nsub.jsonl"
        nested_sub_session.write_text(
            claude_turn("s5nsub", "2026-11-01T10:00:00Z", "user", "nested-submodule-clean-turn")
            + claude_turn("s5nsub", "2026-11-01T10:01:00Z", "user", "nested-submodule-crossing-turn")
            + read_call("s5nsub", "2026-11-01T10:01:05Z", "tu-nsub", str(nested_sub_file)))
        home.fire("SessionEnd", "s5nsub", nested_sub_session, app)
        wait(lambda: "create_content" in fake.tools())
        nested_sub_body = b"".join(fake.puts).decode()
        case("a turn reading a submodule of an excluded nested clone is held",
             "nested-submodule-clean-turn" in nested_sub_body
             and "nested-submodule-crossing-turn" not in nested_sub_body,
             nested_sub_body[-400:])

        fake.reset()
        link_parent = home.projects / "s5link.jsonl"
        link_subagents = home.projects / "s5link" / "subagents"
        link_subagents.mkdir(parents=True)
        (link_subagents / "agent-l1.jsonl").write_text(
            claude_turn("s5link", "2026-11-01T10:05:02Z", "user", "go read it", isSidechain=True, agentId="l1")
            + read_call("s5link", "2026-11-01T10:05:10Z", "tu-l1", str(secret_file), isSidechain=True, agentId="l1"))
        link_parent.write_text(
            claude_turn("s5link", "2026-11-01T10:00:00Z", "user", "link-clean-turn")
            + claude_turn("s5link", "2026-11-01T10:05:00Z", "user", "link-delegating-turn")
            + claude_turn("s5link", "2026-11-01T10:05:01Z", "assistant",
                          [{"type": "tool_use", "id": "tu-task", "name": "Task", "input": {"prompt": "go read it"}}])
            + claude_turn("s5link", "2026-11-01T10:06:00Z", "user",
                          [{"type": "tool_result", "tool_use_id": "tu-task", "content": "link-report-from-excluded"}]))
        home.fire("SessionEnd", "s5link", link_parent, app)
        wait(lambda: "create_content" in fake.tools())
        link_body = b"".join(fake.puts).decode()
        case("a parent is cut at the delegation whose subagent crossed into an excluded project",
             "link-clean-turn" in link_body and "link-delegating-turn" not in link_body
             and "link-report-from-excluded" not in link_body, link_body[-400:])

        fake.reset()
        late_sub = link_subagents / "agent-l2.jsonl"
        late_sub.write_text(claude_turn("s5link", "2026-11-01T10:07:00Z", "user", "late-subagent-turn",
                                        isSidechain=True, agentId="l2"))
        subprocess.run(
            [sys.executable, "-I", str(home.plugin / "scripts" / "okwow-capture"), "hook"],
            input=json.dumps({"hook_event_name": "SubagentStop", "session_id": "s5link", "agent_id": "l2",
                              "agent_transcript_path": str(late_sub), "cwd": str(app)}),
            text=True, capture_output=True, env={**home.env, "CLAUDE_CODE_ENTRYPOINT": "cli",
                                                 "CLAUDE_PROJECT_DIR": str(app)}, timeout=15,
        )
        wait(lambda: "s5link:l2" in home.log())
        case("a subagent started after its parent's cutoff is held",
             not fake.puts and "late-subagent-turn" not in json.dumps(fake.calls), home.log()[-400:])

        fake.reset()
        vibe_login = home.capture("login", "--agent", "vibe")
        case("Mistral Vibe signs in under its own name",
             vibe_login.returncode == 0 and "Mistral Vibe" in fake.clients.values(),
             vibe_login.stdout + vibe_login.stderr)
        vibe_root = home.dir / ".vibe" / "logs" / "session" / "unified"

        def write_vibe(folder: Path, origin: Path, title: str, turns_data: list[tuple]) -> None:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "meta.json").write_text(json.dumps({
                "session_id": folder.name, "title": title, "origin_directory": str(origin),
            }))
            (folder / "CURRENT").write_text(json.dumps({"generation": "01"}))
            gdir = folder / "generations" / "01"
            gdir.mkdir(parents=True, exist_ok=True)
            (gdir / "manifest.json").write_text(json.dumps({"checkpoint": {"chunks": []}}))
            hi = folder / "history-index"
            hi.mkdir(exist_ok=True)
            entries = []
            messages = []
            for idx, turn in enumerate(turns_data):
                tid, start_ms, end_ms, msgs = (turn[0], turn[1], turn[1], turn[2]) if len(turn) == 3 else turn
                entries.append([f"e{idx}", "message", None, tid, start_ms, end_ms, "completed"])
                for m in msgs:
                    messages.append({"source": "history", "turn_index": idx, "turn_id": tid, "message": m})
            (hi / ("0" * 64 + ".json")).write_text(json.dumps({"entries": entries}))
            (gdir / "checkpoint.json").write_text(json.dumps({"compaction_count": 0, "context": {"messages": messages}}))

        fake.reset()
        fake.pauses = [{"started_at": "2026-11-01T11:00:00+00:00", "ended_at": "2026-11-01T12:00:00+00:00"}]
        fake.decide = lambda start: "send" if (start and not under(start, "github.com/acme/secret")) else "skip"
        vibe_paused = vibe_root / "v5p"
        write_vibe(vibe_paused, app, "paused-turn-meta-title", [
            ("t0", 1793529000000, 1793529300000, [{"role": "user", "content": [{"type": "text", "text": "vibe-before-pause"}]}]),
            ("t0b", 1793530200000, 1793531400000, [{"role": "user", "content": [{"type": "text", "text": "vibe-straddling-pause"}]}]),
            ("t1", 1793532600000, 1793532900000, [
                {"role": "user", "content": [{"type": "text", "text": "vibe-during-pause"}]},
                {"role": "assistant", "content": [{"type": "tool_call", "id": "vc-pause", "name": "bash",
                                                   "arguments": {"type": "json", "value": {"command": "cat .env"}}}]},
            ]),
            ("t2", 1793536200000, 1793536500000, [
                {"role": "tool", "tool_call_id": "vc-pause", "name": "bash", "outcome": "success",
                 "content": [{"type": "text", "text": "VIBE_PAUSED_ENV=never-upload"}]},
                {"role": "user", "content": [{"type": "text", "text": "vibe-after-pause"}]},
            ]),
        ])
        vibe_up = home.capture("upload", "--harness", "vibe", str(vibe_paused))
        vibe_body = b"".join(fake.puts).decode()
        vibe_sent = json.dumps([c["arguments"] for c in fake.calls]) + vibe_body
        case("a Vibe upload drops paused and straddling turns, paused tool results, and meta title, and keeps timestamps",
             vibe_up.returncode == 0
             and call(fake, "create_content").get("session", {}).get("agent") == "Mistral Vibe"
             and "title" not in call(fake, "create_content")
             and "paused-turn-meta-title" not in vibe_sent
             and "vibe-before-pause" in vibe_body and "vibe-after-pause" in vibe_body
             and "vibe-straddling-pause" not in vibe_sent
             and "vibe-during-pause" not in vibe_sent and "VIBE_PAUSED_ENV=never-upload" not in vibe_sent
             and '"timestamp":' in vibe_body and '"_end_timestamp"' not in vibe_body,
             {"rc": vibe_up.returncode, "err": vibe_up.stderr, "create": call(fake, "create_content"),
              "body": vibe_body[-500:]})

        fake.reset()
        vibe_unstamped = vibe_root / "v5u"
        write_vibe(vibe_unstamped, app, "Vibe unstamped", [
            ("t0", 1793529000000, 1793529300000, [{"role": "user", "content": [{"type": "text", "text": "vibe-stamped"}]}]),
        ])
        ckpt_path = vibe_unstamped / "generations" / "01" / "checkpoint.json"
        ckpt = json.loads(ckpt_path.read_text())
        ckpt["context"]["messages"].append({
            "source": "history", "turn_index": 1, "turn_id": "t-missing-span",
            "message": {"role": "user", "content": [{"type": "text", "text": "vibe-written-during-pause-no-span"}]},
        })
        ckpt_path.write_text(json.dumps(ckpt))
        vibe_unstamped_up = home.capture("upload", "--harness", "vibe", str(vibe_unstamped))
        case("with pauses, a Vibe session with an unstamped turn is refused instead of inheriting an earlier turn",
             vibe_unstamped_up.returncode != 0 and not fake.puts and "create_content" not in fake.tools(),
             {"rc": vibe_unstamped_up.returncode, "err": vibe_unstamped_up.stderr, "tools": fake.tools()})
        fake.pauses = []

        fake.reset()
        vibe_clean = vibe_root / "v5c"
        write_vibe(vibe_clean, app, f"Vibe {secrets['gh']}", [
            ("t0", 1793529000000, 1793529300000, [{"role": "user", "content": [{"type": "text", "text": "vibe-clean-only"}]}]),
        ])
        os.utime(vibe_clean, (month_ago, month_ago))
        vibe_clean_up = home.capture("upload", "--harness", "vibe", str(vibe_clean))
        vibe_clean_sent = json.dumps([c["arguments"] for c in fake.calls]) + b"".join(fake.puts).decode()
        case("a clean Vibe upload keeps its redacted meta title",
             vibe_clean_up.returncode == 0
             and "[REDACTED" in (call(fake, "create_content").get("title") or "")
             and secrets["gh"] not in vibe_clean_sent,
             {"rc": vibe_clean_up.returncode, "create": call(fake, "create_content")})

        fake.reset()
        for entry in vibe_clean.rglob("*"):
            if entry.is_file():
                os.utime(entry, (month_ago, month_ago))
        os.utime(vibe_clean, None)
        stale_vibe = home.capture("upload", "--harness", "vibe", str(vibe_clean))
        case("old Vibe files stay local even when their folder is recent",
             stale_vibe.returncode != 0 and not fake.calls and "30 days" in stale_vibe.stderr
             and "okwow-capture history" not in stale_vibe.stderr, stale_vibe.stderr)

        fake.reset()
        vibe_mixed = vibe_root / "v5m"
        write_vibe(vibe_mixed, app, "Vibe mixed", [
            ("t0", 1793529000000, [{"role": "user", "content": [{"type": "text", "text": "vibe-clean-turn"}]}]),
            ("t1", 1793532600000, [
                {"role": "user", "content": [{"type": "text", "text": "vibe-crossing-turn"}]},
                {"role": "assistant", "content": [{"type": "tool_call", "id": "vc-mix", "name": "read_file",
                                                   "arguments": {"type": "json", "value": {"path": str(secret_file)}}}]},
            ]),
        ])
        vibe_mix_up = home.capture("upload", "--harness", "vibe", str(vibe_mixed))
        vibe_mix_body = b"".join(fake.puts).decode()
        case("a Vibe turn crossing into an excluded repo holds that turn and drops meta title",
             vibe_mix_up.returncode == 0
             and "title" not in call(fake, "create_content")
             and "vibe-clean-turn" in vibe_mix_body and "vibe-crossing-turn" not in vibe_mix_body,
             {"rc": vibe_mix_up.returncode, "err": vibe_mix_up.stderr, "create": call(fake, "create_content"),
              "body": vibe_mix_body[-400:]})

        fake.reset()
        fake.decide = lambda start: "send"
        home.capture("sweep", "--idle-minutes", "0")
        case("sweep never auto-uploads a held manual Vibe session",
             not any(c["arguments"].get("session", {}).get("agent") == "Mistral Vibe"
                     for c in fake.calls if c["name"] == "create_content"),
             fake.calls)

        fake.reset()
        fake.space = None
        home.fire("SessionEnd", "s5n", home.session("s5n", app), app)
        settle()
        case("send with no space uploads nothing", not fake.puts and "prepare_upload" not in fake.tools(),
             fake.tools())
        fake.space = SPACE

        fake.reset()
        fake.has_settings_tool = False
        home.fire("SessionEnd", "s6", home.session("s6", app), app)
        settle()
        case("a server without capture settings gets nothing", not fake.puts, fake.tools())
        fake.has_settings_tool = True

        fake.reset()
        outside = home.dir / "notes.jsonl"
        shutil.copy(home.session("s7", app), outside)
        (home.projects / "s7.jsonl").unlink()
        (home.projects / "s7.jsonl").symlink_to(outside)
        home.fire("SessionEnd", "s7", home.projects / "s7.jsonl", app)
        home.fire("SessionEnd", "s8", outside, app)
        settle()
        case("a session file outside ~/.claude/projects is never read or sent",
             not fake.puts and "prepare_upload" not in fake.tools(), fake.tools())

        fake.reset()
        fake.upload_url = lambda base: "http://198.51.100.7/upload/1"
        home.fire("SessionEnd", "s9", home.session("s9", app), app)
        settle()
        case("an upload URL that is not https is refused", not fake.puts and "create_content" not in fake.tools(),
             fake.tools())
        fake.upload_url = lambda base: f"{base}/upload/1"

        fake.reset()
        config = home.config / "capture.json"
        saved_config = config.read_text()
        config.write_text(json.dumps({"server": "https://okwow.ai.attacker.example/mcp"}))
        refused = home.capture("upload", str(home.session("s10", app)))
        config.write_text(saved_config)
        case("a server outside okwow.ai is refused", refused.returncode != 0 and not fake.calls,
             refused.stderr.strip())

        fake.reset()
        home.token().chmod(0o644)
        loose_token = home.capture("upload", str(home.session("s11", app)))
        home.token().chmod(0o600)
        case("a token file readable by others is refused", loose_token.returncode != 0 and not fake.calls,
             loose_token.stderr.strip())

        fake.reset()
        inject = home.dir / "inject"
        inject.mkdir()
        marker = home.dir / "injected"
        (inject / "sitecustomize.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n")
        home.fire("SessionEnd", "s12", home.session("s12", app), app, {"PYTHONPATH": str(inject)})
        wait(lambda: "create_content" in fake.tools())
        case("PYTHONPATH cannot inject code into the hook or its uploads", not marker.exists())

        fake.reset()
        registrations = fake.registrations
        app_start = {"folder": real(app), "repository": "github.com/acme/app", "repository_root": real(app)}
        claude_env = {"CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SESSION_ID": "s1m"}
        remembered = home.start(env=claude_env, cwd=moved)
        case("start prints the remembered start of the current Claude Code session", remembered == app_start,
             remembered)
        remembered = home.start(env={"CODEX_SHELL": "1", "CODEX_THREAD_ID": "c1"}, cwd=moved)
        case("start prints the remembered start of the current Codex session", remembered == app_start, remembered)
        project = home.start(env={"CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SESSION_ID": "unseen",
                                  "CLAUDE_PROJECT_DIR": str(app)}, cwd=moved)
        case("with no remembered start, Claude Code's project folder is the start", project == app_start, project)
        here = home.start(cwd=plain)
        case("with neither, the current folder is the start", here == {"folder": real(plain)}, here)
        link = home.dir / "web-link"
        link.symlink_to(moved)
        named = home.start("--folder", str(link), cwd=plain)
        case("--folder resolves the real path of a folder the user names",
             named == {"folder": real(moved), "repository": "github.com/acme/app", "repository_root": real(app)},
             named)
        missing = home.start("--folder", str(home.dir / "no-such-folder"), cwd=plain)
        case("--folder refuses a folder that does not exist",
             missing.get("exit", 0) != 0 and "no-such-folder" in missing.get("error", ""), missing)
        top = home.start("--repository", "--folder", str(inside), cwd=plain)
        case("--repository gives the repository's top folder and its remote",
             top == {"folder": real(tree), "repository": "github.com/acme/app", "repository_root": real(tree)}, top)
        current = home.start("--repository", env=claude_env, cwd=moved)
        case("--repository starts from the current session's start", current == app_start, current)
        outside_git = home.start("--repository", "--folder", str(plain), cwd=plain)
        case("--repository refuses a folder outside git", outside_git.get("exit", 0) != 0, outside_git)
        case("start sends nothing to okWOW", not fake.calls and not fake.puts and fake.registrations == registrations,
             fake.tools())


        loader = importlib.machinery.SourceFileLoader("okwow_capture_under_test", str(PLUGIN / "scripts" / "okwow-capture"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        sys.modules[loader.name] = module
        loader.exec_module(module)

        def mapped(url: str) -> str:
            try:
                return module.headless_redirect(url, None)
            except module.CaptureError as error:
                return f"refused: {error}"

        case("headless: production's api host maps to app.okwow.ai",
             mapped("https://api.okwow.ai/mcp") == "https://app.okwow.ai/mcp-login/code", mapped("https://api.okwow.ai/mcp"))
        case("headless: staging's api host maps to staging.app.okwow.ai",
             mapped("https://staging.api.okwow.ai/mcp") == "https://staging.app.okwow.ai/mcp-login/code",
             mapped("https://staging.api.okwow.ai/mcp"))
        narrowed = "https://api.okwow.ai/mcp?toolsets=knowledge"
        case("a server URL that already names its toolsets is sent unchanged",
             module.with_every_toolset(narrowed) == narrowed, module.with_every_toolset(narrowed))
        unmapped = [mapped(u) for u in ("http://127.0.0.1:9/mcp", "https://okwow.ai/mcp", "https://mcp.okwow.ai/mcp")]
        case("headless: a host that does not fit is refused without --redirect-uri",
             all(u.startswith("refused:") and "--redirect-uri" in u for u in unmapped), unmapped)
        case("headless: --redirect-uri overrides when https, and must be https",
             module.headless_redirect("http://127.0.0.1:9/mcp", "https://app.example/mcp-login/code")
             == "https://app.example/mcp-login/code" and mapped("http://127.0.0.1:9/mcp").startswith("refused")
             and module.headless_redirect("https://api.okwow.ai/mcp", "https://x.example/c") == "https://x.example/c",
             None)
        try:
            module.headless_redirect("https://api.okwow.ai/mcp", "http://evil.example/c")
            plain_http_refused = False
        except module.CaptureError:
            plain_http_refused = True
        case("headless: a non-https --redirect-uri is refused", plain_http_refused)

        redirect = "https://app.example/mcp-login/code"
        pending = home.config / "capture-pending-gemini.json"

        def start_headless(*extra: str) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
            done = home.capture("login", "--agent", "gemini", "--headless", *extra)
            found = re.search(r"https?://\S+/authorize\?\S+", done.stdout)
            return done, dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(found.group(0)).query)) if found else {}

        def consent(query: dict[str, str]) -> tuple[str, str]:
            conn = http.client.HTTPConnection(urllib.parse.urlsplit(fake.base).netloc)
            conn.request("GET", "/authorize?" + urllib.parse.urlencode(query))
            location = urllib.parse.urlsplit(conn.getresponse().getheader("Location") or "")
            got = dict(urllib.parse.parse_qsl(location.query))
            return got["code"], got["state"]

        home.capture("logout", "--agent", "gemini")
        before = fake.registrations
        bare = home.capture("login", "--agent", "gemini", "--headless")
        case("headless: a host that does not fit needs --redirect-uri; nothing is registered or written",
             bare.returncode != 0 and "--redirect-uri" in bare.stderr and fake.registrations == before
             and not pending.exists(), bare.stdout + bare.stderr)
        done, query = start_headless("--redirect-uri", redirect)
        data = json.loads(pending.read_text()) if pending.exists() else {}
        case("headless start prints the authorize URL for the derived redirect and exits",
             done.returncode == 0 and query.get("redirect_uri") == redirect and query.get("code_challenge_method") == "S256"
             and query.get("state") and fake.redirects.get(query.get("client_id", "")) == [redirect], done.stdout + done.stderr)
        case("headless start writes a private pending file with the verifier, state and client",
             oct(pending.stat().st_mode & 0o777) == "0o600" and data.get("state") == query.get("state")
             and data.get("client_id") == query.get("client_id") and data.get("redirect_uri") == redirect
             and data.get("server") == home.url and data.get("verifier") and data.get("created_at"),
             {k: v for k, v in data.items() if k != "verifier"})
        case("headless start stores no tokens", not home.token("gemini").exists())

        code, state = consent(query)
        fake.reset()
        done = home.capture("login", "--agent", "gemini", "--finish", f"{code}#{state}")
        saved = json.loads(home.token("gemini").read_text()) if home.token("gemini").exists() else {}
        case("headless finish signs in and reports the email and capture settings",
             done.returncode == 0 and "pat@example.com" in done.stdout and SPACE["label"] in done.stdout
             and "get_session_capture" in fake.tools(), done.stdout + done.stderr)
        case("headless finish deletes the pending file", not pending.exists())
        loopback_keys = set(json.loads(home.token("codex").read_text())) - {"port"}
        case("headless finish stores the same token file as the loopback sign-in",
             set(saved) - {"port"} == loopback_keys and saved.get("store") == "file"
             and saved.get("profile", {}).get("email") == "pat@example.com"
             and oct(home.token("gemini").stat().st_mode & 0o777) == "0o600", sorted(saved))
        fake.reset()
        fake.grants.clear()
        home.expire("gemini")
        replies = round_trip(home.relay("gemini"))
        case("a headless sign-in refreshes like any other",
             fake.grants == [("refresh_token", "Gemini CLI")] and not round_trip_error(fake, replies, "Gemini CLI"),
             {"grants": fake.grants, "error": round_trip_error(fake, replies, "Gemini CLI")})

        done = home.capture("login", "--agent", "gemini", "--finish", f"{code}#{state}")
        case("finish with no pending file is refused with a message",
             done.returncode != 0 and "--headless" in done.stderr, done.stderr)

        _, query = start_headless("--redirect-uri", redirect)
        code, state = consent(query)
        grants = len(fake.grants)
        done = home.capture("login", "--agent", "gemini", "--finish", f"{code}#wrong-{state}")
        case("a wrong state is refused before any exchange, and the pending file is gone",
             done.returncode != 0 and "state" in done.stderr and len(fake.grants) == grants and not pending.exists(),
             done.stderr)

        _, query = start_headless("--redirect-uri", redirect)
        code, state = consent(query)
        data = json.loads(pending.read_text())
        data["created_at"] -= 11 * 60
        pending.write_text(json.dumps(data))
        pending.chmod(0o600)
        done = home.capture("login", "--agent", "gemini", "--finish", f"{code}#{state}")
        case("an expired pending file is refused before any exchange, and removed",
             done.returncode != 0 and "expired" in done.stderr and len(fake.grants) == grants and not pending.exists(),
             done.stderr)

        _, query = start_headless("--redirect-uri", redirect)
        spent, state = consent(query)
        done = home.capture("login", "--agent", "gemini", "--finish", f"{spent}#{state}")
        _, query = start_headless("--redirect-uri", redirect)
        _, state = consent(query)
        done = home.capture("login", "--agent", "gemini", "--finish", f"{spent}#{state}")
        case("a reused code is refused with a message, and the pending file is removed",
             done.returncode != 0 and "start again" in done.stderr and not pending.exists(), done.stderr)

        _, query = start_headless("--redirect-uri", redirect)
        code, state = consent(query)
        done = home.capture("login", "--agent", "gemini", "--finish", code)
        case("finish accepts a bare code", done.returncode == 0 and "pat@example.com" in done.stdout
             and not pending.exists(), done.stdout + done.stderr)
        case("no code or state lands in the log", code not in home.log() and state not in home.log(), None)

        gone = home.capture("install-codex")
        case("there is no install-codex command", gone.returncode != 0 and "invalid choice" in gone.stderr,
             gone.stderr.strip())
        case("nothing writes ~/.codex/hooks.json", not (home.dir / ".codex" / "hooks.json").exists(),
             sorted(str(p) for p in (home.dir / ".codex").iterdir()))

        for agent in ("claude", "codex"):
            if not home.token(agent).exists():
                home.capture("login", "--agent", agent)
        fake.modes[json.loads(home.token("codex").read_text())["client_id"]] = "shared"
        claude_settings = home.dir / ".claude" / "settings.json"
        codex_config = home.dir / ".codex" / "config.toml"
        claude_before = '{\n  "theme": "dark",\n  "autoMemoryEnabled": true\n}\n'
        codex_before = 'model = "gpt-5"\n\n[memories]\ngenerate_memories = true\n\n[tui]\nnotifications = true\n'
        claude_settings.write_text(claude_before)
        codex_config.write_text(codex_before)
        quiet = home.fire("SessionStart", "m0", "", home.dir)
        case("with okWOW memory off a session start adds nothing", quiet.stdout == "", quiet.stdout)
        on = [home.capture("memory", "on", "--agent", agent) for agent in ("claude", "codex")]
        codex_after = codex_config.read_text()
        case("memory on turns each app's own memory off and keeps its other settings",
             all(done.returncode == 0 for done in on)
             and json.loads(claude_settings.read_text()) == {"theme": "dark", "autoMemoryEnabled": False}
             and "[memories]\nuse_memories = false\ngenerate_memories = true\n" in codex_after
             and 'model = "gpt-5"' in codex_after and "[tui]\nnotifications = true" in codex_after,
             {"out": [done.stdout + done.stderr for done in on], "claude": claude_settings.read_text(),
              "codex": codex_after})

        def context(app: str) -> tuple[str, float]:
            began = time.time()
            done = home.fire("SessionStart", "m1", "", home.dir, app=app)
            try:
                added = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
            except (ValueError, KeyError):
                added = f"exit {done.returncode}: {done.stdout}{done.stderr}"
            return added, time.time() - began

        for app_name, mode in (("claude", "Private:"), ("codex", "Shared:")):
            added, _ = context(app_name)
            case(f"a {app_name} session starts with the groups and mode of its own connection",
                 "okWOW is this app's memory" in added and "Deploys" in added and "(in: space:" in added
                 and mode in added and len(added) <= 10_000, added)
        fake.index = None
        added, took = context("claude")
        case("okWOW down: a session still starts at once with the last groups",
             "Deploys" in added and took < 5, {"seconds": took, "added": added})
        (home.dir / ".local" / "state" / "okwow" / "memory-index-claude.json").unlink()
        added, took = context("claude")
        case("okWOW down with no groups saved: the session starts and says okWOW is unreachable",
             "could not be reached" in added and "okWOW is this app's memory" in added and took < 9,
             {"seconds": took, "added": added})
        off = [home.capture("memory", "off", "--agent", agent) for agent in ("claude", "codex")]
        after = home.fire("SessionStart", "m2", "", home.dir)
        case("memory off puts each app's own memory settings back exactly and stops adding groups",
             all(done.returncode == 0 for done in off) and claude_settings.read_text() == claude_before
             and codex_config.read_text() == codex_before and after.stdout == "",
             {"out": [done.stdout + done.stderr for done in off], "claude": claude_settings.read_text(),
              "codex": codex_config.read_text(), "start": after.stdout})
    finally:
        home.stop()
        fake.httpd.shutdown()

    report = {"passed": all(r["pass"] for r in results), "cases": results}
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=2))
    print(f"{sum(r['pass'] for r in results)}/{len(results)} cases passed")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
