#!/usr/bin/env bash
# Install performance-agent.
#   One-liner:  curl -fsSL https://raw.githubusercontent.com/SimpleCarrot42/performance-agent/main/install.sh | bash
#   From clone: ./install.sh
set -euo pipefail

REPO_URL="${PERF_AGENT_REPO:-https://github.com/SimpleCarrot42/performance-agent}"
INSTALL_DIR="${PERF_AGENT_HOME:-$HOME/.local/share/performance-agent}"
BIN_DIR="$HOME/.local/bin"

SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if ! command -v uv >/dev/null 2>&1; then
    echo "==> Installing uv"
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
    if ! command -v uv >/dev/null 2>&1; then
        echo "error: uv was installed but is not on PATH; add ~/.local/bin to PATH and rerun" >&2
        exit 1
    fi
fi

if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/pyproject.toml" ]; then
    INSTALL_DIR="$SCRIPT_DIR"
    echo "==> Installing from clone at $INSTALL_DIR"
else
    echo "==> Downloading performance-agent into $INSTALL_DIR"
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    curl -fsSL "$REPO_URL/archive/refs/heads/main.tar.gz" | tar -xz -C "$tmp"
    src="$tmp/performance-agent-main"
    if [ ! -d "$src" ]; then
        echo "error: unexpected archive layout from $REPO_URL" >&2
        exit 1
    fi
    mkdir -p "$INSTALL_DIR"
    # keep user settings and context across reinstalls
    if [ -f "$INSTALL_DIR/.env" ]; then cp "$INSTALL_DIR/.env" "$src/.env"; fi
    if [ -f "$INSTALL_DIR/context.md" ]; then cp "$INSTALL_DIR/context.md" "$src/context.md"; fi
    find "$INSTALL_DIR" -mindepth 1 -maxdepth 1 ! -name .venv -exec rm -rf {} +
    cp -a "$src/." "$INSTALL_DIR/"
fi

echo "==> Installing dependencies with uv sync"
cd "$INSTALL_DIR"
uv sync

if [ ! -f .env ]; then
    cp .env.example .env
    echo "==> Created $INSTALL_DIR/.env (edit it for a remote API or another model)"
fi

mkdir -p "$BIN_DIR"
ln -sf "$INSTALL_DIR/.venv/bin/perf-agent" "$BIN_DIR/perf-agent"
echo "==> Linked $BIN_DIR/perf-agent"
case ":${PATH}:" in
    *":${BIN_DIR}:"*) ;;
    *) echo "    note: $BIN_DIR is not on your PATH; add it to run 'perf-agent' directly" ;;
esac

cat <<EOF

Done. Next steps:
  1. Edit $INSTALL_DIR/.env if you are not using local Ollama (LLM_BASE_URL / LLM_MODEL / LLM_API_KEY).
  2. Start Ollama and pull the default model:  ollama pull qwen3:0.6b
  3. Try it:
       perf-agent "Why is the system slow?"
       perf-agent --watch
EOF
