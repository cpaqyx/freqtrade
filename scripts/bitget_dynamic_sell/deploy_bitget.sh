#!/usr/bin/env bash
# =============================================================================
# BitgetDynamicSell 服务器部署兼容入口（转发到 user_data/bitget_dynamic_sell/deploy.sh）
#
# 完整部署逻辑、参数与环境变量见：
#   user_data/bitget_dynamic_sell/deploy.sh --help
#
# 若 /opt/git/freqtrade 尚未 clone，本脚本会先 clone 仓库再交给 deploy.sh；
# 已 clone 时由 deploy.sh 自行 git fetch/快进、校验、同步数据并启动服务。
#
# 用法：
#   sudo bash deploy_bitget.sh                 # 全量部署并启动/重启全部已配置币种
#   sudo bash deploy_bitget.sh --no-start      # 只部署校验，不启动
#   sudo bash deploy_bitget.sh --dryrun btc    # 前台运行 btc dry-run 冒烟
#   sudo bash deploy_bitget.sh btc eth sol     # 指定币种
#
# 环境变量：APP_DIR（默认 /opt/git/freqtrade）、REPO_URL、BRANCH、COINS、PROXY
# =============================================================================
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/git/freqtrade}"
REPO_URL="${REPO_URL:-https://github.com/cpaqyx/freqtrade.git}"
BRANCH="${BRANCH:-develop}"
export APP_DIR REPO_URL BRANCH

if [ ! -d "$APP_DIR/.git" ]; then
    command -v git >/dev/null 2>&1 || { echo "[ERROR] 未安装 git" >&2; exit 1; }
    mkdir -p "$(dirname "$APP_DIR")"
    git clone -b "$BRANCH" "$REPO_URL" "$APP_DIR"
fi

exec bash "$APP_DIR/user_data/bitget_dynamic_sell/deploy.sh" "$@"
