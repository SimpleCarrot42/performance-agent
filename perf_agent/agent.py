"""Performance agent flow:

Start -> API verification -> collect performance values/processes/logs (JSON)
-> MCP server startup -> prompt composer (system prompt + context file + JSON +
MCP tool listing) -> LLM (max 3 tool rounds, tool calls via MCP) -> context
file update -> End.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from mcp import Client, StdioServerParameters

from perf_agent import collect
from perf_agent.llm import LLMClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SYSTEM_PROMPT_FILE = PROJECT_ROOT / "system_prompt.md"
CONTEXT_FILE = PROJECT_ROOT / "context.md"

MAX_ROUNDS = 3
KEEP_CONTEXT_RUNS = 10
DEFAULT_REQUEST = "Analyze the current system performance and tell me what needs attention."


def load_system_prompt(path: Path = SYSTEM_PROMPT_FILE) -> str:
    return path.read_text().strip()


def compose_messages(
    request: str, data: dict, context_text: str, system_prompt: str, tools: list[dict]
) -> list[dict]:
    """Prompt composer: system prompt, context file, JSON values, MCP tool listing, request."""
    tool_listing = "\n".join(
        f"- {t['function']['name']}: {t['function']['description']}" for t in tools
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "system", "content": f"# Context file\n\n{context_text.strip()}"},
        {
            "role": "system",
            "content": f"# Current system snapshot (JSON)\n\n```json\n{json.dumps(data, indent=1)}\n```",
        },
        {"role": "system", "content": f"# MCP tools available\n\n{tool_listing}"},
        {"role": "user", "content": request},
    ]


def record_context(
    request: str, outcome: str, path: Path = CONTEXT_FILE, keep: int = KEEP_CONTEXT_RUNS
) -> None:
    """Append this run to the context file, keeping the header and the newest runs."""
    text = path.read_text() if path.exists() else "# General context\n"
    parts = text.split("\n## Run ")
    header = parts[0].rstrip()
    past = [f"## Run {p}".rstrip() for p in parts[1:]]
    kept = past[-(keep - 1):] if keep > 1 else []
    entry = (
        f"## Run {datetime.now(timezone.utc).isoformat(timespec='seconds')}\n"
        f"Request: {request.strip()[:500]}\n"
        f"Outcome: {outcome.strip()[:1500]}"
    )
    path.write_text(header + "\n\n" + "\n\n".join(kept + [entry]) + "\n")


def _tool_text(result) -> str:
    text = "\n".join(
        block.text for block in result.content if isinstance(getattr(block, "text", None), str) and block.text
    )
    if not text and result.structured_content is not None:
        text = json.dumps(result.structured_content)
    return text or "(empty result)"


def error_detail(exc: BaseException) -> str:
    """Flatten MCP/anyio ExceptionGroups so the real failure is shown."""
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(error_detail(inner) for inner in exc.exceptions)
    return str(exc) or type(exc).__name__


def _parse_arguments(call: dict) -> dict | str:
    """Return parsed arguments, or an error string to hand back to the model."""
    raw = (call.get("function") or {}).get("arguments", "{}")
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        return f"invalid JSON arguments: {exc}"
    return parsed if isinstance(parsed, dict) else "arguments must be a JSON object"


async def converse(
    request: str,
    llm: LLMClient,
    data: dict,
    context_path: Path = CONTEXT_FILE,
    system_prompt_path: Path = SYSTEM_PROMPT_FILE,
) -> str:
    """Run MCP server + prompt composer + LLM loop, update the context file, return the answer."""
    env = {k: os.environ[k] for k in ("PERF_AGENT_STATE", "PERF_AGENT_RULEBOOK") if k in os.environ}
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "perf_agent.mcp_server"], env=env or None
    )

    answer = ""
    async with Client(params) as mcp:
        tools = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description or "",
                    "parameters": tool.input_schema,
                },
            }
            for tool in (await mcp.list_tools()).tools
        ]
        print(f"[mcp] server started, {len(tools)} tools: {', '.join(t['function']['name'] for t in tools)}",
              file=sys.stderr, flush=True)
        context_text = context_path.read_text() if context_path.exists() else ""
        messages = compose_messages(
            request, data, context_text, load_system_prompt(system_prompt_path), tools
        )

        for round_no in range(1, MAX_ROUNDS + 1):
            msg = llm.chat(messages, tools)
            calls = msg["tool_calls"]
            assistant = {"role": "assistant", "content": msg["content"]}
            if calls:
                assistant["tool_calls"] = calls
            messages.append(assistant)
            if not calls:
                answer = msg["content"].strip()
                break
            names = [str((call.get("function") or {}).get("name", "?")) for call in calls]
            print(f"[llm] round {round_no}/{MAX_ROUNDS}: tool calls {names}", file=sys.stderr, flush=True)
            for call in calls:
                name = str((call.get("function") or {}).get("name", ""))
                args = _parse_arguments(call)
                if isinstance(args, str):
                    output = f"Error: {args}"
                else:
                    try:
                        output = _tool_text(await mcp.call_tool(name, args))
                    except Exception as exc:  # MCP/protocol failure: tell the model, keep the loop alive
                        output = f"Tool call failed: {exc}"
                messages.append(
                    {"role": "tool", "tool_call_id": call.get("id") or name, "content": output}
                )

        if not answer:
            print("[llm] tool rounds exhausted, asking for the final answer", file=sys.stderr, flush=True)
            answer = llm.chat(messages)["content"].strip()

    record_context(request, answer, path=context_path)
    return answer


def _ask_request(cli_parts: list[str]) -> str:
    request = " ".join(cli_parts).strip()
    if request:
        return request
    if sys.stdin.isatty():
        request = input("Request (Enter for default): ").strip()
    return request or DEFAULT_REQUEST


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="perf-agent",
        description="LLM performance troubleshooting agent with an MCP tool server.",
    )
    parser.add_argument("request", nargs="*", help="what the agent should do (default: general performance check)")
    parser.add_argument(
        "--watch", action="store_true", help="poll the system and run the agent automatically when it is critical"
    )
    parser.add_argument("--interval", type=float, default=30.0, help="watch poll interval in seconds (default 30)")
    parser.add_argument("--cooldown", type=float, default=900.0, help="seconds between automatic agent runs (default 900)")
    args = parser.parse_args(argv)
    llm = LLMClient.from_env()

    if args.watch:
        from perf_agent.watch import watch

        try:
            return watch(llm, interval=args.interval, cooldown=args.cooldown)
        except KeyboardInterrupt:
            print("\n[watch] stopped", file=sys.stderr)
            return 0

    request = _ask_request(args.request)

    # Start (manual) -> API verification; NO goes back to the manual start.
    while True:
        ok, detail = llm.verify()
        if ok:
            print(f"[api] {detail}", file=sys.stderr, flush=True)
            break
        print(f"[api] verification failed: {detail}", file=sys.stderr, flush=True)
        if not sys.stdin.isatty():
            return 1
        try:
            input("Press Enter to retry, Ctrl+C to quit...")
        except KeyboardInterrupt:
            return 1

    # Get performance values / running processes / latest critical logs -> JSON.
    data = collect.collect_all()

    # MCP server startup -> prompt composer -> LLM loop -> context file -> End.
    try:
        answer = asyncio.run(converse(request, llm, data))
    except Exception as exc:
        print(f"error: {error_detail(exc)}", file=sys.stderr)
        return 1
    print(answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
