#!/usr/bin/env bash
# Install the performance agent: dependencies, .env file and the perf-agent command.
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v uv >/dev/null 2>&1; then
    echo "error: uv is required (https://docs.astral.sh/uv/getting-started/installation/)" >&2
    exit 1
fi

echo "==> Installing Python dependencies with uv sync"
uv sync

if [ ! -f .env ]; then
    cp .env.example .env
    echo "==> Created .env (edit it to set LLM_BASE_URL, LLM_MODEL and LLM_API_KEY)"
fi

BIN_DIR="${HOME}/.local/bin"
mkdir -p "$BIN_DIR"
ln -sf "$PWD/.venv/bin/perf-agent" "$BIN_DIR/perf-agent"
echo "==> Linked $BIN_DIR/perf-agent"
case ":${PATH}:" in
    *":${BIN_DIR}:"*) ;;
    *) echo "    note: $BIN_DIR is not on your PATH; add it to run 'perf-agent' directly" ;;
esac

cat <<'EOF'

Done. Next steps:
  1. Edit .env if you are not using local Ollama (LLM_BASE_URL / LLM_MODEL / LLM_API_KEY).
  2. Start Ollama and pull the default model:  ollama pull qwen3:0.6b
  3. Try it:
       perf-agent "Why is the system slow?"
       perf-agent --watch
EOF
