"""System actions with an undo log, exposed as MCP tools by mcp_server.py.

Every mutating action records the state it changed under an ``action_id`` in a
small JSON state file; ``rollback(action_id)`` restores that state.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import signal
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psutil

SWAPPINESS_FILE = Path("/proc/sys/vm/swappiness")
DROP_CACHES_FILE = Path("/proc/sys/vm/drop_caches")

_IO_NAME_TO_CLASS = {"none": 0, "realtime": 1, "best-effort": 2, "idle": 3}
_IO_PATTERN = re.compile(r"^(none|realtime|best-effort|idle)(?:: prio (\d+))?$")
_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@:\\-]+$")
_SERVICE_ACTIONS = {"start", "stop", "restart", "status"}
_CRON_ACTIONS = {"list", "status", "start", "stop", "suspend"}


class ActionError(Exception):
    """User-facing failure; the MCP layer turns it into a ToolError."""


# --- undo log -----------------------------------------------------------------


def _state_path() -> Path:
    default = "~/.local/state/performance-agent/actions.json"
    return Path(os.environ.get("PERF_AGENT_STATE", default)).expanduser()


def _load_actions() -> dict:
    path = _state_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_actions(actions: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(actions, indent=2))
    tmp.replace(path)


def _record(kind: str, summary: str, undo: dict | None, **extra) -> str:
    action_id = "act-" + uuid.uuid4().hex[:8]
    actions = _load_actions()
    actions[action_id] = {
        "kind": kind,
        "summary": summary,
        "undo": undo,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rolled_back": False,
        **extra,
    }
    _save_actions(actions)
    return action_id


# --- protection rulebook ------------------------------------------------------


def _rulebook_path() -> Path:
    default = Path(__file__).resolve().parent.parent / "rulebook.json"
    return Path(os.environ.get("PERF_AGENT_RULEBOOK", str(default))).expanduser()


def _load_rulebook() -> list[dict]:
    """Load protected_processes rules; fail closed (raise) when missing or malformed."""
    path = _rulebook_path()
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ActionError(f"protection rulebook {path} is unreadable: {exc}") from None
    rules = data.get("protected_processes") if isinstance(data, dict) else None
    valid = isinstance(rules, list) and all(
        isinstance(rule, dict)
        and isinstance(rule.get("patterns"), list)
        and rule["patterns"]
        and all(isinstance(p, str) and p for p in rule["patterns"])
        for rule in rules
    )
    if not valid:
        raise ActionError(
            f"protection rulebook {path} must contain a 'protected_processes' list of "
            "{'patterns': [...], 'reason': ...} rules"
        )
    return rules


def _matched_rule(candidates: list[str]) -> dict | None:
    """Return the first rule whose glob pattern matches any candidate string (case-insensitive)."""
    rules = _load_rulebook()
    lowered = [c.lower() for c in candidates if c]
    for rule in rules:
        for pattern in rule["patterns"]:
            pat = pattern.lower()
            if any(fnmatch.fnmatchcase(c, pat) for c in lowered):
                return rule
    return None


def _rule_reason(rule: dict) -> str:
    return rule.get("reason") or ", ".join(rule["patterns"])


def _process_candidates(proc: psutil.Process) -> list[str]:
    """Strings a rulebook pattern can match against: name, exe, cmdline args."""
    candidates = []
    try:
        candidates.append(proc.name())
    except (psutil.Error, OSError):
        pass
    try:
        exe = proc.exe()
        if exe:
            candidates += [exe, os.path.basename(exe)]
    except (psutil.Error, OSError):
        pass
    try:
        args = proc.cmdline()
    except (psutil.Error, OSError):
        args = []
    candidates += args
    candidates += [os.path.basename(arg) for arg in args]
    if args:
        candidates.append(" ".join(args))
    return candidates


def _assert_process_allowed(pid: int, proc: psutil.Process, verb: str) -> None:
    rule = _matched_rule(_process_candidates(proc))
    if rule is not None:
        try:
            name = proc.name()
        except (psutil.Error, OSError):
            name = "?"
        raise ActionError(
            f"refusing to {verb} pid {pid} ({name}): protected by rulebook ({_rule_reason(rule)})"
        )


def _assert_unit_allowed(target: str, action: str) -> None:
    base = target.rsplit(".", 1)[0]
    rule = _matched_rule([target, base])
    if rule is not None:
        raise ActionError(f"refusing to {action} {target}: protected by rulebook ({_rule_reason(rule)})")


# --- processes ----------------------------------------------------------------


def _get_process(pid: int) -> psutil.Process:
    if pid <= 0:
        raise ActionError(f"invalid pid {pid}")
    try:
        return psutil.Process(pid)
    except psutil.NoSuchProcess:
        raise ActionError(f"no such process: pid {pid}") from None


def _parse_signal(sig: str) -> signal.Signals:
    name = str(sig).strip().upper()
    if name.isdigit():
        try:
            return signal.Signals(int(name))
        except ValueError:
            raise ActionError(f"unknown signal {sig!r}") from None
    if not name.startswith("SIG"):
        name = "SIG" + name
    try:
        return signal.Signals[name]
    except KeyError:
        raise ActionError(f"unknown signal {sig!r}") from None


def signal_process(pid: int, sig: str) -> dict:
    if pid <= 1 or pid in (os.getpid(), os.getppid()):
        raise ActionError(f"refusing to signal protected process pid {pid}")
    signum = _parse_signal(sig)
    proc = _get_process(pid)
    _assert_process_allowed(pid, proc, "signal")
    try:
        was_stopped = proc.status() == psutil.STATUS_STOPPED
        name = proc.name()
        proc.send_signal(signum)
    except psutil.Error as exc:
        raise ActionError(f"cannot signal pid {pid}: {exc}") from None

    undo = None
    if signum == signal.SIGSTOP:
        undo = {"op": "signal", "pid": pid, "sig": "CONT"}
    elif signum == signal.SIGCONT and was_stopped:
        undo = {"op": "signal", "pid": pid, "sig": "STOP"}
    action_id = _record("signal_process", f"sent {signum.name} to pid {pid} ({name})", undo)
    return {
        "ok": True,
        "action_id": action_id,
        "pid": pid,
        "name": name,
        "signal": signum.name,
        "reversible": undo is not None,
        "note": "" if undo else "this signal cannot be rolled back",
    }


def _run_cmd(cmd: list[str], timeout: float = 10) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _get_io_class(pid: int) -> dict | None:
    try:
        proc = _run_cmd(["ionice", "-p", str(pid)])
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    match = _IO_PATTERN.match(proc.stdout.strip())
    if not match:
        return None
    return {"class": match.group(1), "level": int(match.group(2) or 0)}


def _parse_io_class(value: str) -> tuple[int, int | None]:
    name, _, level_text = value.strip().lower().partition(":")
    if name not in _IO_NAME_TO_CLASS:
        raise ActionError("io_class must be none, realtime[:level], best-effort[:level] or idle")
    cls = _IO_NAME_TO_CLASS[name]
    if not level_text:
        return cls, None
    if not level_text.isdigit() or not 0 <= int(level_text) <= 7:
        raise ActionError("io class level must be an integer between 0 and 7")
    if cls not in (1, 2):
        raise ActionError("io class level only applies to realtime and best-effort")
    return cls, int(level_text)


def _set_io_class(pid: int, cls: int, level: int | None) -> None:
    cmd = ["ionice", "-c", str(cls)]
    if level is not None and cls in (1, 2):
        cmd += ["-n", str(level)]
    cmd += ["-p", str(pid)]
    try:
        proc = _run_cmd(cmd)
    except FileNotFoundError:
        raise ActionError("ionice is not installed") from None
    if proc.returncode != 0:
        raise ActionError(proc.stderr.strip() or "ionice failed")


def set_process_priority(pid: int, nice: int, io_class: str | None = None) -> dict:
    if not -20 <= nice <= 19:
        raise ActionError("nice must be between -20 and 19")
    proc = _get_process(pid)
    _assert_process_allowed(pid, proc, "change priority of")
    io_new = _parse_io_class(io_class) if io_class else None
    try:
        old_nice = proc.nice()
        name = proc.name()
    except psutil.Error as exc:
        raise ActionError(f"cannot read priority of pid {pid}: {exc}") from None
    old_io = _get_io_class(pid) if io_new is not None else None

    try:
        os.setpriority(os.PRIO_PROCESS, pid, nice)
    except OSError as exc:
        raise ActionError(f"cannot set nice {nice} on pid {pid}: {exc.strerror or exc}") from None
    if io_new is not None:
        try:
            _set_io_class(pid, *io_new)
        except ActionError as exc:
            os.setpriority(os.PRIO_PROCESS, pid, old_nice)  # do not leave a half-applied change
            raise ActionError(f"cannot set io class: {exc}") from None

    undo = {"op": "priority", "pid": pid, "nice": old_nice, "io": old_io}
    summary = f"pid {pid} ({name}): nice {old_nice} -> {nice}"
    if io_class:
        summary += f", io_class -> {io_class}"
    action_id = _record("set_process_priority", summary, undo)
    return {
        "ok": True,
        "action_id": action_id,
        "pid": pid,
        "name": name,
        "nice": nice,
        "io_class": io_class,
        "previous": {"nice": old_nice, "io_class": old_io},
    }


# --- systemd units (services and timer "cronjobs") -----------------------------


def _systemctl(args: list[str], user: bool = False, timeout: float = 15) -> subprocess.CompletedProcess:
    cmd = ["systemctl"] + (["--user"] if user else []) + args
    env = {**os.environ, "SYSTEMD_PAGER": "", "LC_ALL": "C"}
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise ActionError("systemctl is not available") from None
    except subprocess.TimeoutExpired:
        raise ActionError("systemctl timed out") from None


def _unit_state(target: str, user: bool) -> dict | None:
    try:
        proc = _systemctl(["show", "-p", "LoadState", "-p", "ActiveState", target], user=user, timeout=5)
    except ActionError:
        return None
    if proc.returncode != 0:
        return None
    state = {}
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            state[key.strip()] = value.strip()
    return state


def _find_unit_scope(target: str) -> tuple[bool, str]:
    """Return (is_user_scope, active_state) for the scope that knows the unit."""
    for user in (False, True):
        state = _unit_state(target, user)
        if state and state.get("LoadState") in ("loaded", "masked"):
            return user, state.get("ActiveState", "unknown")
    raise ActionError(f"unit {target!r} not found in system or user systemd")


def _validate_target(target: str) -> None:
    if not _UNIT_RE.match(target):
        raise ActionError(f"invalid unit name {target!r}")


def _status(target: str, user: bool, prior: str) -> dict:
    proc = _systemctl(["status", "--no-pager", "-n", "0", target], user=user)
    return {
        "ok": proc.returncode == 0,
        "scope": "user" if user else "system",
        "target": target,
        "active_state": prior,
        "output": (proc.stdout or proc.stderr).strip()[:2000],
    }


def _unit_change(kind: str, action: str, target: str, user: bool, prior: str) -> dict:
    proc = _systemctl([action, target], user=user)
    if proc.returncode != 0:
        raise ActionError((proc.stderr or proc.stdout).strip() or f"systemctl {action} {target} failed")

    undo = None
    if action in ("stop", "suspend") and prior == "active":
        undo = {"op": "unit", "action": "start", "target": target, "user": user}
    elif action == "start" and prior == "inactive":
        undo = {"op": "unit", "action": "stop", "target": target, "user": user}
    elif action == "restart":
        undo = {"op": "unit", "action": "restart", "target": target, "user": user}

    scope = "user" if user else "system"
    action_id = _record(kind, f"{action} {target} ({scope})", undo, user=user)
    after = _unit_state(target, user) or {}
    return {
        "ok": True,
        "action_id": action_id,
        "target": target,
        "action": action,
        "scope": scope,
        "previous_state": prior,
        "active_state": after.get("ActiveState", "unknown"),
        "reversible": undo is not None,
    }


def manage_service(action: str, target: str) -> dict:
    action = action.strip().lower()
    if action not in _SERVICE_ACTIONS:
        raise ActionError(f"action must be one of {sorted(_SERVICE_ACTIONS)}")
    _validate_target(target)
    if action != "status":
        _assert_unit_allowed(target, action)
    user, prior = _find_unit_scope(target)
    if action == "status":
        return _status(target, user, prior)
    return _unit_change("manage_service", action, target, user, prior)


def cronjob(job_id: str, action: str) -> dict:
    """Control systemd timer units (the scheduled-job facility on this host)."""
    action = action.strip().lower()
    if action not in _CRON_ACTIONS:
        raise ActionError(f"action must be one of {sorted(_CRON_ACTIONS)}")
    if action == "list":
        timers = []
        for user in (False, True):
            try:
                proc = _systemctl(["list-timers", "--all", "--no-pager", "--no-legend"], user=user, timeout=5)
            except ActionError:
                continue
            scope = "user" if user else "system"
            if proc.returncode == 0:
                timers += [f"{scope}: {line}" for line in proc.stdout.splitlines() if line.strip()]
        return {"ok": True, "timers": timers[:40]}

    _validate_target(job_id)
    target = job_id if "." in job_id else job_id + ".timer"
    if action != "status":
        _assert_unit_allowed(target, action)
    user, prior = _find_unit_scope(target)
    if action == "status":
        return _status(target, user, prior)
    # "suspend" is a temporary stop: the timer keeps its configuration and fires
    # again as soon as it is started.
    systemctl_action = "stop" if action == "suspend" else action
    result = _unit_change("cronjob", systemctl_action, target, user, prior)
    result["action"] = action
    return result


# --- memory tuning --------------------------------------------------------------


def _read_proc(path: Path) -> str:
    return path.read_text().strip()


def _write_proc(path: Path, value: str | int) -> None:
    path.write_text(str(value))


def _memory_status() -> dict:
    vm = psutil.virtual_memory()
    return {
        "swappiness": int(_read_proc(SWAPPINESS_FILE)) if SWAPPINESS_FILE.exists() else None,
        "memory_percent": vm.percent,
        "available_mb": round(vm.available / 1e6, 1),
        "cached_mb": round(getattr(vm, "cached", 0) / 1e6, 1),
    }


def tune_memory(action: str) -> dict:
    action = action.strip().lower()
    if action in ("", "status"):
        return {"ok": True, **_memory_status()}

    if action == "drop_caches":
        try:
            subprocess.run(["sync"], timeout=10, check=False)
            _write_proc(DROP_CACHES_FILE, 3)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ActionError(f"cannot drop caches (needs root): {exc}") from None
        action_id = _record("tune_memory", "dropped clean page cache, dentries and inodes", None)
        return {
            "ok": True,
            "action_id": action_id,
            "action": "drop_caches",
            "reversible": False,
            "note": "cache refills on demand and cannot be restored",
        }

    match = re.fullmatch(r"swappiness\s*[= ]\s*(\d{1,3})", action)
    if not match:
        raise ActionError("action must be 'status', 'drop_caches' or 'swappiness=<0-100>'")
    value = int(match.group(1))
    if not 0 <= value <= 100:
        raise ActionError("swappiness must be between 0 and 100")
    old_raw = _read_proc(SWAPPINESS_FILE)
    try:
        _write_proc(SWAPPINESS_FILE, value)
    except OSError as exc:
        raise ActionError(f"cannot set vm.swappiness (needs root): {exc.strerror or exc}") from None
    action_id = _record(
        "tune_memory", f"vm.swappiness {old_raw} -> {value}", {"op": "swappiness", "value": int(old_raw)}
    )
    return {"ok": True, "action_id": action_id, "swappiness": value, "previous": int(old_raw)}


# --- rollback ---------------------------------------------------------------------


def _apply_undo(undo: dict) -> str:
    op = undo["op"]
    if op == "signal":
        proc = _get_process(undo["pid"])
        signum = _parse_signal(undo["sig"])
        try:
            proc.send_signal(signum)
        except psutil.Error as exc:
            raise ActionError(f"cannot send {signum.name} to pid {undo['pid']}: {exc}") from None
        return f"sent {signum.name} to pid {undo['pid']}"

    if op == "priority":
        pid = undo["pid"]
        _get_process(pid)
        try:
            os.setpriority(os.PRIO_PROCESS, pid, undo["nice"])
        except OSError as exc:
            raise ActionError(
                f"cannot restore nice {undo['nice']} on pid {pid}: {exc.strerror or exc} (raising priority needs root)"
            ) from None
        detail = f"pid {pid}: nice restored to {undo['nice']}"
        io = undo.get("io")
        if io:
            _set_io_class(pid, _IO_NAME_TO_CLASS[io["class"]], io.get("level"))
            detail += f", io class restored to {io['class']}"
        return detail

    if op == "unit":
        proc = _systemctl([undo["action"], undo["target"]], user=undo.get("user", False))
        if proc.returncode != 0:
            raise ActionError(
                (proc.stderr or proc.stdout).strip() or f"systemctl {undo['action']} {undo['target']} failed"
            )
        return f"{undo['action']} {undo['target']}"

    if op == "swappiness":
        try:
            _write_proc(SWAPPINESS_FILE, undo["value"])
        except OSError as exc:
            raise ActionError(f"cannot restore swappiness: {exc.strerror or exc}") from None
        return f"vm.swappiness restored to {undo['value']}"

    raise ActionError(f"unknown undo operation {op!r}")


def rollback(action_id: str) -> dict:
    actions = _load_actions()
    record = actions.get(action_id)
    if record is None and not action_id.startswith("act-"):
        action_id = "act-" + action_id  # small models sometimes drop the prefix
        record = actions.get(action_id)
    if record is None:
        raise ActionError(f"unknown action id {action_id!r}")
    if record.get("rolled_back"):
        raise ActionError(f"action {action_id} was already rolled back")
    undo = record.get("undo")
    if undo is None:
        return {
            "ok": False,
            "action_id": action_id,
            "rolled_back": False,
            "message": f"action {action_id} ({record['kind']}: {record['summary']}) is not reversible",
        }
    detail = _apply_undo(undo)
    record["rolled_back"] = True
    record["rolled_back_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _save_actions(actions)
    return {
        "ok": True,
        "action_id": action_id,
        "rolled_back": True,
        "undid": record["summary"],
        "detail": detail,
    }
