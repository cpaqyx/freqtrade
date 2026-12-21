#!/usr/bin/env bash
# =============================================================================
# HTX 动态止损策略（HtxDynamicSell）Linux 一键部署脚本
#
# 用法：把本脚本与 3 份 live 配置（config_htx_dynamic_1d_{btc,eth,sol}_live.json）
#       放到服务器同一目录（例如 /root/htx_deploy/），然后执行：
#
#   bash deploy_htx.sh setup               # 1) 拉代码 + 装环境 + 导入配置 + 设代理 + 鉴权校验 + 同步辅助数据
#   bash deploy_htx.sh dryrun btc          # 2) 跑 dry-run（建议在 tmux 里跑，覆盖一次 00:00~02:00 入场窗口）
#   bash deploy_htx.sh live btc            # 3) 安装 systemd 并启动实盘（先单币 BTC，稳定后再加 eth / sol）
#   bash deploy_htx.sh live eth sol        #    启动其余币种
#   bash deploy_htx.sh status [btc ...]    # 查看状态（不带币种则显示全部）
#   bash deploy_htx.sh stop [btc ...]      # 停止并取消开机自启（注意：不会平掉已开仓位）
#
# 可选环境变量（都带默认值，一般不用改）：
#   APP_DIR=/opt/git/freqtrade                       # 仓库部署路径
#   REPO_URL=https://github.com/cpaqyx/freqtrade.git
#   BRANCH=develop
#   PROXY=""                                         # 服务器直连留空；需要代理：PROXY=http://127.0.0.1:7890；
#                                                    # PROXY=keep 表示保留配置里已有代理设置
#   CONFIG_SRC=<脚本所在目录>                         # 存放 3 份 live 配置的目录
#   DATA_SRC=<脚本所在目录>                           # 若该目录下有 data_htx_live/、data_htx/ 会先导入（可选）
#   WITH_DOWNLOAD=0                                  # =1 时额外全量下载回测 feather（约 3 分钟）
#   PYTHON_BIN=python3                               # 用于创建 .venv 的 Python（需 >= 3.12）
#
# 例：
#   PROXY=http://127.0.0.1:7890 bash deploy_htx.sh setup
#   bash deploy_htx.sh setup && bash deploy_htx.sh live btc
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${APP_DIR:-/opt/git/freqtrade}"
REPO_URL="${REPO_URL:-https://github.com/cpaqyx/freqtrade.git}"
BRANCH="${BRANCH:-develop}"
PROXY="${PROXY:-}"
CONFIG_SRC="${CONFIG_SRC:-$SCRIPT_DIR}"
DATA_SRC="${DATA_SRC:-$SCRIPT_DIR}"
WITH_DOWNLOAD="${WITH_DOWNLOAD:-0}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
STRATEGY_DIR_NAME="htx_dynamic_sell"

COINS_ALL=("btc" "eth" "sol")

info() { printf '\033[32m[INFO]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[WARN]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

if [ "$(id -u)" = "0" ]; then SUDO=""; else SUDO="sudo"; fi

require_repo() {
    [ -d "$APP_DIR/.git" ] || die "未找到仓库 $APP_DIR，请先执行: bash $0 setup"
    [ -f "$APP_DIR/user_data/$STRATEGY_DIR_NAME/HtxDynamicSell.py" ] || die "仓库缺少 HtxDynamicSell.py，请先执行: bash $0 setup"
    [ -x "$APP_DIR/.venv/bin/python" ] || die "未找到虚拟环境 $APP_DIR/.venv，请先执行: bash $0 setup"
}

# -----------------------------------------------------------------------------
# setup：部署环境
# -----------------------------------------------------------------------------
do_setup() {
    info "== 1/7 检查 Python ($PYTHON_BIN) =="
    have "$PYTHON_BIN" || die "未找到 $PYTHON_BIN，请先安装 Python 3.12+"
    "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' \
        || die "需要 Python >= 3.12（当前 $("$PYTHON_BIN" -V 2>&1)）"
    "$PYTHON_BIN" -V

    info "== 2/7 拉取代码（$REPO_URL -> $APP_DIR，分支 $BRANCH）=="
    have git || die "未安装 git"
    if [ ! -d "$APP_DIR/.git" ]; then
        mkdir -p "$(dirname "$APP_DIR")"
        git clone -b "$BRANCH" "$REPO_URL" "$APP_DIR"
    else
        cd "$APP_DIR"
        git fetch origin
        cur="$(git rev-parse --abbrev-ref HEAD)"
        if [ "$cur" != "$BRANCH" ]; then
            warn "当前分支为 $cur，切换到 $BRANCH"
            git checkout "$BRANCH"
        fi
        git pull --ff-only origin "$BRANCH"
    fi
    cd "$APP_DIR"
    info "当前提交: $(git log -1 --oneline)"

    info "== 3/7 导入 live 配置（来自 $CONFIG_SRC）=="
    shopt -s nullglob
    cfgs=("$CONFIG_SRC"/config_htx_dynamic_1d_*_live.json)
    if [ "${#cfgs[@]}" -eq 0 ]; then
        die "未在 $CONFIG_SRC 找到 config_htx_dynamic_1d_*_live.json；请把 3 份 live 配置放到本脚本同目录（或用 CONFIG_SRC= 指定目录）"
    fi
    mkdir -p "$APP_DIR/user_data/$STRATEGY_DIR_NAME"
    for f in "${cfgs[@]}"; do
        cp -f "$f" "$APP_DIR/user_data/$STRATEGY_DIR_NAME/"
        info "已导入 $(basename "$f")"
    done
    found=0
    for c in "${COINS_ALL[@]}"; do
        [ -f "$APP_DIR/user_data/$STRATEGY_DIR_NAME/config_htx_dynamic_1d_${c}_live.json" ] && found=$((found + 1))
    done
    [ "$found" -gt 0 ] || die "导入后仍未找到任何币种的 live 配置"
    info "已就绪的币种配置数量: $found"

    info "== 4/7 安装运行环境（venv + 依赖 + lightgbm）=="
    bash "$APP_DIR/user_data/$STRATEGY_DIR_NAME/install_linux.sh"

    info "== 5/7 收紧权限并设置代理（PROXY='${PROXY}'）=="
    chmod 600 "$APP_DIR"/user_data/$STRATEGY_DIR_NAME/config_htx_dynamic_1d_*_live.json
    if [ "$PROXY" = "keep" ]; then
        info "PROXY=keep，保留配置文件中的代理设置"
    else
        PROXY="$PROXY" "$APP_DIR/.venv/bin/python" - <<'PYEOF'
import glob, json, os
proxy = os.environ.get("PROXY", "").strip()
if proxy.lower() in ("none", "off", "direct"):
    proxy = ""
for p in glob.glob("user_data/htx_dynamic_sell/config_htx_dynamic_1d_*_live.json"):
    d = json.load(open(p, encoding="utf-8"))
    if proxy:
        d["http_proxy"] = d["https_proxy"] = d["ds_update_proxy"] = proxy
        for k in ("ccxt_config", "ccxt_async_config"):
            d["exchange"].setdefault(k, {})
            d["exchange"][k]["httpsProxy"] = proxy
            d["exchange"][k]["wsProxy"] = proxy
    else:
        for k in ("http_proxy", "https_proxy", "ds_update_proxy"):
            d[k] = ""
        for k in ("ccxt_config", "ccxt_async_config"):
            ex = d["exchange"].get(k) or {}
            ex.pop("httpsProxy", None)
            ex.pop("wsProxy", None)
            d["exchange"][k] = ex
    json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("代理已设置:", proxy if proxy else "直连")
PYEOF
        chmod 600 "$APP_DIR"/user_data/$STRATEGY_DIR_NAME/config_htx_dynamic_1d_*_live.json
    fi

    # 可选：导入本机已下载的辅助数据/回测数据
    if [ -d "$DATA_SRC/data_htx_live" ] && [ "$(cd "$DATA_SRC" && pwd)" != "$(cd "$APP_DIR/user_data" && pwd)" ]; then
        info "导入辅助数据 $DATA_SRC/data_htx_live -> $APP_DIR/user_data/data_htx_live"
        mkdir -p "$APP_DIR/user_data/data_htx_live"
        cp -rf "$DATA_SRC/data_htx_live/." "$APP_DIR/user_data/data_htx_live/"
        rm -f "$APP_DIR"/user_data/data_htx_live/*/*.lock || true
    fi
    if [ -d "$DATA_SRC/data_htx" ]; then
        info "导入回测/估算数据 $DATA_SRC/data_htx -> $APP_DIR/user_data/data_htx"
        mkdir -p "$APP_DIR/user_data/data_htx"
        cp -rf "$DATA_SRC/data_htx/." "$APP_DIR/user_data/data_htx/"
    fi

    info "== 6/7 校验策略加载与 HTX 私有接口鉴权 =="
    "$APP_DIR/.venv/bin/python" -m freqtrade list-strategies \
        --strategy-path "$APP_DIR/user_data/$STRATEGY_DIR_NAME" 2>&1 | grep -E "HtxDynamicSell" \
        || die "HtxDynamicSell 策略加载失败"
    "$APP_DIR/.venv/bin/python" - <<'PYEOF'
import json, sys
sys.path.insert(0, ".")
from user_data.htx_dynamic_sell.live_data import _htx_exchange

p = "user_data/htx_dynamic_sell/config_htx_dynamic_1d_btc_live.json"
cfg = json.load(open(p, encoding="utf-8"))
ex = _htx_exchange(cfg.get("ds_update_proxy"))
ex.apiKey, ex.secret = cfg["exchange"]["key"], cfg["exchange"]["secret"]
b = ex.fetch_balance(params={"type": "swap"})
info = b.get("info") or {}
print("fetch_balance:", info.get("code"), info.get("message"))
if str(info.get("code")) != "200":
    print("HTX 鉴权失败，请检查配置中的 key/secret、API 权限与 IP 白名单", file=sys.stderr)
    raise SystemExit(1)
print("USDT total:", b.get("total", {}).get("USDT"), "free:", b.get("free", {}).get("USDT"))
pos = ex.fetch_positions(["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"], params={"type": "swap"})
print("当前持仓数:", len(pos))
PYEOF

    info "== 7/7 同步辅助数据（资金费 / 恐慌贪婪）=="
    proxy_arg="$PROXY"
    if [ "$proxy_arg" = "keep" ]; then proxy_arg=""; fi
    if [ "$proxy_arg" = "" ]; then proxy_arg="none"; fi
    for c in "${COINS_ALL[@]}"; do
        cfg="$APP_DIR/user_data/$STRATEGY_DIR_NAME/config_htx_dynamic_1d_${c}_live.json"
        [ -f "$cfg" ] || continue
        info "更新 $c 辅助数据 ..."
        if [ "$PROXY" = "keep" ]; then
            "$APP_DIR/.venv/bin/python" "$APP_DIR/scripts/htx_dynamic_sell/update_live_data.py" \
                --config "$cfg" --force || warn "$c 辅助数据刷新失败（策略启动后会重试，请检查网络/代理）"
        else
            "$APP_DIR/.venv/bin/python" "$APP_DIR/scripts/htx_dynamic_sell/update_live_data.py" \
                --config "$cfg" --proxy "$proxy_arg" --force || warn "$c 辅助数据刷新失败（策略启动后会重试，请检查网络/代理）"
        fi
    done

    if [ "$WITH_DOWNLOAD" = "1" ]; then
        info "全量下载回测 feather（约 3 分钟）..."
        "$APP_DIR/.venv/bin/python" "$APP_DIR/scripts/htx_dynamic_sell/download_data.py" \
            --coins "$(IFS=,; echo "${COINS_ALL[*]}")" --proxy "$proxy_arg"
    fi

    cat <<EOF

============================================================
部署完成（$(date '+%F %T %Z')）
  仓库:     $APP_DIR  ($(cd "$APP_DIR" && git log -1 --oneline))
  配置:     $APP_DIR/user_data/$STRATEGY_DIR_NAME/config_htx_dynamic_1d_*_live.json (600)
  Python:   $APP_DIR/.venv/bin/python
下一步:
  dry-run（建议 tmux 内运行，覆盖一次 00:00~02:00 入场窗口）:
      tmux new -s htx-dry
      bash $0 dryrun btc
  实盘（systemd，先单币 BTC）:
      bash $0 live btc
  查看状态 / 日志:
      bash $0 status
      tail -f $APP_DIR/logs/htx_btc_live_stdout.log
============================================================
EOF
}

# -----------------------------------------------------------------------------
# 其余动作
# -----------------------------------------------------------------------------
do_dryrun() {
    local coin="${1:-btc}"
    require_repo
    [ -f "$APP_DIR/user_data/$STRATEGY_DIR_NAME/config_htx_dynamic_1d_${coin}_live.json" ] \
        || die "未找到 $coin 的 live 配置"
    info "启动 dry-run（coin=$coin，Ctrl+C 退出；不会下真实订单）"
    cd "$APP_DIR"
    exec env DS_COIN="$coin" bash "$APP_DIR/user_data/$STRATEGY_DIR_NAME/start_dryrun.sh"
}

do_live() {
    [ "$#" -gt 0 ] || die "用法: bash $0 live btc [eth sol]"
    require_repo
    cd "$APP_DIR"
    local unit_dir="/etc/systemd/system"
    for u in freqtrade-htx-dynamic@.service freqtrade-htx-dynamic-data@.service freqtrade-htx-dynamic-data@.timer; do
        src="$APP_DIR/user_data/$STRATEGY_DIR_NAME/systemd/$u"
        [ -f "$src" ] || die "缺少 systemd 模板: $src"
        # 仓库路径与模板默认 /opt/git/freqtrade 不一致时自动替换
        sed "s#/opt/git/freqtrade#${APP_DIR}#g" "$src" | $SUDO tee "$unit_dir/$u" >/dev/null
    done
    $SUDO systemctl daemon-reload
    for coin in "$@"; do
        [ -f "$APP_DIR/user_data/$STRATEGY_DIR_NAME/config_htx_dynamic_1d_${coin}_live.json" ] \
            || die "未找到 $coin 的 live 配置"
    done
    $SUDO bash "$APP_DIR/user_data/$STRATEGY_DIR_NAME/services.sh" start "$@"
    echo
    $SUDO bash "$APP_DIR/user_data/$STRATEGY_DIR_NAME/services.sh" status "$@" || true
    cat <<EOF

日志查看:
  tail -f $APP_DIR/logs/htx_<coin>_live_stdout.log
  journalctl -u freqtrade-htx-dynamic@<coin> -f
注意: 停止进程不会平掉 HTX 已开仓位，需要平仓请在 HTX 手动平仓或调用 forceexit API。
EOF
}

do_services() {
    local action="$1"; shift
    require_repo
    cd "$APP_DIR"
    $SUDO bash "$APP_DIR/user_data/$STRATEGY_DIR_NAME/services.sh" "$action" "$@"
}

usage() {
    awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"
}

main() {
    local action="${1:-setup}"
    shift || true
    case "$action" in
        setup)   do_setup ;;
        dryrun)  do_dryrun "${1:-btc}" ;;
        live)    do_live "$@" ;;
        status)  do_services status "$@" ;;
        stop)    do_services stop "$@" ;;
        restart) do_services restart "$@" ;;
        -h|--help|help) usage ;;
        *) die "未知动作: $action（可用: setup | dryrun | live | status | stop | restart）" ;;
    esac
}

main "$@"
