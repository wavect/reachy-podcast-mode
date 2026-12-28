#!/bin/zsh
set -eu
cd "${0:A:h}"
echo 'Podcast Mode im Dashboard stoppen. Nur diese Zusatz-App wird entfernt.'
read -r '?Weiter mit Enter … '
studio/run.command --remove
