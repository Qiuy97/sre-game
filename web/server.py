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
from typing import Any, Dict, List, Optional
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

STATIC_DIR = os.path.join(ROOT, "web", "static")

SESSIONS: Dict[str, "GameSession"] = {}
SESSION_LOCK = threading.Lock()

# fakek8s 的状态目录是通过**进程级环境变量**传递的，
# 所以同一时刻只能有一个会话"占有"集群状态。
# HTTP 是多线程的，两个玩家同时操作会互相把对方的状态指走。
# 所有涉及集群读写的操作都要先拿这把锁。
CLUSTER_LOCK = threading.RLock()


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
        self.hints_used: List[int] = []
        self.wrong_choices: List[str] = []
        self.finished = False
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

        注意：状态目录通过环境变量传给 fakek8s，而环境变量是**进程级全局**的。
        所以这里设了之后要一直保持指向本会话，直到下一次 reset。
        """
        with CLUSTER_LOCK:
            self._reset_cluster_locked()

    def _reset_cluster_locked(self) -> None:
        """真正地重建集群。调用方必须已持有 CLUSTER_LOCK。"""
        if os.path.isdir(self.state_dir):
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

        cluster = fakek8s.build_cluster(manifests, self.level.fault)
        os.environ[fakek8s.STATE_DIR_ENV] = self.state_dir
        fakek8s.write_cluster(cluster)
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
            fakek8s.write_cluster(cluster)
        self.history = []
        self.step_index = 0
        self.wrong_choices = []

    # -- 执行一个动作 --------------------------------------------------
    def run(self, command: str) -> Dict[str, Any]:
        """执行一条 kubectl 命令，返回它的输出。

        这是网页与命令行的唯一交汇点：玩家点一个候选动作，
        这里就当它真的敲了那条命令。
        """
        runner = game.ClusterRunner()
        try:
            with CLUSTER_LOCK:
                os.environ[fakek8s.STATE_DIR_ENV] = self.state_dir
                result = runner.run(command)
            stdout = result.stdout or ""
            stderr = result.stderr or ""
            code = result.returncode
        except Exception as exc:  # pragma: no cover - 兜底，别让网页崩掉
            stdout, stderr, code = "", "命令执行出错：%s" % exc, 1
        return {"command": command, "stdout": stdout, "stderr": stderr, "code": code}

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
        with CLUSTER_LOCK:
            os.environ[fakek8s.STATE_DIR_ENV] = session.state_dir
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


def _public_step(step: Dict[str, Any], session: GameSession) -> Dict[str, Any]:
    """给前端的步骤数据——不泄露哪个选项是对的。"""
    return {
        "id": step["id"],
        "kind": step["kind"],
        "title": step["title"],
        "description": step["description"],
        "hint": step.get("hint", ""),
        "focus": step.get("focus", ""),
        "choices": [
            {"label": c["label"], "command": c["command"]}
            for c in step["choices"]
        ],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "k8s-quest/1.0"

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

    def _send_file(self, path: str) -> None:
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
        with open(path, "rb") as fh:
            body = fh.read()
        gz = gzip.compress(body)
        use_gzip = self._accepts_gzip() and len(gz) < len(body)
        if use_gzip:
            body = gz
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        # 静态资源必须禁止缓存：前端改动后如果浏览器拿着旧文件，
        # 排查起来会非常费劲（我在这上面浪费了几轮）。
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(body)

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
        if route == "/api/levels":
            self._send_json({"levels": _level_list()})
            return
        if route == "/api/level":
            lid = (query.get("id") or [""])[0]
            try:
                lv = engine.load_level(lid)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 404)
                return
            self._send_json(deep_content.deep_briefing(lv))
            return
        if route == "/api/knowledge":
            self._send_json(knowledge_api.index_view())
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
        if route == "/api/cluster":
            sid = (query.get("sid") or [""])[0]
            with SESSION_LOCK:
                session = SESSIONS.get(sid)
            if not session:
                self._send_json({"error": "会话不存在或已过期"}, 404)
                return
            with CLUSTER_LOCK:
                os.environ[fakek8s.STATE_DIR_ENV] = session.state_dir
                snap = cluster_view.cluster_snapshot()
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
            with SESSION_LOCK:
                SESSIONS[session.id] = session
            self._send_json(self._session_state(session))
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
        steps = levels_api.build_steps(session.level)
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

        output = session.run(command)
        session.record(command, output, step["id"], bool(chosen.get("correct")))

        payload: Dict[str, Any] = {
            "output": output,
            "correct": bool(chosen.get("correct")),
            "step_id": step["id"],
            "kind": step["kind"],
            "message": "",
        }

        if chosen.get("correct"):
            # 选对了：进入下一步
            session.step_index += 1
            steps = levels_api.build_steps(session.level)
            if session.step_index >= len(steps):
                # 所有步骤都走完了——这是修复步骤，说明修好了
                session.finished = True
                payload["finished"] = True
                payload["score"] = _score_session(session)
                payload["message"] = "修复动作已生效，正在结算。"
            else:
                payload["message"] = "这一步查到了该看的东西。"
        else:
            session.wrong_choices.append(command)
            payload["message"] = "这个方向查下去现场就是这样。注意看输出里的现象。"

        payload["state"] = self._session_state(session)
        self._send_json(payload)

    # -- 会话状态 ------------------------------------------------------
    def _session_state(self, session: GameSession) -> Dict[str, Any]:
        steps = levels_api.build_steps(session.level)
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
