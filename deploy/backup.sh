#!/bin/sh
# Saves the database to ~/backups and keeps the last 7 days. Run daily by cron:
#   30 21 * * * $HOME/tomato/deploy/backup.sh
set -eu
umask 077
cd "$(dirname "$0")/.."
mkdir -p "$HOME/backups"
file="$HOME/backups/tomato-$(date -u +%F).dump"
docker compose exec -T postgres pg_dump -U tomato -Fc tomato > "$file.part"
mv "$file.part" "$file"
find "$HOME/backups" -name 'tomato-*.dump' -mtime +7 -delete
