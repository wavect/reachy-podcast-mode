#!/bin/zsh
set -eu
cd "${0:A:h}"
echo 'Bitte die Conversation App im Dashboard stoppen. Reachy bleibt eingeschaltet.'
read -r '?Weiter mit Enter … '
studio/run.command --install
echo 'Jetzt reachy_podcast_mode im Dashboard starten und das Podcast Studio öffnen.'
