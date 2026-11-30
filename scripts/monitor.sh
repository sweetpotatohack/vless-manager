#!/bin/bash
# VLESS Manager — heartbeat-монитор для диагностики блокировок.
# Пишет в /var/log/vless-manager-monitor.log: статус сервисов, исходящую скорость,
# и счётчики строк access-логов (если перестали расти — клиенты не достучались = возможный блок).
LOG=/var/log/vless-manager-monitor.log
TS=$(date '+%Y-%m-%d %H:%M:%S')

SVC=""
for s in xray-reality xray-cf hysteria-server vless-panel; do
    SVC="$SVC $s=$(systemctl is-active "$s" 2>/dev/null)"
done

SPEED=$(curl -s -m 15 -o /dev/null -w '%{speed_download}' 'https://speed.cloudflare.com/__down?bytes=500000' 2>/dev/null || echo 0)
RLOG=$(wc -l < /var/log/xray-reality-access.log 2>/dev/null || echo 0)
CLOG=$(wc -l < /var/log/xray-cf-access.log 2>/dev/null || echo 0)

echo "[$TS] svc:$SVC | outbound:${SPEED}B/s | conn(reality=$RLOG cf=$CLOG)" >> "$LOG"

# ротация, если лог > 1 МБ
if [ -f "$LOG" ] && [ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt 1048576 ]; then
    mv "$LOG" "$LOG.1" 2>/dev/null
fi
