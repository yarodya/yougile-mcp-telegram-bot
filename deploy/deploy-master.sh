#!/bin/bash
# Install as a root-owned file outside the checkout. Read one forced SSH command.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
IFS= read -r command
[[ "$command" =~ ^(check|deploy)\ ([0-9a-f]{40})$ ]] || exit 64
mode=${BASH_REMATCH[1]}
sha=${BASH_REMATCH[2]}
cd "$(cat /etc/yougile-deploy-dir)"
exec 9>/run/lock/yougile-deploy.lock
flock -w 30 9
test -f .env
test -z "$(git status --porcelain)"
git fetch --quiet origin refs/heads/master
test "$(git rev-parse FETCH_HEAD)" = "$sha" || { echo "Stale master SHA"; exit 1; }
compose=(docker compose -p yougile-task-bot)
if [[ "$mode" = check ]]; then
    "${compose[@]}" exec -T bot yougile-bot healthcheck
    echo "Master SHA and running bot verified"
    exit 0
fi
# Require the new deployment workflow, including on the first rollout.
git cat-file -e "$sha:deploy/deploy-master.sh"
if [[ "$(git branch --show-current)" != master ]]; then
    test "$(git rev-parse HEAD)" = "$(cat /etc/yougile-pre-master-sha)"
    git switch master
fi
git merge --ff-only "$sha"
test "$(git rev-parse HEAD)" = "$sha"
"${compose[@]}" build bot
./refresh.sh
"${compose[@]}" up -d --no-recreate --wait --wait-timeout 240 bot
"${compose[@]}" exec -T bot yougile-bot healthcheck
