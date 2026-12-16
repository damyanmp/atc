#!/usr/bin/env bash
# atc uninstaller — reverses install.sh, one confirmed step at a time.
#
#   ./uninstall.sh          # asks before each step (data steps default to No)
#   ./uninstall.sh --all    # remove everything without asking
#
# Order matters: keychain secrets are deleted while the venv still exists,
# the checkout goes last. uv itself and ~/.config/python_keyring are left
# alone (other tools may use them).

set -euo pipefail

ALL=0
[[ "${1:-}" == "--all" || "${1:-}" == "-y" ]] && ALL=1

SELF="${BASH_SOURCE[0]:-}"
if [[ -n "$SELF" && -f "$SELF" && -f "$(dirname "$SELF")/src/main.py" ]]; then
    ATC_DIR="$(cd "$(dirname "$SELF")" && pwd)"
else
    ATC_DIR="${ATC_DIR:-$HOME/repos/atc}"
fi
BIN_DIR="${ATC_BIN_DIR:-$HOME/bin}"
CFG_DIR="$(dirname "${ATC_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/atc/config.yaml}")"
CRYPT_DIR="$HOME/.local/share/atc-keyring"

say()  { printf '\033[1;33m==>\033[0m %s\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
skip() { printf '  \033[2m- %s\033[0m\n' "$*"; }

# ask "question" default(y|n)
ask() {
    [[ $ALL == 1 ]] && return 0
    local hint="[y/N]"; [[ "$2" == y ]] && hint="[Y/n]"
    local reply
    read -r -p "  $1 $hint " reply </dev/tty || reply=""
    reply="${reply:-$2}"
    [[ "$reply" =~ ^[Yy] ]]
}

echo "This removes atc from this machine. Checkout: $ATC_DIR"
echo "Tip: run 'atc export' first if you'll want these secrets/config elsewhere."
echo

# ── 1. Symlink ───────────────────────────────────────────────────────────────
say "Command link"
LINK="$BIN_DIR/atc"
if [[ -L "$LINK" && "$(readlink "$LINK")" == "$ATC_DIR/atc" ]]; then
    if ask "Remove $LINK?" y; then rm "$LINK"; ok "removed"; else skip "kept"; fi
elif [[ -e "$LINK" ]]; then
    skip "$LINK doesn't point at this checkout — not touching it"
else
    skip "not linked"
fi

# ── 2. Keychain secrets ──────────────────────────────────────────────────────
say "Keychain secrets (service 'atc')"
if [[ -f "$ATC_DIR/src/config.py" ]] && command -v uv >/dev/null; then
    COUNT="$(cd "$ATC_DIR" && env -u PYTHONPATH uv run --project "$ATC_DIR" --quiet python -c \
        'import sys; sys.path[:0]=["src"]; import config; print(len(config.secrets_list()))' \
        2>/dev/null || echo "?")"
    if [[ "$COUNT" == "0" ]]; then
        skip "none stored"
    elif ask "Delete $COUNT secret(s) + auth PIN from the keychain?" n; then
        (cd "$ATC_DIR" && env -u PYTHONPATH uv run --project "$ATC_DIR" --quiet python - <<'PY'
import sys
from pathlib import Path
sys.path[:0] = ["src"]
import keyring
import config  # switches to the encrypted backend if present

SVC = config.KEYCHAIN_SERVICE
META = ["__index__", "__local_only__", "atc-pin"]

def wipe(kr, keys):
    n = 0
    for k in keys:
        try:
            if kr.get_password(SVC, k) is not None:
                kr.delete_password(SVC, k)
                n += 1
        except Exception:
            pass
    return n

keys = config.secrets_list()
n = wipe(keyring.get_keyring(), keys + META)
print(f"  \033[32m✓\033[0m deleted {n} entries from {type(keyring.get_keyring()).__name__}")

# Copies left in the old plaintext file by `atc secrets migrate-encryption`.
if (Path.home() / ".local/share/python_keyring/keyring_pass.cfg").exists():
    from keyrings.alt.file import PlaintextKeyring
    m = wipe(PlaintextKeyring(), keys + META)
    if m:
        print(f"  \033[32m✓\033[0m deleted {m} leftover entries from the plaintext keyring file")
PY
        )
    else
        skip "kept"
    fi
else
    skip "venv/uv not available — can't reach the keychain (delete service 'atc' by hand)"
fi

# ── 3. Encrypted keyring files ───────────────────────────────────────────────
say "Encrypted keyring (atc-only)"
KEYFILE="$HOME/.config/atc/keyring.key"   # fixed path in config.py, not $ATC_CONFIG-relative
if [[ -d "$CRYPT_DIR" || -f "$KEYFILE" ]]; then
    if ask "Delete $CRYPT_DIR and $KEYFILE?" n; then
        rm -rf "$CRYPT_DIR" "$KEYFILE"; ok "removed"
    else skip "kept"; fi
else
    skip "not present"
fi

# ── 4. Config ────────────────────────────────────────────────────────────────
say "Config ($CFG_DIR)"
if [[ -d "$CFG_DIR" ]]; then
    if ask "Delete $CFG_DIR (config.yaml, guest files, state)?" n; then
        rm -rf "$CFG_DIR"; ok "removed"
    else skip "kept"; fi
else
    skip "not present"
fi

# ── 5. Checkout ──────────────────────────────────────────────────────────────
say "Checkout ($ATC_DIR)"
if [[ -d "$ATC_DIR/.git" ]]; then
    if [[ -n "$(git -C "$ATC_DIR" status --porcelain 2>/dev/null)" ]]; then
        printf '  \033[33m!\033[0m has uncommitted changes\n'
    fi
    if ask "Delete $ATC_DIR (repo + venv)?" n; then
        cd "$HOME" && rm -rf "$ATC_DIR"; ok "removed"
    else skip "kept"; fi
else
    skip "not a git checkout — not touching it"
fi

echo
echo "Done. uv and ~/.config/python_keyring were left in place."
