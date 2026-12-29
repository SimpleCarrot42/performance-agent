"""Collect system performance data as JSON-serialisable dictionaries."""

from __future__ import annotations

import os
import socket
import subprocess
import time
from datetime import datetime, timezone

import psutil

MAX_LOG_LINES = 10
MAX_LINE_CHARS = 300


def _run(cmd: list[str], timeout: float = 5) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return f"{cmd[0]}: command not found"
    except subprocess.TimeoutExpired:
        return f"{cmd[0]}: timed out"
    return (proc.stdout or proc.stderr).strip()


def _lines(text: str, limit: int = MAX_LOG_LINES) -> list[str]:
    return [line[:MAX_LINE_CHARS] for line in text.splitlines() if line.strip()][-limit:]


def collect_performance() -> dict:
    """CPU, memory, swap, disk and network usage."""
    vm = psutil.virtual_memory()
    sm = psutil.swap_memory()
    net = psutil.net_io_counters()
    disk_io = psutil.disk_io_counters()
    try:
        load = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        load = []
    freq = psutil.cpu_freq()

    disks = []
    seen_mounts = set()
    for part in psutil.disk_partitions(all=False):
        if part.mountpoint in seen_mounts:
            continue
        seen_mounts.add(part.mountpoint)
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        disks.append({
            "mount": part.mountpoint,
            "device": part.device,
            "fs": part.fstype,
            "total_gb": round(usage.total / 1e9, 1),
            "used_gb": round(usage.used / 1e9, 1),
            "percent": usage.percent,
        })

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "host": socket.gethostname(),
        "cpu": {
            "percent": psutil.cpu_percent(interval=0.5),
            "logical_cores": psutil.cpu_count(),
            "physical_cores": psutil.cpu_count(logical=False),
            "load_avg_1_5_15": load,
            "freq_mhz": round(freq.current) if freq else None,
        },
        "memory": {
            "total_mb": round(vm.total / 1e6),
            "used_mb": round(vm.used / 1e6),
            "available_mb": round(vm.available / 1e6),
            "percent": vm.percent,
        },
        "swap": {
            "total_mb": round(sm.total / 1e6),
            "used_mb": round(sm.used / 1e6),
            "percent": sm.percent,
        },
        "disk_io": None if disk_io is None else {
            "read_mb": round(disk_io.read_bytes / 1e6, 1),
            "write_mb": round(disk_io.write_bytes / 1e6, 1),
            "read_count": disk_io.read_count,
            "write_count": disk_io.write_count,
        },
        "disks": disks,
        "network": {
            "bytes_sent_mb": round(net.bytes_sent / 1e6, 1),
            "bytes_recv_mb": round(net.bytes_recv / 1e6, 1),
            "errin": net.errin,
            "errout": net.errout,
            "dropin": net.dropin,
            "dropout": net.dropout,
        },
    }


def collect_processes(top_cpu: int = 5, top_mem: int = 8) -> list[dict]:
    """Running processes with relevant info: busiest by CPU plus biggest by memory."""
    procs = list(psutil.process_iter())
    for proc in procs:
        try:
            proc.cpu_percent(interval=None)  # prime the counter
        except (psutil.Error, OSError):
            pass
    time.sleep(0.3)

    rows = []
    for proc in procs:
        try:
            info = {
                "pid": proc.pid,
                "name": proc.name(),
                "user": proc.username(),
                "status": proc.status(),
                "cpu_percent": round(proc.cpu_percent(interval=None), 1),
                "memory_percent": round(proc.memory_percent(), 1),
                "rss_mb": round(proc.memory_info().rss / 1e6, 1),
                "nice": proc.nice(),
            }
        except (psutil.Error, OSError):
            continue
        try:
            info["cmdline"] = " ".join(proc.cmdline())[:160]
        except (psutil.Error, OSError):
            info["cmdline"] = ""
        rows.append(info)

    by_cpu = sorted(rows, key=lambda r: r["cpu_percent"], reverse=True)[:top_cpu]
    by_mem = sorted(rows, key=lambda r: r["memory_percent"], reverse=True)[:top_mem]
    picked = {r["pid"]: r for r in by_cpu + by_mem}
    return sorted(picked.values(), key=lambda r: r["memory_percent"], reverse=True)


def collect_logs() -> dict:
    """Latest critical logs and crash reports."""
    return {
        "critical": _lines(_run([
            "journalctl", "-p", "2", "-b", "-n", str(MAX_LOG_LINES),
            "--no-pager", "-o", "short-iso",
        ])),
        "kernel_errors": _lines(_run([
            "journalctl", "-k", "-p", "3", "-b", "-n", str(MAX_LOG_LINES),
            "--no-pager", "-o", "short-iso",
        ])),
        "crash_reports": _lines(_run(["coredumpctl", "list", "--no-pager", "-n", "5"])),
    }


def collect_all() -> dict:
    """The full check: performance values, processes and logs."""
    return {
        "performance": collect_performance(),
        "processes": collect_processes(),
        "logs": collect_logs(),
    }
