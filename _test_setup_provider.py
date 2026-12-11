"""Test setup.sh's provider resolution and Hermes runtime detection in isolation.

Like _test_setup_profile.py, this extracts self-contained blocks of setup.sh
and runs them under bash, with temporary files only. Covered:

- a second run must hand the worker the container-facing endpoint, not the
  127.0.0.1 form the first run stored in the profile .env;
- with OpenRouter as the embedding endpoint and no key, the installer must
  stop instead of finishing with a worker that refuses every job;
- uv and the Hermes interpreter are found in both the pre-1.0 layout and the
  v1.0 layout (~/.hermes/tools/...).
"""
import os
import shutil
import subprocess
import tempfile

SETUP_SH = os.path.join(os.path.dirname(__file__), "setup.sh")

all_ok = True


def check(name, cond, detail=""):
    global all_ok
    if not cond:
        print(f"FAIL: {name}" + (f"\n{detail}" if detail else ""))
        all_ok = False


def extract(text, start_marker, end_marker):
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


with open(SETUP_SH) as f:
    SCRIPT = f.read()

PROVIDER_BLOCK = extract(SCRIPT, "# ── Embedding / LLM provider", "# Generate random Redis password")
UV_BLOCK = extract(SCRIPT, "newest() {", "install_requirements() {")
# F5 named the agent root (HERMES_AGENT_ROOT) and added the committed-generation
# lookup right after the detection; the block ends where that lookup starts.
HERMES_PY_BLOCK = extract(SCRIPT, 'HERMES_AGENT_ROOT="${HERMES_HOME}/hermes-agent"',
                          '# committed_venv() answers with the environment Hermes selects at boot.')

PRELUDE = """
set -euo pipefail
YELLOW=""; NC=""
ok() { echo "OK: $1"; }
info() { echo "INFO: $1"; }
warn() { echo "WARN: $1"; }
fail() { echo "FAIL_CALL: $1"; }
"""

CLEAN_ENV_KEYS = ("EMBEDDING_", "OLLAMA_", "LLM_BACKEND", "COLLECTION_NAME",
                  "OPENROUTER", "LLM_API_KEY")


def run(block, home, extra_env=None, epilogue=""):
    env = {k: v for k, v in os.environ.items() if not k.startswith(CLEAN_ENV_KEYS)}
    env.update(extra_env or {})
    script = f"""{PRELUDE}
HERMES_HOME="{home}"
ENV_FILE="{home}/.env"
{block}
{epilogue}
"""
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env=env, stdin=subprocess.DEVNULL)
    return proc.returncode, proc.stdout + proc.stderr


PRINT = 'echo "BASE=${EMBEDDING_API_BASE}"; echo "OLLAMA=${OLLAMA_BASE_URL}"'
LOCAL = {"EMBEDDING_API_BASE": "http://host.docker.internal:11434/v1",
         "EMBEDDING_MODEL": "nomic-embed-text", "EMBEDDING_DIMS": "768"}

with tempfile.TemporaryDirectory() as tmp:
    # 1. No key, OpenRouter default: stop with an actionable message.
    rc, out = run(PROVIDER_BLOCK, tmp, epilogue=PRINT)
    check("no key and OpenRouter default stops the installer", rc == 1, out)
    check("the stop names the local alternative",
          "No embedding provider" in out and "EMBEDDING_API_BASE=" in out, out)
    check("the stop happens before anything is written",
      not any(line.startswith("BASE=") for line in out.splitlines()), out)

    # 2. A key in the profile .env lets the default proceed.
    with open(os.path.join(tmp, ".env"), "w") as f:
        f.write("OPENROUTER_API_KEY=offline-test\n")
    rc, out = run(PROVIDER_BLOCK, tmp, epilogue=PRINT)
    check("a key in the profile .env proceeds", rc == 0 and "BASE=https://openrouter.ai/api/v1" in out, out)

with tempfile.TemporaryDirectory() as tmp:
    # 3. First run wrote 127.0.0.1 into the profile .env (host side) and the
    #    container-facing form into the Compose env file. A second run with
    #    nothing exported must keep the container-facing form.
    with open(os.path.join(tmp, ".env"), "w") as f:
        f.write("EMBEDDING_API_BASE=http://127.0.0.1:11434/v1\n"
                "OLLAMA_BASE_URL=http://127.0.0.1:11434\n")
    with open(os.path.join(tmp, "memory-os-compose.env"), "w") as f:
        f.write("EMBEDDING_API_BASE=http://host.docker.internal:11434/v1\n"
                "EMBEDDING_MODEL=nomic-embed-text\nEMBEDDING_DIMS=768\n"
                "OLLAMA_BASE_URL=http://host.docker.internal:11434\n")
    rc, out = run(PROVIDER_BLOCK, tmp, epilogue=PRINT)
    check("second run keeps the worker's embedding endpoint",
          rc == 0 and "BASE=http://host.docker.internal:11434/v1" in out, out)
    check("second run keeps the worker's Ollama endpoint",
          "OLLAMA=http://host.docker.internal:11434" in out, out)

    # 4. Without a Compose env file, a host-side value from the profile .env is
    #    turned into the container-facing form.
    os.remove(os.path.join(tmp, "memory-os-compose.env"))
    rc, out = run(PROVIDER_BLOCK, tmp, epilogue=PRINT)
    check("profile .env 127.0.0.1 becomes host.docker.internal for the worker",
          rc == 0 and "BASE=http://host.docker.internal:11434/v1" in out
          and "OLLAMA=http://host.docker.internal:11434" in out, out)

    # 5. An exported value always wins.
    rc, out = run(PROVIDER_BLOCK, tmp, {**LOCAL, "EMBEDDING_API_BASE": "http://10.0.0.5:11434/v1"},
                  epilogue=PRINT)
    check("an exported endpoint wins", rc == 0 and "BASE=http://10.0.0.5:11434/v1" in out, out)


def touch_exec(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(path, 0o755)


DETECT = UV_BLOCK + "\n" + HERMES_PY_BLOCK + "\n:\n"
SHOW = 'echo "UV=${UV_BIN}"; echo "PY=${HERMES_PY}"'

with tempfile.TemporaryDirectory() as tmp:
    # Hermes v1.0 layout: versioned tools, no venv.
    for rel in ("tools/uv-0.9.1-linux-x64/uv", "tools/uv-0.13.5-linux-x64/uv",
                "tools/python-3.14.9+20261021-linux-x64/bin/python3"):
        touch_exec(os.path.join(tmp, rel))
    rc, out = run(DETECT, tmp, {"PATH": "/usr/bin:/bin"}, epilogue=SHOW)
    check("v1.0 layout: newest uv found",
          f"UV={tmp}/tools/uv-0.13.5-linux-x64/uv" in out, out)
    check("v1.0 layout: standalone interpreter found",
          f"PY={tmp}/tools/python-3.14.9+20261021-linux-x64/bin/python3" in out, out)

    # An installation upgraded from pre-1.0 keeps bin/uv and the old venv next
    # to the v1.0 tools. The runtime Hermes starts is the standalone one.
    touch_exec(os.path.join(tmp, "bin/uv"))
    touch_exec(os.path.join(tmp, "hermes-agent/venv/bin/python"))
    rc, out = run(DETECT, tmp, {"PATH": "/usr/bin:/bin"}, epilogue=SHOW)
    check("both layouts: bin/uv found", f"UV={tmp}/bin/uv" in out, out)
    check("both layouts: standalone interpreter wins over the venv",
          f"PY={tmp}/tools/python-3.14.9+20261021-linux-x64/bin/python3" in out, out)

    # Pre-1.0 layout: no tools directory at all.
    shutil.rmtree(os.path.join(tmp, "tools"))
    rc, out = run(DETECT, tmp, {"PATH": "/usr/bin:/bin"}, epilogue=SHOW)
    check("pre-1.0 layout: venv interpreter found",
          f"PY={tmp}/hermes-agent/venv/bin/python" in out, out)

if all_ok:
    print("All setup provider tests passed.")
raise SystemExit(0 if all_ok else 1)
