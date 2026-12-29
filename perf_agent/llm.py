"""Minimal OpenAI-compatible chat client (defaults to a local Ollama server)."""

from __future__ import annotations

import os
from pathlib import Path

import requests

DEFAULT_BASE_URL = "http://localhost:11434/v1"
DEFAULT_MODEL = "qwen3:0.6b"
DEFAULT_REASONING_EFFORT = "none"  # qwen3 "thinking" on CPU is slow; "" disables sending the field
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def load_env_file(path: Path = ENV_FILE) -> None:
    """Load KEY=VALUE lines from an env file; existing environment variables take precedence."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


class LLMError(Exception):
    pass


class LLMClient:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout: float = 180.0,
        reasoning_effort: str = "",
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.reasoning_effort = reasoning_effort

    @classmethod
    def from_env(cls) -> "LLMClient":
        load_env_file()
        return cls(
            base_url=os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL),
            model=os.environ.get("LLM_MODEL", DEFAULT_MODEL),
            api_key=os.environ.get("LLM_API_KEY", ""),
            timeout=float(os.environ.get("LLM_TIMEOUT", "180")),
            reasoning_effort=os.environ.get("LLM_REASONING_EFFORT", DEFAULT_REASONING_EFFORT),
        )

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def verify(self) -> tuple[bool, str]:
        """Check the API answers and the configured model is available."""
        try:
            resp = requests.get(f"{self.base_url}/models", headers=self._headers(), timeout=10)
        except requests.RequestException as exc:
            return False, f"cannot reach {self.base_url}: {exc}"
        if resp.status_code != 200:
            return False, f"GET /models returned HTTP {resp.status_code}: {resp.text[:200]}"
        try:
            ids = [m["id"] for m in resp.json().get("data", [])]
        except (ValueError, KeyError, TypeError):
            return False, "GET /models returned unexpected JSON"
        if self.model not in ids:
            return False, f"model {self.model!r} is not listed; available: {ids}"
        return True, f"model {self.model!r} is available at {self.base_url}"

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """One chat completion; returns {'role', 'content', 'tool_calls'}."""
        body: dict = {"model": self.model, "messages": messages}
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        if tools:
            body["tools"] = tools
        try:
            resp = requests.post(
                f"{self.base_url}/chat/completions", json=body, headers=self._headers(), timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise LLMError(f"chat request failed: {exc}") from exc
        if resp.status_code != 200:
            raise LLMError(f"chat request returned HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            message = resp.json()["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected chat response: {resp.text[:300]}") from exc
        return {
            "role": "assistant",
            "content": message.get("content") or "",
            "tool_calls": message.get("tool_calls") or [],
        }
