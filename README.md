# performance-agent

An LLM agent that finds out why a Linux machine is slow and fixes it through an MCP tool server — with rollback for every change, a protection rulebook, and a watch mode that triggers itself when the system goes critical.

![Python](https://img.shields.io/badge/Python-3.11%2B-202020?style=flat-square&logo=python&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-stdio%20tool%20server-202020?style=flat-square)
![LLM](https://img.shields.io/badge/LLM-OpenAI--compatible-202020?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-202020?style=flat-square)

## Features

- **System snapshot as JSON** — CPU, memory, swap, disks, disk/network I/O, busiest processes, critical journal logs, kernel errors and crash reports.
- **MCP tool server over stdio** — `signal_process`, `set_process_priority`, `manage_service`, `cronjob`, `tune_memory`, `rollback`, `performance_check`.
- **Rollback for every change** — mutating tools return an `action_id` and record the prior state; `rollback(action_id)` restores it.
- **Protection rulebook** — `rulebook.json` blocks signals, priority changes and service/timer changes for systemd, ssh, firewalls, honeypots, IDS/audit, network/DNS and the LLM backend. Fails closed.
- **Watch mode** — polls every 30 s and runs the agent when CPU, load, RAM, swap or disk is critical, or a new OOM / kernel fault / crash appears.
- **Persistent context** — each run records its request and outcome in `context.md`, which is fed back into the next prompt.
- **Local by default** — any OpenAI-compatible API works; the default is Ollama at `http://localhost:11434/v1` with `qwen3:0.6b`.

## How it works

```
Start -> API verification -> collect performance / processes / logs (JSON)
      -> MCP server startup -> prompt composer -> LLM (max 3 tool rounds)
      -> tool calls via MCP <-> tool responses -> context file -> End
```

The prompt composer (`perf_agent/agent.py`) builds the prompt from `system_prompt.md`, `context.md`, the JSON snapshot and the MCP tool listing. The LLM can call tools for up to 3 rounds (tool results go back into the conversation); after that it is asked once for a final answer without tools. Each run appends a short record to `context.md` (newest 10 kept).

```
perf_agent/collect.py     performance / process / log collectors
perf_agent/actions.py     system actions, undo log, protection rulebook checks
perf_agent/mcp_server.py  MCP server exposing the tools over stdio
perf_agent/llm.py         OpenAI-compatible chat client + API verification + .env
perf_agent/agent.py       verify -> collect -> MCP -> compose -> LLM loop -> context
perf_agent/watch.py       polling, thresholds, automatic trigger + cooldown
system_prompt.md          system prompt
context.md                persistent context (appended each run)
rulebook.json             protected processes and units
```

## Requirements

- Linux with systemd (`systemctl`, `journalctl`, `coredumpctl`; missing tools just yield empty or error entries in the snapshot)
- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- Local [Ollama](https://ollama.com/) or any OpenAI-compatible chat API

## Installation

```sh
git clone https://github.com/SimpleCarrot42/performance-agent.git
cd performance-agent
./install.sh
```

`install.sh` runs `uv sync`, creates `.env` from `.env.example` if it is missing, and links `perf-agent` into `~/.local/bin`.

For the default local setup, start Ollama and pull the model:

```sh
ollama pull qwen3:0.6b
```

## Configuration

Settings live in `.env` (see `.env.example`). Variables already set in the environment take precedence over the file.

| Variable | Default | Meaning |
|---|---|---|
| `LLM_BASE_URL` | `http://localhost:11434/v1` | OpenAI-compatible API base URL |
| `LLM_MODEL` | `qwen3:0.6b` | Model name |
| `LLM_API_KEY` | empty | Bearer token for remote APIs |
| `LLM_REASONING_EFFORT` | `none` | `none` disables qwen3 thinking on Ollama (faster on CPU); `low`/`medium`/`high` or empty to omit the field |
| `LLM_TIMEOUT` | `180` | Chat request timeout in seconds |
| `PERF_AGENT_STATE` | `~/.local/state/performance-agent/actions.json` | Undo log used by `rollback` |
| `PERF_AGENT_RULEBOOK` | `./rulebook.json` | Protection rulebook |

## Usage

```sh
perf-agent "Why is the system slow? Check memory tuning too."
perf-agent                                        # asks for a request (default check when not a terminal)
perf-agent --watch                                # poll every 30 s, 15 min cooldown
perf-agent --watch --interval 10 --cooldown 600
```

API verification happens first (`GET /models`); if it fails, the CLI prints the reason and asks to retry. The default `qwen3:0.6b` runs on CPU, so a one-shot run takes a minute or two — point `.env` at a stronger model or remote API for real use.

### Watch mode

`perf-agent --watch` polls `collect_all()` and runs the normal flow as soon as something is critical, then stays quiet for `--cooldown` seconds. The first poll only seeds the log/crash baseline, so old OOM kills and crashes do not trigger. Thresholds are constants at the top of `perf_agent/watch.py`:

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

### MCP tools

| Tool | What it does | Rollback |
|---|---|---|
| `signal_process(pid, sig)` | Sends a POSIX signal (TERM, KILL, STOP, CONT, HUP, ...) | SIGSTOP <-> SIGCONT; other signals irreversible |
| `set_process_priority(pid, nice, io_class)` | Sets nice (-20..19) and optional IO class (`none`, `realtime[:n]`, `best-effort[:n]`, `idle`) | restores previous nice + IO class |
| `manage_service(action, target)` | systemd service `start` / `stop` / `restart` / `status`; tries system scope, falls back to `--user` | restores previous active state |
| `cronjob(job_id, action)` | systemd timer `list` / `status` / `start` / `stop` / `suspend` | restores previous active state |
| `tune_memory(action)` | `status`, `swappiness=<0-100>`, `drop_caches` (writes need root) | restores previous swappiness; `drop_caches` is irreversible |
| `rollback(action_id)` | Undoes a recorded mutating action | — |
| `performance_check()` | Runs the same check as at startup and returns JSON | — |

`cronjob` manages systemd timer units (`<name>.timer`); classic crontab is not managed. The MCP server also refuses to signal PID 1, its own process and its parent (the agent).

### Protection rulebook

`rulebook.json` lists what the agent must never take down. Rules are case-insensitive glob `patterns` with a `reason`, matched against process name, exe path, cmdline arguments, or systemd unit names (with or without suffix):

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

Enforced in the MCP server, not by prompt: `signal_process` refuses every signal to a protected process, `set_process_priority` refuses priority changes on it, `manage_service` refuses `start`/`stop`/`restart` of protected units (`status` still works) and `cronjob` refuses `start`/`stop`/`suspend` (`status`/`list` still work). Refusals name the matched rule and reason. The rulebook fails closed: if it is missing, malformed or empty, those tools return an error instead of running unprotected. Edit `rulebook.json` (or point `PERF_AGENT_RULEBOOK` elsewhere) to add your own — e.g. a honeypot named `my-trap`. `rollback` is not blocked because it only undoes an already-recorded action.

## Tests

```sh
uv run python -m unittest discover -s tests -v
```

## Limitations

- Runs as your user: system service changes and `/proc/sys` writes fail with a permission error unless root or PolicyKit allows them; user units work with `systemctl --user`.
- The default `qwen3:0.6b` is small and can repeat a tool call across rounds (capped at 3) — use a stronger model for real troubleshooting.
- Some actions are irreversible by nature (`SIGKILL`, `drop_caches`) and the tool response says so.
- Watch mode runs in the foreground; keep it alive with tmux or your own systemd user unit.

## License

MIT — see [LICENSE](LICENSE).
