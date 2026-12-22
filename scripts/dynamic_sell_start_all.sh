#!/usr/bin/env bash
# 启动当前全部 DynamicSell 实盘策略（10 个币种策略服务 + 对应每日数据定时器）
#
# 覆盖范围（按仓库中实际存在的 live 配置自动发现，与 check_live_health.sh 一致）：
#   Binance : freqtrade-btc-dynamic.service + freqtrade-btc-data.timer
#             freqtrade-other-dynamic@{eth,bnb,sol}.service + freqtrade-other-dynamic-data@{eth,bnb,sol}.timer
#   HTX     : freqtrade-htx-dynamic@{btc,eth,sol}.service + freqtrade-htx-dynamic-data@{btc,eth,sol}.timer
#   Bitget  : freqtrade-bitget-dynamic@{btc,eth,sol}.service + freqtrade-bitget-dynamic-data@{btc,eth,sol}.timer
#
# 说明：
# - 先确保对应单元开机自启（systemctl enable），再启动数据定时器与策略服务；
# - 启动后等待服务 active，并探测各自本地 API /api/v1/ping（端口读取 live 配置的 api_server.listen_port）；
# - 不会下单/平仓，仅恢复 systemd 进程；启动耗时可能因数据预刷新而较长，默认等待 90 秒。
#
# 用法（服务器 /opt/git/freqtrade 下执行，非 root 会自动 sudo）：
#   bash scripts/dynamic_sell_start_all.sh
#   bash scripts/dynamic_sell_start_all.sh --wait 120   # 单个服务等待就绪秒数（默认 90）
#
# 退出码：0=全部启动成功且 API 可响应，1=有服务未 active 或 API 探测失败，2=参数/环境错误。
set -uo pipefail

ORIG_ARGS=("$@")
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
START_WAIT="${DS_START_WAIT_SECS:-90}"

usage() {
    awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"
}

die() { echo "[错误] $*" >&2; exit 2; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --wait)
            [ "$#" -ge 2 ] || die "--wait 需要秒数"
            START_WAIT="$2"; shift 2 ;;
        --wait=*) START_WAIT="${1#*=}"; shift ;;
        *) die "未知参数: $1（--help 查看用法）" ;;
    esac
done

case "$START_WAIT" in
    ''|*[!0-9]*) die "--wait 必须是非负整数秒" ;;
esac

if [ "$(id -u)" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1; then
        echo "[信息] 启动 systemd 服务需要 root，改用 sudo 重新执行 ..."
        exec sudo env APP_DIR="$ROOT" DS_START_WAIT_SECS="$START_WAIT" bash "$SCRIPT_PATH" "${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}"
    fi
    die "需要 root 权限，请执行: sudo bash $SCRIPT_PATH"
fi

command -v systemctl >/dev/null 2>&1 || die "未找到 systemctl，本脚本仅支持 systemd 环境"
ROOT="$(cd "$ROOT" 2>/dev/null && pwd)" || die "仓库目录不存在: $ROOT"

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="$(command -v python3 || true)"
fi

# ---------- 发现策略单元 ----------
# 每行格式：service|timer|config|label
discover_entries() {
    if [ -f "$ROOT/user_data/config_btc_dynamic_1d_live.json" ]; then
        printf 'freqtrade-btc-dynamic.service|freqtrade-btc-data.timer|%s|Binance BTC (BtcDynamicSell)\n' \
            "$ROOT/user_data/config_btc_dynamic_1d_live.json"
    fi
    local f name coin ex
    shopt -s nullglob
    for f in "$ROOT"/user_data/config_other_dynamic_1d_*_live.json; do
        name="$(basename "$f")"
        coin="${name#config_other_dynamic_1d_}"
        coin="${coin%_live.json}"
        printf 'freqtrade-other-dynamic@%s.service|freqtrade-other-dynamic-data@%s.timer|%s|Binance %s (OtherDynamicSell)\n' \
            "$coin" "$coin" "$f" "${coin^^}"
    done
    local ex_label
    for ex in htx bitget; do
        case "$ex" in
            htx) ex_label="HTX" ;;
            *) ex_label="Bitget" ;;
        esac
        for f in "$ROOT"/user_data/${ex}_dynamic_sell/config_${ex}_dynamic_1d_*_live.json; do
            name="$(basename "$f")"
            coin="${name#config_${ex}_dynamic_1d_}"
            coin="${coin%_live.json}"
            printf 'freqtrade-%s-dynamic@%s.service|freqtrade-%s-dynamic-data@%s.timer|%s|%s %s\n' \
                "$ex" "$coin" "$ex" "$coin" "$f" "$ex_label" "${coin^^}"
        done
    done
    shopt -u nullglob
}

mapfile -t ENTRIES < <(discover_entries)
if [ "${#ENTRIES[@]}" -eq 0 ]; then
    die "未发现任何 DynamicSell live 配置（user_data 下配置是否已就位？）"
fi

declare -a SERVICES=() TIMERS=() CONFIGS=() LABELS=()
for line in "${ENTRIES[@]}"; do
    IFS='|' read -r svc tmr cfg label <<<"$line"
    SERVICES+=("$svc")
    TIMERS+=("$tmr")
    CONFIGS+=("$cfg")
    LABELS+=("$label")
done

api_port_of() {
    local cfg="$1" port=""
    if [ -n "$PY" ] && [ -x "$PY" ] && [ -f "$cfg" ]; then
        port="$("$PY" - "$cfg" <<'PYEOF' 2>/dev/null || true
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    p = (d.get("api_server") or {}).get("listen_port") or 0
    print(int(p) if p else 0)
except Exception:
    print(0)
PYEOF
)"
    fi
    printf '%s' "${port:-0}"
}

api_up() {
    local port="$1"
    [ "$port" -gt 0 ] 2>/dev/null || return 1
    if [ -n "$PY" ] && [ -x "$PY" ]; then
        "$PY" - "$port" <<'PYEOF' >/dev/null 2>&1
import sys, urllib.request
port = int(sys.argv[1])
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(f"http://127.0.0.1:{port}/api/v1/ping", timeout=2) as r:
    raise SystemExit(0 if r.status == 200 else 1)
PYEOF
    else
        return 1
    fi
}

unit_exists() {
    systemctl show -p LoadState --value "$1" 2>/dev/null | grep -qv '^not-found$'
}

unit_active() {
    systemctl is-active --quiet "$1" 2>/dev/null
}

echo "======================================================================"
echo " DynamicSell 全部策略启动"
echo " 时间: $(date '+%Y-%m-%d %H:%M:%S %Z') | 主机: $(hostname)"
echo " 仓库: $ROOT"
echo " 策略数: ${#SERVICES[@]}（含对应数据定时器）"
echo "======================================================================"

systemctl daemon-reload >/dev/null 2>&1 || true

# ---------- 启动 ----------
echo "[1/3] 启用并启动数据定时器与策略服务 ..."
declare -a START_FAIL=()
for i in "${!SERVICES[@]}"; do
    svc="${SERVICES[$i]}"
    tmr="${TIMERS[$i]}"
    label="${LABELS[$i]}"
    if ! unit_exists "$svc"; then
        START_FAIL+=("$label：$svc 未安装（请先按对应 README 安装 systemd 单元）")
        echo "   - [失败] $label：$svc 未安装"
        continue
    fi
    systemctl enable "$svc" >/dev/null 2>&1 || true
    if unit_exists "$tmr"; then
        systemctl enable "$tmr" >/dev/null 2>&1 || true
        systemctl start "$tmr" >/dev/null 2>&1 || echo "   - [警告] 数据定时器启动失败: $tmr"
    fi
    if systemctl start "$svc" 2>&1 | sed 's/^/       /'; then
        echo "   - [已启动] $label：$svc"
    else
        START_FAIL+=("$label：systemctl start 返回失败（$svc）")
        echo "   - [失败] $label：systemctl start 返回失败（$svc）"
    fi
    sleep 1
done

# ---------- 等待 active + API 就绪 ----------
echo "[2/3] 等待服务就绪（最多 ${START_WAIT}s，含启动前数据预刷新）..."
declare -a PORTS=()
for i in "${!SERVICES[@]}"; do
    PORTS+=("$(api_port_of "${CONFIGS[$i]}")")
done

deadline=$(( $(date +%s) + START_WAIT ))
while :; do
    pending=0
    for i in "${!SERVICES[@]}"; do
        svc="${SERVICES[$i]}"
        unit_exists "$svc" || continue
        if ! unit_active "$svc"; then
            pending=1
            break
        fi
        port="${PORTS[$i]}"
        if [ "$port" -gt 0 ] 2>/dev/null && ! api_up "$port"; then
            pending=1
            break
        fi
    done
    [ "$pending" -eq 0 ] && break
    [ "$(date +%s)" -ge "$deadline" ] && break
    sleep 2
done

# ---------- 校验并输出 ----------
echo "[3/3] 启动结果："
declare -a NOT_READY=()
unchecked_ports=0
printf ' %-34s %-10s %-8s %s\n' "STRATEGY" "SERVICE" "PID" "API"
for i in "${!SERVICES[@]}"; do
    svc="${SERVICES[$i]}"
    label="${LABELS[$i]}"
    port="${PORTS[$i]}"
    if ! unit_exists "$svc"; then
        printf ' %-34s %-10s %-8s %s\n' "$label" "missing" "-" "-"
        continue
    fi
    if ! unit_active "$svc"; then
        printf ' %-34s %-10s %-8s %s\n' "$label" "failed" "-" "-"
        NOT_READY+=("$label：服务未处于 active（$svc）")
        continue
    fi
    pid="$(systemctl show -p MainPID --value "$svc" 2>/dev/null || echo '?')"
    if [ "$port" -gt 0 ] 2>/dev/null; then
        if api_up "$port"; then
            printf ' %-34s %-10s %-8s %s\n' "$label" "active" "$pid" "127.0.0.1:${port} ping=ok"
        else
            printf ' %-34s %-10s %-8s %s\n' "$label" "active" "$pid" "127.0.0.1:${port} ping=超时/失败"
            NOT_READY+=("$label：API 127.0.0.1:${port} 未响应（进程可能仍在启动/预刷新数据）")
        fi
    else
        printf ' %-34s %-10s %-8s %s\n' "$label" "active" "$pid" "端口未识别（未探测）"
        unchecked_ports=$((unchecked_ports + 1))
    fi
done

echo "======================================================================"
if [ "${#START_FAIL[@]}" -gt 0 ] || [ "${#NOT_READY[@]}" -gt 0 ]; then
    echo "[未完全就绪]"
    for x in "${START_FAIL[@]}" "${NOT_READY[@]}"; do [ -n "$x" ] && echo "  - $x"; done
    echo "  请查看: sudo bash $ROOT/scripts/check_live_health.sh --no-color"
    echo "  或日志: journalctl -u <unit> -n 50 --no-pager"
    exit 1
fi

if [ "$unchecked_ports" -gt 0 ]; then
    echo "[完成] 全部 ${#SERVICES[@]} 个策略服务已启动；其中 ${unchecked_ports} 个未识别到 API 端口，未做 ping 探测，请检查配置 api_server.listen_port。"
else
    echo "[完成] 全部 ${#SERVICES[@]} 个策略服务已启动，API 均响应正常。"
fi
echo "       建议随后执行健康检查: sudo bash $ROOT/scripts/check_live_health.sh --no-color"
exit 0
