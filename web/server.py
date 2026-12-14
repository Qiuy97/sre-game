"""网页版的后端服务。

用 Python 标准库的 http.server 起服务，零外部依赖——
与命令行版共用同一套引擎与关卡数据，所以两边的判定结果完全一致。

## 会话模型

每个浏览器会话对应一个 GameSession，落在内存里（进程重启即清空，
这是刻意的：这是练习工具，不是账号系统）。
每个会话持有：
  - 一个关卡
  - 一个独立的模拟集群状态目录（lab/state/web-<会话id>/）
  - 当前的步骤指针
  - 已完成的诊断动作历史
  - 用时、提示次数、错误次数

## 判定为什么能用同一套

网页上玩家"点"一个候选动作，后端把它当成执行了那条 kubectl 命令。
之后仍然用 engine.execute_checks 跑一遍断言，
用 engine.compute_score 算分。
诊断类检查靠"命令历史"回看——
这正好对应网页的玩法：玩家查过的东西留在历史里，
修好之后诊断证据消失，但"你查过"这件事还在。

## 一个关键设计：选错不等于失败

选错一个诊断动作，返回的是"当前集群的真实状态"，
而不是"你错了"。玩家看到的是"我查了这个方向，现场就是这样"，
错误方向自己就不成立了——这是排查能力的训练，不是记忆题的训练。
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse, parse_qs

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "web"))

import engine  # noqa: E402
import game  # noqa: E402
import fakek8s  # noqa: E402

import levels_api  # noqa: E402
import cluster_base  # noqa: E402
import cluster_view  # noqa: E402
import deep_content  # noqa: E402
import knowledge_api  # noqa: E402
import case_api  # noqa: E402
import acts  # noqa: E402
import cache  # noqa: E402

STATIC_DIR = os.path.join(ROOT, "web", "static")

SESSIONS: Dict[str, "GameSession"] = {}
SESSION_LOCK = threading.Lock()

# fakek8s 的状态目录是**线程局部**的（见 fakek8s.use_state_dir），
# 每个请求线程各自指向自己那个会话的状态目录。
#
# 之前这里是进程级的 os.environ + 一把全局 CLUSTER_LOCK：
# 两个玩家同时操作时，后一个请求把环境变量指走，
# 前一个请求就读到了别人的集群——只能靠全局锁把所有集群操作串起来，
# 代价是所有玩家排队。
#
# 改成线程局部之后，不同会话的状态天然隔离，
# 全局锁就不需要了：多玩家可以真正并发。
#
# 注意：HTTP/1.1 长连接下，同一个线程会连续处理同一个连接的多个请求，
# 所以状态目录要在**每个请求的开头**重新设置一次，不能只在建连接时设。


class GameSession:
    """一个玩家在一个关卡上的进度。"""

    def __init__(self, level_id: str) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.level_id = level_id
        self.level = engine.load_level(level_id)
        self.state_dir = os.path.join(engine.state_dir_for("web"), self.id)
        self.step_index = 0
        self.history: List[Dict[str, Any]] = []
        self.started_at = time.time()
        # 计分时钟从玩家第一条处置命令起算（审计 A2）：会话在打开简报时创建，
        # 读简报的时间不应计入时间奖励；界面计时器从进入处置页起算，两者对齐。
        self.play_started = False
        self.hints_used: List[int] = []
        self.wrong_choices: List[str] = []
        self.decisions: List[Dict[str, Any]] = []
        self.finished = False
        self.probe = False
        self.outcome: Optional[Dict[str, Any]] = None
        self._reset_cluster()

    # -- 集群状态 ------------------------------------------------------
    def _reset_cluster(self) -> None:
        """按关卡声明重建模拟集群。

        与命令行版用同一套逻辑（game.resolve_manifest_paths + fakek8s.build_cluster），
        保证网页上看到的初始现场和命令行版一模一样。

        为什么不用 game.build_fake_cluster：
        它内部调 engine.reset_state(level.id)，状态会写到**关卡的**目录，
        网页上多个玩家玩同一关会互相覆盖。所以这里自己搭，
        状态写到本会话独占的目录。

        **底座先行**：先铺一整套健康的电商集群（十几个服务），
        再把关卡自己的清单盖上去。这样故障服务是"集群里出问题的那个"，
        而不是"集群里唯一的服务"——这是代入感的地基。

        状态目录通过 fakek8s.use_state_dir 设成**线程局部**，
        所以重建与后续的集群操作都在当前请求线程里指向本会话的目录，
        多个玩家同时玩不会互相污染，也不需要全局锁。
        """
        self._reset_cluster_locked()

    def _reset_cluster_locked(self) -> None:
        """真正地重建集群。"""
        if not fakek8s.is_memory_state(self.state_dir) and os.path.isdir(self.state_dir):
            shutil.rmtree(self.state_dir, ignore_errors=True)
        os.makedirs(self.state_dir, exist_ok=True)

        # 关卡自己定义的服务要从底座里排除。
        # 否则 Deployment 派生的 Pod 名会同名合并，副本数变成两者之和
        # （L11 就因此变成 "2 desired | 2 updated | 3 total"），
        # 而且"ConfigMap 不存在"类故障会因为底座建了同名对象而不成立（L05）。
        skip = cluster_base.level_service_names(self.level)
        manifests = list(cluster_base.base_manifests(skip))
        manifests.extend(cluster_base.base_configmaps(skip))
        paths = game.resolve_manifest_paths(self.level)
        for path in paths:
            manifests.extend(fakek8s.load_manifests_from_paths([path]))

        cluster = fakek8s.build_cluster(
            manifests,
            {"type": "none"} if engine.is_sim_level(self.level) else self.level.fault)
        inline = self.level.raw.get("objects")
        if isinstance(inline, list):
            extra = fakek8s.build_cluster(inline, self.level.fault)
            merged = extra.get("namespaces", {})
            for ns, ns_data in merged.items():
                target = cluster["namespaces"].setdefault(
                    ns, {"namespace": ns, "resources": {}})
                for kind, bucket in (ns_data.get("resources", {}) or {}).items():
                    target.setdefault("resources", {}).setdefault(kind, {}).update(bucket)
            cluster["meta"]["namespaces"] = list(cluster["namespaces"].keys())
        # 只写一次。
        # 之前合并 inline 对象之后又整体写了一遍，
        # 而 _atomic_write_json 带 fsync——同一份集群落盘两次。
        #
        # 内存模式：网页版的状态本来就只活在进程里
        # （"这是练习工具，不是账号系统"，进程重启即清空），
        # 落盘只是白白付出 fsync 的代价。命令行版仍然落盘，
        # 那些 lab/state/L01/ 的文件是要给人看的。
        fakek8s.enable_memory_state(self.state_dir)
        fakek8s.use_state_dir(self.state_dir)
        fakek8s.write_cluster(cluster)
        # 非 k8s 关卡的模拟世界（Linux 主机、数据库实例……）
        # 与集群状态落在同一个会话目录里，所以隔离是同一套机制。
        try:
            import sim.state
            sim.state.reset_world(self.level)
        except Exception:  # pragma: no cover - 世界构建失败不该让关卡打不开
            pass
        self.history = []
        self.step_index = 0
        self.wrong_choices = []
        # 初始现场：预跑第一步观察命令。玩家点开处置页就该看到集群现场
        # （告警附带的第一手观察），「看哪里」注解的是这份输出——
        # 提示跟随现场，而不是预览还没执行的下一步。判定仍全走引擎：
        # 预跑输出进 history，diagnosis 回看与 CLI 版口径一致。
        self.initial_obs = None
        steps = levels_api.build_steps(self.level, self.id)
        if steps and steps[0]["kind"] == "diagnosis":
            cmd = str(steps[0]["command"])
            out = self.run(cmd)
            self.record(cmd, out, str(steps[0]["id"]), True)
            self.initial_obs = {"command": cmd, "output": out,
                                "focus": str(steps[0].get("focus") or ""),
                                "read": str(steps[0].get("read") or ""),
                                "step_id": str(steps[0]["id"])}
            self.step_index = 1

    # -- 执行一个动作 --------------------------------------------------
    def mark_play_start(self) -> None:
        """计分时钟从第一条玩家命令起算，读简报的时间不计入（审计 A2）。"""
        if not self.play_started:
            self.play_started = True
            self.started_at = time.time()

    def run(self, command: str) -> Dict[str, Any]:
        """执行一条 kubectl 命令，返回它的输出。

        这是网页与命令行的唯一交汇点：玩家点一个候选动作，
        这里就当它真的敲了那条命令。
        """
        runner = game.ClusterRunner()
        try:
            fakek8s.use_state_dir(self.state_dir)
            result = runner.run(command)
            stdout = result.stdout or ""
            stderr = result.stderr or ""
            code = result.returncode
        except Exception as exc:  # pragma: no cover - 兜底，别让网页崩掉
            stdout, stderr, code = "", "命令执行出错：%s" % exc, 1
        stdout = self._noise(command, stdout)
        self._evolve()
        return {"command": command, "stdout": stdout, "stderr": stderr, "code": code}

    # -- 活现场：噪声与随时间演化 --------------------------------------
    def _noise(self, command: str, stdout: str) -> str:
        """日志混入无关 INFO：真实现场不是只给你需要的行。"""
        if not stdout or "logs" not in command.split()[:2]:
            return stdout
        noise = [
            "INFO  [scheduling-1] c.s.c.CacheRefresher : refresh tick ok, entries=412",
            "INFO  [http-nio-8080-exec-3] c.s.o.AccessLog : GET /actuator/health 200 2ms",
            "INFO  [scheduling-1] c.s.c.CacheRefresher : refresh tick ok, entries=412",
        ]
        lines = stdout.rstrip("\n").split("\n")
        return "\n".join(lines[:2] + noise + lines[2:]) + "\n"

    def _evolve(self) -> None:
        """现场随时间演化：crashloop 重启数增长、BackOff 事件累积。"""
        import fakek8s as fk
        elapsed = time.time() - self.started_at
        store = fk._memory_store()
        if store is None:
            return
        ns_map = store.get("namespaces") or {}
        changed = False
        # 渲染从 meta.fault 推导 restartCount，演化要改 fault cfg 而非 pod status
        meta_blob = store.get("meta")
        if meta_blob:
            meta = json.loads(meta_blob)
            cfg = meta.get("fault") or {}
            if cfg.get("type") == "crash_loop_backoff":
                base = int(cfg.get("restart_count_base", cfg.get("restart_count", 6)))
                cfg["restart_count_base"] = base
                want = base + int(elapsed // 25)
                if want != cfg.get("restart_count"):
                    cfg["restart_count"] = want
                    meta["fault"] = cfg
                    store["meta"] = json.dumps(meta, ensure_ascii=False)
                    changed = True
        want_restarts = None
        if meta_blob:
            m2 = json.loads(store.get("meta") or "{}")
            c2 = m2.get("fault") or {}
            if c2.get("type") == "crash_loop_backoff":
                want_restarts = int(c2.get("restart_count") or 6)
        for ns, blob in ns_map.items():
            data = json.loads(blob)
            res = data.get("resources") or {}
            ns_changed = False
            backoff_pod = ""
            if want_restarts is not None:
                for pod in (res.get("pods") or {}).values():
                    for cs in ((pod.get("status") or {}).get("containerStatuses") or []):
                        if ((cs.get("state") or {}).get("waiting") or {}).get("reason") == "CrashLoopBackOff":
                            if cs.get("restartCount") != want_restarts:
                                cs["restartCount"] = want_restarts
                                changed = True
                                ns_changed = True
                                backoff_pod = (pod.get("metadata") or {}).get("name") or backoff_pod
            # BackOff 事件只注入真正演化了故障 Pod 的那个命名空间，且点名实际
            # Pod（审计 GK-16：原先硬编码 checkout-service 且每个 ns 都注入）。
            if ns_changed:
                evs = res.setdefault("events", {})
                key = "evolve-backoff-%d" % int(elapsed // 25)
                if key not in evs:
                    evs[key] = {
                        "reason": "BackOff",
                        "message": "Back-off restarting failed container",
                        "type": "Warning",
                        "lastTimestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "involvedObject": {"kind": "Pod", "name": backoff_pod or "checkout-service", "namespace": ns},
                    }
                ns_map[ns] = json.dumps(data, ensure_ascii=False)
        if changed:
            store["namespaces"] = ns_map

    # -- 记录一次观察 --------------------------------------------------
    def record(self, command: str, output: Dict[str, Any], step_id: str,
               correct: bool) -> None:
        self.history.append({
            "command": command,
            "output": output,
            "step_id": step_id,
            "correct": correct,
            "at": time.time() - self.started_at,
        })

    # -- 历史回看（诊断类检查靠它） -------------------------------------
    def history_lookup(self, command: str) -> List[str]:
        """返回历史上执行过的、命令等价的那些**输出文本**。

        engine.execute_checks 在诊断类检查失败时会回看历史，
        这与命令行版的语义一致：玩家查过就算数。

        两个要点：
        1. 返回的是**输出字符串**，不是结果对象——引擎直接拿它做
           match_expectation，传对象会报"not iterable"。
        2. 命令比较要忽略引号写法差异，用 game._same_command，
           否则玩家在网页上点出来的命令与关卡里写的可能差一个引号，
           明明查过却回看不上。
        """
        results: List[str] = []
        for item in self.history:
            if game._same_command(item["command"], command):
                out = item["output"]
                results.append((out.get("stdout", "") or "") + (out.get("stderr", "") or ""))
        return results


def _score_session(session: GameSession) -> Dict[str, Any]:
    """跑一遍判定并算分。"""
    try:
        # engine.execute_checks 要的是一个**可调用对象**（接收命令返回结果），
        # 不是 runner 实例本身。
        runner = game.ClusterRunner()
        fakek8s.use_state_dir(session.state_dir)
        outcomes = engine.execute_checks(
            session.level, runner=runner.run,
            history_lookup=session.history_lookup)
        elapsed = time.time() - session.started_at
        result = engine.compute_score(
            session.level, outcomes,
            {"elapsed_seconds": elapsed,
             "red_herring_triggered": session.wrong_choices[-1] if session.wrong_choices else None})
        breakdown = []
        for key, item in (result.items or {}).items():
            breakdown.append({
                "key": key,
                "label": item.get("label", key),
                "earned": item.get("earned", 0),
                "possible": item.get("possible", 0),
                "note": item.get("note", ""),
                "required": item.get("required", True),
            })
        return {
            "total": result.score,
            "max": result.max_score,
            "solved": result.score >= result.max_score and result.max_score > 0,
            "breakdown": breakdown,
        }
    except Exception as exc:  # pragma: no cover
        return {"total": 0, "max": 100, "solved": False, "breakdown": [],
                "error": str(exc)}


def _level_list() -> List[Dict[str, Any]]:
    """列出所有关卡。

    engine.list_level_files() 返回的是**文件路径**，不是关卡 id，
    所以这里从路径里取文件名（去掉 .yaml）当 id 再加载。
    """
    out = []
    for path in sorted(engine.list_level_files()):
        lid = os.path.splitext(os.path.basename(path))[0]
        try:
            lv = engine.load_level(lid)
        except Exception:
            continue
        out.append(levels_api.level_summary(lv))
    return out


def _levels_fingerprint() -> Tuple[Any, ...]:
    """关卡列表的内容指纹：所有关卡文件的 (路径, mtime, size)。

    有任何一个关卡文件被改动，指纹就变，缓存自动失效。
    """
    parts = []
    for path in sorted(engine.list_level_files()):
        fp = cache.file_fingerprint(path)
        if fp is not None:
            parts.append(fp)
    return tuple(parts)


def _level_fingerprint(level: Any) -> Any:
    """单个关卡的内容指纹：关卡文件 + 它引用的清单文件。

    清单也要算进去——证据层（evidence_blocks）读的是清单内容，
    改了清单，原理页的"现场配置"就该跟着变。
    """
    parts = []
    path = getattr(level, "path", None)
    if path:
        fp = cache.file_fingerprint(path)
        if fp is not None:
            parts.append(fp)
    raw = getattr(level, "raw", {}) or {}
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for entry in (raw.get("lab", {}) or {}).get("manifests", []) or []:
        mpath = entry.get("path") if isinstance(entry, dict) else None
        if not mpath:
            continue
        full = mpath if os.path.isabs(mpath) else os.path.join(root, mpath)
        fp = cache.file_fingerprint(full)
        if fp is not None:
            parts.append(fp)
    return tuple(parts)


def _public_step(step: Dict[str, Any], session: GameSession) -> Dict[str, Any]:
    """给前端的步骤数据——不泄露哪个选项是对的。"""
    return {
        "id": step["id"],
        "kind": step["kind"],
        "title": step["title"],
        "description": step["description"],
        "hint": step.get("hint", ""),
        "focus": step.get("focus", ""),
        "why": step.get("why", ""),
        # 决策步 read 点名参考项（Pick/CostWan/Spent），选择前下发会泄漏答案
        # （审计 GK-18）：非 probe 模式下决策步 read 置空，执行后由 run 响应给。
        "read": step.get("read", "") if (step["kind"] != "decision" or session.probe) else "",
        "knowledge": step.get("knowledge", []),
        "authored": bool(step.get("authored")),
        "choices": [
            {"label": c["label"], "command": c["command"],
             **({"correct": c["correct"]} if session.probe else {})}
            for c in step["choices"]
        ],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "k8s-quest/1.0"

    # HTTP/1.1 打开长连接。
    #
    # BaseHTTPRequestHandler 默认是 HTTP/1.0，每个响应都带 Connection: close，
    # 浏览器于是每个请求都要重新走一次 TCP 握手。线上机器 RTT 12ms，
    # 一次完整的通关要发 15 个请求——光握手就多花 180ms，
    # 比所有服务端计算加起来还多。
    #
    # 用 HTTP/1.1 的前提是**每个响应都有正确的 Content-Length**，
    # 否则客户端会一直等 body 末尾。当前所有响应路径都设了
    # （_send_json / _send_json_bytes / _send_file / 304 分支），
    # 回归脚本 web/regress_web.py 会逐关跑一遍来守住这条。
    protocol_version = "HTTP/1.1"

    # 关掉 Nagle 算法。
    #
    # BaseHTTPRequestHandler 的 wbufsize=0，响应头和响应体是**两次 write**，
    # 也就是两个 TCP 段。开着 Nagle 时第二个段可能要多等一会儿才发出去。
    #
    # 实测说明：这里**不是**瓶颈。线上一次请求的 req→响应头 是 25ms，
    # 而一个 RTT 是 13ms——这 25ms 其实是两个 RTT：
    # 请求过去 13ms，响应回来 13ms。请求/响应本来就要两个来回，
    # 不是白等的。关掉 Nagle 后实测没有变化。
    #
    # 但仍然关掉：HTTP 服务器这么干是标准做法，
    # 避免小包被 Nagle 攒着，在响应体较小或链路拥塞时少一点不确定性。
    disable_nagle_algorithm = True

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("[web] %s\n" % (fmt % args))

    # -- 工具 ----------------------------------------------------------
    def _accepts_gzip(self) -> bool:
        """客户端是否接受 gzip。

        必须先问一句再压：直接发 gzip 而不带 Accept-Encoding 检查，
        有些客户端会直接把压缩字节当明文解析。
        """
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # 关卡列表有十几 KB，gzip 后能小一个量级。
        gz = gzip.compress(body)
        use_gzip = self._accepts_gzip() and len(gz) < len(body)
        if use_gzip:
            body = gz
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json_bytes(self, body: bytes, status: int = 200) -> None:
        """直接发已经序列化好的 JSON 字节。

        给缓存层用：/api/levels 与 /api/level 的内容只跟关卡文件有关，
        指纹没变就复用上次的序列化结果，连 json.dumps 都不再跑。
        """
        gz = gzip.compress(body)
        use_gzip = self._accepts_gzip() and len(gz) < len(body)
        if use_gzip:
            body = gz
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: str, body_only: bool = True) -> None:
        """发静态文件。

        走缓存：原始字节与 gzip 字节各存一份，文件改了自动重算。
        带 ETag，客户端拿着 If-None-Match 来时回 304，**不传响应体**。
        """
        if not os.path.isfile(path):
            self._send_json({"error": "not found"}, 404)
            return
        ctype = "text/html; charset=utf-8"
        if path.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif path.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif path.endswith(".svg"):
            ctype = "image/svg+xml"
        elif path.endswith(".woff2"):
            ctype = "font/woff2"
        try:
            body, gz, etag = cache.file_entry(path)
        except OSError:
            self._send_json({"error": "not found"}, 404)
            return
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        use_gzip = self._accepts_gzip() and len(gz) < len(body)
        payload = gz if use_gzip else body
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("ETag", etag)
        # no-cache 的意思是"每次都要回来问一次，但可以用 304 换 0 字节响应体"。
        # 这样作者改了 CSS/JS 刷新就能看到，同时重复访问不再传一遍 38KB。
        # 字体例外：CSS 里的 url 带内容指纹 query（?v=hash），名字不变内容也不会变，
        # 所以给 immutable 长缓存，二次访问连问都不问（DESIGN.md 字体策略）。
        if os.path.basename(os.path.dirname(path)) == "fonts":
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        elif os.path.basename(path) == "index.html":
            # 入口页绝不缓存：避免旧 tab/bfcache 残留已移除的顶栏装饰
            self.send_header("Cache-Control", "no-store")
        else:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if body_only:
            self.wfile.write(payload)

    def _body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}

    # -- 路由 ----------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        query = parse_qs(parsed.query)
        if route in ("/", "/index.html"):
            self._send_file(os.path.join(STATIC_DIR, "index.html"))
            return
        if route.startswith("/static/"):
            rel = route[len("/static/"):]
            safe = os.path.normpath(os.path.join(STATIC_DIR, rel))
            if not safe.startswith(STATIC_DIR):
                self._send_json({"error": "forbidden"}, 403)
                return
            self._send_file(safe)
            return
        if route == "/api/acts":
            self._send_json({"acts": acts.acts_view()})
            return
        if route == "/api/levels":
            body = cache.json_bytes(
                "levels", _levels_fingerprint(),
                lambda: {"levels": _level_list()})
            self._send_json_bytes(body)
            return
        if route == "/api/level":
            lid = (query.get("id") or [""])[0]
            try:
                lv = engine.load_level(lid)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 404)
                return
            body = cache.json_bytes(
                "level:%s" % lid, _level_fingerprint(lv),
                lambda: deep_content.deep_briefing(lv))
            self._send_json_bytes(body)
            return
        if route == "/api/knowledge":
            body = cache.json_bytes(
                "knowledge", cache.file_fingerprint(knowledge_api.TOPICS_PATH),
                knowledge_api.index_view)
            self._send_json_bytes(body)
            return
        if route == "/api/knowledge/topic":
            tid = (query.get("id") or [""])[0]
            try:
                self._send_json(knowledge_api.topic_detail(tid))
            except KeyError:
                self._send_json({"error": "没有这个知识点：%s" % tid}, 404)
            return
        if route == "/api/knowledge/search":
            kw = (query.get("q") or [""])[0]
            self._send_json({"results": knowledge_api.search(kw)})
            return
        if route == "/api/case/list":
            body = cache.json_bytes(
                "cases", case_api.fingerprint(), case_api.index_view)
            self._send_json_bytes(body)
            return
        if route == "/api/case":
            cid = (query.get("id") or [""])[0]
            detail = case_api.case_detail(cid)
            if detail is None:
                self._send_json({"error": "没有这个案例：%s" % cid}, 404)
                return
            body = cache.json_bytes(
                "case:" + cid, case_api.fingerprint(), lambda: detail)
            self._send_json_bytes(body)
            return
        if route == "/api/cluster":
            sid = (query.get("sid") or [""])[0]
            with SESSION_LOCK:
                session = SESSIONS.get(sid)
            if not session:
                self._send_json({"error": "会话不存在或已过期"}, 404)
                return
            fakek8s.use_state_dir(session.state_dir)
            snap = cluster_view.cluster_snapshot()
            if not snap.get("catalog"):
                # k8s 关卡要带上服务目录（架构面板用）；
                # 非 k8s 关卡的目录已经在模拟世界的快照里了。
                snap["catalog"] = cluster_view.catalog_list()
            self._send_json(snap)
            return
        if route == "/api/session":
            sid = (query.get("sid") or [""])[0]
            with SESSION_LOCK:
                session = SESSIONS.get(sid)
            if not session:
                self._send_json({"error": "会话不存在或已过期"}, 404)
                return
            self._send_json(self._session_state(session))
            return
        self._send_json({"error": "not found"}, 404)

    def do_HEAD(self) -> None:
        """只回响应头，不回响应体。

        有了它，`curl -I` 能直接看到 ETag 与 Content-Length，
        不用为了看响应头先下载一遍整个文件。
        """
        parsed = urlparse(self.path)
        route = parsed.path
        if route in ("/", "/index.html"):
            self._send_file(os.path.join(STATIC_DIR, "index.html"), body_only=False)
            return
        if route.startswith("/static/"):
            rel = route[len("/static/"):]
            safe = os.path.normpath(os.path.join(STATIC_DIR, rel))
            if not safe.startswith(STATIC_DIR):
                self._send_json({"error": "forbidden"}, 403)
                return
            self._send_file(safe, body_only=False)
            return
        self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        body = self._body()

        if route == "/api/session":
            lid = str(body.get("level_id") or "")
            try:
                engine.load_level(lid)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)
                return
            session = GameSession(lid)
            session.probe = bool(body.get("probe"))
            with SESSION_LOCK:
                SESSIONS[session.id] = session
            self._send_json(self._session_state(session))
            return

        if route == "/api/run":
            sid = str(body.get("sid") or "")
            with SESSION_LOCK:
                session = SESSIONS.get(sid)
            if not session:
                self._send_json({"error": "会话不存在或已过期"}, 404)
                return
            command = str(body.get("command") or "").strip()
            if not command:
                self._send_json({"error": "缺少命令"}, 400)
                return
            session.mark_play_start()
            output = session.run(command)
            # 自由输入与候选按钮同一套推进口径（审计 A9）：命中当前步的正确
            # 动作（或决策步任一选择）就推进步骤，否则只作为自由观察记入历史。
            step = self._current_step(session)
            chosen = None
            if step:
                chosen = next((c for c in step["choices"] if c["command"] == command), None)
            advanced = False
            if chosen and (chosen.get("correct") or step["kind"] == "decision"):
                session.record(command, output, step["id"], True)
                if step["kind"] == "decision":
                    session.decisions.append({"step_id": step["id"], "command": command,
                                              "at": time.time() - session.started_at})
                session.step_index += 1
                advanced = True
                if session.step_index >= len(levels_api.build_steps(session.level, session.id)):
                    session.finished = True
            else:
                session.record(command, output, "free", False)
            payload = {"output": output, "state": self._session_state(session),
                       "advanced": advanced}
            if session.finished:
                payload["finished"] = True
                payload["score"] = _score_session(session)
            m = levels_api.reasoning_for_command(session.level, session.id, command,
                                                 upto_index=session.step_index)
            if m:
                if m["read"]:
                    payload["read"] = m["read"]
                    payload["read_step"] = m["step_id"]
                if m.get("focus"):
                    payload["focus"] = m["focus"]
            self._send_json(payload)
            return

        if route == "/api/solve":
            sid = str(body.get("sid") or "")
            with SESSION_LOCK:
                session = SESSIONS.get(sid)
            if not session:
                self._send_json({"error": "会话不存在或已过期"}, 404)
                return
            session.finished = True
            payload = {"finished": True, "score": _score_session(session),
                       "state": self._session_state(session)}
            self._send_json(payload)
            return

        if route == "/api/action":
            sid = str(body.get("sid") or "")
            with SESSION_LOCK:
                session = SESSIONS.get(sid)
            if not session:
                self._send_json({"error": "会话不存在或已过期"}, 404)
                return
            self._handle_action(session, body)
            return

        if route == "/api/case/answer":
            cid = str(body.get("case_id") or "")
            try:
                idx = int(body.get("idx"))
            except (TypeError, ValueError):
                self._send_json({"error": "idx 必须是整数"}, 400)
                return
            res = case_api.answer(cid, idx, str(body.get("choice") or ""))
            if res is None:
                self._send_json({"error": "案例或追问不存在"}, 404)
                return
            self._send_json(res)
            return
        if route == "/api/hint":
            sid = str(body.get("sid") or "")
            with SESSION_LOCK:
                session = SESSIONS.get(sid)
            if not session:
                self._send_json({"error": "会话不存在或已过期"}, 404)
                return
            step = self._current_step(session)
            hint = str(step.get("hint") or "")
            tier = len(session.hints_used) + 1
            if tier not in session.hints_used:
                session.hints_used.append(tier)
            self._send_json({"hint": hint or "这一关没有更多提示了。",
                             "tier": tier, "hints_used": session.hints_used})
            return

        if route == "/api/reset":
            sid = str(body.get("sid") or "")
            with SESSION_LOCK:
                session = SESSIONS.get(sid)
            if not session:
                self._send_json({"error": "会话不存在或已过期"}, 404)
                return
            session._reset_cluster()
            self._send_json(self._session_state(session))
            return

        self._send_json({"error": "not found"}, 404)

    # -- 动作处理 ------------------------------------------------------
    def _current_step(self, session: GameSession) -> Dict[str, Any]:
        steps = levels_api.build_steps(session.level, session.id)
        if session.step_index >= len(steps):
            return {}
        return steps[session.step_index]

    def _handle_action(self, session: GameSession, body: Dict[str, Any]) -> None:
        step = self._current_step(session)
        if not step:
            self._send_json(self._session_state(session))
            return
        command = str(body.get("command") or "")
        if not command:
            self._send_json({"error": "缺少命令"}, 400)
            return
        chosen = None
        for c in step["choices"]:
            if c["command"] == command:
                chosen = c
                break
        if chosen is None:
            self._send_json({"error": "这个动作不在当前步骤的候选项里"}, 400)
            return

        session.mark_play_start()
        output = session.run(command)
        session.record(command, output, step["id"], bool(chosen.get("correct")))

        # 决策步（设计/混沌/机制关）：任何选择都推进，权衡不是误判。
        # 不进 wrong_choices（它喂 no_red_herring 与星级），评分只看终态 rubric。
        if step["kind"] == "decision":
            session.decisions.append({"step_id": step["id"], "command": command,
                                      "at": time.time() - session.started_at})
            session.step_index += 1
            steps = levels_api.build_steps(session.level, session.id)
            payload: Dict[str, Any] = {
                "output": output,
                "correct": bool(chosen.get("correct")),
                "step_id": step["id"],
                "kind": "decision",
                "message": "决策已记录。没有唯一正确解，终态按原则验收。",
                # 决策步 read 描述的是参考项的结果（审计 GK-11）：只有选参考项
                # 才附该 read；选非参考项时终端输出是该选择的实际结果，注解若
                # 仍讲参考项的 Pick/CostWan/Mitigated 就与眼前输出矛盾。
                "read": step.get("read", "") if chosen.get("correct") else
                        "你选的是非参考项。终端输出是这个选择的实际结果，对照上方 why 的权衡分析与终态 rubric 看它与参考项的差距——决策关没有唯一正确解，按原则验收。",
                "focus": step.get("focus", ""),
            }
            if session.step_index >= len(steps):
                session.finished = True
                payload["finished"] = True
                payload["score"] = _score_session(session)
                payload["message"] = "决策链走完，正在按原则验收。"
            payload["state"] = self._session_state(session)
            self._send_json(payload)
            return

        payload: Dict[str, Any] = {
            "output": output,
            "correct": bool(chosen.get("correct")),
            "step_id": step["id"],
            "kind": step["kind"],
            "message": "",
        }
        # 注解锚定实际执行的命令（审计 A1）：选对时就是本步 read；
        # 选错时若该命令是别的步骤的合法观察，给那一步的 read；
        # 都不是（纯红鲱鱼）则 read 为空，前端隐藏注解、只显示 correction。
        m = levels_api.reasoning_for_command(session.level, session.id, command,
                                             upto_index=session.step_index)
        payload["read"] = (m or {}).get("read", "")
        payload["focus"] = (m or {}).get("focus", "")

        if chosen.get("correct"):
            # 选对了：进入下一步
            session.step_index += 1
            steps = levels_api.build_steps(session.level, session.id)
            if session.step_index >= len(steps):
                # 所有步骤都走完了——这是修复步骤，说明修好了
                session.finished = True
                payload["finished"] = True
                payload["score"] = _score_session(session)
                payload["message"] = ("修复动作已生效，正在结算。" if step["kind"] == "fix"
                                      else "观察完成，正在结算。")
            else:
                payload["message"] = "这一步查到了该看的东西。"
        else:
            session.wrong_choices.append(command)
            payload["message"] = "这个方向查下去现场就是这样。注意看输出里的现象。"
            rh_cmds = levels_api._red_herring_commands(session.level)
            rhs = (session.level.raw.get("incident") or {}).get("red_herrings") or []
            if command in rh_cmds:
                i = rh_cmds.index(command)
                if i < len(rhs) and isinstance(rhs[i], dict):
                    payload["correction"] = rhs[i].get("why_wrong") or ""

        payload["state"] = self._session_state(session)
        self._send_json(payload)

    # -- 会话状态 ------------------------------------------------------
    def _session_state(self, session: GameSession) -> Dict[str, Any]:
        steps = levels_api.build_steps(session.level, session.id)
        current = steps[session.step_index] if session.step_index < len(steps) else None
        elapsed = time.time() - session.started_at
        state: Dict[str, Any] = {
            "sid": session.id,
            "level_id": session.level_id,
            "level_title": session.level.title,
            "step_index": session.step_index,
            "total_steps": len(steps),
            "finished": session.finished,
            "elapsed": int(elapsed),
            "hints_used": session.hints_used,
            "wrong_count": len(session.wrong_choices),
            "current": _public_step(current, session) if current else None,
            "step_kinds": [st["kind"] for st in steps],
            "initial_observation": session.initial_obs,
            "has_fix_step": any(s["kind"] == "fix" for s in steps),
            "output": session.history[-1]["output"] if session.history else None,
        }
        if session.finished:
            state["score"] = _score_session(session)
            state["review"] = levels_api.level_review(session.level)
        return state


def _preload() -> None:
    """启动时先把所有关卡解析一遍。

    不做这个的话，第一个访问首页的人要等全量 YAML 解析（约 0.2 秒），
    之后靠缓存才快。放到启动阶段做，第一个玩家就不用等了。
    """
    try:
        levels = _level_list()
        for lv in levels:
            try:
                levels_api.level_summary(lv)
            except Exception:
                pass
        sys.stderr.write("已预加载 %d 关。\n" % len(levels))
    except Exception as exc:
        sys.stderr.write("预加载失败（不影响启动）：%s\n" % exc)


def main() -> int:
    port = int(os.environ.get("K8S_QUEST_PORT") or 8770)
    host = os.environ.get("K8S_QUEST_HOST") or "127.0.0.1"
    _preload()
    srv = ThreadingHTTPServer((host, port), Handler)
    sys.stderr.write("k8s-quest 网页版已启动： http://%s:%d/\n" % (host, port))
    sys.stderr.write("按 Ctrl-C 停止。\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\n已停止。\n")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
