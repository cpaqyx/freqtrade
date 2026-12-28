#!/usr/bin/env bash
# 每日把 logs/ 顶层 10 个策略的当天日志追加到同名 .his.log 尾部，然后清空当前文件
# （copytruncate，无需停止/重启服务；当前文件继续由 systemd 写入同一 inode）。
# 处理对象：ds_<exchange>_<coin>_{live_stdout,live_stderr,data_update,live_data}.log
# 追加目标：<原名去掉 .log>.his.log
set -uo pipefail
export TZ=Asia/Shanghai

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DRY_RUN=0

usage() {
    cat <<'EOF'
用法: rotate_logs_ds.sh [选项]

选项:
  --dry-run            只预览，不修改任何文件
  --root DIR           指定项目根目录（默认脚本上级目录）
  -h, --help           显示帮助

处理对象（仅 logs/ 顶层）:
  ds_<exchange>_<coin>_live_stdout.log
  ds_<exchange>_<coin>_live_stderr.log
  ds_<exchange>_<coin>_data_update.log
  ds_<exchange>_<coin>_live_data.log

行为:
  把当前文件内容追加到 <原名去掉 .log>.his.log 尾部，成功后清空当前文件；
  当前文件只保留当天内容，空文件跳过。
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
[ -d "$LOG_DIR" ] || { echo "[错误] 日志目录不存在: $LOG_DIR" >&2; exit 2; }

if [ "$DRY_RUN" -eq 0 ] && command -v flock >/dev/null 2>&1; then
    LOCK_FILE="$LOG_DIR/.rotate_logs_ds.lock"
    exec 9>>"$LOCK_FILE"
    if ! flock -n 9; then
        echo "[跳过] 已有日志轮转任务在执行"
        exit 0
    fi
fi

appended=0
skipped_empty=0
failed=0

shopt -s nullglob
for f in "$LOG_DIR"/ds_*.log; do
    [ -f "$f" ] || continue
    base="${f##*/}"
    case "$base" in
        ds_*_live_stdout.log|ds_*_live_stderr.log|ds_*_data_update.log|ds_*_live_data.log) ;;
        *) continue ;;
    esac
    if [ ! -s "$f" ]; then
        skipped_empty=$((skipped_empty + 1))
        continue
    fi
    stem="${base%.log}"
    target="$LOG_DIR/${stem}.his.log"
    size="$(wc -c < "$f" | tr -d ' ')"
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[预览] ${base} 追加到 ${target##*/} (${size} bytes) 并清空当前文件"
        appended=$((appended + 1))
        continue
    fi

    tmp="$LOG_DIR/.${stem}.append.tmp.$$"
    if ! cp -p -- "$f" "$tmp"; then
        rm -f -- "$tmp"
        echo "[错误] 复制当前日志失败: ${base}" >&2
        failed=$((failed + 1))
        continue
    fi

    created=0
    if [ -f "$target" ]; then
        old_size="$(wc -c < "$target" | tr -d ' ')"
    else
        old_size=0
        created=1
    fi
    if ! cat -- "$tmp" >> "$target"; then
        rm -f -- "$tmp"
        echo "[错误] 追加到 ${target##*/} 失败: ${base}" >&2
        failed=$((failed + 1))
        continue
    fi
    if ! truncate -s 0 -- "$f" 2>/dev/null && ! : > "$f"; then
        if [ "$created" -eq 1 ]; then
            rm -f -- "$target"
        else
            truncate -s "$old_size" -- "$target" 2>/dev/null || true
        fi
        rm -f -- "$tmp"
        echo "[错误] 清空当前日志失败: ${base}" >&2
        failed=$((failed + 1))
        continue
    fi
    rm -f -- "$tmp"
    echo "[追加] ${base} -> ${target##*/} (${size} bytes)，当前文件已清空"
    appended=$((appended + 1))
done

echo "----"
if [ "$DRY_RUN" -eq 1 ]; then
    echo "预览：待追加 ${appended}，空文件跳过 ${skipped_empty}，失败 ${failed}"
else
    echo "完成：已追加 ${appended}，空文件跳过 ${skipped_empty}，失败 ${failed}"
fi
[ "$failed" -eq 0 ] || exit 1
exit 0
