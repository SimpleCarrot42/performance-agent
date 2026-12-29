#!/usr/bin/env bash
# Install performance-agent.
#   One-liner:  curl -fsSL https://raw.githubusercontent.com/SimpleCarrot42/performance-agent/main/install.sh | bash
#   From clone: ./install.sh
set -euo pipefail

REPO_URL="${PERF_AGENT_REPO:-https://github.com/SimpleCarrot42/performance-agent}"
INSTALL_DIR="${PERF_AGENT_HOME:-$HOME/.local/share/performance-agent}"
BIN_DIR="$HOME/.local/bin"

SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ]; then
    case "${BASH_SOURCE[0]}" in
        */*) candidate="${BASH_SOURCE[0]%/*}" ;;
        *) candidate="." ;;
    esac
    if [ -f "$candidate/pyproject.toml" ]; then
        SCRIPT_DIR="$(cd "$candidate" && pwd)"
    fi
fi

PYTHON=""
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1; then
        PYTHON="$candidate"
        break
    fi
done

bootstrap_uv() {
    # No tar needed: fetch the uv release archive with curl and unpack just the binary in Python.
    "$PYTHON" - "$BIN_DIR" <<'PY'
import io, os, platform, shutil, subprocess, sys, tarfile

bin_dir = sys.argv[1]
machine = platform.machine().lower()
arch = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(machine)
if not arch:
    sys.exit(f"error: unsupported architecture for uv bootstrap: {machine}")
url = f"https://github.com/astral-sh/uv/releases/latest/download/uv-{arch}-unknown-linux-gnu.tar.gz"
try:
    data = subprocess.run(["curl", "-fsSL", url], check=True, stdout=subprocess.PIPE).stdout
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        member = next(m for m in archive.getmembers() if m.isfile() and os.path.basename(m.name) == "uv")
        with archive.extractfile(member) as src:
            os.makedirs(bin_dir, exist_ok=True)
            tmp = os.path.join(bin_dir, ".uv.tmp")
            with open(tmp, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(tmp, 0o755)
            os.replace(tmp, os.path.join(bin_dir, "uv"))
except Exception as exc:
    sys.exit(f"error: could not install uv: {exc}")
PY
}

if ! command -v uv >/dev/null 2>&1; then
    echo "==> Installing uv"
    if [ -n "$PYTHON" ] && bootstrap_uv; then
        export PATH="$BIN_DIR:$PATH"
    elif command -v tar >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh | sh
        export PATH="$BIN_DIR:$PATH"
    else
        echo "error: uv is not installed and neither python3 nor tar is available to bootstrap it; install python3 or tar and rerun" >&2
        exit 1
    fi
    if ! command -v uv >/dev/null 2>&1; then
        echo "error: uv was installed but is not on PATH; add $BIN_DIR to PATH and rerun" >&2
        exit 1
    fi
fi

if [ -z "$PYTHON" ]; then
    echo "==> No python3 on PATH, using uv's Python for setup"
    PYTHON="uv run --no-project --quiet python"
fi

if [ -n "$SCRIPT_DIR" ]; then
    INSTALL_DIR="$SCRIPT_DIR"
    echo "==> Installing from clone at $INSTALL_DIR"
else
    echo "==> Downloading performance-agent into $INSTALL_DIR"
    # No tar dependency: download with curl and extract the GitHub tarball with Python.
    $PYTHON - "$REPO_URL" "$INSTALL_DIR" <<'PY'
import io, os, shutil, subprocess, sys, tarfile, tempfile

repo, install_dir = sys.argv[1].rstrip("/"), os.path.abspath(os.path.expanduser(sys.argv[2]))
if repo.endswith(".git"):
    repo = repo[:-4]
url = repo + "/archive/refs/heads/main.tar.gz"

with tempfile.TemporaryDirectory() as tmp:
    try:
        data = subprocess.run(["curl", "-fsSL", url], check=True, stdout=subprocess.PIPE).stdout
    except Exception as exc:
        sys.exit(f"error: could not download {url}: {exc}")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        try:
            archive.extractall(tmp, filter="data")
        except TypeError:
            archive.extractall(tmp)
    entries = [os.path.join(tmp, name) for name in os.listdir(tmp)]
    src = next((path for path in entries if os.path.isdir(path)), None)
    if src is None:
        sys.exit(f"error: unexpected archive layout from {repo}")
    if os.path.isdir(install_dir):
        # keep user settings and context across reinstalls
        for keep in (".env", "context.md"):
            old = os.path.join(install_dir, keep)
            if os.path.isfile(old):
                shutil.copy2(old, os.path.join(src, keep))
        shutil.rmtree(install_dir)
    os.makedirs(os.path.dirname(install_dir), exist_ok=True)
    shutil.move(src, install_dir)
PY
fi

echo "==> Installing dependencies with uv sync"
cd "$INSTALL_DIR"
uv sync

VENV_PY="$INSTALL_DIR/.venv/bin/python"

# --- .env configuration -------------------------------------------------------

can_prompt() { { : < /dev/tty; } 2>/dev/null; }

write_env() {  # write_env <base_url> <model> <api_key> <reasoning_effort>
    "$VENV_PY" - "$INSTALL_DIR" "$1" "$2" "$3" "$4" <<'PY'
import os, re, sys

install_dir, url, model, key, effort = sys.argv[1:6]
with open(os.path.join(install_dir, ".env.example")) as fh:
    text = fh.read()
values = {"LLM_BASE_URL": url, "LLM_MODEL": model, "LLM_API_KEY": key, "LLM_REASONING_EFFORT": effort}
for name, value in values.items():
    text = re.sub(rf"(?m)^{name}=.*$", lambda _m, n=name, v=value: f"{n}={v}", text)
env_path = os.path.join(install_dir, ".env")
with open(env_path, "w") as fh:
    fh.write(text)
os.chmod(env_path, 0o600)
PY
}

configure() {
    "$VENV_PY" - "$INSTALL_DIR" <<'PY'
import certifi, json, os, re, ssl, sys, termios, urllib.request

install_dir = sys.argv[1]
tty_out = open("/dev/tty", "w")
tty_in = open("/dev/tty", "rb", buffering=0)


def out(text=""):
    print(text, file=tty_out, flush=True)


def read_line():
    data = bytearray()
    while True:
        char = tty_in.read(1)
        if not char or char == b"\n":
            break
        if char != b"\r":
            data += char
    return data.decode(errors="replace")


def ask(prompt):
    tty_out.write(prompt)
    tty_out.flush()
    return read_line()


def ask_secret(prompt):
    fd = tty_in.fileno()
    old = termios.tcgetattr(fd)
    new = termios.tcgetattr(fd)
    new[3] &= ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSADRAIN, new)
    try:
        tty_out.write(prompt)
        tty_out.flush()
        return read_line()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        tty_out.write("\n")
        tty_out.flush()


PROVIDERS = {
    "1": ("Ollama (local)", "http://localhost:11434/v1", "qwen3:0.6b", "none"),
    "2": ("OpenAI", "https://api.openai.com/v1", "gpt-4o-mini", ""),
    "3": ("OpenRouter", "https://openrouter.ai/api/v1", "openrouter/free", ""),
    "4": ("Groq", "https://api.groq.com/openai/v1", "llama-3.3-70b-versatile", ""),
    "5": ("OpenCode", "https://opencode.ai/inference/openai/v1", "claude-haiku-5-5", ""),
    "6": ("Custom OpenAI-compatible API", "", "", ""),
}

out()
out(f"==> Configure the LLM provider (stored in {install_dir}/.env)")
out("""Select your LLM provider:
  1) Ollama (local)      http://localhost:11434/v1   (no API key needed)
  2) OpenAI              https://api.openai.com/v1
  3) OpenRouter          https://openrouter.ai/api/v1   (free: openrouter/free)
  4) Groq                https://api.groq.com/openai/v1
  5) OpenCode            https://opencode.ai/inference/openai/v1   (paid API; free models OpenCode-only)
  6) Custom OpenAI-compatible API
""")
choice = ask("Provider [1-6, default 1]: ").strip() or "1"
if choice not in PROVIDERS:
    sys.exit(f"error: invalid provider choice {choice!r}")
_, base_url, default_model, effort = PROVIDERS[choice]
if choice == "6":
    base_url = ask("API base URL (e.g. https://host/v1): ").strip()
    if not base_url:
        sys.exit("error: base URL is required")

api_key = ask_secret("API key (leave empty if none): ").strip()

models = []
models_url = base_url.rstrip("/") + "/models"
try:
    req = urllib.request.Request(models_url, headers={"Accept": "application/json", "User-Agent": "perf-agent-installer"})
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    context = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(req, timeout=10, context=context) as resp:
        data = json.load(resp)
    models = []
    for m in data.get("data", []):
        if not isinstance(m, dict) or not isinstance(m.get("id"), str) or m.get("type", "chat") != "chat":
            continue
        # OpenCode's free models only work inside the OpenCode app, not through its API.
        price = (((m.get("cost") or {}).get("text") or {}).get("input") or {}).get("price")
        if "opencode.ai" in base_url and price == 0:
            continue
        models.append(m["id"])
    if not models:
        out(f"Could not fetch the model list from {models_url} (empty response).")
except Exception as exc:
    out(f"Could not fetch the model list from {models_url} ({exc}).")

if models:
    out(f"Available models from {base_url}:")
    for index, model_id in enumerate(models[:30], 1):
        out(f"{index:2d}) {model_id}")
    if len(models) > 30:
        out(f"   ... and {len(models) - 30} more (type the exact model id)")
    default_choice = default_model if default_model in models else models[0]
else:
    default_choice = default_model

model = ""
while not model:
    answer = ask(f"Model (number or name) [default: {default_choice or 'none'}]: ").strip()
    if not answer:
        model = default_choice
        if not model:
            out("A model is required.")
    elif answer.isdigit():
        number = int(answer)
        if models and 1 <= number <= len(models):
            model = models[number - 1]
        else:
            out("Invalid number; enter a number from the list or the model name.")
    else:
        model = answer

with open(os.path.join(install_dir, ".env.example")) as fh:
    text = fh.read()
values = {"LLM_BASE_URL": base_url, "LLM_MODEL": model, "LLM_API_KEY": api_key, "LLM_REASONING_EFFORT": effort}
for key, value in values.items():
    text = re.sub(rf"(?m)^{key}=.*$", lambda _m, k=key, v=value: f"{k}={v}", text)
env_path = os.path.join(install_dir, ".env")
with open(env_path, "w") as fh:
    fh.write(text)
os.chmod(env_path, 0o600)
out(f"==> Wrote {env_path} (base URL: {base_url}, model: {model})")
PY
}

if [ -f .env ]; then
    if can_prompt; then
        printf 'Existing %s found. Keep it? [Y/n]: ' "$INSTALL_DIR/.env" > /dev/tty
        IFS= read -r REPLY < /dev/tty || REPLY=""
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
