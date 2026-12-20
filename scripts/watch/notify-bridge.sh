#!/bin/sh
# moto-update-watch notify bridge: durable local log + best-effort relay to a
# bot-notify endpoint over ssh (optional) + local bot-notify if present.
# Env: MOTW_LOG (default ~/.local/state/moto-update-watch/notify.log)
#      MOTW_RELAY_SSH (e.g. "you@relay-host moto-watch-relay"); empty = log only
LOG="${MOTW_LOG:-$HOME/.local/state/moto-update-watch/notify.log}"
mkdir -p "$(dirname "$LOG")"
MSG=""
NEXT=0
for a in "$@"; do
  if [ "$NEXT" = "1" ]; then MSG="$a"; NEXT=0; continue; fi
  case "$a" in --message) NEXT=1 ;; esac
done
[ -n "$MSG" ] || MSG="$*"
printf '%s %s\n' "$(date -Is)" "$MSG" >> "$LOG" 2>/dev/null
if [ -n "$MOTW_RELAY_SSH" ] && [ -n "$MOTW_RELAY_KEY" ]; then
  OUT=$(printf '%s\n' "$MSG" | ssh -i "$MOTW_RELAY_KEY" -o IdentitiesOnly=yes -o BatchMode=yes \
        -o ConnectTimeout=8 $MOTW_RELAY_SSH 2>&1)
  RC=$?
  if [ $RC -eq 0 ]; then printf '%s relayed rc=0\n' "$(date -Is)" >> "$LOG"
  else printf '%s relay FAILED rc=%s: %s\n' "$(date -Is)" "$RC" "$(printf '%s' "$OUT" | tr '\n' ' ' | cut -c1-200)" >> "$LOG"; fi
fi
if command -v bot-notify >/dev/null 2>&1; then bot-notify "$@" >/dev/null 2>&1 || true; fi
exit 0
