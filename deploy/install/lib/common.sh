#!/bin/bash
# BaluHost Install System - Shared Library
# Provides logging, OS detection, secret generation, and utility functions.

set -euo pipefail

# ─── Colors ──────────────────────────────────────────────────────────
readonly RED='\033[0;31m'
readonly GREEN='\033[0;32m'
readonly YELLOW='\033[1;33m'
readonly BLUE='\033[0;34m'
readonly CYAN='\033[0;36m'
readonly BOLD='\033[1m'
readonly NC='\033[0m' # No Color

# ─── Logging ─────────────────────────────────────────────────────────
log_info()  { echo -e "${GREEN}[INFO]${NC}  $*"; }
log_warn()  { echo -e "${YELLOW}[WARN]${NC}  $*" >&2; }
log_error() { echo -e "${RED}[ERROR]${NC} $*" >&2; }
log_step()  { echo -e "\n${BLUE}${BOLD}── $* ──${NC}"; }

# ─── Checks ──────────────────────────────────────────────────────────

require_root() {
    if [[ $EUID -ne 0 ]]; then
        log_error "This script must be run as root (use sudo)."
        exit 1
    fi
}

detect_debian_version() {
    if [[ ! -f /etc/os-release ]]; then
        log_error "Cannot detect OS: /etc/os-release not found."
        exit 1
    fi
    # shellcheck source=/dev/null
    . /etc/os-release
    if [[ "${ID:-}" != "debian" ]]; then
        log_error "Unsupported OS: ${ID:-unknown}. Only Debian is supported."
        exit 1
    fi
    DEBIAN_VERSION="${VERSION_ID:-}"
    DEBIAN_CODENAME="${VERSION_CODENAME:-}"
    if [[ "$DEBIAN_VERSION" != "12" && "$DEBIAN_VERSION" != "13" ]]; then
        log_warn "Untested Debian version: $DEBIAN_VERSION ($DEBIAN_CODENAME). Tested on 12 (bookworm) and 13 (trixie)."
    fi
    log_info "Detected Debian $DEBIAN_VERSION ($DEBIAN_CODENAME)"
}

# ─── Node.js ─────────────────────────────────────────────────────────

# Lowest Node.js major the frontend build accepts. Must equal "engines.node"
# in client/package.json; backend/tests/test_node_version_floor.py checks this
# together with ci-deploy.sh and the CI images. Debian 12/13 ship only Node
# 18/20, so the installer no longer takes nodejs from Debian.
BALUHOST_MIN_NODE_MAJOR=22

# Returns 0 if `node` on PATH is at least BALUHOST_MIN_NODE_MAJOR. Otherwise
# prints how to install it from NodeSource and returns 1, so callers write
# `require_node_version || exit 1`.
require_node_version() {
    local version major
    version=$(node --version 2>/dev/null) || version=""
    major="${version#v}"
    major="${major%%.*}"
    if [[ "$major" =~ ^[0-9]+$ ]] && (( major >= BALUHOST_MIN_NODE_MAJOR )); then
        log_info "Node.js $version (>= $BALUHOST_MIN_NODE_MAJOR required)"
        return 0
    fi
    log_error "Node.js >= $BALUHOST_MIN_NODE_MAJOR required, found: ${version:-none}."
    log_error "Debian ships an older Node.js. Install Node.js $BALUHOST_MIN_NODE_MAJOR from NodeSource as root, then re-run:"
    {
        echo "    install -d -m 0755 /etc/apt/keyrings"
        echo "    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key -o /etc/apt/keyrings/nodesource.asc"
        echo "    echo 'deb [signed-by=/etc/apt/keyrings/nodesource.asc] https://deb.nodesource.com/node_${BALUHOST_MIN_NODE_MAJOR}.x nodistro main' > /etc/apt/sources.list.d/nodesource.list"
        echo "    apt-get update && apt-get install -y nodejs"
    } >&2
    log_error "Key fingerprint and details: docs/deployment/DEPLOYMENT.en.md, section \"Node.js $BALUHOST_MIN_NODE_MAJOR\"."
    return 1
}

# ─── Secret Generation ───────────────────────────────────────────────

generate_secret() {
    # Generates a 64-character URL-safe random secret
    python3 -c "import secrets; print(secrets.token_urlsafe(48))"
}

generate_fernet_key() {
    # Generates a Fernet key for AES encryption (VPN key encryption)
    python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
}

generate_db_password() {
    # Generates a 32-character alphanumeric password (safe for DB connection strings)
    python3 -c "import secrets, string; print(''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32)))"
}

# ─── User Interaction ────────────────────────────────────────────────

confirm() {
    local prompt="${1:-Continue?}"
    if [[ "${NON_INTERACTIVE:-false}" == "true" ]]; then
        return 0
    fi
    echo -en "${CYAN}${prompt} [y/N]: ${NC}"
    read -r answer
    [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]]
}

prompt_value() {
    local prompt="$1"
    local default="${2:-}"
    local value=""

    if [[ "${NON_INTERACTIVE:-false}" == "true" ]]; then
        echo "$default"
        return
    fi

    if [[ -n "$default" ]]; then
        echo -en "${CYAN}${prompt} [${default}]: ${NC}"
    else
        echo -en "${CYAN}${prompt}: ${NC}"
    fi
    read -r value
    echo "${value:-$default}"
}

prompt_password() {
    local prompt="$1"
    local value=""

    if [[ "${NON_INTERACTIVE:-false}" == "true" ]]; then
        echo ""
        return
    fi

    echo -en "${CYAN}${prompt}: ${NC}"
    read -rs value
    echo  # newline after silent read
    echo "$value"
}

# ─── Template Processing ─────────────────────────────────────────────

process_template() {
    # Replace @@PLACEHOLDER@@ tokens in a template file.
    # Usage: process_template <template_file> <output_file> KEY1=VALUE1 KEY2=VALUE2 ...
    local template="$1"
    local output="$2"
    shift 2

    if [[ ! -f "$template" ]]; then
        log_error "Template not found: $template"
        return 1
    fi

    local content
    content=$(<"$template")

    # patsub_replacement (bash >= 5.2, ON by default — Debian 13 ships 5.2)
    # makes an unquoted '&' in the replacement expand to the matched text, so a
    # value containing one would render "@@KEY@@" back into the output. The
    # result still looks like a valid config file, so it installs silently and
    # only the rule it belongs to stops working (#581). No-op on older bash.
    local _patsub_was_set=""
    shopt -q patsub_replacement 2>/dev/null && _patsub_was_set=1
    shopt -u patsub_replacement 2>/dev/null || true

    for pair in "$@"; do
        local key="${pair%%=*}"
        local val="${pair#*=}"
        content="${content//@@${key}@@/$val}"
    done

    # Restore — this lib is sourced, so the setting belongs to the caller.
    [[ -n "$_patsub_was_set" ]] && shopt -s patsub_replacement 2>/dev/null

    echo "$content" > "$output"
}

root_owned_0644() {
    # Give config files to root, readable by all, writable by root only.
    # Usage: root_owned_0644 <file>...
    #
    # process_template writes with `>`, and `>` keeps the owner and mode of a
    # file that already exists. A config a root process loads must not stay
    # writable by whoever owned it before -- for nginx that turned code
    # execution as the service user into the configuration of a root process
    # (#862). Returns non-zero when either step fails, so a caller under
    # `set -e` stops instead of activating the file as it is.
    chown root:root "$@" && chmod 0644 "$@"
}

install_sudoers_file() {
    # Render a sudoers template to <dest>, set 0440 and validate with visudo.
    # A file that fails any step is removed so a broken rule never stays live.
    # Usage: install_sudoers_file <template> <dest> [KEY=VALUE ...]
    # Returns 0 on success or when the template is absent (warns and skips),
    # 1 when writing, chmod or validation fails.
    #
    # Callers invoke this inside `if`, where errexit is OFF — so every command
    # below guards itself instead of relying on `set -e` (#683).
    local template="$1"
    local dest="$2"
    shift 2

    if [[ ! -f "$template" ]]; then
        log_warn "Sudoers template not found: $template (skipping)"
        return 0
    fi

    if ! process_template "$template" "$dest" "$@"; then
        log_error "Could not write sudoers file: $dest"
        rm -f "$dest"
        return 1
    fi
    if ! chmod 440 "$dest"; then
        log_error "Could not set permissions on $dest"
        rm -f "$dest"
        return 1
    fi
    # Keep visudo's message: the file is deleted below, so it is the only
    # diagnostic the operator gets.
    local check
    if ! check=$(visudo -cf "$dest" 2>&1); then
        log_error "Sudoers syntax check failed! Removing $dest"
        [[ -z "$check" ]] || log_error "visudo: $check"
        rm -f "$dest"
        return 1
    fi
    log_info "Installed sudoers rule: $dest"
}

# ─── Optional steps ──────────────────────────────────────────────────
# Labels of optional steps that failed; filled by run_optional, printed by
# report_optional_failures so a skipped security rule does not hide in the log.
OPTIONAL_FAILURES=()

# Run one optional step. Never fails. The step runs inside an `if`, which
# switches errexit OFF for its whole body — every command in it must guard
# itself with `|| return 1` (#683).
run_optional() {
    local label="$1"
    shift
    if "$@"; then
        return 0
    fi
    log_warn "$label: not installed — the core installation is unaffected."
    OPTIONAL_FAILURES+=("$label")
    return 0
}

report_optional_failures() {
    if [[ ${#OPTIONAL_FAILURES[@]} -eq 0 ]]; then
        return 0
    fi
    local label
    log_warn "These optional steps were NOT installed:"
    for label in "${OPTIONAL_FAILURES[@]}"; do
        log_warn "  - $label"
    done
}

# ─── Idempotency Helpers ─────────────────────────────────────────────

user_exists() {
    id "$1" &>/dev/null
}

group_exists() {
    getent group "$1" &>/dev/null
}

service_exists() {
    systemctl list-unit-files "$1" &>/dev/null 2>&1
}

pg_db_exists() {
    sudo -u postgres psql -lqt 2>/dev/null | cut -d'|' -f1 | grep -qw "$1"
}

pg_user_exists() {
    # :'u' = psql-quoted string literal; prevents a username with special
    # characters from breaking the query or injecting SQL (#219).
    sudo -u postgres psql -v u="$1" -tAc "SELECT 1 FROM pg_roles WHERE rolname = :'u'" 2>/dev/null | grep -q 1
}
