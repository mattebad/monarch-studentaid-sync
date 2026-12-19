#!/bin/bash
# Unraid "User Scripts" entry for the daily sync, with a push/GUI notification when a run fails.
# Install as: /boot/config/plugins/user.scripts/scripts/monarch_loan_automation/script
#
# Unraid's own `notify` helper raises a notification in the web UI (and any agents configured under
# Settings -> Notifications, e.g. mobile push/email), so a failed run is no longer silent.

REPO=/mnt/user/appdata/monarch-studentaid-sync
NOTIFY=/usr/local/emhttp/webGui/scripts/notify

cd "$REPO" || exit 1

docker compose run --rm studentaid-monarch-sync sync --config /app/config.yaml --payments-since 2026-01-01
rc=$?

if [ "$rc" -ne 0 ]; then
  if tail -n 200 data/sync.log 2>/dev/null | grep -q "bootstrap-monarch-oauth"; then
    msg="Monarch login expired or was revoked. On your PC run scripts/refresh_monarch_oauth_nas.ps1 (about 1 minute)."
  else
    msg="Sync exited with code $rc. See $REPO/data/sync.log and the newest data/debug_bundle_*.zip."
  fi
  [ -x "$NOTIFY" ] && "$NOTIFY" -e "Student loan sync" -s "Student loan sync FAILED" -d "$msg" -i alert
fi

exit "$rc"
