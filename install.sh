#!/bin/sh
# clichess installer for Linux and macOS.
#
#   curl -LsSf https://raw.githubusercontent.com/Helios1919/clichess/main/install.sh | sh
#
# Installs uv if missing, a managed Python if needed, clichess itself, and a
# Stockfish binary into ~/.local/bin. Set CLICHESS_SKIP_ENGINE=1 to skip the
# engine (saves ~80 MB), or CLICHESS_VERSION=<version> to pin a PyPI release.
set -eu

BIN="${HOME}/.local/bin"
SKIP_ENGINE="${CLICHESS_SKIP_ENGINE:-0}"
INDEX="${CLICHESS_INDEX:-}"

say() { printf '\033[36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }
die() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }

need() { command -v "$1" >/dev/null 2>&1 || die "missing $1, install it and retry"; }

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

case "$(uname -s)" in
  Linux) OS=linux ;;
  Darwin) OS=macos ;;
  *) die "unsupported system: $(uname -s) (Windows: use install.ps1)" ;;
esac
case "$(uname -m)" in
  x86_64|amd64) ARCH=x64 ;;
  arm64|aarch64) ARCH=arm64 ;;
  *) die "unsupported cpu: $(uname -m)" ;;
esac

mkdir -p "$BIN"
need curl
need tar

# ── uv ──────────────────────────────────────────────────────────────────────
export PATH="${BIN}:${PATH}"
if ! command -v uv >/dev/null 2>&1; then
  say "installing uv"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="${BIN}:${PATH}"
  command -v uv >/dev/null 2>&1 || die "uv install failed"
fi

# ── python + clichess ───────────────────────────────────────────────────────
say "installing clichess"
uv python install 3.12 >/dev/null 2>&1 || warn "could not fetch a private python, using the system one"

PKG="clichess-cli"
[ -n "${CLICHESS_VERSION:-}" ] && PKG="clichess-cli==${CLICHESS_VERSION}"

pip_args=""
[ -n "$INDEX" ] && pip_args="--index-url $INDEX"
# shellcheck disable=SC2086
uv tool install --force --python 3.12 $pip_args "$PKG" \
  || uv tool install --force $pip_args "$PKG" \
  || die "clichess install failed (a newer PyPI mirror may not have it yet)"
command -v clichess >/dev/null 2>&1 || warn "${BIN} is not on PATH yet - add it to your shell profile"

# ── stockfish ───────────────────────────────────────────────────────────────
if [ "$SKIP_ENGINE" != "1" ]; then
  "$BIN/clichess" --install-engine || warn "engine download failed - run 'clichess --install-engine' later"
else
  say "skipping stockfish (CLICHESS_SKIP_ENGINE=1)"
fi

printf '\n'
say "done. run: clichess"
