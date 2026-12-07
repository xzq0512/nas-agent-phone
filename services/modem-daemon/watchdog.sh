#!/bin/sh
# modem-daemon watchdog: restart when the serial port stays dead (stale /dev/modem bind after USB re-enumeration)
C="${MODEM_CONTAINER:-modem-daemon}"
D="${MODEM_DATA_DIR:-/path/to/nas/Docker/modem-daemon}"
ST="$D/watchdog-state"
mkdir -p "$ST"
N=$(docker logs --since 5m "$C" 2>&1 | grep -c 'cannot open /dev/modem')
H=$(docker logs --since 5m "$C" 2>&1 | grep -c 'serial port lost')
NOW=$(date +%s)
LAST=$(cat "$ST/last-restart" 2>/dev/null || echo 0)
if [ "$((NOW-LAST))" -lt 1800 ]; then exit 0; fi
if [ "$N" -ge 6 ] || [ "$H" -ge 3 ]; then
    logger -t modem-watchdog "restart: errno6=$N portlost=$H" 2>/dev/null
    docker restart "$C" >/dev/null 2>&1 && echo "$NOW" > "$ST/last-restart"
fi
