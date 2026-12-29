"""Watch mode: poll system health and run the agent automatically when it is critical."""

from __future__ import annotations

import asyncio
import sys
import time

from perf_agent import collect
from perf_agent.agent import CONTEXT_FILE, SYSTEM_PROMPT_FILE, converse, error_detail
from perf_agent.llm import LLMClient

# Trigger thresholds (tune here).
CPU_PERCENT = 90.0      # overall CPU busy
LOAD_PER_CORE = 1.5     # 1-min load average per logical core
MEMORY_PERCENT = 90.0   # RAM used
MIN_AVAILABLE_MB = 500  # RAM still available
SWAP_PERCENT = 90.0     # swap used (only when swap exists)
DISK_PERCENT = 90.0     # any mounted filesystem full
CRITICAL_LOG_PATTERNS = (
    "Out of memory",
    "oom-kill",
    "Killed process",
    "segfault",
    "general protection fault",
    "soft lockup",
    "hard LOCKUP",
    "blocked for more than",
    "I/O error",
)


def resource_findings(data: dict) -> list[str]:
    """Current-state checks: CPU, load, memory, swap, disk."""
    perf = data["performance"]
    findings = []

    cpu = perf["cpu"]
    cores = cpu.get("logical_cores") or 1
    if cpu["percent"] >= CPU_PERCENT:
        findings.append(f"CPU usage is {cpu['percent']}%")
    load = cpu.get("load_avg_1_5_15") or []
    if load and load[0] >= cores * LOAD_PER_CORE:
        findings.append(f"1-min load average {load[0]} on {cores} logical cores")

    mem = perf["memory"]
    if mem["percent"] >= MEMORY_PERCENT or mem["available_mb"] < MIN_AVAILABLE_MB:
        findings.append(f"memory {mem['percent']}% used, only {mem['available_mb']} MB available")

    swap = perf.get("swap") or {}
    if swap.get("total_mb", 0) > 0 and swap.get("percent", 0) >= SWAP_PERCENT:
        findings.append(f"swap {swap['percent']}% used")

    for disk in perf.get("disks") or []:
        if disk["percent"] >= DISK_PERCENT:
            findings.append(f"disk {disk['mount']} is {disk['percent']}% full")
    return findings


def critical_findings(data: dict, previous: dict | None = None) -> tuple[list[str], dict]:
    """Return (findings, snapshot for the next poll).

    With previous=None the log/crash baseline is only seeded, so old OOM kills and
    crashes that were already in the logs do not trigger the agent.
    """
    findings = resource_findings(data)
    kernel = list(data["logs"].get("kernel_errors") or [])
    crashes = list(data["logs"].get("crash_reports") or [])

    if previous is not None:
        old_kernel = previous.get("kernel", set())
        old_crashes = previous.get("crashes", set())
        for line in kernel:
            if line not in old_kernel and any(p in line for p in CRITICAL_LOG_PATTERNS):
                findings.append(f"new kernel error: {line[:160]}")
        for line in crashes:
            is_row = not line.startswith("TIME") and "No coredumps" not in line
            if is_row and line not in old_crashes:
                findings.append(f"new crash report: {line[:160]}")
    return findings, {"kernel": set(kernel), "crashes": set(crashes)}


def compose_alert(findings: list[str]) -> str:
    return (
        "Automatic critical system alert: " + "; ".join(findings) + ". "
        "Investigate the cause using the snapshot and tools, take corrective action only if it "
        "is safe and clearly needed, report every action_id you create and what still needs the user."
    )


def watch(
    llm: LLMClient,
    interval: float = 30.0,
    cooldown: float = 900.0,
    context_path=CONTEXT_FILE,
    system_prompt_path=SYSTEM_PROMPT_FILE,
    max_polls: int | None = None,
) -> int:
    """Poll the system; on critical findings run the agent (at most once per cooldown)."""
    print(
        f"[watch] polling every {interval:g}s, cooldown {cooldown:g}s, Ctrl+C to stop",
        file=sys.stderr,
        flush=True,
    )
    previous = None
    next_run = 0.0
    polls = 0
    while max_polls is None or polls < max_polls:
        polls += 1
        data = collect.collect_all()
        findings, previous = critical_findings(data, previous)
        perf = data["performance"]
        stamp = time.strftime("%H:%M:%S")
        load = perf["cpu"]["load_avg_1_5_15"]
        summary = (
            f"cpu {perf['cpu']['percent']}% mem {perf['memory']['percent']}% "
            f"swap {perf['swap']['percent']}% load {load[0] if load else 'n/a'}"
        )

        if not findings:
            print(f"[watch] {stamp} ok ({summary})", file=sys.stderr, flush=True)
        else:
            print(f"[watch] {stamp} CRITICAL: {'; '.join(findings)}", file=sys.stderr, flush=True)
            if time.monotonic() < next_run:
                print("[watch] cooldown active, not triggering again yet", file=sys.stderr, flush=True)
            else:
                ok, detail = llm.verify()
                if not ok:
                    print(
                        f"[watch] API verification failed, will retry next poll: {detail}",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    print(f"[watch] triggering agent: {detail}", file=sys.stderr, flush=True)
                    try:
                        answer = asyncio.run(
                            converse(
                                compose_alert(findings),
                                llm,
                                data,
                                context_path=context_path,
                                system_prompt_path=system_prompt_path,
                            )
                        )
                    except Exception as exc:
                        print(f"[watch] agent run failed: {error_detail(exc)}", file=sys.stderr, flush=True)
                    else:
                        print(f"\n=== agent answer ({stamp}) ===\n{answer}\n", flush=True)
                        next_run = time.monotonic() + cooldown

        if max_polls is None or polls < max_polls:
            time.sleep(interval)
    return 0
