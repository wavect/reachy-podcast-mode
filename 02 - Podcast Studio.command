#!/bin/zsh
set -eu
cd "${0:A:h}"
echo 'Das Terminal bis zum abgeschlossenen Export geöffnet lassen. Mit Ctrl+C beenden.'
exec /usr/bin/caffeinate -i studio/run.command
