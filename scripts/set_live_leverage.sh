#!/usr/bin/env bash
# 一键统一修改 10 个 DynamicSell 实盘策略配置中的杠杆倍数
#
# 覆盖范围（按仓库中实际存在的 live 配置自动发现）：
#   Binance : config_btc_dynamic_1d_live.json（btc_leverage）
#             config_other_dynamic_1d_{eth,bnb,sol}_live.json（ds_leverage）
#   HTX     : htx_dynamic_sell/config_htx_dynamic_1d_{btc,eth,sol}_live.json（ds_leverage）
#   Bitget  : bitget_dynamic_sell/config_bitget_dynamic_1d_{btc,eth,sol}_live.json（ds_leverage）
#
# 说明：
# - 只改配置中的 btc_leverage / ds_leverage 数值，不动其他内容；dry_run 配置不改；
# - 校验杠杆范围 1 ~ 125，支持整数或小数（如 4、4.5），写入时整数统一格式化为 4.0；
# - 幂等：已是目标值时跳过；改完需重启 10 个策略服务才会生效；
# - 已开仓位不会被调整，平仓后新开仓按新杠杆执行。
#
# 用法（服务器 /opt/git/freqtrade 下执行）：
#   bash scripts/set_live_leverage.sh 4
#   bash scripts/set_live_leverage.sh 3.5 --dry-run   # 只预览，不写入
#   bash scripts/set_live_leverage.sh 4 --root /opt/git/freqtrade
#
# 退出码：0=全部成功（或无需修改），1=修改/校验失败，2=参数或环境错误。
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
LEV_ARG=""
DRY_RUN=0

usage() {
    awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"
}

die() { echo "[错误] $*" >&2; exit 2; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --dry-run) DRY_RUN=1; shift ;;
        --root)
            [ "$#" -ge 2 ] || die "--root 需要目录参数"
            ROOT="$2"; shift 2 ;;
        --root=*) ROOT="${1#*=}"; shift ;;
        -*) die "未知参数: $1（--help 查看用法）" ;;
        *)
            [ -z "$LEV_ARG" ] || die "只能指定一个杠杆倍数（已指定 $LEV_ARG，又收到 $1）"
            LEV_ARG="$1"; shift ;;
    esac
done

[ -n "$LEV_ARG" ] || die "缺少杠杆倍数参数，用法: bash scripts/set_live_leverage.sh <倍数>"
ROOT="$(cd "$ROOT" 2>/dev/null && pwd)" || die "仓库目录不存在: $ROOT"

# 校验并格式化目标杠杆：整数/小数，1 <= x <= 125；整数补一位小数（4 -> 4.0）
if ! LEV_FMT="$(LC_ALL=C awk -v L="$LEV_ARG" 'BEGIN {
        if (L !~ /^[0-9]+(\.[0-9]+)?$/) exit 1;
        v = L + 0;
        if (v < 1 || v > 125) exit 2;
        if (v == int(v)) printf "%.1f", v;
        else {
            s = sprintf("%.4f", v);
            sub(/0+$/, "", s);
            sub(/\.$/, "", s);
            if (s !~ /\./) s = s ".0";
            printf "%s", s;
        }
    }')"; then
    die "杠杆倍数无效: $LEV_ARG（需为 1 ~ 125 的数字，如 4 或 3.5）"
fi

# 发现 live 配置：每行格式 绝对路径|字段|标签
ENTRIES=()
add_cfg() {
    local f="$1" field="$2" label="$3"
    [ -f "$f" ] || return 0
    ENTRIES+=("$f|$field|$label")
}

add_cfg "$ROOT/user_data/config_btc_dynamic_1d_live.json" "btc_leverage" "Binance BTC"

shopt -s nullglob
for f in "$ROOT"/user_data/config_other_dynamic_1d_*_live.json; do
    coin="$(basename "$f")"
    coin="${coin#config_other_dynamic_1d_}"
    coin="${coin%_live.json}"
    add_cfg "$f" "ds_leverage" "Binance ${coin^^}"
done
for f in "$ROOT"/user_data/htx_dynamic_sell/config_htx_dynamic_1d_*_live.json; do
    coin="$(basename "$f")"
    coin="${coin#config_htx_dynamic_1d_}"
    coin="${coin%_live.json}"
    add_cfg "$f" "ds_leverage" "HTX ${coin^^}"
done
for f in "$ROOT"/user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_*_live.json; do
    coin="$(basename "$f")"
    coin="${coin#config_bitget_dynamic_1d_}"
    coin="${coin%_live.json}"
    add_cfg "$f" "ds_leverage" "Bitget ${coin^^}"
done
shopt -u nullglob

[ "${#ENTRIES[@]}" -gt 0 ] || die "在 $ROOT 下未找到任何 live 配置文件"

read_value() {
    local file="$1" field="$2"
    sed -n -E "s/.*\"${field}\"[[:space:]]*:[[:space:]]*([0-9]+(\.[0-9]+)?).*/\1/p" "$file" | head -1
}

changed=0
skipped=0
failed=0

for entry in "${ENTRIES[@]}"; do
    IFS='|' read -r file field label <<< "$entry"
    rel="${file#"$ROOT"/}"
    re="\"${field}\"[[:space:]]*:[[:space:]]*[0-9]+(\.[0-9]+)?"

    count="$(grep -c -E "$re" "$file" || true)"
    old="$(read_value "$file" "$field")"

    if [ "$count" -ne 1 ] || [ -z "$old" ]; then
        echo "[失败] $rel: 未找到唯一的 \"$field\" 字段（匹配行数=$count）" >&2
        failed=$((failed + 1))
        continue
    fi

    if LC_ALL=C awk -v A="$old" -v B="$LEV_FMT" 'BEGIN { exit !(A + 0 == B + 0) }'; then
        echo "[跳过] $rel ($label): $field 已是 $old"
        skipped=$((skipped + 1))
        continue
    fi

    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[预览] $rel ($label): $field $old -> $LEV_FMT"
        changed=$((changed + 1))
        continue
    fi

    sed -i -E "s/(\"${field}\"[[:space:]]*:[[:space:]]*)[0-9]+(\.[0-9]+)?/\1${LEV_FMT}/" "$file"
    new="$(read_value "$file" "$field")"
    if ! LC_ALL=C awk -v A="$new" -v B="$LEV_FMT" 'BEGIN { exit !(A + 0 == B + 0) }'; then
        echo "[失败] $rel: 写入后校验不一致（期望 $LEV_FMT，实际 ${new:-空}）" >&2
        failed=$((failed + 1))
        continue
    fi
    echo "[写入] $rel ($label): $field $old -> $new"
    changed=$((changed + 1))
done

total="${#ENTRIES[@]}"
if [ "$DRY_RUN" -eq 1 ]; then
    echo "[预览] 共 $total 个 live 配置：将修改 $changed 个，已符合 $skipped 个，失败 $failed 个（未写入任何文件）"
else
    echo "[完成] 共 $total 个 live 配置：已修改 $changed 个，已符合 $skipped 个，失败 $failed 个"
fi

if [ "$failed" -gt 0 ]; then
    exit 1
fi

if [ "$DRY_RUN" -eq 0 ] && [ "$changed" -gt 0 ]; then
    echo "[提醒] 修改后需重启全部 10 个策略服务才会生效；已开仓位不受影响，平仓后新开仓按新杠杆执行。"
fi
