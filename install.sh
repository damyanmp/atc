#!/usr/bin/env bash
# atc installer — macOS / Linux.
#
#   curl -fsSL https://raw.githubusercontent.com/damyanmp/atc/main/install.sh | bash
#   # or, from a checkout:
#   ./install.sh
#
# Safe to re-run: every step checks before acting.
# Env overrides: ATC_DIR (default ~/repos/atc), ATC_BIN_DIR (default ~/bin),
# ATC_REPO (default the public GitHub repo), ATC_PYTHON (default 3.12, first
# install only), ATC_NO_PROMPT=1 (skip the final menu).

set -euo pipefail

REPO="${ATC_REPO:-https://github.com/damyanmp/atc.git}"
BIN_DIR="${ATC_BIN_DIR:-$HOME/bin}"

say()  { printf '\033[1;33m==>\033[0m %s\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

# ── 1. Locate or fetch the repo ──────────────────────────────────────────────
# Running from a checkout? Use it. Piped from curl? Clone/update ATC_DIR.
SELF="${BASH_SOURCE[0]:-}"
if [[ -n "$SELF" && -f "$SELF" && -f "$(dirname "$SELF")/src/main.py" ]]; then
    ATC_DIR="$(cd "$(dirname "$SELF")" && pwd)"
    say "Using checkout at $ATC_DIR"
else
    ATC_DIR="${ATC_DIR:-$HOME/repos/atc}"
    command -v git >/dev/null || die "git is required (install it, then re-run)."
    if [[ -d "$ATC_DIR/.git" ]]; then
        say "Updating $ATC_DIR"
        if [[ -n "$(git -C "$ATC_DIR" status --porcelain)" ]]; then
            warn "local changes present — not pulling (run 'atc upgrade' later)"
        else
            git -C "$ATC_DIR" pull --ff-only --quiet
            ok "up to date"
        fi
    elif [[ -e "$ATC_DIR" ]]; then
        die "$ATC_DIR exists but isn't a git checkout. Move it or set ATC_DIR."
    else
        say "Cloning $REPO → $ATC_DIR"
        mkdir -p "$(dirname "$ATC_DIR")"
        git clone --quiet "$REPO" "$ATC_DIR"
        ok "cloned"
    fi
fi

# ── 2. uv ────────────────────────────────────────────────────────────────────
say "Checking uv"
if ! command -v uv >/dev/null; then
    [[ -x "$HOME/.local/bin/uv" ]] || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
    export PATH="$HOME/.local/bin:$PATH"
    command -v uv >/dev/null || die "uv install failed — see https://astral.sh/uv/"
fi
ok "uv $(uv --version | awk '{print $2}')"

say "Installing Python dependencies"
# Pin the interpreter on first sync: with no system Python, uv would grab the
# newest release, which often lacks wheels for msgpack/pyyaml/aiohttp and then
# fails without a C compiler. Later `uv run`s reuse this venv.
PY_ARGS=()
[[ -d "$ATC_DIR/.venv" ]] || PY_ARGS=(--python "${ATC_PYTHON:-3.12}")
uv sync --project "$ATC_DIR" --quiet ${PY_ARGS[@]+"${PY_ARGS[@]}"}  # bash 3.2-safe empty array
ok "venv ready ($("$ATC_DIR/.venv/bin/python" -V))"

# ── 3. Symlink onto PATH ─────────────────────────────────────────────────────
say "Linking atc into $BIN_DIR"
mkdir -p "$BIN_DIR"
LINK="$BIN_DIR/atc"
if [[ -L "$LINK" && "$(readlink "$LINK")" == "$ATC_DIR/atc" ]]; then
    ok "already linked"
elif [[ -e "$LINK" && ! -L "$LINK" ]]; then
    die "$LINK exists and isn't a symlink — remove it and re-run."
else
    ln -sfn "$ATC_DIR/atc" "$LINK"
    ok "$LINK → $ATC_DIR/atc"
fi
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) warn "$BIN_DIR is not on PATH. Add to your shell rc:  export PATH=\"$BIN_DIR:\$PATH\""
       export PATH="$BIN_DIR:$PATH" ;;
esac

# ── 4. Keyring backend (headless Linux only) ─────────────────────────────────
# Without an OS keychain (macOS Keychain, Secret Service, KWallet) keyring falls
# through to keyrings.cryptfile, which prompts for a password on every run.
# Point keyring at the file fallback (so nothing prompts), then create atc's
# AES-256 encrypted store right away so no secret is ever written in plaintext.
say "Checking keyring backend"
RC="${XDG_CONFIG_HOME:-$HOME/.config}/python_keyring/keyringrc.cfg"
BACKEND="$(cd "$ATC_DIR" && uv run --project "$ATC_DIR" --quiet python -c '
import keyring
kr = keyring.get_keyring()
subs = getattr(kr, "backends", None) or [kr]
native = [b for b in subs if type(b).__module__.startswith("keyring.backends.")
          and type(b).__module__ not in ("keyring.backends.fail", "keyring.backends.chainer")]
print("native:" + type(native[0]).__name__ if native else "none")' 2>/dev/null || echo unknown)"
case "$BACKEND" in
    native:*) ok "OS keychain (${BACKEND#native:})" ;;
    none)
        if [[ -f "$RC" ]]; then
            ok "no OS keychain; using existing $RC"
        else
            mkdir -p "$(dirname "$RC")"
            printf '[backend]\ndefault-keyring=keyrings.alt.file.PlaintextKeyring\n' > "$RC"
            ok "no OS keychain — wrote $RC"
        fi
        ENC="$(cd "$ATC_DIR" && env -u PYTHONPATH uv run --project "$ATC_DIR" --quiet python -c \
            'import sys; sys.path[:0] = ["src"]; import config; print(config.encrypted_keyring_init())' \
            2>/dev/null || echo failed)"
        case "$ENC" in
            created) ok "created encrypted keyring (AES-256, key in ~/.config/atc/keyring.key, 0600)" ;;
            exists)  ok "encrypted keyring already set up" ;;
            skipped) warn "plaintext keyring already holds secrets — run 'atc secrets migrate-encryption'" ;;
            *)       warn "couldn't create encrypted keyring — run 'atc secrets migrate-encryption' later" ;;
        esac ;;
    *) warn "couldn't detect keyring backend — see README step 4 if secrets fail" ;;
esac

# ── 5. Next step ─────────────────────────────────────────────────────────────
CFG="${ATC_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/atc/config.yaml}"
echo
if [[ -f "$CFG" ]]; then
    ok "config found at $CFG — you're set. Try: atc get hosts"
    exit 0
fi

if [[ -z "${ATC_NO_PROMPT:-}" ]] && { : </dev/tty; } 2>/dev/null; then
    echo "  1) Fresh setup        (atc init)"
    echo "  2) Import a bundle    (atc import <file>, from 'atc export' on another machine)"
    echo "  3) Later"
    read -r -p "Choose [1]: " choice </dev/tty || choice=3
    case "${choice:-1}" in
        1) exec "$LINK" init </dev/tty ;;
        2) read -r -p "Bundle path: " bundle </dev/tty
           exec "$LINK" import "${bundle/#\~/$HOME}" </dev/tty ;;
    esac
fi
echo "Next: run 'atc init' for a fresh setup, or 'atc import <file>' to bring config from another machine."
