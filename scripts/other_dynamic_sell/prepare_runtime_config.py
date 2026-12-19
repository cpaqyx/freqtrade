"""按环境变量生成运行时配置（不改动仓库内原始配置），供 Linux/Windows 启动脚本使用。

支持覆盖：
- 代理：--proxy URL（写 http_proxy/https_proxy/ds_update_proxy 与 ccxt 代理；--proxy none 清空）
- --dry-run 1|0 覆盖 dry_run
- --api-port PORT 覆盖 api_server.listen_port
- --listen-ip IP 覆盖 api_server.listen_ip_address
- --db-url URL 覆盖 db_url
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path


def _apply_proxy(cfg: dict, proxy: str | None) -> None:
    if proxy is None:
        return
    val = "" if proxy.lower() in ("none", "off", "") else proxy
    cfg["http_proxy"] = val
    cfg["https_proxy"] = val
    cfg["ds_update_proxy"] = val
    ex = cfg.setdefault("exchange", {})
    for key in ("ccxt_config", "ccxt_async_config"):
        sub = ex.setdefault(key, {})
        if val:
            sub["httpsProxy"] = val
            sub["wsProxy"] = val
        else:
            sub.pop("httpsProxy", None)
            sub.pop("wsProxy", None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--dry-run", dest="dry_run", choices=["0", "1"], default=None)
    ap.add_argument("--api-port", type=int, default=None)
    ap.add_argument("--listen-ip", default=None)
    ap.add_argument("--db-url", default=None)
    args = ap.parse_args()

    cfg = json.loads(Path(args.base).read_text(encoding="utf-8"))
    _apply_proxy(cfg, args.proxy)
    if args.dry_run is not None:
        cfg["dry_run"] = args.dry_run == "1"
    if args.api_port is not None:
        cfg.setdefault("api_server", {})["listen_port"] = args.api_port
    if args.listen_ip:
        cfg.setdefault("api_server", {})["listen_ip_address"] = args.listen_ip
    if args.db_url:
        cfg["db_url"] = args.db_url
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, out)
    try:
        os.chmod(out, 0o600)
    except OSError:
        pass
    print(out)


if __name__ == "__main__":
    main()
