#!/usr/bin/env bash
# Linux 一次性环境安装脚本（在 /opt/git/freqtrade 下执行）
# 需要系统已安装：git、python3.12+、python3-venv、gcc/build-essential（TA-Lib 若需编译）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${APP_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
cd "$ROOT"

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

chmod +x "$ROOT"/user_data/btc_dynamic_sell/*.sh

if [ ! -f "$ROOT/user_data/config_btc_dynamic_1d_live.json" ]; then
    cp "$ROOT/user_data/config_btc_dynamic_1d_live.example.json" \
       "$ROOT/user_data/config_btc_dynamic_1d_live.json"
    chmod 600 "$ROOT/user_data/config_btc_dynamic_1d_live.json"
    echo "[提示] 已生成 user_data/config_btc_dynamic_1d_live.json，请填入 API key/secret 并按需修改代理"
fi
mkdir -p "$ROOT/logs"
echo "安装完成。下一步: 编辑配置后运行 user_data/btc_dynamic_sell/start_dryrun.sh 或 start_live.sh"
