#!/usr/bin/env bash
# Bitget 版 Linux 一次性环境安装脚本（在 /opt/git/freqtrade 下执行）
# 需要系统已安装：git、python3.12+、python3-venv、gcc/build-essential（TA-Lib 若需编译）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
cd "$ROOT"
COIN="${DS_COIN:-btc}"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    echo "[错误] 未找到 $PYTHON_BIN，请先安装 Python 3.12+" >&2
    exit 1
fi
PY_VER="$("$PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
echo "使用 Python: $PYTHON_BIN ($PY_VER)"
"$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' || {
    echo "[错误] 需要 Python >= 3.12（当前 $PY_VER），请安装 python3.12 / python3.13" >&2
    exit 1
}

if [ ! -x ".venv/bin/python" ]; then
    echo "创建虚拟环境 .venv ..."
    "$PYTHON_BIN" -m venv .venv || {
        echo "[错误] 创建虚拟环境失败，请先安装 python3-venv（如 sudo apt-get install -y python3-venv）" >&2
        exit 1
    }
fi

.venv/bin/python -m pip install --upgrade pip wheel setuptools
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip install -e .
# 策略模型推理依赖 lightgbm（freqtrade 仅把它放在 freqai 可选依赖中，这里显式安装并锁定版本）
.venv/bin/python -m pip install "lightgbm==4.7.0"
if ! .venv/bin/python -c "import lightgbm" 2>/dev/null; then
    echo "[错误] lightgbm 导入失败（Ubuntu 通常缺少 libgomp1，请执行 sudo apt-get install -y libgomp1 后重试）" >&2
    exit 1
fi
.venv/bin/python -c "import lightgbm; print('lightgbm', lightgbm.__version__)"

# 可选：安装 FreqUI（失败不影响策略运行）
.venv/bin/python -m freqtrade install-ui || echo "[警告] FreqUI 安装失败，可稍后手动执行 .venv/bin/python -m freqtrade install-ui"

chmod +x "$ROOT"/user_data/bitget_dynamic_sell/*.sh
mkdir -p "$ROOT/logs"

echo "检查模型目录（随 Git 提交，沿用 qlib 导出模型）："
for c in btc eth sol; do
    if [ "$c" = "btc" ]; then
        reg="$ROOT/user_data/models/btc_dynamic_sell_btc/registry.json"
    else
        reg="$ROOT/user_data/models/other_dynamic_sell_${c}/registry.json"
    fi
    if [ -f "$reg" ]; then
        echo "  - $c: OK ($reg)"
    else
        echo "  - $c: 未找到 registry.json ($reg)"
    fi
done

CFG="$ROOT/user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_${COIN}_live.json"
if [ ! -f "$CFG" ]; then
    echo "[提示] 未找到配置文件 $CFG"
    echo "       配置文件含密钥、不入 Git，请从本机复制（按需选择 btc/eth/sol）："
    echo "       scp user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_btc_live.json <user>@<host>:$ROOT/user_data/bitget_dynamic_sell/"
    echo "       chmod 600 $ROOT/user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_*_live.json"
else
    chmod 600 "$ROOT"/user_data/bitget_dynamic_sell/config_bitget_dynamic_1d_*_live.json 2>/dev/null || true
    echo "配置已就绪: $CFG (权限 600)"
fi

echo "安装完成。下一步:"
echo "  1) 填写 exchange.secret 与 exchange.password（Bitget API Secret 与 Passphrase），config 保持 chmod 600"
echo "  2) dry-run 验证: DS_COIN=btc bash user_data/bitget_dynamic_sell/start_dryrun.sh"
echo "  3) 实盘: DS_COIN=btc bash user_data/bitget_dynamic_sell/start_live.sh（或 systemd 模板 freqtrade-bitget-dynamic@btc.service）"
