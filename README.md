# okWOW plugin

Search and save your okWOW knowledge from your coding agent. One plugin serves
every supported app (see [Install the plugin](#install-the-plugin)). It
connects your agent to the okWOW MCP server and adds four skills:

- **recall**: searches okWOW before answering questions about past decisions,
  conventions and project facts, then fetches and cites what it used.
- **save**: saves a verified fact as a memory or a write-up as a document, in a
  destination you choose, and shows the agent how to claim, work and complete
  okWOW tasks.
- **setup**: a guided setup in chat (`/okwow:setup`): reads your okWOW account
  and your agent's setup first, then sets up people, spaces, skills,
  transcripts and session capture, can move your agent's local memory
  into okWOW, can make okWOW your agent's default for memory, skills and
  tasks, and can schedule an agent to work through your tasks.
- **capture**: checks and changes session capture, which saves your agent
  sessions as okWOW chats (see [Send your sessions to okWOW](#send-your-sessions-to-okwow)).

The agent acts as you, with the access you have in okWOW. Each app signs in
once on its own, and that one sign-in covers both its okWOW tools and its
session capture. You choose "Read", "Read and write" or "Manage account" when
you connect, and you can revoke an app's connection at any time in okWOW under
Settings → Authorized apps, where each app has its own row.

## Releases

The Claude Code and Codex commands below install the latest plugin, from
`main`, and follow it as it moves; Gemini CLI installs the latest release. Every change reaches `main` through a reviewed pull request. To stay on
one version instead, see [Pin a version](#pin-a-version). Releases are listed on
[GitHub](https://github.com/ok-wow/plugin/releases).

## Install the plugin

### Claude Code

```bash
claude plugin marketplace add ok-wow/plugin
claude plugin install okwow@okwow
```

Start Claude Code. Your browser opens okWOW once: sign in and approve access
for Claude Code. Its okWOW tools and session capture share this one sign-in.
In the session that was open while you signed in, run `/mcp` and reconnect
`plugin:okwow:okwow`; later sessions connect on their own. Session capture
needs "Read and write".

Then run `/okwow:setup` to set up your spaces, people and knowledge in chat.

Capture reads Claude Code's session files in `~/.claude/projects` and routes
each session by the project folder Claude Code started it in
(`CLAUDE_PROJECT_DIR`), even after the session moves to another folder.

### Codex

```bash
codex plugin marketplace add ok-wow/plugin
codex plugin add okwow@okwow
```

`codex plugin marketplace add` also takes a local folder holding this
repository. Start Codex. Your browser opens okWOW once: sign in and approve
access for Codex. Its okWOW tools and session capture share this one sign-in;
there is no separate `codex mcp login`. If the okWOW tools were not available
while you signed in, start a new session. Then ask Codex to run the okWOW setup
skill.

Codex runs the plugin's own session capture hooks (`hooks/hooks.json`). It asks
you once to trust them, and asks again whenever a hook or a script it runs
changes, for example after a plugin update. Capture reads Codex's session files
in `~/.codex/sessions` and routes each session by the folder recorded in the
file's first line, where Codex started it.

### Gemini CLI

```bash
gemini extensions install https://github.com/ok-wow/plugin
```

Gemini CLI installs the latest release. Then run `/mcp auth okwow` in Gemini
CLI: your browser opens okWOW to sign in and approve access. The Gemini extension
includes the recall and save skills; it does not include setup or session
capture.

### Pin a version

To install one release and stay on it, add its tag (the latest is on the
[releases page](https://github.com/ok-wow/plugin/releases)):

```bash
claude plugin marketplace add https://github.com/ok-wow/plugin.git#<tag>
codex plugin marketplace add ok-wow/plugin --ref <tag>
gemini extensions install https://github.com/ok-wow/plugin --ref <tag>
```

A pinned install does not move until you add the marketplace again with a newer
tag.

## Send your sessions to okWOW

Session capture saves each coding session as one of your okWOW chats, so your
conversations with every AI end up in one place and feed your team's
knowledge. okWOW stores the session in its model-neutral chat format and
processes it like a chat in the app: a title, a summary and the memories it
learns, which start as yours. A session is sent when it ends or after 30 idle
minutes; if you resume it, the new turns are added to the same chat.

There is nothing to set up. The first session in each app after you install
the plugin opens okWOW in your browser once to sign that app in, the same
sign-in its okWOW tools use. From then on each session is routed by where it
started: its folder, and inside git its remote and repository root. A session
is sent only when a rule covers its folder or repository; unapproved folders
are held locally until you add a rule
([Choose where sessions go](#choose-where-sessions-go)). Ask your agent "are my
sessions going to okWOW?" for the current state.

- **Private to you.** A captured session is your chat; other members cannot
  open it.
- **Paused capture stays on your machine.** Lines written while capture was
  paused are left out of the upload. A record with no timestamp, such as a
  session title, is treated as paused when any pause falls between the timed
  lines around it, so a pause during a long idle gap can leave a resumed
  session without that title.
- **Secrets stay on your machine.** API keys and tokens for the common cloud,
  AI and developer services, JWTs, passwords, connection strings, credentials
  in URLs and headers, and the output of commands and files that hold
  credentials (`.env`, keys, `printenv`, `gh auth token`, Terraform state and
  more) are redacted before upload; okWOW redacts again before storing.
  System prompts and encrypted reasoning are never sent. Run
  `upload <session file> --dry-run` to inspect the locally redacted session
  offline (it does not fetch server pause windows).
- **Paused means never sent.** okWOW keeps every time you paused capture.
  Lines a session wrote while capture was paused are left out of every later
  upload, and okWOW drops them again on import. When okWOW returns no pause
  history, nothing is sent.
- **Deleted means never sent again.** Capture names the session to okWOW before
  it sends any bytes. Once you delete a captured session's chat in okWOW, okWOW
  refuses that session from every machine and fresh installation, also when
  its rule now points to another space or its space was deleted. Capture then
  marks it skipped as deleted and stops offering it; `coverage` counts it as
  deleted.
- **Explicit folder approval and project boundaries.** A session is sent only
  when a rule covers its folder or repository; unapproved folders are held
  locally (and asked about once on session start) until you approve or dismiss
  them. If a turn crosses into another git repository that is excluded or
  unapproved, including one nested inside the start folder, or into a folder
  an explicit rule skips (including via a symlink), that turn and everything
  after it are held locally. A git submodule of the approved repository stays
  in scope, because its superproject chain ends at that repository; a plain
  nested clone is still looked up, and so is a submodule of that nested clone.
  Inside the start's own repository, a folder holds the turn only when a rule
  skips it or files it in another space, so a session started in a subfolder
  can still read the repository root. A turn into another repository whose
  rule files it in another space is held too. A Codex turn whose working
  folder no longer exists is held, unless that folder was inside the start's
  repository. OS directories
  (`/dev`, `/usr`, `/bin`, `/sbin`, `/System`, `/Library`, `/etc`, `/proc`,
  `/sys`), temp folders without a git repo, and non-repo dot-directories under
  `$HOME` or toolchain roots (`/opt`, `/nix`, `/Applications`) are ignored; git
  clones inside those dot-directories or toolchain roots (such as Homebrew or
  `~/.nvm`) trigger the cutoff only when skipped by an explicit rule, so an
  unapproved work clone kept there (for example under `/opt`) is sent with the
  session unless a rule says Don't send. Subagents are checked on their own,
  and the link holds both ways: a parent is cut at the turn that delegated to
  a subagent that crossed a boundary, and a subagent started after its
  parent's cutoff is held.
- **Check what was saved.** `coverage` counts this machine's session files
  from the last 7 days against okWOW's receipts: complete, written to after
  sending, waiting, held for approval or project boundaries, skipped and why,
  and unknown. `--days` looks back up to 30 days. It works offline and prints
  counts only, never paths, ids or content.
- **Older sessions, by consent.** `okwow-capture history <session file>
  --harness claude|codex --project <repository root> --since YYYY-MM-DD
  --until YYYY-MM-DD --confirm` sends one complete Claude Code or Codex session
  that started in that project. It checks folders as automatic capture does,
  so reads of OS and temp folders do not count. The whole session stays on the
  machine when a timed line falls outside those UTC dates or has no time zone,
  when the session reaches a folder automatic capture would hold or one filed
  in another space (the error names that folder), has an unknown working
  directory or more than one session id, or is or holds a subagent. Pauses
  apply as in automatic capture, and a title set between dated lines is kept.
  `okwow-capture upload` refuses a session last written more than 30 days
  ago. Use `history` for older Claude Code and Codex sessions.
- **Mistral Vibe, by hand.** Vibe sessions are not captured or retried
  automatically. `okwow-capture upload --harness vibe <session folder>` sends
  one if a file in the folder changed within 30 days. Older sessions can
  still be exported locally as JSONL with `--dry-run`. Exported
  unified sessions carry per-turn timestamps and drop any turn whose span
  overlaps a pause window. `meta.json` `end_time` is not a turn end. The
  latest turn stays open unless `latestTurn.completedAt` is set. A turn with
  no recorded end is refused when a pause starts after the turn began and no
  later than the newest file write under the session folder. A pause that
  starts after those files last changed does not refuse the upload.
- **Only okWOW, only your sessions.** Capture talks only to okwow.ai over
  https and reads only the apps' own session files. It asks okWOW where a
  session goes, with only where it started, before reading the session's
  messages; a session your rules skip is never read further or sent. To find
  where a session crossed into another project, it then asks okWOW about each
  other repository or folder the session's turns touched, sending that
  folder, its repository root and its remote. Turns written while capture was
  paused are not looked up.
  Repositories are named by their remote, with any credentials in the URL
  left out.
- **One connection per app.** Each app signs in to okWOW once, under its own
  name ("Claude Code" or "Codex"), and both its okWOW tools and
  its session capture use that sign-in; one app's sign-in, sign-out or
  revocation leaves the others alone. You can revoke each in okWOW under
  Settings → Authorized apps. On macOS the tokens are kept in your Keychain;
  elsewhere in a file only you can read. The plugin refuses a token or config
  file that other users could change.
- **Upgrading from one shared sign-in.** Earlier versions signed in once for
  every app, as "okWOW plugin". The first time an app signs in on its own, the
  plugin deletes that old sign-in from this machine and asks you to remove
  "okWOW plugin" in okWOW under Settings → Authorized apps.

Every app runs capture from the plugin's one set of hooks. The hooks name no
app: capture detects it from the session file's folder and the hook's
environment.

## Headless and cloud sessions

On a machine with no browser (a cloud or remote session, a container), sign an
app in with two commands. Use the full path to `okwow-capture` in
`plugins/okwow/scripts/`, and `claude`, `codex` or `gemini` for `--agent`:

```
okwow-capture login --agent claude --headless
okwow-capture login --agent claude --finish '<code#state>'
```

The first prints a URL and stops. Open it in a browser on any machine, sign in
to okWOW and approve access; okWOW then shows a code. Paste that code
(`code#state`) into the second command within 10 minutes. For staging, set
`OKWOW_MCP_URL=https://staging.api.okwow.ai/mcp` before both commands.

The pasted code is single-use and useless on its own: it only works with the
verifier that `--headless` kept on this machine, so anyone who sees the code
cannot sign in with it. If it expires or was already used, start again with
`--headless`.

## Choose where sessions go

Ask your coding agent. It confirms each change with you before saving it:

- "Send this repo's sessions to Engineering."
- "Stop syncing this folder."

okWOW → Settings → Authorized apps → Agent sessions shows every rule and
edits them, and is where you pause capture.

## Connect without the plugin

The server is `https://api.okwow.ai/mcp` (Streamable HTTP, OAuth). These
paths add the tools without the skills.

### Claude Code

```bash
claude mcp add --transport http okwow https://api.okwow.ai/mcp
```

Then run `/mcp` in Claude Code and authenticate `okwow`.

### Codex

```bash
codex mcp add okwow --url https://api.okwow.ai/mcp
codex mcp login okwow
```

### Grok CLI

```bash
grok mcp add --transport http okwow https://api.okwow.ai/mcp
grok mcp login okwow
```

### Antigravity CLI

```bash
agy mcp add okwow https://api.okwow.ai/mcp
```

Then run `/mcp` in `agy`, authenticate `okwow`, approve access in the browser
and paste the code back.

### Claude (claude.ai and Claude Desktop)

Open Customize → Connectors, choose Add custom connector, name it okWOW and
enter `https://api.okwow.ai/mcp`. Connect, then sign in to okWOW and
approve access.

### ChatGPT

In ChatGPT settings, open Apps & Connectors, turn on developer mode under
Advanced settings, and create a connector with the URL
`https://api.okwow.ai/mcp` and OAuth authentication. Sign in to okWOW and
approve access.

### Which account and which approvals

Each app signs in on its own, with the okWOW account the browser is signed in
to at that moment. Check that it is the account whose spaces the agent should
work in; to switch, sign the app in again after changing the account in the
browser.

A run nobody watches cannot approve a tool call, so allow the okWOW tools
for it up front:

- Claude Code: `claude -p "<prompt>" --allowedTools "mcp__okwow__list_tasks,mcp__okwow__start_task,mcp__okwow__update_task,mcp__okwow__complete_task"`
- Grok CLI: `grok -p "<prompt>" --allowedTools "mcp__okwow__list_tasks,mcp__okwow__start_task,mcp__okwow__update_task,mcp__okwow__complete_task"`
- Codex: `codex exec -c 'mcp_servers.okwow.tools.list_tasks.approval_mode="approve"' -c 'mcp_servers.okwow.tools.start_task.approval_mode="approve"' -c 'mcp_servers.okwow.tools.update_task.approval_mode="approve"' -c 'mcp_servers.okwow.tools.complete_task.approval_mode="approve"' "<prompt>"`
- Antigravity CLI: `agy --settings '{"permissions":{"allow":["mcp(okwow/list_tasks)","mcp(okwow/start_task)","mcp(okwow/update_task)","mcp(okwow/complete_task)"]}}' -p "<prompt>"`

List every okWOW tool the run needs.

## Tools

| Tool | Access | What it does |
| --- | --- | --- |
| `get_profile` | Read | Shows the signed-in user, this connection, the organization and the user's role there |
| `switch_mode` | Read | Switches this connection between private and shared saving |
| `list_spaces` | Read | Lists available spaces, organizations and allowed actions, optionally with members |
| `create_space`, `update_space` | Read and write | Creates spaces; joins, leaves or changes one and who belongs |
| `list_invites` | Read | Lists organization invites sent and received |
| `create_invites` | Manage account | Invites people to the organization (admins and owners) |
| `update_invite` | Read and write | Accepts or declines an invite; admins revoke one |
| `get_session_capture` | Read | Shows where sessions that start in a folder go, and which rule applies |
| `set_session_capture_rule` | Read and write | Sends a folder's or repository's sessions to a space, or skips them |
| `remove_session_capture_rule` | Read and write | Removes a folder's or repository's rule |
| `search`, `fetch` | Read | Finds knowledge and reads exact items with source links |
| `list_memories`, `list_items`, `list_tasks` | Read | Browses saved memories, tasks and items in the Vault |
| `search_entities`, `get_node`, `list_edges`, `list_paths` | Read | Reads the knowledge graph of people and subjects |
| `prepare_upload` | Read and write | Starts a file upload |
| `create_memory`, `create_content`, `create_task` | Read and write | Saves knowledge, content and tasks |
| `update_memory`, `update_content`, `update_task` | Read and write | Changes existing items within your permissions |
| `start_task`, `complete_task` | Read and write | Claims a task before working on it; closes it with a report |
| `create_share_link` | Read and write | Makes a public link to one artifact |
| `delete_content` | Read and write | Deletes one item for every member of its place |

Tools from okWOW plugins you gave this agent access to (email, chat, calendar,
meetings) also appear, named `<app>_<tool>`. They act as you.

A plain connection lists the everyday tools: knowledge, tasks, the graph and
your plugins. The space, invite and session-capture tools are listed when the
server URL asks for them, as this plugin does: add `?toolsets=all`, or name
sets such as `?toolsets=knowledge,tasks,account`. `?read_only=true` lists only
the tools that read.

The server may expose additional tools. The live connection defines its current
contract; see [MCP documentation](https://okwow.ai/docs/okwow-mcp/).

## Layout

One set of files serves every app:

```
.claude-plugin/marketplace.json   plugin marketplace
.agents/plugins/marketplace.json  marketplace metadata some apps read
plugins/okwow/
  .claude-plugin/plugin.json      plugin manifest
  .mcp.json                       okWOW MCP server: a local relay, signed in as the app
  hooks/hooks.json                session capture hooks, for every app
  scripts/okwow-capture           sign-in, MCP relay and session capture (Python 3, no dependencies)
  skills/recall/SKILL.md
  skills/save/SKILL.md            plus references/ loaded on demand
  skills/setup/SKILL.md           plus references/ loaded on demand
  skills/capture/SKILL.md
```

Check capture with `python3 tests/check_redaction.py` (planted secrets) and
`python3 tests/check_capture.py` (end to end against a fake okWOW). Check changes with `claude plugin validate --strict .` and
`claude plugin validate --strict plugins/okwow`. Bump `version` in
`plugin.json` to publish an update.

## License

MIT
