# FreeWilly

**A Windows-focused fork of Microsoft Research's [Freehand](https://github.com/microsoft/FreeHand) coding agent harness** — synced with upstream **0.2.1 Preview**.

FreeWilly keeps Freehand's core design — a minimal ~200-word prompt, one `bash` tool, self-editable `transcript.json` memory, and a full terminal, browser (`freehand web`), and Electron desktop workbench — while adding interactive command permissions, Windows persistent MCP daemons, context-pruning helpers, and cleaner desktop shutdown behavior.

---

## What's different from upstream Freehand

| Feature | Upstream `microsoft/FreeHand` | FreeWilly |
|---|---|---|
| **Command permissions** | None — every command runs immediately with no prompt | Interactive approval gate in CLI, Web, and Desktop (`risky` default, `all`, or `off`) |
| **Persistent stdio MCP on Windows** | Disabled (requires POSIX `AF_UNIX`; spawns a fresh process per call) | Supported via loopback `127.0.0.1` + per-daemon random token with fast dead-PID recovery |
| **Context inspection & pruning** | Manual Python scripts editing `transcript.json` | Top-5 `largest:` item map in the status line + `freehand ctx list/drop/replace` CLI |
| **Desktop quit behavior** | Background `freehand.exe` stays alive for 10 min after closing | Automatically shuts down the daemon on quit when idle (active turns still continue safely) |

### 1. Interactive Command Permissions
- **Modes** (stored under `"permissions"` in `~/.freehand/config.json`):
  - **`risky` (default):** Normal local commands (`ls`, `cat`, `grep`, `pytest`, `git status/diff/commit`, file edits) run automatically. Destructive file ops (`rm`, `rmdir`, `find -delete`, `dd`), destructive/remote Git (`git push`, `reset`, `clean`, `checkout --`, `restore`, `branch -D`, `fetch`/`pull`), network calls (`curl`, `wget`, `ssh`, `scp`, `gh` writes), package installs (`pip`, `uv`, `npm`, `npx`, `winget`, etc.), and system/privilege commands (`sudo`, `taskkill`, `chmod`, `reg`, piped shell evals) pause and ask first.
  - **`all`:** Ask before every shell command.
  - **`off`:** Never ask (original Freehand behavior).
- **In the Terminal UI:** A live **Permission required** banner appears above the input with single-key shortcuts when the input is empty: **`y`** (allow once), **`a`** (allow that category for this session), **`s`** (allow all this session), **`n`** (deny). Switch modes anytime with `/permissions [risky|all|off]`.
- **In the Web & Desktop UI:** A **Permission required** card appears above the composer showing the command, category badge, an optional denial reason field (sent back to the model), and **Deny / Allow `<category>` / Allow all this session / Allow once** buttons. Change the default under **Settings → General → Ask permission before running**.

### 2. Persistent Stdio MCP Daemons on Windows
Stateful stdio MCP servers (such as **Roblox Studio MCP** or browser automation MCPs) require the server process to stay alive between tool calls. FreeWilly adds a Windows loopback TCP (`127.0.0.1`) + random secret-token transport in [src/freehand/mcp.py](src/freehand/mcp.py) alongside upstream's per-project daemon scoping and lockfile serialization, plus instant dead-PID detection so stale endpoints recover cleanly.

```powershell
# Example: connect Roblox Studio MCP in persistent mode
freehand mcp add roblox-studio --persistent -- "$env:LOCALAPPDATA\Roblox\mcp.bat"
freehand mcp tools roblox-studio
```

### 3. Low-Token Context Helpers (`largest:` + `freehand ctx`)
- **Status-line map:** Whenever any transcript item past `#0` is ≥800 estimated tokens, the per-turn status line appends the top 5 largest items (e.g. `| largest: #53 tool_call 13.9k, #67 tool_call 10.8k`), so you or the model can spot bloat without an extra inspection turn.
- **`freehand ctx` CLI** ([src/freehand/ctx.py](src/freehand/ctx.py)): Pair-safe editing of `$FREEHAND_SESSION/transcript.json` across OpenAI Responses, Chat Completions/Copilot, and Anthropic formats:
  ```powershell
  freehand ctx list [--min-tokens 1000]     # compact table of #idx, est tokens, kind, preview
  freehand ctx drop 4 9 11-13               # stubs bulky tool outputs in place or drops full pairs
  freehand ctx replace 4-12 "Summary..."    # collapses a range into one summary without breaking pairs
  ```
- Upstream's `src/freehand/prompt.md` is kept **unchanged**.

### 4. Idle Daemon Auto-Shutdown on Desktop Quit
When you quit the Desktop app ([desktop/main.js](desktop/main.js)), it calls `POST /api/shutdown` (1.5s timeout):
- If **idle**, `freehand.exe` exits immediately (no lingering background process or locked `.exe` during rebuilds).
- If a **turn is running**, `/api/shutdown` returns `409` and the turn keeps running uninterrupted.

---

## Install on Windows

### Prerequisites
- [Git for Windows](https://git-scm.com/download/win) (`winget install --id Git.Git -e`) — provides Git Bash for the agent's `bash` tool
- [uv](https://docs.astral.sh/uv/) — manages Python and dependencies
- [Node.js](https://nodejs.org/) 22.12+ *(only needed for the Desktop app)*

### CLI and Browser UI (`freehand` / `freehand web`)
```powershell
git clone https://github.com/Copeium/FreeWilly.git
cd FreeWilly
.\install.ps1
freehand doctor
freehand login            # ChatGPT Plus/Pro OAuth, or: freehand login openai | anthropic | gemini
```

Then run in any project folder:
```powershell
freehand                  # interactive terminal UI
freehand -c               # continue the last session here
freehand -p "fix tests"   # headless mode
freehand web              # browser UI (files, diffs, Git, integrated PowerShell terminal)
```

### Desktop App (Windows x64)
Build the local installer (bundles your local CLI and all FreeWilly changes):
```powershell
Stop-Process -Name freehand -Force -ErrorAction SilentlyContinue
cd C:\Users\Acer\Documents\FreeWilly
uv sync --locked
cd desktop
npm ci
npm run dist
```
Run `desktop\dist\Freehand-Beta-Setup-*.exe` to install or upgrade in place (or run `npm start` inside `desktop/` to launch without building an installer).

---

## Where data is stored

All sessions, settings, credentials, snapshots, and UI state live in `%USERPROFILE%\.freehand` (override with `FREEHAND_HOME`):
- `sessions/` — per-session `transcript.json`, `config.json`, `log/journal.jsonl`, and `log/outputs/`
- `config.json` — global settings (model/provider, `permissions`, MCP servers, trusted folders, theme)
- `auth.json` — saved sign-in tokens and API keys
- `snapshots/` — internal Git snapshots powering per-turn Undo/Rewind
- `workbench.sqlite3` — Web/Desktop drafts and UI state

Reclaim disk space anytime with `freehand gc`.

---

## Syncing with upstream `microsoft/FreeHand`

```powershell
# One-time setup (if upstream remote is not already added)
git remote add upstream https://github.com/microsoft/FreeHand.git

# Pull and merge upstream updates
git fetch upstream main
git merge upstream/main
# Resolve any conflicts, then:
git push
```

After syncing, reinstall the CLI (`.\install.ps1`) and/or rebuild the Desktop app (`uv sync --locked; cd desktop; npm ci; npm run dist`).

---

## Development & Tests

```powershell
uv sync --extra dev
uv run --no-sync pyflakes src tests .github/scripts
uv run --no-sync pytest -q tests/test_permissions.py tests/test_ctx.py tests/test_mcp_windows_persistent.py
```

For full documentation on usage, configuration, providers, benchmarks, and security, see the upstream docs in [docs/](docs/):
- [docs/windows.md](docs/windows.md) · [docs/usage.md](docs/usage.md) · [docs/config.md](docs/config.md) · [docs/web-ui.md](docs/web-ui.md) · [docs/workbench.md](docs/workbench.md) · [docs/security.md](docs/security.md)

---

## Credits & License

FreeWilly is a fork of [microsoft/FreeHand](https://github.com/microsoft/FreeHand) (part of the Microsoft Research AgentOpt series, [arXiv:2612.02442](https://arxiv.org/abs/2612.02442)). FreeWilly is an independent fork and is not affiliated with or endorsed by Microsoft, OpenAI, Anthropic, or Google.

Licensed under the MIT License — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
