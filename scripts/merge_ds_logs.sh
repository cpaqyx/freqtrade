#!/usr/bin/env bash
# 合并/清理 10 个实盘策略现存的历史按天日志文件。
# 1) logs/dynamic_sell/：把 ds_<ex>_<coin>_<live|dryrun>.YYYY-MM-DD.log 按日期顺序
#    合并回单文件 ds_<ex>_<coin>_<live|dryrun>.log（历史在前、当前文件在后），
#    成功后删除日归档；此后关键日志只追加到该单文件。
# 2) logs/：把 ds_<ex>_<coin>_{live_stdout,live_stderr,data_update,live_data}.YYYY-MM-DD.log
#    按日期顺序合并到同名 .his.log；当天 ds_...log 保持不动，后续由 rotate_logs_ds.sh
#    每天把当前内容追加到 .his.log 尾部再清空。
set -uo pipefail
export TZ=Asia/Shanghai

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DRY_RUN=0

usage() {
    cat <<'EOF'
用法: merge_ds_logs.sh [选项]

选项:
  --dry-run     只预览，不修改/删除任何文件
  --root DIR    指定项目根目录（默认脚本上级目录）
  -h, --help    显示帮助

处理范围:
  1) logs/dynamic_sell/ds_<ex>_<coin>_<live|dryrun>.YYYY-MM-DD.log
     合并到 ds_<ex>_<coin>_<live|dryrun>.log，并删除已合并的日归档。
  2) logs/ds_<ex>_<coin>_{live_stdout,live_stderr,data_update,live_data}.YYYY-MM-DD.log
     合并到 ds_<ex>_<coin>_{...}.his.log，并删除已合并的日归档；
     当前文件 ds_<ex>_<coin>_{...}.log 不修改。
  仅处理 binance/htx/bitget 与 btc/eth/bnb/sol。
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --root)
            [ $# -ge 2 ] || { echo "[错误] --root 需要目录参数" >&2; exit 2; }
            ROOT="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "[错误] 未知参数: $1" >&2; usage >&2; exit 2 ;;
    esac
done

ROOT="$(cd "$ROOT" 2>/dev/null && pwd)" || { echo "[错误] 根目录不存在" >&2; exit 2; }
LOG_DIR="$ROOT/logs"
DYN_DIR="$LOG_DIR/dynamic_sell"
[ -d "$LOG_DIR" ] || { echo "[错误] 日志目录不存在: $LOG_DIR" >&2; exit 2; }

if [ "$DRY_RUN" -eq 0 ] && command -v flock >/dev/null 2>&1; then
    # 与 rotate_logs_ds.sh 使用同一把锁，避免合并 .his.log 与每日追加互相踩踏
    exec 9>>"$LOG_DIR/.rotate_logs_ds.lock"
    if ! flock -n 9; then
        echo "[错误] 已有日志轮转/合并任务在执行" >&2
        exit 2
    fi
fi

KEY_RE='^(ds_(binance|htx|bitget)_(btc|eth|bnb|sol)_(live|dryrun))\.[0-9]{4}-[0-9]{2}-[0-9]{2}\.log$'
ROOT_RE='^(ds_(binance|htx|bitget)_(btc|eth|bnb|sol)_(live_stdout|live_stderr|data_update|live_data))\.[0-9]{4}-[0-9]{2}-[0-9]{2}\.log$'

key_merged=0
key_archives=0
root_merged=0
root_archives=0
failed=0

append_err=0

process_key_group() {
    local stem="$1"
    shift
    local archives=("$@")
    local target="$DYN_DIR/${stem}.log"
    local n="${#archives[@]}"
    append_err=0
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[预览] 关键日志: ${stem}.log <- ${n} 个日归档 + 当前文件"
        local a
        for a in "${archives[@]}"; do
            echo "        + ${a##*/}"
        done
        key_merged=$((key_merged + 1))
        key_archives=$((key_archives + n))
        return 0
    fi

    local lock="${target}.lock"
    local lfd=""
    exec {lfd}>>"$lock"
    if command -v flock >/dev/null 2>&1; then
        flock -x "$lfd" || true
    fi

    local tmp="$DYN_DIR/.${stem}.merge.tmp.$$"
    local ok=1
    : > "$tmp" || ok=0
    if [ "$ok" -eq 1 ]; then
        local a
        for a in "${archives[@]}"; do
            if ! cat -- "$a" >> "$tmp"; then
                ok=0
                break
            fi
        done
    fi
    if [ "$ok" -eq 1 ] && [ -f "$target" ]; then
        cat -- "$target" >> "$tmp" || ok=0
    fi
    if [ "$ok" -eq 1 ]; then
        if [ -f "$target" ]; then
            chmod --reference="$target" "$tmp" 2>/dev/null || chmod 644 "$tmp" 2>/dev/null || true
        else
            chmod 644 "$tmp" 2>/dev/null || true
        fi
        if ! mv -f -- "$tmp" "$target"; then
            ok=0
        fi
    fi

    if [ "$ok" -eq 1 ]; then
        local removed=0 a
        for a in "${archives[@]}"; do
            if rm -f -- "$a"; then
                removed=$((removed + 1))
            else
                echo "[错误] 删除日归档失败: ${a##*/}" >&2
                append_err=1
            fi
        done
        echo "[合并] 关键日志: ${stem}.log <- ${n} 个日归档 + 当前文件，已删除归档 ${removed} 个"
        key_merged=$((key_merged + 1))
        key_archives=$((key_archives + removed))
    else
        rm -f -- "$tmp"
        echo "[错误] 关键日志合并失败: ${stem}.log" >&2
        append_err=1
    fi

    [ -n "$lfd" ] && exec {lfd}>&-
    return 0
}

process_root_group() {
    local stem="$1"
    shift
    local archives=("$@")
    local target="$LOG_DIR/${stem}.his.log"
    local n="${#archives[@]}"
    append_err=0
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[预览] 普通日志: ${stem}.his.log <- ${n} 个日归档"
        local a
        for a in "${archives[@]}"; do
            echo "        + ${a##*/}"
        done
        root_merged=$((root_merged + 1))
        root_archives=$((root_archives + n))
        return 0
    fi

    local tmp="$LOG_DIR/.${stem}.his.merge.tmp.$$"
    local ok=1
    : > "$tmp" || ok=0
    if [ "$ok" -eq 1 ] && [ -f "$target" ]; then
        cat -- "$target" >> "$tmp" || ok=0
    fi
    if [ "$ok" -eq 1 ]; then
        local a
        for a in "${archives[@]}"; do
            if ! cat -- "$a" >> "$tmp"; then
                ok=0
                break
            fi
        done
    fi
    if [ "$ok" -eq 1 ]; then
        if [ -f "$target" ]; then
            chmod --reference="$target" "$tmp" 2>/dev/null || chmod 644 "$tmp" 2>/dev/null || true
        else
            chmod 644 "$tmp" 2>/dev/null || true
        fi
        if ! mv -f -- "$tmp" "$target"; then
            ok=0
        fi
    fi

    if [ "$ok" -eq 1 ]; then
        local removed=0 a
        for a in "${archives[@]}"; do
            if rm -f -- "$a"; then
                removed=$((removed + 1))
            else
                echo "[错误] 删除日归档失败: ${a##*/}" >&2
                append_err=1
            fi
        done
        echo "[合并] 普通日志: ${stem}.his.log <- ${n} 个日归档，已删除归档 ${removed} 个"
        root_merged=$((root_merged + 1))
        root_archives=$((root_archives + removed))
    else
        rm -f -- "$tmp"
        echo "[错误] 普通日志合并失败: ${stem}.his.log" >&2
        append_err=1
    fi
    return 0
}

shopt -s nullglob

# ---- 1) logs/dynamic_sell 关键日志 ----
if [ -d "$DYN_DIR" ]; then
    declare -A key_groups=()
    key_stems=()
    for f in "$DYN_DIR"/ds_*_live.[0-9]*.log "$DYN_DIR"/ds_*_dryrun.[0-9]*.log; do
        [ -f "$f" ] || continue
        base="${f##*/}"
        if [[ "$base" =~ $KEY_RE ]]; then
            stem="${BASH_REMATCH[1]}"
            if [ -z "${key_groups[$stem]+x}" ]; then
                key_stems+=("$stem")
                key_groups[$stem]="$f"
            else
                key_groups[$stem]+=$'\n'"$f"
            fi
        fi
    done
    for stem in "${key_stems[@]}"; do
        archives=()
        while IFS= read -r line; do
            [ -n "$line" ] && archives+=("$line")
        done <<< "${key_groups[$stem]}"
        if [ "${#archives[@]}" -gt 0 ]; then
            process_key_group "$stem" "${archives[@]}"
            if [ "$append_err" -ne 0 ]; then
                failed=$((failed + 1))
            fi
        fi
    done
    unset key_groups
fi

# ---- 2) logs/ 顶层普通日志 ----
declare -A root_groups=()
root_stems=()
for f in "$LOG_DIR"/ds_*_live_stdout.[0-9]*.log \
         "$LOG_DIR"/ds_*_live_stderr.[0-9]*.log \
         "$LOG_DIR"/ds_*_data_update.[0-9]*.log \
         "$LOG_DIR"/ds_*_live_data.[0-9]*.log; do
    [ -f "$f" ] || continue
    base="${f##*/}"
    if [[ "$base" =~ $ROOT_RE ]]; then
        stem="${BASH_REMATCH[1]}"
        if [ -z "${root_groups[$stem]+x}" ]; then
            root_stems+=("$stem")
            root_groups[$stem]="$f"
        else
            root_groups[$stem]+=$'\n'"$f"
        fi
    fi
done
for stem in "${root_stems[@]}"; do
    archives=()
    while IFS= read -r line; do
        [ -n "$line" ] && archives+=("$line")
    done <<< "${root_groups[$stem]}"
    if [ "${#archives[@]}" -gt 0 ]; then
        process_root_group "$stem" "${archives[@]}"
        if [ "$append_err" -ne 0 ]; then
            failed=$((failed + 1))
        fi
    fi
done
unset root_groups

echo "----"
if [ "$DRY_RUN" -eq 1 ]; then
    echo "预览：关键日志合并 ${key_merged} 组（归档 ${key_archives} 个），普通日志合并 ${root_merged} 组（归档 ${root_archives} 个），失败 ${failed}"
elif [ "$key_merged" -eq 0 ] && [ "$root_merged" -eq 0 ] && [ "$failed" -eq 0 ]; then
    echo "完成：未发现需要合并的日归档文件"
else
    echo "完成：关键日志合并 ${key_merged} 组（归档 ${key_archives} 个），普通日志合并 ${root_merged} 组（归档 ${root_archives} 个），失败 ${failed}"
fi
[ "$failed" -eq 0 ] || exit 1
exit 0
