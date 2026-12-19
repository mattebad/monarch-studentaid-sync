#!/bin/bash
# Unraid "User Scripts" entry for the daily sync, with a notification when a run fails.
# Install as: /boot/config/plugins/user.scripts/scripts/monarch_loan_automation/script
#
# Unraid's own `notify` helper raises a notification in the web UI (and any agents configured under
# Settings -> Notifications, e.g. mobile push/email), so a failed run is no longer silent.

REPO="${REPO:-/mnt/user/appdata/monarch-studentaid-sync}"
PAYMENTS_SINCE="${PAYMENTS_SINCE:-2026-01-01}"   # earliest payment date to sync; adjust for your account history
NOTIFY=/usr/local/emhttp/webGui/scripts/notify

notify_failure() {
  [ -x "$NOTIFY" ] && "$NOTIFY" -e "Student loan sync" -s "Student loan sync FAILED" -d "$1" -i alert
}

cd "$REPO" || { notify_failure "Cannot cd to $REPO; the sync did not run."; exit 1; }

out="$(mktemp)"
trap 'rm -f "$out"' EXIT

# Keep the normal log behaviour (output still goes to the User Scripts log) while capturing this run only.
docker compose run --rm studentaid-monarch-sync sync --config /app/config.yaml --payments-since "$PAYMENTS_SINCE" 2>&1 | tee "$out"
rc=${PIPESTATUS[0]}

if [ "$rc" -ne 0 ]; then
  if grep -q "bootstrap-monarch-oauth" "$out"; then
    msg="Monarch login expired or was revoked. On your PC run scripts/refresh_monarch_oauth_nas.ps1 (about 1 minute)."
  else
    msg="Sync exited with code $rc. See $REPO/data/sync.log and the newest data/debug_bundle_*.zip."
  fi
  notify_failure "$msg"
fi

exit "$rc"
