"""MCP server exposing the performance agent's system tools over stdio."""

from __future__ import annotations

import json

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

import perf_agent.actions as actions
from perf_agent.collect import collect_all

mcp = MCPServer(
    "performance-agent",
    instructions="Inspect and tune Linux system performance. Mutating tools return an action_id that rollback can undo.",
)


def _tool(fn, *args) -> str:
    try:
        return json.dumps(fn(*args))
    except actions.ActionError as exc:
        raise ToolError(str(exc)) from None


@mcp.tool()
def signal_process(pid: int, sig: str) -> str:
    """Send a POSIX signal (name like TERM, KILL, STOP, CONT, HUP or a number) to process PID. SIGSTOP/SIGCONT can be rolled back; other signals cannot."""
    return _tool(actions.signal_process, pid, sig)


@mcp.tool()
def set_process_priority(pid: int, nice: int, io_class: str | None = None) -> str:
    """Change a process's scheduling priority: nice (-20..19) and optionally IO class (none, realtime, best-effort, idle, optionally with :level 0-7, e.g. 'best-effort:4'). Reversible with rollback."""
    return _tool(actions.set_process_priority, pid, nice, io_class)


@mcp.tool()
def manage_service(action: str, target: str) -> str:
    """Control a systemd service unit. action: start, stop, restart or status. target: unit name like 'cups.service' or 'cups'. Looks in system scope first, then systemd --user. Changes return an action_id for rollback."""
    return _tool(actions.manage_service, action, target)


@mcp.tool()
def cronjob(job_id: str, action: str) -> str:
    """Control a systemd timer unit (scheduled job). action: list, status, start, stop or suspend. job_id: timer name like 'logrotate' or 'logrotate.timer'; use '' for action=list. suspend stops the timer temporarily until started again. Changes return an action_id for rollback."""
    return _tool(actions.cronjob, job_id, action)


@mcp.tool()
def tune_memory(action: str) -> str:
    """Memory tuning. action: 'status' (current swappiness and memory), 'swappiness=<0-100>' (set vm.swappiness), or 'drop_caches' (free clean page cache). Changing values needs root."""
    return _tool(actions.tune_memory, action)


@mcp.tool()
def rollback(action_id: str) -> str:
    """Undo a previous mutating tool call using the action_id it returned. Restores the previous nice/IO class, resumes a stopped process, restores a service/timer state or restores vm.swappiness."""
    return _tool(actions.rollback, action_id)


@mcp.tool()
def performance_check() -> str:
    """Run the same check as at agent start: CPU, memory, swap, disk, network, busiest processes, critical journal logs, kernel errors and crash reports as JSON."""
    return json.dumps(collect_all())


if __name__ == "__main__":
    mcp.run()
