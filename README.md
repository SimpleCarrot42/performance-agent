# performance-agent

An LLM agent that finds out why a Linux machine is slow and fixes it through an MCP tool server — with rollback for every change, a protection rulebook, and a watch mode that triggers itself when the system goes critical.

![Python](https://img.shields.io/badge/Python-3.11%2B-202020?style=flat-square&logo=python&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-stdio%20tool%20server-202020?style=flat-square)
![LLM](https://img.shields.io/badge/LLM-OpenAI--compatible-202020?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-202020?style=flat-square)

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/SimpleCarrot42/performance-agent/main/install.sh | bash
```

The script installs [uv](https://docs.astral.sh/uv/) if it is missing, downloads the agent into `~/.local/share/performance-agent`, runs `uv sync`, writes `~/.local/share/performance-agent/.env` and links `perf-agent` into `~/.local/bin` (keep that directory on your `PATH`).

When run in a terminal it configures the model interactively:

1. choose your provider — Ollama (local), OpenAI, OpenRouter, Groq, OpenCode or a custom OpenAI-compatible URL,
2. enter the API key (stored only in `~/.local/share/performance-agent/.env`, mode `600`),
3. it scans `<LLM_BASE_URL>/models` and shows the available models — pick one by number or type a model name (if the scan fails, type the model id directly).

OpenCode's free models only work inside the OpenCode app, not through its API; there the installer only lists paid models. For a free API-backed model pick OpenRouter (default `openrouter/free`, needs a free OpenRouter API key) or local Ollama.

Without a terminal, or when you choose to keep an existing `.env`, it writes the default local Ollama config. Re-running the same command updates the agent: `.env` and `context.md` are kept; other files (including `rulebook.json` and the prompt files) are reset to the repo versions.

For local Ollama, start it and pull the chosen model:

```sh
ollama pull qwen3:0.6b
perf-agent "Why is the system slow? Check memory tuning too."
```

<details>
<summary>Install from a clone instead (development)</summary>

```sh
git clone https://github.com/SimpleCarrot42/performance-agent.git
cd performance-agent
./install.sh
```

`./install.sh` runs `uv sync` in the clone, creates `.env` if missing and links `~/.local/bin/perf-agent` to the clone's `.venv/bin/perf-agent`.

</details>

## Usage

```sh
perf-agent "Why is the system slow?"              # one-shot request
perf-agent                                        # asks for a request (default check if not a terminal)
perf-agent --watch                                # poll every 30 s, 15 min cooldown
perf-agent --watch --interval 10 --cooldown 600
```

The agent verifies the API (`GET /models`) first; if that fails it prints the reason and asks to retry. The default `qwen3:0.6b` runs on CPU, so a one-shot run takes a minute or two — point `.env` at a stronger model or remote API for real use.

## What it does

- **One-shot flow** — API verification → collect performance data (CPU, memory, swap, disks, disk/network I/O, busiest processes, critical journal logs, kernel errors, crash reports) as JSON → MCP server startup → prompt composer (system prompt + context file + JSON snapshot + MCP tool listing) → LLM for up to 3 tool rounds → context file update → final answer.
- **MCP tool server over stdio** — the LLM inspects and changes the system only through these tools:

| Tool | What it does | Rollback |
|---|---|---|
| `signal_process(pid, sig)` | Sends a POSIX signal (TERM, KILL, STOP, CONT, HUP, ...) | SIGSTOP <-> SIGCONT; other signals irreversible |
| `set_process_priority(pid, nice, io_class)` | Sets nice (-20..19) and optional IO class (`none`, `realtime[:n]`, `best-effort[:n]`, `idle`) | restores previous nice + IO class |
| `manage_service(action, target)` | systemd service `start` / `stop` / `restart` / `status`; tries system scope, falls back to `--user` | restores previous active state |
| `cronjob(job_id, action)` | systemd timer `list` / `status` / `start` / `stop` / `suspend` (classic crontab is not managed) | restores previous active state |
| `tune_memory(action)` | `status`, `swappiness=<0-100>`, `drop_caches` (writes need root) | restores previous swappiness; `drop_caches` is irreversible |
| `rollback(action_id)` | Undoes a recorded mutating action | — |
| `performance_check()` | Runs the same check as at startup and returns JSON | — |

- **Rollback for every change** — mutating tools return an `action_id` and record the prior state in `~/.local/state/performance-agent/actions.json`; `rollback(action_id)` restores it. The MCP server also refuses to signal PID 1, its own process and its parent (the agent).
- **Persistent context** — each run appends its request and outcome to `context.md` (newest 10 kept), which goes into the next prompt.
- **Protection rulebook** — `rulebook.json` lists what the agent must never take down.

### Protection rulebook

Rules are case-insensitive glob `patterns` with a `reason`, matched against process name, exe path, cmdline arguments, or systemd unit names (with or without suffix):

| Rule group | Examples | Reason |
|---|---|---|
| init / systemd / session units | `systemd`, `systemd-*`, `init`, `user@*`, `*.slice`, `*.target`, `*.scope` | init, systemd and session-wide units |
| message bus | `dbus*` | system/session bus |
| remote access | `ssh`, `sshd`, `sshd-*`, `dropbear*` | do not lock the user out |
| firewall | `ufw`, `nft`, `nftables*`, `iptables*`, `*firewall*` | firewall |
| honeypots | `*honeypot*`, `*cowrie*`, `*dionaea*`, `*glutton*`, `*kippo*` | honeypot |
| IDS / IPS / audit | `snort*`, `suricata*`, `zeek*`, `fail2ban*`, `auditd` | IDS / IPS / audit |
| network / DNS | `NetworkManager`, `wpa_supplicant`, `dhcpcd*`, `unbound`, `dnsmasq` | network / DNS |
| LLM backend | `ollama*`, `llama-server*` | the agent's own model server |

Enforced in the MCP server, not by prompt: `signal_process` refuses every signal to a protected process, `set_process_priority` refuses priority changes on it, `manage_service` refuses `start`/`stop`/`restart` of protected units (`status` still works) and `cronjob` refuses `start`/`stop`/`suspend` (`status`/`list` still work). Refusals name the matched rule and reason. The rulebook fails closed: if it is missing, malformed or empty, those tools return an error instead of running unprotected. Edit `rulebook.json` in the install directory (or point `PERF_AGENT_RULEBOOK` elsewhere) to add your own — e.g. a honeypot named `my-trap`. `rollback` is not blocked because it only undoes an already-recorded action.

### Watch mode

`perf-agent --watch` polls the system every `--interval` seconds and runs the normal flow as soon as something is critical, then stays quiet for `--cooldown` seconds. The first poll only seeds the log/crash baseline, so old OOM kills and crashes do not trigger. Thresholds are constants at the top of `perf_agent/watch.py`:

| Trigger | Threshold |
|---|---|
| CPU saturated | `cpu.percent >= 90` |
| Run queue | 1-min load average `>= 1.5 x logical cores` |
| RAM low | `memory.percent >= 90` or available `< 500 MB` |
| Swap full | `swap.percent >= 90` (only if swap exists) |
| Disk full | any mounted filesystem `>= 90%` used |
| New OOM / kernel fault | new kernel log line matching Out of memory, Killed process, segfault, general protection fault, lockup, blocked task or I/O error |
| New crash | new `coredumpctl` entry |

The agent acts autonomously on the alert with the same tools and rulebook; each answer prints under `=== agent answer (...) ===`.

## Configuration

Settings live in `.env` inside the install directory (`~/.local/share/performance-agent/.env` for the one-liner); `.env.example` lists them. Variables already set in the environment take precedence over the file.

| Variable | Default | Meaning |
|---|---|---|
| `LLM_BASE_URL` | `http://localhost:11434/v1` | OpenAI-compatible API base URL |
| `LLM_MODEL` | `qwen3:0.6b` | Model name |
| `LLM_API_KEY` | empty | Bearer token for remote APIs |
| `LLM_REASONING_EFFORT` | `none` | `none` disables qwen3 thinking on Ollama (faster on CPU); `low`/`medium`/`high` or empty to omit the field |
| `LLM_TIMEOUT` | `180` | Chat request timeout in seconds |
| `PERF_AGENT_STATE` | `~/.local/state/performance-agent/actions.json` | Undo log used by `rollback` |
| `PERF_AGENT_RULEBOOK` | `<install dir>/rulebook.json` | Protection rulebook |

## Project layout

```
perf_agent/collect.py     performance / process / log collectors
perf_agent/actions.py     system actions, undo log, protection rulebook checks
perf_agent/mcp_server.py  MCP server exposing the tools over stdio
perf_agent/llm.py         OpenAI-compatible chat client, API verification, .env loader
perf_agent/agent.py       verify -> collect -> MCP -> compose -> LLM loop -> context
perf_agent/watch.py       polling, thresholds, automatic trigger + cooldown
system_prompt.md          system prompt
context.md                persistent context (appended each run)
rulebook.json             protected processes and units
install.sh                bash installer (one-liner or from clone)
```

## Tests

```sh
uv run python -m unittest discover -s tests -v
```

## Limitations

- Runs as your user: system service changes and `/proc/sys` writes fail with a permission error unless root or PolicyKit allows them; user units work with `systemctl --user`.
- The default `qwen3:0.6b` is small and can repeat a tool call across rounds (capped at 3) — use a stronger model for real troubleshooting.
- Some actions are irreversible by nature (`SIGKILL`, `drop_caches`) and the tool response says so.
- Watch mode runs in the foreground; keep it alive with tmux or your own systemd user unit.
- Reinstalling via the one-liner resets app files including `rulebook.json`; back up custom edits.

## License

MIT — see [LICENSE](LICENSE).
