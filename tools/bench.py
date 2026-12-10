#!/usr/bin/env python3
"""性能基准：量出每个接口的**服务端处理耗时**。

## 为什么这么测

"性能提升 N 倍"是一句没有口径的话。这份工具把口径钉死：

- **主指标是服务端处理耗时**：把一次 HTTP 请求在服务端真正干的活
  （解析 YAML、构造集群、渲染输出、序列化响应）直接调用一遍来计时。
  理由有三：
    1. 这是代码唯一能控制的部分，跨机器可比；
    2. 网络往返是物理约束，代码改不动，算进来只会掩盖真实优化；
    3. 结果确定，没有网络抖动，不需要取很多次才稳。

- **次指标是 HTTP 端到端耗时**（含网络）：单独列出来，
  用来观察 keep-alive 打开之后真实用户等待的变化。
  本机上网络耗时约 0，线上机器约 12ms 一个 RTT。

每个场景跑 N 次，报 **p50 / p95**（不是平均值——平均值会被抖动带偏）。

## 用法

```bash
python3 tools/bench.py                      # 直接跑，打印表格
python3 tools/bench.py --json before.json   # 存一份基线
python3 tools/bench.py --json after.json    # 优化后再存一份
python3 tools/bench.py --diff before.json after.json   # 对比，输出倍数
python3 tools/bench.py --http --host http://<deploy-host>:5001   # 附带端到端
```

## 场景与真实接口的对应关系

| 场景 | 对应接口 | 服务端做的事 |
|---|---|---|
| `GET /api/level?id=L01` | `/api/level` | 算指纹、查缓存、拿序列化字节 |
| `GET /api/levels` | `/api/levels` | 同上（指纹覆盖全部关卡文件） |
| `GET /api/cluster` | `/api/cluster` | 读集群状态、算每个服务的健康度与影响面 |
| `POST /api/session` | `/api/session` | 搭整个电商集群底座、建会话 |
| `POST /api/action` | `/api/action` | 执行一条 kubectl、渲染输出 |
| `POST /api/action (计分)` | `/api/action` | 执行 11 条断言（通关时的一次性开销） |
| `static /static/app.js` | `/static/app.js` | 查缓存（命中时零读盘零压缩） |
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "web"))

DEFAULT_HOST = os.environ.get("K8S_QUEST_URL") or "http://127.0.0.1:8770"


# ---------------------------------------------------------------------------
# 计时原语
# ---------------------------------------------------------------------------

def measure(name: str, fn: Callable[[], Any], n: int,
            results: Dict[str, Dict[str, Any]]) -> None:
    """跑一个场景，记录 p50 / p95。fn 的返回值会被忽略，只计时。"""
    try:
        fn()  # 预热
    except Exception as exc:
        results[name] = {"error": str(exc)}
        print("  %-30s  SKIP (%s)" % (name, exc))
        return
    times: List[float] = []
    for _ in range(n):
        t0 = time.perf_counter()
        try:
            fn()
        except Exception as exc:
            results[name] = {"error": str(exc)}
            print("  %-30s  ERROR (%s)" % (name, exc))
            return
        times.append((time.perf_counter() - t0) * 1000)
    times.sort()
    p50 = statistics.median(times)
    p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
    results[name] = {
        "p50_ms": round(p50, 4),
        "p95_ms": round(p95, 4),
        "min_ms": round(times[0], 4),
        "samples": len(times),
    }
    print("  %-30s p50=%9.3fms  p95=%9.3fms" % (name, p50, p95))


# ---------------------------------------------------------------------------
# 服务端场景（主指标）
# ---------------------------------------------------------------------------

def collect_server(n: int) -> Dict[str, Any]:
    import engine
    import deep_content
    import cluster_view
    import fakek8s
    import server

    # 缓存层是后加的。为了让**同一份基准脚本**能跑优化前与优化后两个版本
    # （这样前后对比是同口径的），这里按"服务端有没有缓存层"来分支。
    # 判据用服务端自己的接口是否存在——不能用"cache 模块能不能 import"，
    # 因为优化前的工作区里可能残留着新模块，那样会量到错的路径。
    optimized = hasattr(server, "_level_fingerprint")
    try:
        import cache
    except ImportError:  # pragma: no cover - 优化前的版本没有这个模块
        cache = None
    if not optimized:
        cache = None

    results: Dict[str, Dict[str, Any]] = {}
    print("主指标：服务端处理耗时（不含网络）")
    print("每个场景 %d 次\n" % n)

    # ---- 原理页：算指纹 → 查缓存 → 拿字节 ----
    #
    # 这里量的是**服务端实际做的事**（用的是 server 模块里同一套函数，
    # 不是另写一份），指纹没变时只查表，不重新构造内容。
    lv01 = engine.load_level("L01")
    lv19 = engine.load_level("L19")

    def level_case(level: Any):
        def fn() -> None:
            if optimized:
                cache.json_bytes("level:%s" % level.id,
                                 server._level_fingerprint(level),
                                 lambda: deep_content.deep_briefing(level))
            else:
                # 优化前：每次都重新解析关卡、重新构造深度内容
                deep_content.deep_briefing(level)
        return fn

    measure("GET /api/level?id=L01", level_case(lv01), n, results)
    measure("GET /api/level?id=L19", level_case(lv19), n, results)

    # ---- 关卡列表 ----
    def levels_payload() -> None:
        if optimized:
            cache.json_bytes("levels", server._levels_fingerprint(),
                             lambda: {"levels": server._level_list()})
        else:
            json.dumps({"levels": server._level_list()}, ensure_ascii=False)

    measure("GET /api/levels", levels_payload, n, results)

    # ---- 静态资源：查缓存（命中时零读盘零压缩） ----
    static_path = os.path.join(ROOT, "web", "static", "app.js")
    if optimized:
        measure("static /static/app.js",
                lambda: cache.file_entry(static_path), n, results)
    else:
        import gzip
        measure("static /static/app.js",
                lambda: gzip.compress(open(static_path, "rb").read()), n, results)

    # ---- 会话：搭集群 ----
    #
    # 这里直接用 server.GameSession，而不是另写一份等价逻辑：
    # 基准必须量**服务端真正走的那条路**，否则量的是一个影子，
    # 优化了影子而线上没变，就成了自欺欺人。
    sessions: List[Any] = []

    def build_session() -> None:
        # 只量"建会话"本身；清理目录放在计时段之外，
        # 否则 rmtree 的开销会被算进被测项里。
        sessions.append(server.GameSession("L01"))

    measure("POST /api/session", build_session, n, results)

    # 留下一个会话，用来量"执行动作"与"集群总览"
    live = server.GameSession("L01")
    if hasattr(fakek8s, "use_state_dir"):
        fakek8s.use_state_dir(live.state_dir)

    # ---- 执行一条命令 ----
    runner = game_runner()
    cmd = "kubectl get pods -n ecommerce-prod"
    measure("POST /api/action",
            lambda: runner.run(cmd), n, results)

    # ---- 一次计分：11 条断言 ----
    measure("POST /api/action (计分)",
            lambda: engine.execute_checks(lv01, runner=runner.run,
                                          history_lookup=lambda c: []), n, results)

    # ---- 集群总览 ----
    measure("GET /api/cluster",
            lambda: cluster_view.cluster_snapshot(), n, results)

    for sess in sessions + [live]:
        shutil.rmtree(sess.state_dir, ignore_errors=True)
    return {"metric": "server_processing_time", "samples_per_case": n,
            "results": results}


def game_runner():
    import game
    return game.ClusterRunner()


# ---------------------------------------------------------------------------
# HTTP 端到端（次指标）
# ---------------------------------------------------------------------------

def _http_once(url: str, body: Optional[Dict[str, Any]] = None
               ) -> Tuple[float, int]:
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=60) as res:
        payload = res.read()
    return (time.perf_counter() - t0) * 1000, len(payload)


def collect_http(host: str, n: int) -> Dict[str, Any]:
    """端到端耗时（含网络与连接建立）。

    这不是主指标。它回答的是"用户实际等多久"，
    用来观察 keep-alive 与响应缓存对真实等待的改善。
    """
    host = host.rstrip("/")
    results: Dict[str, Dict[str, Any]] = {}
    print("\n次指标：HTTP 端到端耗时（含网络往返）")
    print("目标：%s   每项 %d 次\n" % (host, n))

    def get_case(path: str):
        def fn() -> None:
            _http_once(host + path)
        return fn

    measure("GET /", get_case("/"), n, results)
    measure("GET /static/app.js", get_case("/static/app.js"), n, results)
    measure("GET /api/levels", get_case("/api/levels"), n, results)
    measure("GET /api/level?id=L01", get_case("/api/level?id=L01"), n, results)

    def session_case() -> None:
        _http_once(host + "/api/session", {"level_id": "L01"})

    measure("POST /api/session", session_case, n, results)

    return {"metric": "http_end_to_end", "host": host,
            "samples_per_case": n, "results": results}


# ---------------------------------------------------------------------------
# 对比
# ---------------------------------------------------------------------------

def diff(before_path: str, after_path: str) -> int:
    with open(before_path, "r", encoding="utf-8") as fh:
        before = json.load(fh)
    with open(after_path, "r", encoding="utf-8") as fh:
        after = json.load(fh)

    bres = before.get("results", {})
    ares = after.get("results", {})
    names = list(bres.keys())
    for name in ares:
        if name not in names:
            names.append(name)

    print("=" * 76)
    print("  性能对比（%s）" % (before.get("metric", "?")))
    print("=" * 76)
    print("  %-30s %12s %12s %11s" % ("场景", "优化前", "优化后", "倍数"))
    print("  " + "-" * 70)
    total_b = 0.0
    total_a = 0.0
    counted = 0
    for name in names:
        bv = (bres.get(name) or {}).get("p50_ms")
        av = (ares.get(name) or {}).get("p50_ms")
        if bv is None or av is None:
            print("  %-30s %12s %12s %11s" % (name, _fmt(bv), _fmt(av), "-"))
            continue
        total_b += bv
        total_a += av
        counted += 1
        factor = (bv / av) if av > 0 else float("inf")
        print("  %-30s %10.3fms %10.3fms %10.1fx" % (name, bv, av, factor))
    print("  " + "-" * 70)
    if counted and total_a > 0:
        print("  %-30s %10.3fms %10.3fms %10.1fx" % (
            "合计（%d 项）" % counted, total_b, total_a, total_b / total_a))
    print("=" * 76)
    return 0


def _fmt(value: Optional[float]) -> str:
    return "-" if value is None else "%.3fms" % value


def main() -> int:
    ap = argparse.ArgumentParser(description="k8s-quest 性能基准")
    ap.add_argument("--host", default=DEFAULT_HOST, help="HTTP 目标地址")
    ap.add_argument("--n", type=int, default=15, help="每个场景跑几次")
    ap.add_argument("--json", help="把结果写入这个文件")
    ap.add_argument("--http", action="store_true", help="附带 HTTP 端到端测量")
    ap.add_argument("--diff", nargs=2, metavar=("BEFORE", "AFTER"),
                    help="对比两份结果")
    args = ap.parse_args()

    if args.diff:
        return diff(args.diff[0], args.diff[1])

    data = collect_server(args.n)
    if args.http:
        http_data = collect_http(args.host, args.n)
        for key, value in http_data.items():
            if key == "results":
                data["results"].update(value)
            else:
                data[key] = value
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        print("\n已写入 %s" % args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
