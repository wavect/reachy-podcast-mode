#!/bin/zsh
set -eu
cd "${0:A:h}/.."
export TMPDIR="${PWD:h}/tmp" PYTHONDONTWRITEBYTECODE=1
mkdir -p "$TMPDIR"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
exec python3 -m studio "$@"
