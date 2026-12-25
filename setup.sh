#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────────────────────
# Memory OS — Setup Script
# ──────────────────────────────────────────────────────────────────────────────
# Installs the complete Memory OS stack into your Hermes Agent.
#
# Usage:
#   curl -sSL https://raw.githubusercontent.com/ClaudioDrews/memory-os/main/setup.sh | bash
#
# Or, if you already cloned the repo:
#   bash setup.sh [--profile <name>] [--install-type local|docker] [--hermes-container <name>]
#
# Docker mode requires a shared Hermes home mounted at the same absolute
# path and membership in the Compose project default network. If missing,
# setup prints the network connect command after creating the stack. Attach
# the trusted Hermes container, persist that network in its deployment, then
# rerun setup. Host cron uses the loopback ports, not Compose DNS.
#
# What this script does:
#   1. Checks prerequisites (Docker, Python, Hermes)
#   2. Clones the repo (if needed)
#   3. Installs Python dependencies
#   4. Creates SQLite databases (state.db, memory_store.db)
#   5. Installs the Icarus plugin
#   6. Creates wiki/vault directory structure
#   7. Starts Redis + Qdrant + Worker (Docker Compose)
#   8. Configures environment variables
#   9. Applies rulebook modifications
#
# Idempotent — safe to run multiple times.
# ──────────────────────────────────────────────────────────────────────────────
set -euo pipefail

# ── Safe defaults for optional env vars ──────────────────────────────────────
# Must come before any reference to these names.  set -u would abort with
# \"unbound variable\" if they were never exported by the caller.
QDRANT_API_KEY="${QDRANT_API_KEY:-}"
REDIS_PASSWORD="${REDIS_PASSWORD:-}"

# ── Colors ────────────────────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BOLD='\033[1m'
NC='\033[0m'

PASS=0
FAIL=0
WARN=0

ok()  { printf "  ${GREEN}✅${NC} %s\n" "$1"; PASS=$((PASS + 1)); }
fail() { printf "  ${RED}❌${NC} %s\n" "$1"; FAIL=$((FAIL + 1)); }
warn() { printf "  ${YELLOW}⚠️${NC}  %s\n" "$1"; WARN=$((WARN + 1)); }
info() { printf "  📘 %s\n" "$1"; }

banner() {
    echo ""
    echo -e "${BOLD}── $1 ──${NC}"
    echo ""
}

# ── Detect script directory ──────────────────────────────────────────────────
# When run via curl|bash, SCRIPT_DIR is the current directory.
# When run from a cloned repo, it's the script's location.
if [ -n "${BASH_SOURCE[0]:-}" ] && [ "${BASH_SOURCE[0]}" != "bash" ]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
else
    SCRIPT_DIR="$(pwd)"
fi

REPO_URL="https://github.com/ClaudioDrews/memory-os.git"
REPO_DIR="${MEMORY_OS_ROOT:-${SCRIPT_DIR}}"
if [ ! -f "${REPO_DIR}/docker/docker-compose.yml" ]; then REPO_DIR="${HOME}/memory-os"; fi

# ── Profile support ─────────────────────────────────────────────────────────
# Pass --profile <name> to install into that Hermes profile instead of the
# default ~/.hermes.  Each profile gets its own HERMES_HOME
# (<root>/profiles/<name>), so its memory (fabric, state.db, logs) stays
# isolated from other profiles.
PROFILE_NAME=""
INSTALL_TYPE="${HERMES_INSTALL_TYPE:-local}"
HERMES_CONTAINER="${HERMES_CONTAINER:-}"
while [ "$#" -gt 0 ]; do
    case "$1" in
        --profile)
            if [ "$#" -lt 2 ] || [ -z "$2" ]; then fail "--profile requires a name"; exit 1; fi
            PROFILE_NAME="$2"; shift 2 ;;
        --profile=*)
            PROFILE_NAME="${1#--profile=}"
            if [ -z "$PROFILE_NAME" ]; then fail "--profile requires a name"; exit 1; fi
            shift ;;
        --install-type)
            if [ "$#" -lt 2 ] || [ -z "$2" ]; then fail "--install-type requires 'local' or 'docker'"; exit 1; fi
            INSTALL_TYPE="$2"; shift 2 ;;
        --install-type=*)
            INSTALL_TYPE="${1#--install-type=}"
            if [ -z "$INSTALL_TYPE" ]; then fail "--install-type requires 'local' or 'docker'"; exit 1; fi
            shift ;;
        --hermes-container)
            if [ "$#" -lt 2 ] || [ -z "$2" ]; then fail "--hermes-container requires a container name"; exit 1; fi
            HERMES_CONTAINER="$2"; shift 2 ;;
        --hermes-container=*)
            HERMES_CONTAINER="${1#--hermes-container=}"
            if [ -z "$HERMES_CONTAINER" ]; then fail "--hermes-container requires a container name"; exit 1; fi
            shift ;;
        *) fail "Unknown option: $1"; exit 1 ;;
    esac
done

case "${INSTALL_TYPE}" in
    local|docker) ;;
    *)
        fail "Invalid --install-type '${INSTALL_TYPE}' — use 'local' or 'docker'"
        exit 1
        ;;
esac

if [ -n "${HERMES_CONTAINER}" ]; then
    case "${HERMES_CONTAINER}" in
        -*|*[!A-Za-z0-9_.-]*)
            fail "Invalid --hermes-container name '${HERMES_CONTAINER}' — use only letters, numbers, '_', '.' and '-' (cannot start with '-')"
            exit 1
            ;;
    esac
fi

if [ "${INSTALL_TYPE}" = "docker" ] && [ -z "${HERMES_CONTAINER}" ]; then
    fail "--install-type docker requires --hermes-container <name> (or HERMES_CONTAINER=<name>)"
    exit 1
fi

# Restrict to a safe charset — PROFILE_NAME becomes a directory component
# below, so reject anything that could escape ~/.hermes/profiles/.
case "${PROFILE_NAME}" in
    *[!A-Za-z0-9_-]*)
        fail "Invalid --profile name '${PROFILE_NAME}' — use only letters, numbers, '_' and '-'"
        exit 1
        ;;
esac

if [ -n "${PROFILE_NAME}" ]; then
    HERMES_HOME="${HOME}/.hermes/profiles/${PROFILE_NAME}"
else
    HERMES_HOME="${HERMES_HOME:-${HOME}/.hermes}"
fi
# Export so subprocesses (setup/setup_db.py, python3 invocations below) that
# read HERMES_HOME from the environment see the active profile instead of
# silently falling back to ~/.hermes.
export HERMES_HOME

VAULT_PATH="${VAULT_PATH:-${HERMES_HOME}/vault}"
ENV_FILE="${HERMES_HOME}/.env"
# A profile must never replace another profile's containers/volumes or ports.
if [ -n "${PROFILE_NAME}" ]; then
    if [ -z "${QDRANT_HOST_PORT:-}" ] || [ -z "${REDIS_HOST_PORT:-}" ]; then
        fail "Profile installs require distinct QDRANT_HOST_PORT and REDIS_HOST_PORT"
        exit 1
    fi
    VAULT_PATH="${VAULT_PATH:-${HERMES_HOME}/vault}"
fi
QDRANT_HOST_PORT="${QDRANT_HOST_PORT:-6333}"
REDIS_HOST_PORT="${REDIS_HOST_PORT:-6379}"
COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-memory-os-${PROFILE_NAME:-default}}"
if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
    for port in "${QDRANT_HOST_PORT}" "${REDIS_HOST_PORT}"; do
        if ! [[ "$port" =~ ^[1-9][0-9]{0,4}$ ]] || (( port > 65535 )); then
            fail "Docker cron requires numeric host ports in the range 1-65535"
            exit 1
        fi
    done
fi


# ──────────────────────────────────────────────────────────────────────────────
# Phase 1: Bootstrap — clone repo if needed
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 1: Bootstrap"

if [ -d "${REPO_DIR}/.git" ]; then
    ok "Repo already exists at ${REPO_DIR}"
    cd "${REPO_DIR}"
elif [ -f "${REPO_DIR}/docker/docker-compose.yml" ] && [ -f "${REPO_DIR}/setup.sh" ]; then
    # A usable checkout is a tree that carries the compose file — not
    # necessarily a clone. Archive-extracted trees (GitHub "Download ZIP", a
    # release tarball) and plain copies have no .git; testing only for .git made
    # the installer `git clone` over a non-empty directory and abort with
    # `fatal: destination path ... already exists` (exit 128 under pipefail).
    ok "Using existing checkout at ${REPO_DIR} (copied tree, no .git)"
    cd "${REPO_DIR}"
elif [ -e "${REPO_DIR}" ] && [ -n "$(ls -A "${REPO_DIR}" 2>/dev/null)" ]; then
    fail "${REPO_DIR} exists but is not a Memory OS checkout"
    fail "Move it aside, or set MEMORY_OS_ROOT to the checkout location, then re-run"
    exit 1
else
    info "Cloning Memory OS..."
    git clone "${REPO_URL}" "${REPO_DIR}" 2>&1 | tail -1
    cd "${REPO_DIR}"
    ok "Repo cloned to ${REPO_DIR}"
fi

# ──────────────────────────────────────────────────────────────────────────────
# Phase 2: Pre-flight Checks
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 2: Pre-flight Checks"

# Docker
if docker info >/dev/null 2>&1; then
    ok "Docker $(docker --version | awk '{print $3}' | tr -d ',')"
else
    fail "Docker is not running — install and start Docker first"
    exit 1
fi

# Docker Compose
if docker compose version >/dev/null 2>&1; then
    ok "Docker Compose $(docker compose version --short 2>/dev/null || echo 'ok')"
else
    warn "Docker Compose plugin not detected — required to start the stack"
fi

# Python
PYTHON_VERSION=$(python3 --version 2>/dev/null | awk '{print $2}' || echo "none")
if [ "$PYTHON_VERSION" != "none" ]; then
    ok "Python ${PYTHON_VERSION}"
else
    fail "Python 3 not found"
    exit 1
fi

# Hermes. The CLI is resolved once, here, and its directory put on PATH for
# the rest of the run: a non-interactive shell (curl|bash, a service, CI)
# often has no ~/.local/bin on PATH, and every later phase gates a step on
# `command -v hermes` - the Icarus plugin, the facts provider, the state.db
# repair and the gateway. All of those warned, the run still ended with
# "installed successfully", and nothing had been enabled.
hermes_available() {
    if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
        [ -n "${HERMES_BIN:-}" ]
    else
        command -v hermes >/dev/null 2>&1
    fi
}

hermes_cmd() {
    if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
        if [ -n "${HERMES_HOME:-}" ]; then
            docker exec -i -e "HERMES_HOME=${HERMES_HOME}" "${HERMES_CONTAINER}" hermes "$@"
        else
            docker exec -i "${HERMES_CONTAINER}" hermes "$@"
        fi
    else
        hermes "$@"
    fi
}

resolve_hermes_cli() {
    local candidate dir running
    HERMES_BIN=""
    if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
        if [ -z "${HERMES_CONTAINER:-}" ]; then
            return 1
        fi
        running="$(docker inspect -f '{{.State.Running}}' "${HERMES_CONTAINER}" 2>/dev/null || echo false)"
        [ "${running}" = "true" ] || return 1
        docker exec "${HERMES_CONTAINER}" hermes --version >/dev/null 2>&1 || return 1
        HERMES_BIN="docker:${HERMES_CONTAINER}"
        return 0
    fi
    if command -v hermes >/dev/null 2>&1; then
        HERMES_BIN="$(command -v hermes)"
    else
        for candidate in "${HOME}/.local/bin/hermes" "${HERMES_HOME}/bin/hermes" \
                         "${HERMES_HOME}/hermes-agent/venv/bin/hermes"; do
            if [ -x "${candidate}" ]; then
                HERMES_BIN="${candidate}"
                break
            fi
        done
    fi
    [ -n "${HERMES_BIN}" ] || return 1
    dir="$(dirname "${HERMES_BIN}")"
    case ":${PATH}:" in
        *":${dir}:"*) ;;
        *) PATH="${dir}:${PATH}"; export PATH ;;
    esac
    return 0
}

if resolve_hermes_cli; then
    if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
        ok "Hermes Agent CLI found in Docker container (${HERMES_CONTAINER})"
    else
        ok "Hermes Agent CLI found (${HERMES_BIN})"
    fi
elif [ "${INSTALL_TYPE:-local}" = "docker" ]; then
    fail "Hermes Agent CLI not reachable in Docker container '${HERMES_CONTAINER:-}' - ensure the container is running and contains 'hermes'"
else
    fail "Hermes Agent CLI not found - Icarus, the facts provider, the session repair and the gateway are skipped; fix it and re-run: export PATH=\"\$HOME/.local/bin:\$PATH\""
    info "Looked for 'hermes' on PATH, in ${HOME}/.local/bin, ${HERMES_HOME}/bin and ${HERMES_HOME}/hermes-agent/venv/bin"
fi

# ──────────────────────────────────────────────────────────────────────────────
# Phase 3: Python Dependencies
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 3: Python Dependencies"

REQ_FILE="${REPO_DIR}/requirements.txt"
if [ -f "${REQ_FILE}" ]; then
    : # dependencies are installed below, into both interpreters that need them
else
    fail "requirements.txt not found at $(pwd)"
    exit 1
fi

# The Hermes install ships uv, which installs into any interpreter without
# system privileges — the only route that works on a Hermes venv (it has no
# pip) and on PEP 668 "externally managed" system pythons.
# Hermes before v1.0 keeps it at ~/.hermes/bin/uv; v1.0 keeps a versioned copy
# under ~/.hermes/tools/uv-<version>-<platform>/uv.
newest() { ls -d "$@" 2>/dev/null | sort -V | tail -1; }
UV_BIN=""
if [ -x "${HERMES_HOME}/bin/uv" ]; then
    UV_BIN="${HERMES_HOME}/bin/uv"
elif [ -n "$(newest "${HERMES_HOME}"/tools/uv-*/uv)" ]; then
    UV_BIN="$(newest "${HERMES_HOME}"/tools/uv-*/uv)"
elif command -v uv >/dev/null 2>&1; then
    UV_BIN="$(command -v uv)"
fi

# What each interpreter has to import after the install. The system python3
# runs the scheduled scripts and needs every distribution in requirements.txt;
# the Hermes runtime runs the Icarus plugin and scripts/context_enhancer.py
# (whose sparse subprocess runs sys.executable) and needs requests and
# fastembed - without fastembed retrieval degrades to lexical fallback and
# hybrid (BM25) search never runs.
SYSTEM_MODULES="requests aiohttp arq redis dotenv yaml qdrant_client httpx fastembed"
HERMES_MODULES="requests fastembed"

MISSING_MODULE=""
# How the import check runs. Hermes starts its runtime with -I (isolated: no
# PYTHON* variables, no user site), so a route that only fills the user site -
# pip --user - passes a plain import check and still fails in the gateway.
# The scheduled scripts run as plain python3 from cron, without -I.
IMPORT_FLAGS=""
# The function that decides whether an install route worked: modules_import
# runs the interpreter it installed into, hermes_runtime_imports runs the
# store interpreter the way Hermes itself starts its runtime.
IMPORT_CHECK="modules_import"
modules_import() {  # <interpreter> <module>... - leaves the first failure in MISSING_MODULE
    local py="$1" module
    shift
    for module in "$@"; do
        # shellcheck disable=SC2086  # IMPORT_FLAGS is empty or a single flag
        if ! "${py}" ${IMPORT_FLAGS} -c "import ${module}" >/dev/null 2>&1; then
            MISSING_MODULE="${module}"
            return 1
        fi
    done
    MISSING_MODULE=""
    return 0
}

# Hermes v1.0 does not import from the store interpreter's own site-packages.
# Every process it starts calls pm.environments.activate_dependencies(root) at
# boot (hermes_bootstrap.py), which drops every site-packages entry from
# sys.path and puts the committed dependency generation in its place:
#   ~/.hermes/installs/<key>/environments/<generation>/venv
# That venv is the environment the Icarus plugin and the context enhancer
# import from, so it is the one that has to answer the imports below.
hermes_runtime_imports() {  # <venv python> <module>... - leaves the first failure in MISSING_MODULE
    local module
    shift
    for module in "$@"; do
        if ! "${STORE_PY}" -I -c '
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from pm.environments import activate_dependencies
activate_dependencies(root)
__import__(sys.argv[2])
' "${HERMES_AGENT_ROOT}" "${module}" >/dev/null 2>&1; then
            MISSING_MODULE="${module}"
            return 1
        fi
    done
    MISSING_MODULE=""
    return 0
}

attempt_install() {  # <py> <label> <modules> <route> <command...>
    local py="$1" label="$2" modules="$3" route="$4" output status=0
    shift 4
    output="$("$@" 2>&1)" || status=$?
    if [ "${status}" -ne 0 ]; then
        if [ -n "${output}" ]; then printf '%s\n' "${output}" | tail -2; fi
        return 1
    fi
    # A zero exit status says nothing about whether the interpreter can import
    # what it needs: uv can report success while installing somewhere the
    # runtime never reads (the user site, which -I disables).
    # shellcheck disable=SC2086  # modules is a plain list of module names
    if ! "${IMPORT_CHECK}" "${py}" ${modules}; then
        info "${route} reported success but ${MISSING_MODULE} does not import from ${py} - trying the next route"
        return 1
    fi
    ok "Python dependencies installed for ${label} (${route})"
    return 0
}

install_requirements() {
    # $1 = interpreter, $2 = label, $3 = "system" for the system python3,
    # "generation" for the plugin manager's committed venv, anything else for
    # the runtime interpreter itself, $4 = modules that must import afterwards
    local py="$1" label="$2" kind="${3:-venv}" modules="$4"
    local usersite purelib
    local -a packages=(-r "${REQ_FILE}")
    MISSING_MODULE=""
    if [ "${kind}" = "runtime" ]; then IMPORT_FLAGS="-I"; else IMPORT_FLAGS=""; fi
    if [ "${kind}" = "generation" ]; then
        # Exactly what the plugin and the enhancer import, and nothing else:
        # this environment is built and owned by the plugin manager.
        packages=(requests fastembed)
        IMPORT_CHECK="hermes_runtime_imports"
    else
        IMPORT_CHECK="modules_import"
    fi
    if [ "${kind}" = "system" ]; then
        DEPS_MANUAL_CMD="${UV_BIN:-uv} pip install --system --break-system-packages --python ${py} -r ${REQ_FILE}"
    elif [ "${kind}" = "generation" ]; then
        DEPS_MANUAL_CMD="${UV_BIN:-uv} pip install --python ${py} requests fastembed"
    else
        DEPS_MANUAL_CMD="${UV_BIN:-uv} pip install --python ${py} -r ${REQ_FILE}"
    fi
    [ -x "${py}" ] || return 2
    if [ -n "${UV_BIN}" ]; then
        if [ "${kind}" = "system" ]; then
            # uv has no --user: install into this interpreter's user site
            # directory, which is on its sys.path and needs no privileges.
            usersite="$("${py}" -c 'import site; print(site.getusersitepackages())' 2>/dev/null || true)"
            if [ -n "${usersite}" ] && \
               attempt_install "${py}" "${label}" "${modules}" "uv --target" \
                   "${UV_BIN}" pip install --quiet --target "${usersite}" --python "${py}" "${packages[@]}"; then
                return 0
            fi
        elif attempt_install "${py}" "${label}" "${modules}" "uv" \
                 "${UV_BIN}" pip install --quiet --python "${py}" "${packages[@]}"; then
            return 0
        fi
        # The routes above can report success while the interpreter still
        # imports nothing (a standalone runtime Hermes starts with -I ignores
        # the user site), so the remaining ones are tried whenever the import
        # check fails: the interpreter's own environment, then its purelib.
        if attempt_install "${py}" "${label}" "${modules}" "uv --system" \
               "${UV_BIN}" pip install --quiet --system --python "${py}" "${packages[@]}"; then
            return 0
        fi
        if attempt_install "${py}" "${label}" "${modules}" "uv --system --break-system-packages" \
               "${UV_BIN}" pip install --quiet --system --break-system-packages --python "${py}" "${packages[@]}"; then
            return 0
        fi
        purelib="$("${py}" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])' 2>/dev/null || true)"
        if [ -n "${purelib}" ] && \
           attempt_install "${py}" "${label}" "${modules}" "uv --target purelib" \
               "${UV_BIN}" pip install --quiet --target "${purelib}" --python "${py}" "${packages[@]}"; then
            return 0
        fi
    fi
    if "${py}" -m pip --version >/dev/null 2>&1; then
        # --user keeps the system environment clean; --break-system-packages is
        # what a PEP 668 ("externally managed") interpreter requires.
        if attempt_install "${py}" "${label}" "${modules}" "pip --user" \
               "${py}" -m pip install --quiet --user --break-system-packages "${packages[@]}" \
           || attempt_install "${py}" "${label}" "${modules}" "pip" \
               "${py}" -m pip install --quiet --break-system-packages "${packages[@]}"; then
            return 0
        fi
    fi
    # Report what this interpreter still cannot import, for the caller's message.
    # shellcheck disable=SC2086
    "${IMPORT_CHECK}" "${py}" ${modules} || true
    return 1
}

# Two interpreters matter, and they are not the same one:
#   - the system python3 runs the scheduled scripts (wiki watcher, triggers);
#   - the Hermes runtime imports the Icarus plugin and the context enhancer,
#     so it needs requests and fastembed - from the environment Hermes
#     activates at boot (the committed generation venv below, or the runtime
#     interpreter itself on a Hermes without a plugin manager).
DEPS_MISSING=0
DEPS_MANUAL_CMD=""
SYSTEM_PY="$(command -v python3 || true)"
if install_requirements "${SYSTEM_PY}" "system python3 (scheduled scripts)" "system" "${SYSTEM_MODULES}"; then
    :
else
    fail "Could not install dependencies for ${SYSTEM_PY:-python3}${MISSING_MODULE:+ (${MISSING_MODULE} does not import)} - run: ${DEPS_MANUAL_CMD}"
    DEPS_MISSING=1
fi

# Hermes before v1.0 runs from its own venv; v1.0 runs from a standalone
# interpreter under ~/.hermes/tools/python-<version>-<platform>/, started with
# -I, and the sparse subprocess runs sys.executable. The standalone
# interpreter is the runtime whenever it exists: installing into the venv
# instead left the v1.0 runtime unable to import fastembed, so hybrid search
# never ran, while the installer reported success.
#
# That store interpreter is also a plugin-manager store entry: the digest
# recorded in ~/.hermes/tools/facts.json covers every file in it, so anything
# installed into it makes the digest mismatch and the next explicit sync
# (hermes plugins enable|disable|install|update|remove, moving plugin
# directories, hermes update, hermes pm install, hermes pm doctor --repair)
# re-extracts the pristine interpreter and the packages are gone. Nothing
# imports from it either (see hermes_runtime_imports above). So with a plugin
# manager the packages go into the committed generation venv, which is what
# Hermes activates at boot, and the store interpreter is only run to resolve
# that venv and to verify the imports. icarus/plugin.yaml declares
# python_dependencies: [requests, fastembed], so every generation the manager
# builds - now and after the next sync - carries both.
HERMES_AGENT_ROOT="${HERMES_HOME}/hermes-agent"
HERMES_PY="${HERMES_AGENT_ROOT}/venv/bin/python"
STORE_PY=""
if [ -n "$(newest "${HERMES_HOME}"/tools/python-*/bin/python3)" ]; then
    STORE_PY="$(newest "${HERMES_HOME}"/tools/python-*/bin/python3)"
    HERMES_PY="${STORE_PY}"
fi

# committed_venv() answers with the environment Hermes selects at boot. It
# answers with nothing when pm.environments cannot be imported (Hermes before
# the plugin manager) or when no generation was committed yet, and it raises
# when the recorded selection is broken - all three keep the old route below,
# which installs into the runtime interpreter itself.
GEN_VENV=""
if [ -n "${STORE_PY}" ] && [ -x "${STORE_PY}" ]; then
    GEN_VENV="$("${STORE_PY}" -I -c '
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from pm.environments import committed_venv
venv = committed_venv(root)
if venv is not None:
    print(venv)
' "${HERMES_AGENT_ROOT}" 2>/dev/null || true)"
fi

if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
    if [ -n "${HERMES_CONTAINER:-}" ] && docker exec "${HERMES_CONTAINER}" python3 -c "import requests, fastembed" >/dev/null 2>&1; then
        ok "Python dependencies already importable in container (${HERMES_CONTAINER})"
    elif [ -n "${HERMES_CONTAINER:-}" ] && docker exec "${HERMES_CONTAINER}" python3 -m pip install --quiet --break-system-packages requests fastembed >/dev/null 2>&1 \
         && docker exec "${HERMES_CONTAINER}" python3 -c "import requests, fastembed" >/dev/null 2>&1; then
        ok "Python dependencies installed in container (${HERMES_CONTAINER})"
    else
        warn "Could not verify/install requests and fastembed inside container '${HERMES_CONTAINER:-}' — run: docker exec ${HERMES_CONTAINER:-<container>} python3 -m pip install --break-system-packages requests fastembed"
    fi
elif [ -n "${GEN_VENV}" ] && [ -x "${GEN_VENV}/bin/python" ]; then
    info "Hermes runtime environment: ${GEN_VENV} (store interpreter ${STORE_PY} left untouched)"
    if install_requirements "${GEN_VENV}/bin/python" "Hermes runtime (plugin, context enhancer)" "generation" "${HERMES_MODULES}"; then
        :
    else
        fail "Could not install dependencies into the Hermes runtime environment (${GEN_VENV}/bin/python)${MISSING_MODULE:+ (${MISSING_MODULE} does not import)} - run: ${DEPS_MANUAL_CMD}"
        DEPS_MISSING=1
    fi
elif [ -x "${HERMES_PY}" ]; then
    if install_requirements "${HERMES_PY}" "Hermes runtime (plugin, context enhancer)" "runtime" "${HERMES_MODULES}"; then
        :
    else
        fail "Could not install dependencies into the Hermes runtime (${HERMES_PY})${MISSING_MODULE:+ (${MISSING_MODULE} does not import)} - run: ${DEPS_MANUAL_CMD}"
        DEPS_MISSING=1
    fi
else
    warn "Hermes runtime interpreter not found (${HERMES_HOME}/tools/python-*/bin/python3, ${HERMES_PY}) — skipped those dependencies"
    info "If the plugin reports missing modules, run: ${UV_BIN:-uv} pip install --python <hermes runtime python> -r requirements.txt"
fi

if [ "${DEPS_MISSING}" -eq 1 ]; then
    fail "Python dependencies are incomplete — the plugin or the scheduled scripts will fail to import"
    info "Install uv (ships with Hermes under ${HERMES_HOME}/bin or ${HERMES_HOME}/tools) or pip (e.g. apt-get install python3-pip), then re-run this script"
    exit 1
fi

# ──────────────────────────────────────────────────────────────────────────────
# Phase 4: SQLite Databases
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 4: Database Setup"

# Memory OS up to v0.3.1 created Hermes' session tables in state.db with an
# old schema when the file did not exist yet; Hermes v1.0 then refuses the
# file ("no such index: idx_messages_session"). Hermes' own repair keeps the
# sessions and messages. Only a file that already has session tables is
# checked: one with only Memory OS tables is initialised by Hermes itself.
STATE_DB_FILE="${HERMES_HOME}/state.db"
if hermes_available && [ -f "${STATE_DB_FILE}" ] \
   && python3 -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); sys.exit(0 if c.execute("select 1 from sqlite_master where name=\"messages\"").fetchone() else 1)' "${STATE_DB_FILE}" 2>/dev/null; then
    if hermes_cmd sessions repair --check-only >/dev/null 2>&1; then
        ok "Hermes session database opens cleanly"
    elif hermes_cmd sessions repair </dev/null >/dev/null 2>&1; then
        ok "Hermes session database repaired (a backup copy was kept next to it)"
    else
        warn "Hermes session database does not open cleanly — run: hermes sessions repair"
    fi
fi

if [ -f "setup/setup_db.py" ]; then
    python3 setup/setup_db.py 2>&1 && \
        ok "SQLite databases created (state.db, memory_store.db)" || \
        fail "setup_db.py failed"
else
    fail "setup/setup_db.py not found"
    exit 1
fi

# ──────────────────────────────────────────────────────────────────────────────
# Phase 5: Icarus Plugin
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 5: Icarus Plugin"

ICARUS_DEST="${HERMES_HOME}/plugins/icarus"

if [ -d "icarus" ]; then
    mkdir -p "${HERMES_HOME}/plugins"
    # Replace the dest on every run. `cp -r icarus/ dest/` into an existing
    # dest nests a second icarus/ directory, which is what a second
    # (advertised-idempotent) installer run used to do.
    rm -rf "${ICARUS_DEST}"
    cp -r icarus "${ICARUS_DEST}"
    ok "Icarus plugin installed at ${ICARUS_DEST}"
else
    fail "icarus/ directory not found"
    exit 1
fi

# Hermes 0.21+ copies plugins as opt-in. Without this step, `hermes plugins
# list` shows icarus as "not enabled" and the hooks never run. --no-allow-tool-override
# skips the TTY prompt so curl|bash stays non-interactive.
if hermes_available; then
    if hermes_cmd plugins enable icarus --no-allow-tool-override >/dev/null 2>&1; then
        ok "Icarus plugin enabled"
    else
        warn "Icarus copied but not enabled — run: hermes plugins enable icarus"
    fi
else
    warn "'hermes' not on PATH — enable later: hermes plugins enable icarus"
fi

# ──────────────────────────────────────────────────────────────────────────────
# Phase 5a: Structured facts (layer 3)
# ──────────────────────────────────────────────────────────────────────────────
# Facts with trust scores, entities and HRR recall come from Hermes'
# "holographic" memory provider, which left Hermes core in v1.0 and installs
# from the plugin catalog. Without it nothing writes memory_store.db and the
# [facts] block Icarus injects stays empty. auto_extract stores the user's
# stated preferences and decisions as facts without a model call. A provider
# the user already chose is left alone: Hermes runs one external provider.
banner "Phase 5a: Structured facts"

memory_provider() {  # memory.provider from config.yaml ("" when unset)
    [ -f "${HERMES_HOME}/config.yaml" ] || return 0
    awk '/^memory:/{m=1;next} m&&/^[^[:space:]#]/{m=0} m&&/^[[:space:]]+provider:/{sub(/^[[:space:]]+provider:[[:space:]]*/,"");sub(/[[:space:]]*#.*/,"");gsub(/["\047]/,"");print;exit}' "${HERMES_HOME}/config.yaml"
}

if hermes_available; then
    CURRENT_PROVIDER="$(memory_provider)"
    case "${CURRENT_PROVIDER}" in
        ""|none|null|None|"~")
            if [ -d "${HERMES_HOME}/plugins/holographic" ]; then
                hermes_cmd plugins enable holographic >/dev/null 2>&1 || true
            else
                hermes_cmd plugins install holographic --yes-deps --enable </dev/null >/dev/null 2>&1 || true
            fi
            hermes_cmd config set memory.provider holographic >/dev/null 2>&1 || true
            if [ -d "${HERMES_HOME}/plugins/holographic" ] && [ "$(memory_provider)" = "holographic" ]; then
                hermes_cmd config set plugins.hermes-memory-store.auto_extract true >/dev/null 2>&1 || true
                ok "Fact provider installed and active (holographic, auto_extract on)"
            else
                warn "Fact provider not installed — run: hermes plugins install holographic --enable"
            fi
            ;;
        holographic)
            ok "Fact provider already active (holographic)"
            ;;
        *)
            warn "Memory provider '${CURRENT_PROVIDER}' is active; Memory OS facts need holographic (left unchanged)"
            ;;
    esac
    if [ "$(memory_provider)" = "holographic" ]; then
        # Measured on the test VM (December 2026): with auto_extract on, the
        # provider stored no fact in any session. Its rule set has patterns for
        # English, Russian, French, Spanish and Chinese, none for Portuguese,
        # and a one-shot session (hermes -z) ends before the memory shutdown
        # that runs extraction. Facts written with the fact_store tool were
        # stored and recalled normally.
        info "Automatic fact extraction is on, but it stored no fact in the release tests: the provider has no Portuguese patterns and a one-shot session (hermes -z) ends before its memory shutdown. Facts written with the fact_store tool work."
    fi
else
    warn "'hermes' not on PATH — install facts later: hermes plugins install holographic --enable"
fi

# ──────────────────────────────────────────────────────────────────────────────
# Phase 5b: Context Enhancer Symlink
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 5b: Context Enhancer"

CE_SRC="${REPO_DIR}/scripts/context_enhancer.py"
CE_DEST="${HERMES_HOME}/scripts/context_enhancer.py"

# Never write through a symlink left by an earlier local installation.
copy_helper() {
    if [ -L "$2" ]; then
        unlink "$2"
    fi
    cp -f "$1" "$2"
}

if [ -f "${CE_SRC}" ]; then
    mkdir -p "${HERMES_HOME}/scripts"
    if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
        copy_helper "${REPO_DIR}/scripts/hermes_env.py" "${HERMES_HOME}/scripts/hermes_env.py"
        copy_helper "${CE_SRC}" "${CE_DEST}"
        ok "context_enhancer.py copied to ${CE_DEST} (Docker install)"
    else
        ln -sf "${CE_SRC}" "${CE_DEST}"
        ok "context_enhancer.py symlinked to ${CE_DEST}"
    fi
else
    fail "${CE_SRC} not found"
    exit 1
fi

# The Icarus hook loads the redaction module by path and looks for it next to
# the context enhancer (<hermes_home>/scripts/redaction.py). The source is the
# worker task the Docker image uses too, so the hook and the conversation
# indexer cannot drift apart. Without it the hook's [sessions] keyword layer
# returns nothing rather than injecting unredacted text - a warning, not a
# failed install.
RED_SRC="${REPO_DIR}/docker/worker/tasks/redaction.py"
RED_DEST="${HERMES_HOME}/scripts/redaction.py"

if [ -f "${RED_SRC}" ]; then
    mkdir -p "${HERMES_HOME}/scripts"
    if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
        copy_helper "${RED_SRC}" "${RED_DEST}"
        ok "redaction.py copied to ${RED_DEST} (Docker install)"
    else
        ln -sf "${RED_SRC}" "${RED_DEST}"
        ok "redaction.py symlinked to ${RED_DEST}"
    fi
else
    warn "${RED_SRC} not found — the Icarus hook's [sessions] keyword layer stays off without ${RED_DEST}"
fi

# ──────────────────────────────────────────────────────────────────────────────
# Phase 6: Wiki + Vault Structure (BEFORE Docker — prevents root ownership)
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 6: Wiki & Vault"

mkdir -p "${VAULT_PATH}/wiki/"{raw,concepts,entities,comparisons,_meta,_archive}
mkdir -p "${VAULT_PATH}/fabric"
# Ensure Docker worker can read wiki files (umask may create 600)
chmod -R 755 "${VAULT_PATH}/wiki"
chmod -R 755 "${VAULT_PATH}/fabric"
ok "Directory structure created at ${VAULT_PATH}"
info "Permissions set to 755 on wiki/ and fabric/ (ensures Docker worker read access)"

if [ -n "${PROFILE_NAME}" ]; then
    # Profiles default to their own fabric under HERMES_HOME (see Phase 8 —
    # we deliberately don't write FABRIC_DIR into the profile .env), so
    # create it here rather than relying on the shared ${VAULT_PATH}/fabric.
    mkdir -p "${HERMES_HOME}/fabric"
    chmod -R 755 "${HERMES_HOME}/fabric"
    ok "Profile fabric directory created at ${HERMES_HOME}/fabric"
fi

# ──────────────────────────────────────────────────────────────────────────────
# Phase 7: Docker Stack
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 7: Docker Stack"

DOCKER_DIR="${REPO_DIR}/docker"

if [ ! -d "${DOCKER_DIR}" ]; then
    fail "docker/ directory not found at ${REPO_DIR}"
    exit 1
fi

cd "${DOCKER_DIR}"

# ── Embedding / LLM provider ────────────────────────────────────────────────
# Precedence: environment variable > value in the Compose env file a previous
# run wrote > value in the profile .env > default. A local or self-hosted
# OpenAI-compatible endpoint needs no API key at all, so the key is only
# requested when the endpoint really is OpenRouter.
#
# The worker reads the Compose env file and runs in a container; the profile
# .env holds the host-side form of the same endpoints (127.0.0.1, see
# host_reachable below). Reading the profile .env first made every second run
# hand the worker 127.0.0.1, which inside the container is the container
# itself, so ingestion failed while the installer reported success. A value
# taken from the profile .env is turned back into its container-facing form.
DOCKER_ENV_FILE="${HERMES_HOME}/memory-os-compose.env"
env_value() { sed -n "s/^$1=//p" "${ENV_FILE}" 2>/dev/null | tail -1 || true; }
compose_value() { sed -n "s/^$1=//p" "${DOCKER_ENV_FILE}" 2>/dev/null | tail -1 || true; }
container_reachable() {
    local v="$1"
    v="${v//:\/\/127.0.0.1/://host.docker.internal}"
    printf '%s' "${v//:\/\/localhost/://host.docker.internal}"
}
worker_value() {
    local v
    v="$(compose_value "$1")"
    [ -n "${v}" ] || v="$(env_value "$1")"
    printf '%s' "${v}"
}

EMBEDDING_API_BASE="${EMBEDDING_API_BASE:-$(container_reachable "$(worker_value EMBEDDING_API_BASE)")}"
EMBEDDING_MODEL="${EMBEDDING_MODEL:-$(worker_value EMBEDDING_MODEL)}"
EMBEDDING_API_KEY="${EMBEDDING_API_KEY:-$(worker_value EMBEDDING_API_KEY)}"
EMBEDDING_DIMS="${EMBEDDING_DIMS:-$(worker_value EMBEDDING_DIMS)}"
LLM_BACKEND="${LLM_BACKEND:-$(worker_value LLM_BACKEND)}"
OLLAMA_BASE_URL="${OLLAMA_BASE_URL:-$(container_reachable "$(worker_value OLLAMA_BASE_URL)")}"
OLLAMA_MODEL="${OLLAMA_MODEL:-$(worker_value OLLAMA_MODEL)}"
COLLECTION_NAME="${COLLECTION_NAME:-$(worker_value COLLECTION_NAME)}"
EMBEDDING_API_BASE="${EMBEDDING_API_BASE:-https://openrouter.ai/api/v1}"
EMBEDDING_MODEL="${EMBEDDING_MODEL:-qwen/qwen3-embedding-8b}"
EMBEDDING_DIMS="${EMBEDDING_DIMS:-4096}"
COLLECTION_NAME="${COLLECTION_NAME:-knowledge_base}"
LLM_BACKEND="${LLM_BACKEND:-ollama}"
OLLAMA_BASE_URL="${OLLAMA_BASE_URL:-http://host.docker.internal:11434}"
OLLAMA_MODEL="${OLLAMA_MODEL:-deepseek-v4-flash:cloud}"

# Detect API key from Hermes .env
OPENROUTER_KEY=""
if [ -f "${ENV_FILE}" ]; then
    OPENROUTER_KEY=$(grep -oP '(?:OPENROUTER.*API_KEY|LLM_API_KEY)=\K.*' "${ENV_FILE}" 2>/dev/null | head -1 || true)
fi
OPENROUTER_KEY="${OPENROUTER_KEY:-${OPENROUTER_API_KEY:-}}"

if [ -n "${OPENROUTER_KEY}" ]; then
    ok "Embedding endpoint ${EMBEDDING_API_BASE} with a configured key"
elif [ "${EMBEDDING_API_BASE#*openrouter.ai}" != "${EMBEDDING_API_BASE}" ]; then
    echo ""
    echo -e "  ${YELLOW}No API key found for OpenRouter, the configured embedding endpoint.${NC}"
    echo "  The worker needs an embedding-capable API key (OpenRouter or compatible)."
    echo "  Press Enter to skip and point EMBEDDING_API_BASE at a local endpoint instead"
    echo "  (e.g. Ollama: EMBEDDING_API_BASE=http://host.docker.internal:11434/v1 EMBEDDING_MODEL=qwen3-embedding:0.6b EMBEDDING_DIMS=1024)."
    echo ""
    if [ -t 0 ]; then
        read -r -p "  Paste your API key (e.g. sk-or-v1-...), or Enter to skip: " OPENROUTER_KEY || OPENROUTER_KEY=""
    else
        info "Not running interactively — no key can be entered here"
    fi
    echo ""
    if [ -z "${OPENROUTER_KEY}" ]; then
        # Continuing would start a worker that refuses every job and still
        # end with "installed successfully"; stop here instead.
        fail "No embedding provider: OpenRouter is the default embedding endpoint and no key was found"
        info "Either put OPENROUTER_API_KEY in ${ENV_FILE} (paid embeddings, ${EMBEDDING_MODEL}),"
        info "or re-run with a local endpoint, for example:"
        info "  EMBEDDING_API_BASE=http://host.docker.internal:11434/v1 EMBEDDING_MODEL=qwen3-embedding:0.6b EMBEDDING_DIMS=1024 bash setup.sh"
        info "The steps already done are safe to repeat."
        exit 1
    fi
else
    info "Embedding endpoint ${EMBEDDING_API_BASE} — no API key required"
fi

# Generate random Redis password
REDIS_PW="${REDIS_PASSWORD:-}"
if [ -z "$REDIS_PW" ] && [ -f "$ENV_FILE" ]; then REDIS_PW=$(sed -n 's/^REDIS_PASSWORD=//p' "$ENV_FILE" | head -1); fi
REDIS_PW="${REDIS_PW:-$(openssl rand -hex 16)}"

# Qdrant API key. Qdrant only checks the api-key header when it was started
# with one (docker/docker-compose.yml unsets it when empty), so without a key
# anything that can reach the port reads and writes the vector store. An
# existing key wins - environment variable first, then a key the profile .env
# already holds (one written by hand has to keep working: it is what the host
# scripts send), then the Compose env file a previous run wrote - and a new
# one is generated otherwise. The value is never printed.
QDRANT_KEY_PREV=""
if [ -f "${DOCKER_ENV_FILE}" ]; then QDRANT_KEY_PREV="$(compose_value QDRANT_API_KEY)"; fi
QDRANT_KEY_HERMES=""
if [ -f "${ENV_FILE}" ]; then
    # First line wins, like hermes_env.load_profile_env(); quotes a hand-edited
    # line may carry are not part of the key.
    QDRANT_KEY_HERMES="$(sed -n 's/^QDRANT_API_KEY=//p' "${ENV_FILE}" | head -1 | tr -d "\"'")"
fi
QDRANT_KEY="${QDRANT_API_KEY:-}"
[ -n "${QDRANT_KEY}" ] || QDRANT_KEY="${QDRANT_KEY_HERMES}"
[ -n "${QDRANT_KEY}" ] || QDRANT_KEY="${QDRANT_KEY_PREV}"
[ -n "${QDRANT_KEY}" ] || QDRANT_KEY="$(openssl rand -hex 24)"
# Qdrant reads its key when the container starts, so a container that ran
# without one keeps serving without one until it is recreated.
QDRANT_KEY_CHANGED=0
QDRANT_KEY_ADDED=0
if [ -f "${DOCKER_ENV_FILE}" ] && [ "${QDRANT_KEY}" != "${QDRANT_KEY_PREV}" ]; then
    QDRANT_KEY_CHANGED=1
    if [ -z "${QDRANT_KEY_PREV}" ]; then QDRANT_KEY_ADDED=1; fi
fi

# Create Docker Compose .env
if [ -n "${PROFILE_NAME}" ]; then STACK_FABRIC="${HERMES_HOME}/fabric"; else STACK_FABRIC="${VAULT_PATH}/fabric"; fi
umask 077
cat > "${DOCKER_ENV_FILE}" << DOCKERENV
OPENROUTER_API_KEY=${OPENROUTER_KEY}
REDIS_PASSWORD=${REDIS_PW}
QDRANT_API_KEY=${QDRANT_KEY}
QDRANT_HOST_PORT=${QDRANT_HOST_PORT}
REDIS_HOST_PORT=${REDIS_HOST_PORT}
EMBEDDING_API_BASE=${EMBEDDING_API_BASE}
EMBEDDING_MODEL=${EMBEDDING_MODEL}
EMBEDDING_API_KEY=${EMBEDDING_API_KEY}
EMBEDDING_DIMS=${EMBEDDING_DIMS}
COLLECTION_NAME=${COLLECTION_NAME}
LLM_BACKEND=${LLM_BACKEND}
OLLAMA_BASE_URL=${OLLAMA_BASE_URL}
OLLAMA_MODEL=${OLLAMA_MODEL}
LOG_LEVEL=INFO
MEMORY_OS_WIKI_PATH=${VAULT_PATH}/wiki
MEMORY_OS_HERMES_HOME=${HERMES_HOME}
MEMORY_OS_FABRIC_DIR=${STACK_FABRIC}
MEMORY_OS_UID=$(id -u)
MEMORY_OS_GID=$(id -g)
DOCKERENV

ok "Profile-specific Compose environment created"
info "Worker embedding: ${EMBEDDING_MODEL} @ ${EMBEDDING_API_BASE}, ${EMBEDDING_DIMS} dims, collection ${COLLECTION_NAME}"
compose() { docker compose --env-file "${DOCKER_ENV_FILE}" -p "${COMPOSE_PROJECT_NAME}" "$@"; }

# Pull pre-built images first (Redis, Qdrant) — fast
info "Downloading pre-built images (Redis, Qdrant)..."
compose pull redis qdrant 2>&1 | tail -3
ok "Base images downloaded"

# Build worker image — SLOW on first run (gcc + build-essential)
info "Building worker image (may take 5-10 minutes on first run)..."
info "  (Future builds will use Docker cache)"
if compose build worker 2>&1; then
    ok "Worker image built"
else
    fail "Failed to build worker image"
    exit 1
fi

# Start everything
info "Starting containers..."
# A Qdrant container that was started with a different key, or with none,
# keeps its old configuration until it is recreated.
if [ "${QDRANT_KEY_CHANGED}" -eq 1 ]; then
    if [ "${QDRANT_KEY_ADDED}" -eq 1 ]; then
        info "Qdrant had no API key - recreating its container so the new key takes effect"
    fi
    if compose up -d --force-recreate qdrant 2>&1 | tail -3; then
        :
    else
        fail "Could not recreate the Qdrant container for its API key - run: docker compose --env-file ${DOCKER_ENV_FILE} -p ${COMPOSE_PROJECT_NAME} up -d --force-recreate qdrant"
    fi
fi
if compose up -d 2>&1; then
    ok "Docker stack started (redis, qdrant, worker)"
else
    fail "docker compose up failed — check Docker"
    exit 1
fi

# Wait for healthy
info "Waiting for services to become healthy..."
sleep 3
if compose ps --format json 2>/dev/null | grep -q '"Health":"healthy"'; then
    ok "All services healthy"
else
    warn "Services may still be starting — check with: docker compose ps"
fi

# Return to repo directory
cd "${REPO_DIR}"

# Redis and Qdrant publish only on host loopback. A bridge container must
# share the project network to resolve their internal service names.
if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
    stack_network="${COMPOSE_PROJECT_NAME}_default"
    if ! docker inspect -f '{{range $name, $_ := .NetworkSettings.Networks}}{{println $name}}{{end}}' "${HERMES_CONTAINER}" | grep -Fxq -- "${stack_network}"; then
        fail "Attach Hermes to the stack network and rerun setup: docker network connect ${stack_network} ${HERMES_CONTAINER}"
        exit 1
    fi
fi

# ──────────────────────────────────────────────────────────────────────────────
# Phase 7b: Scheduled jobs (wiki watcher, decay, dedup report)
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 7b: Scheduled jobs"

# System crontab doesn't propagate Hermes's profile env the way Hermes cron
# does, so HERMES_HOME is set inline on each line. The markers are per-profile
# too — otherwise a second `setup.sh --profile X` run would see the first
# profile's marker and skip installing its own entries.
install_cron() {  # <marker name> <schedule> <script and args> <log name> <label>
    local marker="# memory-os $1"
    [ -n "${PROFILE_NAME}" ] && marker="${marker} (${PROFILE_NAME})"
    # The watcher, decay and dedup processes run on the host. Explicit
    # environment variables win over the container's shared profile .env.
    local endpoints=""
    if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
        endpoints="QDRANT_URL=http://127.0.0.1:${QDRANT_HOST_PORT} REDIS_HOST=127.0.0.1 REDIS_PORT=${REDIS_HOST_PORT} "
    fi
    local entry="$2 cd \"${REPO_DIR}\" && HERMES_HOME=\"${HERMES_HOME}\" ${endpoints}python3 scripts/$3 >> \"${HERMES_HOME}/logs/$4\" 2>&1"
    # Every copy of this job's marker and every line that runs this job's script
    # is dropped, wherever it sits, and exactly one marker and one entry are
    # appended at the end: a changed schedule, a moved repository, an edited
    # entry, a deleted one and an orphan left by an earlier run all have to
    # reach the crontab. Only the single line right under the marker used to be
    # examined, so with somebody else's line there the job's own entry below it
    # was kept and a second marker and entry were appended on top. A comment or
    # a blank line is never dropped, even one that names the script, and every
    # other line keeps its place.
    local current kept="" line trimmed markers=0 entries=0 same=0
    # The trailing "x" stops command substitution from stripping the tab's
    # final newlines, so blank lines at the end survive as well.
    current="$(crontab -l 2>/dev/null || true; printf x)"
    current="${current%x}"
    if [ -n "${current}" ]; then
        while IFS= read -r line || [ -n "${line}" ]; do
            case "${line}" in
                "${marker}")                        # this job's marker, wherever it sits
                    markers=$((markers + 1))
                    continue ;;
            esac
            # The first non-blank character decides: a line that starts with
            # '#' is a comment and a line without one is blank, and neither is
            # ever dropped - even when it names the script.
            trimmed="${line#"${line%%[![:blank:]]*}"}"
            case "${trimmed}" in
                "#"*|"") ;;                        # a comment or a blank line is kept
                *"$3"*)                             # a line that runs this job's script
                    entries=$((entries + 1))
                    if [ "${line}" = "${entry}" ]; then same=1; fi
                    continue ;;
            esac
            kept+="${line}"$'\n'
        done < <(printf '%s' "${current}")
    fi
    if [ "${markers}" -eq 1 ] && [ "${entries}" -eq 1 ] && [ "${same}" -eq 1 ]; then
        ok "$5 cron already installed"
        return 0
    fi
    {
        if [ -n "${kept}" ]; then printf '%s' "${kept}"; fi
        printf '%s\n%s\n' "${marker}" "${entry}"
    } | crontab -
    if [ "${markers}" -eq 0 ]; then
        ok "$5 cron installed"
    else
        ok "$5 cron updated"
    fi
}

mkdir -p "${HERMES_HOME}/logs"
install_cron "wiki watcher" "0 * * * *" "wiki_continuous_ingest.py" "wiki-ingest.log" "Wiki watcher (hourly ingestion)"
# Decay archives stale AI-generated points (reflections); vault files are
# human-written and exempt. Recall skips archived points.
install_cron "decay scanner" "0 3 * * 0" "decay_scanner.py" "decay-scanner-cron.log" "Decay scanner (weekly, Sunday 03:00)"
# Near-duplicates are merged at write time (cosine > 0.92); this monthly scan
# reports pairs that slipped through, without deleting anything.
install_cron "semantic dedup" "0 4 1 * *" "semantic_dedup.py" "semantic-dedup-cron.log" "Semantic dedup report (monthly, day 1 04:00)"

# ──────────────────────────────────────────────────────────────────────────────
# Phase 8: Environment Variables
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 8: Hermes .env"

if [ ! -f "${ENV_FILE}" ]; then
    warn "${ENV_FILE} not found — creating a new one"
    touch "${ENV_FILE}"
fi

add_env() {
    local key="$1"
    local value="$2"
    if grep -q "^${key}=" "${ENV_FILE}" 2>/dev/null; then
        # Already exists — don't overwrite
        return 0
    fi
    echo "${key}=${value}" >> "${ENV_FILE}"
}

# Same, but an existing line is replaced in place. add_env never overwrites,
# so a value that was measured again (the relevance thresholds below) or that
# has to match what Qdrant was started with (the API key) could never reach an
# installation that already ran the installer. Every other key keeps add_env's
# append-if-missing behaviour.
set_env() {
    local key="$1"
    local value="$2"
    local line out="" found=0
    if ! grep -q "^${key}=" "${ENV_FILE}" 2>/dev/null; then
        echo "${key}=${value}" >> "${ENV_FILE}"
        return 0
    fi
    while IFS= read -r line || [ -n "${line}" ]; do
        case "${line}" in
            "${key}="*)
                if [ "${found}" -eq 0 ]; then
                    out+="${key}=${value}"$'\n'
                    found=1
                fi
                continue ;;
        esac
        out+="${line}"$'\n'
    done < "${ENV_FILE}"
    printf '%s' "${out}" > "${ENV_FILE}"
    return 0
}

# set_env plus one info line when an existing value is replaced. The embedding
# settings have to reach an installation that already ran the installer: a
# re-run with another model changes the Compose env file the worker reads and
# the relevance thresholds below, and a profile .env that kept the old model
# made the host-side enhancer embed with the old model while the worker
# indexed with the new one. A secret is reported without its value.
set_env_reported() {  # <key> <value> [secret]
    local key="$1" value="$2" secret="${3:-}" old="" found=0
    if grep -q "^${key}=" "${ENV_FILE}" 2>/dev/null; then
        found=1
        old="$(sed -n "s/^${key}=//p" "${ENV_FILE}" 2>/dev/null | head -1 || true)"
    fi
    set_env "${key}" "${value}"
    if [ "${found}" -eq 1 ] && [ "${old}" != "${value}" ]; then
        if [ -n "${secret}" ]; then
            info "${key} changed (value not shown)"
        else
            info "${key} changed: ${old} -> ${value}"
        fi
    fi
}

if [ -z "${PROFILE_NAME}" ]; then
    add_env "FABRIC_DIR" "${VAULT_PATH}/fabric"
else
    # Leave FABRIC_DIR unset so each profile falls back to its own
    # <HERMES_HOME>/fabric (hermes_env.fabric_dir()) instead of every
    # profile colliding on the shared ${VAULT_PATH}/fabric.
    info "FABRIC_DIR left unset — profile '${PROFILE_NAME}' defaults to ${HERMES_HOME}/fabric"
fi
add_env "ICARUS_EXTRACTION_MAX_TOKENS" "4096"
add_env "ICARUS_EXTRACTION_MODEL" "deepseek/deepseek-v4-flash"
# `host.docker.internal` is a Docker-only name: it resolves inside the worker
# container (via extra_hosts), but NOT on the host, where the Hermes gateway and
# the Icarus hook run scripts/context_enhancer.py. Writing it into the profile
# .env made the host-side retrieval path fail to embed — dense and sparse both
# errored, every query degraded to lexical fallback, and hybrid (BM25) retrieval
# never ran. The Compose env file keeps the container-facing value; the profile
# .env gets the host-reachable one.
#
# These three keys are replaced in place (set_env_reported), not appended when
# missing (add_env): a re-run with another model changes the Compose env file
# the worker reads and the relevance thresholds below, and a profile .env that
# kept the old model made the host-side enhancer embed with the old model while
# the worker indexed with the new one. The resolved values come from the
# environment or from the Compose env file a previous run wrote (see
# worker_value above), so replacing them here cannot undo a choice made on the
# command line.
host_reachable() {
    if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
        printf '%s' "$1"
    else
        printf '%s' "${1//host.docker.internal/127.0.0.1}"
    fi
}
set_env_reported "EMBEDDING_API_BASE" "$(host_reachable "${EMBEDDING_API_BASE}")"
set_env_reported "EMBEDDING_MODEL" "${EMBEDDING_MODEL}"
if [ -n "${EMBEDDING_API_KEY}" ]; then
    set_env_reported "EMBEDDING_API_KEY" "${EMBEDDING_API_KEY}" secret
else
    # A local endpoint needs no key at all: never replace a key the profile
    # .env already holds with an empty one.
    add_env "EMBEDDING_API_KEY" "${EMBEDDING_API_KEY}"
fi
add_env "EMBEDDING_REQUEST_TIMEOUT" "30"
add_env "EMBEDDING_REQUEST_RETRIES" "1"
set_env_reported "EMBEDDING_DIMS" "${EMBEDDING_DIMS}"
# Relevance thresholds are cosines, and each embedding model has its own
# scale: a gate that separates related from unrelated text for one model
# lets everything through, or nothing, for another. Measured with the
# v0.4.0 probe matrix (Portuguese and English, 16 embeddings per model):
#   qwen/qwen3-embedding-8b (4096 dims): related pairs 0.470-0.591,
#     unrelated 0.047-0.310. At 0.55 three of the seven related pairs were
#     dropped (0.531, 0.470, 0.543) with no false positive; 0.40 keeps all
#     seven and still rejects every unrelated pair - 0.09 above the highest
#     unrelated score, 0.07 below the lowest related one.
#   qwen3-embedding:0.6b (1024 dims): the probes give related 0.415-0.597,
#     unrelated 0.032-0.300 and near-miss 0.401-0.495, and the wiki
#     document's related pairs are 0.510 and 0.592. Live sessions (real
#     exchanges up to 4000 characters, unlike the 2-3 sentence probes)
#     returned unrelated conversations at 0.41, 0.43, 0.53, 0.59 and 0.60
#     and related ones at 0.62, 0.68, 0.79 and 0.84, and the wiki gate at
#     0.35 let an unrelated runbook through at 0.37 and 0.43. So the session
#     gate is 0.61 - above every unrelated hit observed and below every
#     related one, a thin margin - and the wiki gate 0.45, which keeps the
#     wiki document's related pairs and drops those two false positives.
#     The wiki gate was measured again on 12 wiki-like documents with 50
#     labelled questions (dense cosine, real model): relevant questions score
#     0.392-0.809 (median 0.548; the top hit is the right document in 23 of
#     24), unrelated ones 0.218-0.419 (median 0.318) and same-domain but
#     unanswered ones 0.469-0.621. At 0.45, 19 of 24 relevant questions keep
#     their document and 0 of 20 unrelated ones let one through; at 0.42 it
#     would be 21 of 24 and 0 of 20, but only 0.001 above the highest unrelated
#     score, so the gate stays at 0.45.
# bge-m3 and nomic-embed-text keep the values measured earlier. The model
# name is matched in lower case: Ollama tags and OpenRouter ids differ in
# case, and QWEN3-EMBEDDING:0.6B used to fall into the default branch and
# get the 0.55 gate of a model nothing was measured for.
case "${EMBEDDING_MODEL,,}" in
    *qwen3-embedding*0.6b*)
        WIKI_THRESHOLD=0.45; SESSION_THRESHOLD=0.61
        warn "The relevance margin of qwen3-embedding:0.6b is thin; bge-m3 or qwen3-embedding:8b separate related from unrelated text with a wider margin"
        ;;
    *bge-m3*)               WIKI_THRESHOLD=0.42; SESSION_THRESHOLD=0.42 ;;
    *nomic-embed-text*)
        WIKI_THRESHOLD=0.62; SESSION_THRESHOLD=0.62
        warn "nomic-embed-text cannot tell related from unrelated text outside English; recall will be noisy or empty"
        info "Prefer a multilingual model: ollama pull qwen3-embedding:0.6b (EMBEDDING_DIMS=1024)"
        ;;
    *qwen3-embedding*8b*)   WIKI_THRESHOLD=0.40; SESSION_THRESHOLD=0.40 ;;
    *)
        WIKI_THRESHOLD=0.55; SESSION_THRESHOLD=0.55
        info "No measured relevance thresholds for ${EMBEDDING_MODEL}; using 0.55 (ICARUS_WIKI_SCORE_THRESHOLD, SESSION_SCORE_THRESHOLD in ${ENV_FILE})"
        ;;
esac
set_env "ICARUS_WIKI_SCORE_THRESHOLD" "${WIKI_THRESHOLD}"
set_env "SESSION_SCORE_THRESHOLD" "${SESSION_THRESHOLD}"
add_env "COLLECTION_NAME" "${COLLECTION_NAME}"
add_env "LLM_BACKEND" "${LLM_BACKEND}"
add_env "OLLAMA_BASE_URL" "$(host_reachable "${OLLAMA_BASE_URL}")"
add_env "OLLAMA_MODEL" "${OLLAMA_MODEL}"
add_env "HERMES_AGENT_NAME" "${PROFILE_NAME:-hermes}"
if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
    set_env "QDRANT_URL" "http://qdrant:6333"
    set_env "REDIS_HOST" "redis"
    set_env "REDIS_PORT" "6379"
else
    add_env "QDRANT_URL" "http://127.0.0.1:${QDRANT_HOST_PORT}"
    add_env "REDIS_HOST" "127.0.0.1"
    add_env "REDIS_PORT" "${REDIS_HOST_PORT}"
fi
set_env "QDRANT_API_KEY" "${QDRANT_KEY}"
add_env "WIKI_ROOT" "${VAULT_PATH}/wiki"
add_env "WORKER_WIKI_ROOT" "/wiki"
add_env "REDIS_PASSWORD" "${REDIS_PW}"
add_env "OPENROUTER_API_KEY" "${OPENROUTER_KEY}"

ok "Environment variables added to Hermes .env"

# ──────────────────────────────────────────────────────────────────────────────
# Phase 9: Rulebook Modifications
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 9: Rulebook"

SOUL_FILE="${HERMES_HOME}/SOUL.md"
RULEBOOK="${HERMES_HOME}/rulebook.md"
PROTOCOL_FILE="${REPO_DIR}/modifications/execution-agent-protocol.md"
MARKER="Mandatory Pre-Action Protocol"

if [ ! -f "${PROTOCOL_FILE}" ]; then
    warn "execution-agent-protocol.md not found — skipping modifications"
else
    # Try SOUL.md first — behavioral tests show 3/6 compliance when protocol
    # is in SOUL.md vs 0/6 when it is only in rulebook.md.
    if [ -f "${SOUL_FILE}" ]; then
        if grep -q "${MARKER}" "${SOUL_FILE}" 2>/dev/null; then
            ok "Mandatory Pre-Action Protocol already in SOUL.md"
        else
            echo "" >> "${SOUL_FILE}"
            cat "${PROTOCOL_FILE}" >> "${SOUL_FILE}"
            ok "Mandatory Pre-Action Protocol appended to SOUL.md"
        fi
    elif [ -f "${RULEBOOK}" ]; then
        if grep -q "${MARKER}" "${RULEBOOK}" 2>/dev/null; then
            ok "Rulebook amendments already applied"
        else
            echo "" >> "${RULEBOOK}"
            cat "${PROTOCOL_FILE}" >> "${RULEBOOK}"
            ok "Mandatory Pre-Action Protocol appended to rulebook"
        fi
    else
        warn "Neither SOUL.md nor rulebook.md found"
        info "To install the protocol manually:"
        info "  cat ${PROTOCOL_FILE} >> ${HERMES_HOME}/SOUL.md"
    fi
fi

# ──────────────────────────────────────────────────────────────────────────────
# Phase 10: Gateway
# ──────────────────────────────────────────────────────────────────────────────
banner "Phase 10: Gateway"

if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
    info "Hermes is running in Docker (${HERMES_CONTAINER}) — restart it to pick up changes: docker restart ${HERMES_CONTAINER}"
elif command -v hermes >/dev/null 2>&1; then
    # `hermes gateway restart` on an installation without a gateway *service*
    # starts the gateway in the foreground and never returns, which used to hang
    # this script before it printed its summary. Only a real service is
    # restarted, and even that is bounded.
    if systemctl --user list-unit-files 2>/dev/null | grep -q "^hermes-gateway"; then
        info "Restarting the Hermes gateway service..."
        if timeout 120 hermes gateway restart >/dev/null 2>&1; then
            ok "Gateway restarted"
        else
            warn "Gateway restart failed — run: hermes gateway restart"
        fi
    else
        info "No Hermes gateway service installed — nothing to restart"
        info "Messaging and Hermes cron need it: hermes gateway install"
    fi
else
    warn "'hermes' command not available — install the gateway later with: hermes gateway install"
fi

# ──────────────────────────────────────────────────────────────────────────────
# Summary
# ──────────────────────────────────────────────────────────────────────────────
banner "Summary"

echo "  Passed:  ${PASS}"
echo "  Failed:  ${FAIL}"
echo "  Warnings: ${WARN}"
echo ""

if [ "${FAIL}" -eq 0 ]; then
    echo -e "  ${GREEN}${BOLD}✅ Memory OS installed successfully!${NC}"
    echo ""
    echo "  To verify:"
    if [ "${INSTALL_TYPE:-local}" = "docker" ]; then
        echo "    • docker exec ${HERMES_CONTAINER} hermes plugins list → icarus enabled"
    else
        echo "    • hermes plugins list → icarus enabled"
    fi
    echo "    • docker compose -f docker/docker-compose.yml --env-file ${DOCKER_ENV_FILE} -p ${COMPOSE_PROJECT_NAME} ps → 3 services (redis, qdrant, worker)"
    echo "    • fabric_brief()    → fabric entries (initially empty)"
    echo "    • qdrant_search()   → semantic search (requires populated wiki)"
    echo ""
    echo "  Next step: add .md files to ${VAULT_PATH}/wiki/raw/"
    echo "  and the ingestion pipeline will index them automatically."
    echo ""
else
    echo -e "  ${RED}${BOLD}❌ ${FAIL} error(s) found — review the output above.${NC}"
    exit 1
fi
