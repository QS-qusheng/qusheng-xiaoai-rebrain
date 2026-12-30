#!/bin/sh
# Hardened boot autostart & anti-OTA script for flashed Xiaomi OH2P / LX06 speakers.
# Supports both upstream open-xiaoai (/data/init.sh) and xiaoai-plus (/data/xiaoai-plus/boot.sh) rc.local hooks.
# BusyBox v1.27.2 compatible: uses `mount -o bind` and shell backgrounding (no `nohup`).
# Usage (run on the speaker via SSH):
#   sh speaker_setup.sh "ws://<SERVER_IP_OR_DOMAIN>:4399/ws/<LUNA_WS_TOKEN>"

set -u

SERVER_URL="${1:-}"
if [ -z "$SERVER_URL" ]; then
    echo "Usage: sh $0 \"ws://<SERVER_IP_OR_DOMAIN>:4399/ws/<LUNA_WS_TOKEN>\""
    exit 1
fi

case "$SERVER_URL" in
    ws://*|wss://*) ;;
    *)
        echo "ERROR: SERVER_URL must start with ws:// or wss://"
        exit 1
        ;;
esac

DATA_DIR="/data/open-xiaoai"
SERVER_FILE="$DATA_DIR/server.txt"
CLIENT_BIN="$DATA_DIR/client"
BOOT_DIR="/data/xiaoai-plus"
BOOT_SCRIPT="$BOOT_DIR/boot.sh"
INIT_SCRIPT="/data/init.sh"
OTA_FLAG="$DATA_DIR/ota_disabled.flag"

echo "[1/4] Writing server endpoint to $SERVER_FILE ..."
mkdir -p "$DATA_DIR" "$BOOT_DIR"
umask 077
printf '%s\n' "$SERVER_URL" > "$SERVER_FILE"

echo "[2/4] Locking boot partition to boot0 & checking anti-OTA patch ..."
if command -v fw_env >/dev/null 2>&1; then
    cur_boot="$(fw_env -g boot_part 2>/dev/null || echo unknown)"
    echo "  Current boot_part: $cur_boot"
    if [ "$cur_boot" != "boot0" ]; then
        fw_env -s boot_part boot0 && echo "  Updated boot_part -> boot0" || echo "  WARN: failed to set boot_part=boot0"
    fi
else
    echo "  WARN: fw_env not found; cannot verify boot_part"
fi

if [ -r /bin/ota ] && grep -q "no upgrade" /bin/ota 2>/dev/null; then
    echo "  Anti-OTA patch verified in /bin/ota (upstream 03-ota.patch active)."
else
    echo "  NOTE: /bin/ota is unpatched; runtime bind-mount anti-OTA guard will be enabled on every boot."
fi
date -u +"%Y-%m-%dT%H:%M:%SZ" > "$OTA_FLAG" 2>/dev/null || touch "$OTA_FLAG"

echo "[3/4] Installing dual boot-hook watchdog ($BOOT_SCRIPT + $INIT_SCRIPT) ..."
cat <<'BOOT_EOF' > "$BOOT_SCRIPT"
#!/bin/sh
# Self-healing boot watchdog + runtime anti-OTA guard for OH2P / LX06.
# Invoked automatically by /etc/rc.local (/data/xiaoai-plus/boot.sh or /data/init.sh).

DATA_DIR="/data/open-xiaoai"
SERVER_FILE="$DATA_DIR/server.txt"
CLIENT_BIN="$DATA_DIR/client"
PID_FILE="/tmp/open_xiaoai_watchdog.pid"
LOG_FILE="/tmp/open_xiaoai_client.log"
UPSTREAM_INIT_URL="https://gitee.com/idootop/artifacts/releases/download/open-xiaoai-client/init.sh"

# 1) Runtime Anti-OTA Guard (idempotent BusyBox `mount -o bind` over unpatched /bin/ota & crontab)
if ! grep -q "no upgrade" /bin/ota 2>/dev/null; then
    NO_OTA="/tmp/luna_no_ota.sh"
    cat <<'OTA_EOF' > "$NO_OTA"
#!/bin/sh
logger -t ota "OTA blocked by open-xiaoai-luna boot guard"
exit 0
OTA_EOF
    chmod +x "$NO_OTA"

    if ! mount | grep -q " /bin/ota "; then
        mount -o bind "$NO_OTA" /bin/ota 2>/dev/null || true
    fi
    if [ -e /bin/flash.sh ] && ! mount | grep -q " /bin/flash.sh "; then
        mount -o bind "$NO_OTA" /bin/flash.sh 2>/dev/null || true
    fi
    if [ -f /etc/crontabs/root ] && grep -q "/bin/ota" /etc/crontabs/root 2>/dev/null; then
        if ! mount | grep -q " /etc/crontabs/root "; then
            grep -v "/bin/ota" /etc/crontabs/root > /tmp/luna_crontab_root 2>/dev/null || true
            if [ -s /tmp/luna_crontab_root ]; then
                mount -o bind /tmp/luna_crontab_root /etc/crontabs/root 2>/dev/null || true
                killall -HUP crond 2>/dev/null || /etc/init.d/cron restart 2>/dev/null || true
            fi
        fi
    fi
fi

# 2) Guard against duplicate watchdog instances
if [ -f "$PID_FILE" ]; then
    old_pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    case "$old_pid" in
        ''|*[!0-9]*) ;;
        *)
            if [ -r "/proc/$old_pid/cmdline" ] && tr '\0' ' ' < "/proc/$old_pid/cmdline" 2>/dev/null | grep -q "boot.sh"; then
                exit 0
            fi
            ;;
    esac
fi
echo "$$" > "$PID_FILE"

# Truncate RAM log on boot so tmpfs stays small
: > "$LOG_FILE"
echo "[open-xiaoai] boot watchdog started (pid=$$)" >> "$LOG_FILE"

# 3) Wait up to 60s for default network route after power-on
waited=0
while [ "$waited" -lt 60 ]; do
    if ip route 2>/dev/null | grep -q '^default ' || route -n 2>/dev/null | grep -q '^0\.0\.0\.0'; then
        break
    fi
    sleep 2
    waited=$((waited + 2))
done

# Ensure upstream Rust client binary is present
if [ ! -x "$CLIENT_BIN" ]; then
    echo "[open-xiaoai] client binary missing, attempting upstream init.sh ..." >> "$LOG_FILE"
    curl -sSfL "$UPSTREAM_INIT_URL" | sh >> "$LOG_FILE" 2>&1 || true
    chmod +x "$CLIENT_BIN" 2>/dev/null || true
fi

# 4) Self-healing reconnect loop (never log SERVER_URL / auth token)
while true; do
    if [ ! -r "$SERVER_FILE" ] || [ ! -x "$CLIENT_BIN" ]; then
        echo "[open-xiaoai] missing server.txt or executable client, retrying in 5s ..." >> "$LOG_FILE"
        sleep 5
        continue
    fi
    SERVER_URL="$(head -n 1 "$SERVER_FILE" | tr -d '\r\n')"
    if [ -z "$SERVER_URL" ]; then
        sleep 5
        continue
    fi
    # Keep RAM log bounded (~64 KB)
    if [ -f "$LOG_FILE" ]; then
        log_sz="$(wc -c < "$LOG_FILE" 2>/dev/null || echo 0)"
        if [ "$log_sz" -gt 65536 ]; then
            tail -n 100 "$LOG_FILE" > "${LOG_FILE}.tmp" 2>/dev/null && mv -f "${LOG_FILE}.tmp" "$LOG_FILE"
        fi
    fi
    echo "[open-xiaoai] launching client" >> "$LOG_FILE"
    "$CLIENT_BIN" "$SERVER_URL" >> "$LOG_FILE" 2>&1
    rc=$?
    echo "[open-xiaoai] client exited rc=$rc, restarting in 5s ..." >> "$LOG_FILE"
    sleep 5
done
BOOT_EOF
chmod +x "$BOOT_SCRIPT"

# Delegate /data/init.sh to /data/xiaoai-plus/boot.sh for upstream rc.local compatibility
cat <<'INIT_EOF' > "$INIT_SCRIPT"
#!/bin/sh
exec /bin/sh /data/xiaoai-plus/boot.sh
INIT_EOF
chmod +x "$INIT_SCRIPT"

echo "[4/4] Starting watchdog in background ..."
if [ -f /tmp/open_xiaoai_watchdog.pid ]; then
    wpid="$(cat /tmp/open_xiaoai_watchdog.pid 2>/dev/null || true)"
    case "$wpid" in
        ''|*[!0-9]*) ;;
        *) kill "$wpid" 2>/dev/null || true ;;
    esac
    rm -f /tmp/open_xiaoai_watchdog.pid
fi
killall client 2>/dev/null || true
sleep 1

( /bin/sh "$BOOT_SCRIPT" </dev/null >/dev/null 2>&1 ) &
sleep 3

echo "=== SETUP COMPLETE ==="
echo "Verify commands:"
echo "  fw_env -g boot_part"
echo "  mount | grep -E '/bin/ota|/bin/flash.sh|/etc/crontabs/root'"
echo "  ps | grep -E 'boot\\.sh|client' | grep -v grep"
echo "  tail -n 10 /tmp/open_xiaoai_client.log"
