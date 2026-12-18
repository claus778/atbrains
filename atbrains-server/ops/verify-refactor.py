#!/usr/bin/env python3
"""atbrains-server 端到端健康与架构自检脚本（适配独立 atbrains-server 结构）。

用法：
  python3 ops/verify-refactor.py               # 仅做离线代码/配置/契约自检
  python3 ops/verify-refactor.py --live        # 额外校验 MariaDB / Redis / 本机 HTTP /v1
"""
from __future__ import annotations

import argparse
import compileall
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

from _boot import load_server

SERVER_ROOT = Path(__file__).resolve().parent.parent
PASS: list[str] = []
FAIL: list[str] = []


def chk(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  — {detail}" if detail else ""))


def http_req(base_url: str, method: str, path: str, body=None, headers=None) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}{path}",
        method=method,
        headers=headers or {},
        data=json.dumps(body).encode("utf-8") if body is not None else None,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return exc.code, {}
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": str(exc)}


def main() -> int:
    ap = argparse.ArgumentParser(description="atbrains-server 架构与运行态验收")
    ap.add_argument("--live", action="store_true", help="检查实时 MariaDB / Redis 与本机 HTTP 服务")
    ap.add_argument("--url", default="http://127.0.0.1:8787", help="HTTP 服务地址（--live 时生效）")
    ap.add_argument("--config-home", default=None, help="配置目录")
    args = ap.parse_args()

    print("=" * 62)
    print("① 编译与包结构")
    ok_compile = compileall.compile_dir(str(SERVER_ROOT / "atbrains_server"), quiet=1)
    chk("编译 atbrains_server", bool(ok_compile))
    AtbrainsStore, resolve_config = load_server()
    from atbrains_server.config import resolve_server_http_config
    from atbrains_server.schema import SCHEMA_VERSION
    from atbrains_server.tokens import TokenStore
    from atbrains_server.util import _memory_type

    chk("schema 目标版本", SCHEMA_VERSION >= 13, f"v{SCHEMA_VERSION}")
    chk(
        "_memory_type 映射",
        _memory_type("builtin-memory") == "profile"
        and _memory_type("fact") == "knowledge"
        and _memory_type("note") == "episodic",
        "profile/knowledge/episodic",
    )
    cfg = resolve_config(args.config_home)
    s = AtbrainsStore(cfg, start_workers=False)
    chk("默认 Redis key 前缀", s._rk("hot", "index") == "brain:hot:index", s._rk("hot", "index"))
    chk("rerank 默认关闭", int(cfg.get("rerank_enabled") or 0) == 0)

    if args.live:
        print("=" * 62)
        print("② 存储与 Schema（实时）")
        ping = s.ping()
        chk("MariaDB 连通", bool(ping.get("mariadb")), str(ping.get("mariadb_error") or "ok"))
        chk("Redis 连通", bool(ping.get("redis")), str(ping.get("redis_error") or "ok"))
        if ping.get("mariadb"):
            ver = s.schema_version()
            chk(f"schema 版本 == v{SCHEMA_VERSION}", ver == SCHEMA_VERSION, f"v{ver}")
            cols = [r["Field"] for r in s._exec("SHOW COLUMNS FROM brain_memories", fetch=True)]
            for c in ("superseded_by", "superseded_at", "memory_type", "agent", "expires_at"):
                chk(f"brain_memories.{c}", c in cols)

        print("=" * 62)
        print("③ HTTP /v1 与控制台鉴权（实时）")
        http_cfg = resolve_server_http_config(args.config_home)
        data_dir = Path(http_cfg["data_dir"])
        st, d = http_req(args.url, "GET", "/v1/health")
        chk("GET /v1/health", st == 200 and bool(d.get("ok")), str(d)[:70])
        st, _ = http_req(args.url, "POST", "/v1/memory/status")
        chk("/v1 无令牌 401", st == 401)
        st, _ = http_req(args.url, "GET", "/v1/admin/overview")
        chk("/v1/admin 无令牌 401", st == 401)
        tok_file = data_dir / ".token"
        if tok_file.is_file():
            ct = tok_file.read_text(encoding="utf-8").strip()
            st, _ = http_req(args.url, "GET", "/v1/admin/overview", headers={"X-Auth-Token": ct})
            chk("GET /v1/admin/overview (X-Auth-Token)", st == 200)
            st, _ = http_req(args.url, "POST", "/v1/memory/status", {}, {"Authorization": f"Bearer {ct}"})
            chk("控制台口令不能冒充 /v1 Bearer", st == 401)
        ts = TokenStore(data_dir / "service-tokens.json")
        srv_tok = ts.load().get("server", "")
        if srv_tok:
            st, _ = http_req(
                args.url, "POST", "/v1/memory/status", {"light": True},
                headers={"Authorization": f"Bearer {srv_tok}", "Content-Type": "application/json"},
            )
            chk("POST /v1/memory/status (server 令牌)", st == 200)

    print("=" * 62)
    print(f"通过 {len(PASS)} 项 · 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
