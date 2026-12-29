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

# --- .env configuration -------------------------------------------------------

PY="$INSTALL_DIR/.venv/bin/python"

can_prompt() { { : < /dev/tty; } 2>/dev/null; }

ask() {
    printf '%s' "$1" > /dev/tty
    IFS= read -r REPLY < /dev/tty || REPLY=""
}

ask_secret() {
    printf '%s' "$1" > /dev/tty
    IFS= read -rs REPLY < /dev/tty || REPLY=""
    printf '\n' > /dev/tty
}

write_env() {  # write_env <base_url> <model> <api_key> <reasoning_effort>
    cp .env.example .env
    "$PY" - .env "$1" "$2" "$3" "$4" <<'PY'
import re, sys
path, url, model, key, effort = sys.argv[1:6]
text = open(path).read()
values = {"LLM_BASE_URL": url, "LLM_MODEL": model, "LLM_API_KEY": key, "LLM_REASONING_EFFORT": effort}
for name, value in values.items():
    text = re.sub(rf"(?m)^{name}=.*$", lambda _m, n=name, v=value: f"{n}={v}", text)
open(path, "w").write(text)
PY
    chmod 600 .env
}

scan_models() {  # scan_models <base_url> <api_key> -> one model id per line, fails if unreachable
    PERF_AGENT_SCAN_KEY="$2" "$PY" - "$1" <<'PY'
import json, os, sys, urllib.request
url = sys.argv[1].rstrip("/") + "/models"
req = urllib.request.Request(url, headers={"Accept": "application/json"})
key = os.environ.get("PERF_AGENT_SCAN_KEY", "")
if key:
    req.add_header("Authorization", f"Bearer {key}")
try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.load(resp)
    ids = [m["id"] for m in data.get("data", []) if isinstance(m, dict) and isinstance(m.get("id"), str)]
    if not ids:
        raise ValueError("no models returned")
except Exception as exc:
    print(f"{url}: {exc}", file=sys.stderr)
    sys.exit(1)
print("\n".join(ids))
PY
}

configure() {
    echo
    echo "==> Configure the LLM provider (stored in $INSTALL_DIR/.env)"
    cat > /dev/tty <<'EOF'
Select your LLM provider:
  1) Ollama (local)      http://localhost:11434/v1   (no API key needed)
  2) OpenAI              https://api.openai.com/v1
  3) OpenRouter          https://openrouter.ai/api/v1
  4) Groq                https://api.groq.com/openai/v1
  5) Custom OpenAI-compatible API
EOF
    ask "Provider [1-5, default 1]: "
    local choice="${REPLY:-1}"
    local base_url default_model effort
    case "$choice" in
        1) base_url="http://localhost:11434/v1"; default_model="qwen3:0.6b"; effort="none" ;;
        2) base_url="https://api.openai.com/v1"; default_model="gpt-4o-mini"; effort="" ;;
        3) base_url="https://openrouter.ai/api/v1"; default_model="openai/gpt-4o-mini"; effort="" ;;
        4) base_url="https://api.groq.com/openai/v1"; default_model="llama-3.3-70b-versatile"; effort="" ;;
        5)
            ask "API base URL (e.g. https://host/v1): "
            base_url="$REPLY"
            if [ -z "$base_url" ]; then
                echo "error: base URL is required" >&2
                exit 1
            fi
            default_model=""
            effort=""
            ;;
        *)
            echo "error: invalid provider choice '$choice'" >&2
            exit 1
            ;;
    esac

    ask_secret "API key (leave empty if none): "
    local api_key="$REPLY"

    local models="" default_choice=""
    if models="$(scan_models "$base_url" "$api_key" 2>/dev/null)"; then
        local count
        count="$(printf '%s\n' "$models" | wc -l | tr -d ' ')"
        echo "Available models from $base_url:"
        if [ "$count" -le 30 ]; then
            printf '%s\n' "$models" | nl -w2 -s') ' > /dev/tty
        else
            printf '%s\n' "$models" | head -n 30 | nl -w2 -s') ' > /dev/tty
            echo "   ... and $((count - 30)) more (type the exact model id)" > /dev/tty
        fi
        if [ -n "$default_model" ] && printf '%s\n' "$models" | grep -Fxq "$default_model"; then
            default_choice="$default_model"
        else
            default_choice="$(printf '%s\n' "$models" | head -n 1)"
        fi
    else
        echo "Could not fetch the model list from $base_url/models." > /dev/tty
        default_choice="$default_model"
    fi

    local model="" answer picked
    while [ -z "$model" ]; do
        ask "Model (number or name) [default: ${default_choice:-none}]: "
        answer="$REPLY"
        if [ -z "$answer" ]; then
            model="$default_choice"
            if [ -z "$model" ]; then
                echo "A model is required." > /dev/tty
            fi
        elif printf '%s' "$answer" | grep -Eq '^[0-9]+$'; then
            picked=""
            if [ -n "$models" ]; then
                picked="$(printf '%s\n' "$models" | sed -n "${answer}p")"
            fi
            if [ -n "$picked" ]; then
                model="$picked"
            else
                echo "Invalid number; enter a number from the list or the model name." > /dev/tty
            fi
        else
            model="$answer"
        fi
    done

    write_env "$base_url" "$model" "$api_key" "$effort"
    echo "==> Wrote $INSTALL_DIR/.env (base URL: $base_url, model: $model)"
}

if [ -f .env ]; then
    if can_prompt; then
        ask "Existing $INSTALL_DIR/.env found. Keep it? [Y/n]: "
        case "${REPLY:-Y}" in
            [Yy]*|"") echo "==> Keeping existing .env" ;;
            *) configure ;;
        esac
    else
        echo "==> Keeping existing .env"
    fi
elif can_prompt; then
    configure
else
    write_env \
        "${LLM_BASE_URL:-http://localhost:11434/v1}" \
        "${LLM_MODEL:-qwen3:0.6b}" \
        "${LLM_API_KEY:-}" \
        "${LLM_REASONING_EFFORT:-none}"
    echo "==> Wrote default Ollama config to $INSTALL_DIR/.env (edit it to change provider, model or key)"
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
  1. Settings live in $INSTALL_DIR/.env (edit to change provider, model or key).
  2. Using local Ollama: make sure the chosen model is pulled, e.g.  ollama pull qwen3:0.6b
  3. Try it:
       perf-agent "Why is the system slow?"
       perf-agent --watch
EOF
