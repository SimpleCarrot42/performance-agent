"""Self-checks for the performance agent. Run: uv run python -m unittest discover -s tests -v"""

from __future__ import annotations

import copy
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from contextlib import redirect_stderr
from unittest import mock

import psutil
from mcp import Client

from perf_agent import actions, collect
from perf_agent.agent import compose_messages, converse, error_detail, record_context
from perf_agent.mcp_server import mcp
from perf_agent.watch import compose_alert, critical_findings, resource_findings, watch

EXPECTED_TOOLS = {
    "signal_process",
    "set_process_priority",
    "manage_service",
    "cronjob",
    "tune_memory",
    "rollback",
    "performance_check",
}


class CollectTests(unittest.TestCase):
    def test_collect_all_is_json(self):
        data = collect.collect_all()
        json.dumps(data)
        perf = data["performance"]
        for key in ("timestamp", "cpu", "memory", "swap", "disk_io", "disks", "network"):
            self.assertIn(key, perf)
        self.assertTrue(data["processes"])
        for key in ("pid", "name", "user", "cpu_percent", "memory_percent", "rss_mb", "nice", "cmdline"):
            self.assertIn(key, data["processes"][0])
        for key in ("critical", "kernel_errors", "crash_reports"):
            self.assertIsInstance(data["logs"][key], list)


class ComposeTests(unittest.TestCase):
    def test_compose_includes_all_sources(self):
        tools = [
            {
                "type": "function",
                "function": {"name": "tune_memory", "description": "Tune memory", "parameters": {}},
            }
        ]
        messages = compose_messages(
            "why is it slow?", {"cpu": {"percent": 5}}, "# Context\nnote-123", "# Prompt\nbe-careful", tools
        )
        blob = json.dumps(messages)
        for needle in ("be-careful", "note-123", "tune_memory", "why is it slow?"):
            self.assertIn(needle, blob)
        self.assertIn('"percent": 5', messages[2]["content"])
        self.assertEqual(messages[-1], {"role": "user", "content": "why is it slow?"})

    def test_record_context_keeps_header_and_newest_runs(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "context.md"
            path.write_text("# General context\n\nseed\n")
            for i in range(5):
                record_context(f"req {i}", f"out {i}", path=path, keep=3)
            text = path.read_text()
            self.assertIn("seed", text)
            self.assertIn("req 4", text)
            self.assertNotIn("req 1", text)
            self.assertEqual(text.count("## Run "), 3)


class ServerToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(
            os.environ, {"PERF_AGENT_STATE": str(Path(self.tmp.name) / "actions.json")}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _call(self, client, name, args):
        result = await client.call_tool(name, args)
        text = result.content[0].text
        return result.is_error, (text if result.is_error else json.loads(text))

    async def test_tool_listing(self):
        async with Client(mcp) as client:
            names = {t.name for t in (await client.list_tools()).tools}
        self.assertEqual(names, EXPECTED_TOOLS)

    async def test_performance_check_returns_full_snapshot(self):
        async with Client(mcp) as client:
            is_error, data = await self._call(client, "performance_check", {})
        self.assertFalse(is_error)
        self.assertEqual(set(data), {"performance", "processes", "logs"})

    async def test_signal_stop_and_rollback(self):
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        async with Client(mcp) as client:
            is_error, payload = await self._call(client, "signal_process", {"pid": proc.pid, "sig": "STOP"})
            self.assertFalse(is_error)
            self.assertTrue(payload["reversible"])
            time.sleep(0.2)
            self.assertEqual(psutil.Process(proc.pid).status(), psutil.STATUS_STOPPED)

            is_error, undone = await self._call(client, "rollback", {"action_id": payload["action_id"]})
            self.assertFalse(is_error)
            self.assertTrue(undone["rolled_back"])
            time.sleep(0.2)
            self.assertNotEqual(psutil.Process(proc.pid).status(), psutil.STATUS_STOPPED)

    async def test_signal_kill_is_not_reversible(self):
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        async with Client(mcp) as client:
            is_error, payload = await self._call(client, "signal_process", {"pid": proc.pid, "sig": "KILL"})
            self.assertFalse(is_error)
            self.assertFalse(payload["reversible"])
            proc.wait(timeout=5)
            is_error, undone = await self._call(client, "rollback", {"action_id": payload["action_id"]})
            self.assertFalse(is_error)
            self.assertFalse(undone["rolled_back"])

    async def test_signal_refuses_own_process(self):
        async with Client(mcp) as client:
            is_error, message = await self._call(client, "signal_process", {"pid": os.getpid(), "sig": "TERM"})
        self.assertTrue(is_error)
        self.assertIn("protected", message)

    async def test_io_class_and_rollback(self):
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        p = psutil.Process(proc.pid)
        old_nice = p.nice()
        async with Client(mcp) as client:
            is_error, payload = await self._call(
                client, "set_process_priority", {"pid": proc.pid, "nice": old_nice, "io_class": "idle"}
            )
            self.assertFalse(is_error, payload)
            io_now = subprocess.run(["ionice", "-p", str(proc.pid)], capture_output=True, text=True).stdout
            self.assertIn("idle", io_now)

            is_error, undone = await self._call(client, "rollback", {"action_id": payload["action_id"]})
            self.assertFalse(is_error, undone)
            self.assertTrue(undone["rolled_back"])
            self.assertEqual(p.nice(), old_nice)
            io_after = subprocess.run(["ionice", "-p", str(proc.pid)], capture_output=True, text=True).stdout
            self.assertNotIn("idle", io_after)

    async def test_nice_change_is_applied(self):
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        p = psutil.Process(proc.pid)
        old_nice = p.nice()
        async with Client(mcp) as client:
            is_error, payload = await self._call(
                client, "set_process_priority", {"pid": proc.pid, "nice": old_nice + 10}
            )
            self.assertFalse(is_error, payload)
            self.assertEqual(p.nice(), old_nice + 10)

    async def test_tune_memory_status_and_invalid_action(self):
        async with Client(mcp) as client:
            is_error, data = await self._call(client, "tune_memory", {"action": "status"})
            self.assertFalse(is_error)
            self.assertIn("swappiness", data)
            is_error, message = await self._call(client, "tune_memory", {"action": "bogus"})
        self.assertTrue(is_error)
        self.assertIn("swappiness", message)

    async def test_unknown_action_rollback_fails(self):
        async with Client(mcp) as client:
            is_error, message = await self._call(client, "rollback", {"action_id": "act-missing"})
        self.assertTrue(is_error)
        self.assertIn("unknown action id", message)

    async def test_protected_unit_refusal_is_tool_error(self):
        async with Client(mcp) as client:
            is_error, message = await self._call(client, "manage_service", {"action": "stop", "target": "ssh.service"})
            self.assertTrue(is_error)
            self.assertIn("protected by rulebook", message)
            is_error, message = await self._call(client, "cronjob", {"job_id": "honeypot-refresh", "action": "stop"})
            self.assertTrue(is_error)
            self.assertIn("protected by rulebook", message)

    async def test_protected_process_refusal_is_tool_error(self):
        proc = subprocess.Popen(["python3", "-c", "import time; time.sleep(60)", "honeypot-sim"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        async with Client(mcp) as client:
            is_error, message = await self._call(client, "signal_process", {"pid": proc.pid, "sig": "KILL"})
        self.assertTrue(is_error)
        self.assertIn("protected by rulebook (honeypot)", message)
        self.assertIsNone(proc.poll())


class SwappinessRollbackTests(unittest.TestCase):
    def test_swappiness_set_and_rollback(self):
        writes = []

        def fake_write(path, value):
            writes.append((str(path), str(value)))

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"PERF_AGENT_STATE": str(Path(td) / "actions.json")}
        ), mock.patch.object(actions, "_write_proc", side_effect=fake_write), mock.patch.object(
            actions, "_read_proc", return_value="60"
        ):
            result = actions.tune_memory("swappiness=20")
            self.assertEqual(result["previous"], 60)
            undone = actions.rollback(result["action_id"])
            self.assertTrue(undone["rolled_back"])
        self.assertEqual(
            writes,
            [(str(actions.SWAPPINESS_FILE), "20"), (str(actions.SWAPPINESS_FILE), "60")],
        )

    def test_nice_rollback_restores_previous_value(self):
        calls = []

        def fake_setpriority(which, pid, nice):
            calls.append((which, pid, nice))

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"PERF_AGENT_STATE": str(Path(td) / "actions.json")}
        ), mock.patch.object(actions.os, "setpriority", side_effect=fake_setpriority), mock.patch.object(
            actions, "_get_process"
        ) as get_process:
            get_process.return_value.nice.return_value = 5
            get_process.return_value.name.return_value = "demo"
            result = actions.set_process_priority(123, 10)
            undone = actions.rollback(result["action_id"])
            self.assertTrue(undone["rolled_back"])
        self.assertEqual(calls, [(actions.os.PRIO_PROCESS, 123, 10), (actions.os.PRIO_PROCESS, 123, 5)])


USER_UNIT_DIR = Path.home() / ".config/systemd/user"


@unittest.skipUnless(
    os.environ.get("XDG_RUNTIME_DIR") and shutil.which("systemctl"), "systemd user session not available"
)
class SystemdUnitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(
            os.environ, {"PERF_AGENT_STATE": str(Path(self.tmp.name) / "actions.json")}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.units = []
        self.files = []

    def tearDown(self):
        for unit in self.units:
            subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)
        for path in self.files:
            path.unlink(missing_ok=True)
        if self.files:
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)

    def _make_unit(self, kind):
        """Install and start a temporary user service or timer unit."""
        name = f"perfagent-test-{os.getpid()}-{len(self.files)}"
        sleep = shutil.which("sleep")
        try:
            USER_UNIT_DIR.mkdir(parents=True, exist_ok=True)
            service = USER_UNIT_DIR / f"{name}.service"
            service.write_text(f"[Service]\nExecStart={sleep} 60\n")
            self.files.append(service)
            if kind == "timer":
                timer = USER_UNIT_DIR / f"{name}.timer"
                timer.write_text("[Timer]\nOnCalendar=daily\nPersistent=false\n")
                self.files.append(timer)
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
            unit = f"{name}.service" if kind == "service" else f"{name}.timer"
            made = subprocess.run(["systemctl", "--user", "start", unit], capture_output=True, text=True)
        except OSError as exc:
            self.skipTest(f"cannot set up user unit: {exc}")
        if made.returncode != 0:
            self.skipTest(f"cannot start user unit: {made.stderr.strip()}")
        self.units.append(unit)
        return name, unit

    def _active(self, unit):
        return subprocess.run(
            ["systemctl", "--user", "is-active", unit], capture_output=True, text=True
        ).stdout.strip()

    async def test_manage_service_stop_and_rollback(self):
        _, unit = self._make_unit("service")
        async with Client(mcp) as client:
            result = await client.call_tool("manage_service", {"action": "status", "target": unit})
            status = json.loads(result.content[0].text)
            self.assertFalse(result.is_error)
            self.assertEqual(status["scope"], "user")
            self.assertEqual(status["active_state"], "active")

            result = await client.call_tool("manage_service", {"action": "stop", "target": unit})
            self.assertFalse(result.is_error)
            payload = json.loads(result.content[0].text)
            self.assertEqual(payload["active_state"], "inactive")

            result = await client.call_tool("rollback", {"action_id": payload["action_id"]})
            self.assertFalse(result.is_error)
            self.assertEqual(self._active(unit), "active")

    async def test_cronjob_suspend_and_rollback(self):
        name, timer = self._make_unit("timer")
        async with Client(mcp) as client:
            result = await client.call_tool("cronjob", {"job_id": name, "action": "status"})
            status = json.loads(result.content[0].text)
            self.assertFalse(result.is_error)
            self.assertEqual(status["scope"], "user")
            self.assertEqual(status["active_state"], "active")

            result = await client.call_tool("cronjob", {"job_id": name, "action": "suspend"})
            self.assertFalse(result.is_error)
            payload = json.loads(result.content[0].text)
            self.assertEqual(payload["active_state"], "inactive")

            result = await client.call_tool("rollback", {"action_id": payload["action_id"]})
            self.assertFalse(result.is_error)
            self.assertEqual(self._active(timer), "active")


class RulebookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rulebook = Path(self.tmp.name) / "rulebook.json"

    def test_builtin_rulebook_protects_critical_processes_and_units(self):
        protected = [
            ["systemd-journald"], ["nft"], ["firewalld"], ["ufw"], ["iptables"],
            ["python3", "/opt/honeypot/server.py"], ["cowrie"], ["sshd"], ["llama-server"],
            ["user@1000"], ["user-1000.slice"], ["ollama"],
        ]
        allowed = [["sleep"], ["python3", "-m", "perf_agent.mcp_server"], ["firefox"]]
        for candidates in protected:
            self.assertIsNotNone(actions._matched_rule(candidates), candidates)
        for candidates in allowed:
            self.assertIsNone(actions._matched_rule(candidates), candidates)

    def test_custom_rulebook_blocks_signal_and_priority(self):
        self.rulebook.write_text(json.dumps({
            "protected_processes": [{"patterns": ["sleep"], "reason": "test rule"}]
        }))
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        with mock.patch.dict(os.environ, {"PERF_AGENT_RULEBOOK": str(self.rulebook)}):
            with self.assertRaises(actions.ActionError) as ctx:
                actions.signal_process(proc.pid, "TERM")
            self.assertIn("protected by rulebook (test rule)", str(ctx.exception))
            with self.assertRaises(actions.ActionError):
                actions.set_process_priority(proc.pid, 10)
        self.assertIsNone(proc.poll())  # still alive

    def test_protected_units_cannot_be_changed(self):
        calls = [
            lambda: actions.manage_service("stop", "sshd.service"),
            lambda: actions.manage_service("restart", "nftables.service"),
            lambda: actions.manage_service("stop", "user@1000.service"),
            lambda: actions.cronjob("honeypot-refresh", "suspend"),
        ]
        for call in calls:
            with self.assertRaises(actions.ActionError) as ctx:
                call()
            self.assertIn("protected by rulebook", str(ctx.exception))

    def test_missing_or_broken_rulebook_fails_closed(self):
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        for content in (None, "{not json", json.dumps({"protected_processes": [{"patterns": []}]})):
            if content is not None:
                self.rulebook.write_text(content)
            with mock.patch.dict(os.environ, {"PERF_AGENT_RULEBOOK": str(self.rulebook)}):
                with self.assertRaises(actions.ActionError) as ctx:
                    actions.signal_process(proc.pid, "TERM")
                self.assertIn("rulebook", str(ctx.exception))
        self.assertIsNone(proc.poll())


class LLMClientTests(unittest.TestCase):
    def test_verify_and_chat_request_shape(self):
        from perf_agent.llm import LLMClient

        client = LLMClient("http://example/v1", "m1", api_key="k", reasoning_effort="none")
        models = mock.Mock(status_code=200)
        models.json.return_value = {"data": [{"id": "m1"}]}
        with mock.patch("perf_agent.llm.requests.get", return_value=models) as get:
            ok, _ = client.verify()
        self.assertTrue(ok)
        self.assertTrue(get.call_args.args[0].endswith("/models"))
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer k")

        chat = mock.Mock(status_code=200)
        chat.json.return_value = {"choices": [{"message": {"content": "hi", "tool_calls": []}}]}
        with mock.patch("perf_agent.llm.requests.post", return_value=chat) as post:
            msg = client.chat([{"role": "user", "content": "x"}], tools=None)
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["model"], "m1")
        self.assertNotIn("tools", body)
        self.assertEqual(msg, {"role": "assistant", "content": "hi", "tool_calls": []})

    def test_verify_reports_missing_model(self):
        from perf_agent.llm import LLMClient

        models = mock.Mock(status_code=200)
        models.json.return_value = {"data": [{"id": "other"}]}
        with mock.patch("perf_agent.llm.requests.get", return_value=models):
            ok, detail = LLMClient("http://example/v1", "m1").verify()
        self.assertFalse(ok)
        self.assertIn("not listed", detail)

    def test_env_file_loading(self):
        from perf_agent.llm import load_env_file

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / ".env"
            path.write_text(
                "# comment\n"
                "LLM_TEST_PLAIN=value1\n"
                "export LLM_TEST_QUOTED=\"value 2\"\n"
                "LLM_TEST_EXISTING=from-file\n"
                "not a pair\n"
            )
            with mock.patch.dict(os.environ, {"LLM_TEST_EXISTING": "from-env"}):
                load_env_file(path)
                self.assertEqual(os.environ["LLM_TEST_PLAIN"], "value1")
                self.assertEqual(os.environ["LLM_TEST_QUOTED"], "value 2")
                self.assertEqual(os.environ["LLM_TEST_EXISTING"], "from-env")


class FakeLLM:
    def __init__(self, replies, verified=True):
        self.replies = list(replies)
        self.verified = verified
        self.calls = []

    def verify(self):
        return self.verified, "fake api" if self.verified else "fake api down"

    def chat(self, messages, tools=None):
        self.calls.append((messages, tools))
        return self.replies.pop(0)


def sample_data() -> dict:
    """A healthy system snapshot shaped like collect.collect_all()."""
    return {
        "performance": {
            "cpu": {"percent": 10.0, "logical_cores": 8, "load_avg_1_5_15": [0.5, 0.4, 0.3]},
            "memory": {"percent": 40.0, "available_mb": 4000},
            "swap": {"total_mb": 1000, "percent": 0.0},
            "disks": [{"mount": "/", "percent": 50.0}],
        },
        "processes": [],
        "logs": {
            "critical": [],
            "kernel_errors": ["old kernel line"],
            "crash_reports": ["TIME PID", "old crash row"],
        },
    }


class AgentLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.context = Path(self.tmp.name) / "context.md"
        self.context.write_text("# General context\n\nseed-note\n")
        patcher = mock.patch.dict(
            os.environ, {"PERF_AGENT_STATE": str(Path(self.tmp.name) / "actions.json")}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _tool_call(self, name, args, call_id="call_1"):
        return {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }

    async def test_tool_round_then_answer_updates_context(self):
        fake = FakeLLM([
            {"role": "assistant", "content": "", "tool_calls": [self._tool_call("tune_memory", {"action": "status"})]},
            {"role": "assistant", "content": "Swappiness is fine.", "tool_calls": []},
        ])
        answer = await converse("check swappiness", fake, {"performance": {}}, context_path=self.context)

        self.assertEqual(answer, "Swappiness is fine.")
        self.assertEqual(len(fake.calls), 2)
        first_messages, first_tools = fake.calls[0]
        self.assertEqual({t["function"]["name"] for t in first_tools}, EXPECTED_TOOLS)
        self.assertIn("seed-note", json.dumps(first_messages))
        tool_messages = [m for m in fake.calls[1][0] if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertIn("swappiness", tool_messages[0]["content"])
        text = self.context.read_text()
        self.assertIn("seed-note", text)
        self.assertIn("Swappiness is fine.", text)

    async def test_bad_tool_arguments_are_fed_back(self):
        bad_call = {
            "id": "call_bad",
            "type": "function",
            "function": {"name": "tune_memory", "arguments": "{not json"},
        }
        fake = FakeLLM([
            {"role": "assistant", "content": "", "tool_calls": [bad_call]},
            {"role": "assistant", "content": "Recovered.", "tool_calls": []},
        ])
        answer = await converse("check", fake, {"performance": {}}, context_path=self.context)
        self.assertEqual(answer, "Recovered.")
        tool_messages = [m for m in fake.calls[1][0] if m["role"] == "tool"]
        self.assertIn("invalid JSON", tool_messages[0]["content"])

    async def test_three_rounds_then_forced_final_answer(self):
        call = self._tool_call("tune_memory", {"action": "status"})
        fake = FakeLLM(
            [{"role": "assistant", "content": "", "tool_calls": [call]} for _ in range(3)]
            + [{"role": "assistant", "content": "Final after cap.", "tool_calls": []}]
        )
        answer = await converse("loop forever", fake, {"performance": {}}, context_path=self.context)
        self.assertEqual(answer, "Final after cap.")
        self.assertEqual(len(fake.calls), 4)
        self.assertIsNone(fake.calls[-1][1])  # forced final call has no tools

    async def test_real_tool_execution_through_subprocess_server(self):
        proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        fake = FakeLLM([
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [self._tool_call("signal_process", {"pid": proc.pid, "sig": "STOP"})],
            },
            {"role": "assistant", "content": "Paused it.", "tool_calls": []},
        ])
        answer = await converse("pause it", fake, {"performance": {}}, context_path=self.context)
        self.assertEqual(answer, "Paused it.")
        time.sleep(0.2)
        self.assertEqual(psutil.Process(proc.pid).status(), psutil.STATUS_STOPPED)
        tool_messages = [m for m in fake.calls[1][0] if m["role"] == "tool"]
        payload = json.loads(tool_messages[-1]["content"])
        self.assertTrue(payload["ok"])
        self.assertTrue(Path(os.environ["PERF_AGENT_STATE"]).exists())


class WatchDetectionTests(unittest.TestCase):
    def test_healthy_system_has_no_findings(self):
        data = sample_data()
        findings, state = critical_findings(data, None)
        self.assertEqual(findings, [])
        self.assertEqual(state["kernel"], {"old kernel line"})

    def test_resource_thresholds_trigger(self):
        cases = [
            (lambda d: d["performance"]["cpu"].update(percent=95.0), "CPU usage"),
            (lambda d: d["performance"]["cpu"].update(load_avg_1_5_15=[12.5, 10.0, 9.0]), "load average"),
            (lambda d: d["performance"]["memory"].update(percent=91.0), "memory 91.0%"),
            (lambda d: d["performance"]["memory"].update(available_mb=300), "only 300 MB"),
            (lambda d: d["performance"]["swap"].update(percent=95.0), "swap 95.0%"),
            (lambda d: d["performance"]["disks"].append({"mount": "/data", "percent": 97.0}), "disk /data"),
        ]
        for mutate, expected in cases:
            data = sample_data()
            mutate(data)
            findings = resource_findings(data)
            self.assertTrue(any(expected in f for f in findings), (expected, findings))

    def test_swap_without_swap_does_not_trigger(self):
        data = sample_data()
        data["performance"]["swap"] = {"total_mb": 0, "percent": 0.0}
        self.assertEqual(resource_findings(data), [])

    def test_new_kernel_error_and_crash_trigger_once(self):
        data = sample_data()
        findings, previous = critical_findings(data, None)  # first poll only seeds the baseline
        self.assertEqual(findings, [])

        findings, previous = critical_findings(data, previous)  # unchanged data
        self.assertEqual(findings, [])

        data["logs"]["kernel_errors"] = [
            "old kernel line",
            "2026-12-29 kernel: Out of memory: Killed process 123 (chrome)",
        ]
        data["logs"]["crash_reports"] = [
            "TIME PID",
            "old crash row",
            "Mon 2026-12-29 15:00:00 CET 999 1000 100 SIGSEGV present /usr/bin/app 1.2M",
        ]
        findings, previous = critical_findings(data, previous)
        self.assertTrue(any("new kernel error" in f and "Out of memory" in f for f in findings), findings)
        self.assertTrue(any("new crash report" in f for f in findings), findings)

        findings, previous = critical_findings(data, previous)  # same lines again: no repeat
        self.assertEqual(findings, [])

    def test_compose_alert_mentions_findings(self):
        alert = compose_alert(["memory 95.0% used, only 200 MB available"])
        self.assertIn("memory 95.0% used", alert)
        self.assertIn("action_id", alert)


class WatchLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.context = Path(self.tmp.name) / "context.md"
        self.context.write_text("# General context\n\nseed-note\n")
        patcher = mock.patch.dict(
            os.environ, {"PERF_AGENT_STATE": str(Path(self.tmp.name) / "actions.json")}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.data = sample_data()
        self.data["performance"]["memory"].update(percent=95.0, available_mb=200)

    def test_triggers_once_per_cooldown(self):
        fake = FakeLLM([{"role": "assistant", "content": "Memory pressure handled.", "tool_calls": []}])
        with mock.patch("perf_agent.watch.collect.collect_all", return_value=self.data), mock.patch(
            "perf_agent.watch.time.sleep"
        ) as sleep:
            rc = watch(fake, interval=1, cooldown=600, context_path=self.context, max_polls=3)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.calls), 1)  # poll 1 runs the agent, polls 2-3 are in cooldown
        user_messages = [m["content"] for m in fake.calls[0][0] if m["role"] == "user"]
        self.assertIn("Automatic critical system alert", user_messages[0])
        self.assertIn("seed-note", self.context.read_text())
        self.assertIn("Memory pressure handled.", self.context.read_text())
        self.assertEqual(sleep.call_count, 2)

    def test_api_failure_skips_run(self):
        fake = FakeLLM([{"role": "assistant", "content": "Recovered.", "tool_calls": []}], verified=False)
        with mock.patch("perf_agent.watch.collect.collect_all", return_value=self.data), mock.patch(
            "perf_agent.watch.time.sleep"
        ):
            rc = watch(fake, interval=1, cooldown=600, context_path=self.context, max_polls=2)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.calls, [])
        self.assertNotIn("Recovered", self.context.read_text())

    def test_watch_unwraps_taskgroup_error(self):
        nested = ExceptionGroup(
            "unhandled errors in a TaskGroup",
            [ExceptionGroup("unhandled errors in a TaskGroup", [RuntimeError("HTTP 429: free usage limit")])],
        )
        self.assertEqual(error_detail(nested), "HTTP 429: free usage limit")

        def fail(coro):
            coro.close()
            raise nested

        with mock.patch("perf_agent.watch.collect.collect_all", return_value=self.data), mock.patch(
            "perf_agent.watch.time.sleep"
        ), mock.patch("perf_agent.watch.asyncio.run", side_effect=fail), redirect_stderr(io.StringIO()) as err:
            rc = watch(FakeLLM([]), interval=1, cooldown=600, context_path=self.context, max_polls=1)
        self.assertEqual(rc, 0)
        self.assertIn("[watch] agent run failed: HTTP 429: free usage limit", err.getvalue())
        self.assertNotIn("TaskGroup", err.getvalue())


if __name__ == "__main__":
    unittest.main()
