#!/bin/sh
set -eu

cd "$(dirname "$0")"
if [ "$#" -eq 0 ]; then
    exec docker compose -p yougile-task-bot up -d --force-recreate bot
elif [ "$#" -eq 1 ] && [ "$1" = stop ]; then
    exec docker compose -p yougile-task-bot stop bot
else
    echo "Usage: ./refresh.sh [stop]" >&2
    exit 2
fi
