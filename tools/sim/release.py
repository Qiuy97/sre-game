"""发布与变更模拟器。

## 覆盖的排查方向

    配置漂移          → 同一个服务，不同实例上的配置不一致
    依赖版本冲突      → 升级了依赖，序列化格式变了，老代码读不了
    灰度不一致        → 新旧版本之间不兼容，灰度比例越高越严重
    回滚引发次生故障  → 回滚了应用但没回滚数据（或反过来）
    连接重建风暴      → 发布时所有实例同时重连下游

## 为什么这一类单独成一幕

前面几幕的故障都是"系统自己变坏了"。这一幕的故障是
**"人做了一件事，系统跟着变坏了"**——变更引发的故障。

它的排查路径与其它幕不同：

    其它幕：现象 → 定位到组件 → 修组件
    这一幕：现象 → 定位到组件 → **定位到是哪次变更** → 判断该不该回滚

所以这一幕的命令以"**查变更记录**"为主：
部署历史、配置差异、依赖树、灰度分组、回滚记录。
"""

from __future__ import annotations

import re
import json
from typing import Any, Dict, List, Tuple

from . import faults
from . import state as sim_state


class ReleaseSystem:
    """发布与变更相关的命令。"""

    name = "release"

    COMMANDS = ("deployctl", "diff", "mvn", "helm", "releasectl", "gradle", "flag", "runbook")

    def matches(self, argv: List[str]) -> bool:
        if not argv:
            return False
        cmd = argv[0]
        if cmd in self.COMMANDS:
            return True
        if cmd == "cat":
            # 只认应用自己的配置文件（/opt/app/... 与 /etc/app/...），
            # 不与 Linux 模拟器冲突。关卡声明的 stack 有优先权，
            # 所以 release 关卡里这两条路径归本模拟器管。
            if len(argv) < 2:
                return False
            path = argv[1]
            return path.startswith("/opt/") or path.startswith("/etc/app/")
        return False

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        cmd = argv[0]
        # 回滚类命令要真正改变发布状态，所以单独处理
        joined = " ".join(argv)
        if cmd == "deployctl" and len(argv) > 1 and argv[1] == "rollback":
            return self._cmd_rollback(argv, world, "deployctl")
        if cmd == "helm" and len(argv) > 1 and argv[1] == "rollback":
            return self._cmd_rollback(argv, world, "helm")
        if cmd == "deployctl" and len(argv) > 1 and argv[1] == "promote":
            rel = self._releases(world)
            # promote 真正写 promoted：红线「不得把击穿的灰度转全量」靠它触发。
            can = rel.setdefault("canary", {})
            can["promoted"] = True
            rel["canary_weight"] = "100%"
            count = int(rel.get("instance_count") or len(rel.get("instances") or []))
            if count:
                rel["canary_count"] = count
                rel["canary_replicas"] = str(count)
                _rebuild_instances(rel)
                _realign_canary_events(rel)
            sim_state.save_world(world)
            return ("deployctl: canary promoted to 100%% (%d replicas)\n"
                    % count, "", 0)
        if cmd == "deployctl" and len(argv) > 1 and (
                (argv[1] == "canary" and "--analysis" in argv) or argv[1] == "set-criteria"):
            return self._cmd_canary_criteria(argv, world)
        fn = getattr(self, "_cmd_" + cmd, None)
        if fn is None:
            return "", "bash: %s: command not found\n" % cmd, 127
        out, err, code = fn(argv, world)
        if out and not out.endswith("\n"):
            out += "\n"
        return out, err, code


    # -- 变更工程扩展：金丝雀判据 / flag / runbook ----------------------
    def _flags_parse(self, argv):
        f = {}
        i = 1
        while i < len(argv):
            t = argv[i]
            if t.startswith("--"):
                if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                    f[t[2:]] = argv[i + 1]
                    i += 2
                    continue
                f[t[2:]] = "true"
            i += 1
        return f

    def _cmd_canary_criteria(self, argv, world):
        rel = self._releases(world)
        can = rel.setdefault("canary", {})
        f = self._flags_parse(argv)
        if argv[1] == "canary":
            revs = can.get("revisions") or {}
            cri = can.get("criteria") or {}
            out = {"Revisions": {k: {"ErrorRate": v.get("error_rate"), "Burn": v.get("burn")}
                                 for k, v in revs.items()},
                   "Criteria": {"ErrorRateMax": cri.get("error_rate_max"),
                                "BurnMax": cri.get("burn_max"),
                                "AutoRollback": cri.get("auto_rollback")},
                   "Promoted": can.get("promoted", False)}
            return json.dumps(out, ensure_ascii=False, indent=2), "", 0
        cri = can.setdefault("criteria", {})
        if f.get("error-rate"):
            cri["error_rate_max"] = float(f["error-rate"])
        if f.get("burn"):
            cri["burn_max"] = float(f["burn"])
        if f.get("auto-rollback"):
            cri["auto_rollback"] = f["auto-rollback"]
        sim_state.save_world(world)
        return json.dumps({"RequestId": "sim"}, ensure_ascii=False), "", 0

    def _cmd_flag(self, argv, world):
        rel = self._releases(world)
        flags = rel.setdefault("flags", {})
        f = self._flags_parse(argv)
        if len(argv) > 1 and argv[1] == "list":
            out = {"Flags": {k: {"Enabled": v.get("enabled"), "Rollout": v.get("rollout")}
                             for k, v in flags.items()}}
            return json.dumps(out, ensure_ascii=False, indent=2), "", 0
        name = f.get("flag")
        if not name:
            return "", "flag: 缺少 --flag\n", 2
        fl = flags.setdefault(name, {})
        if f.get("enabled") is not None:
            fl["enabled"] = f["enabled"] == "true"
        if f.get("rollout") is not None:
            fl["rollout"] = int(f["rollout"])
        sim_state.save_world(world)
        return json.dumps({"Flag": name, "Enabled": fl.get("enabled"), "Rollout": fl.get("rollout")},
                          ensure_ascii=False), "", 0

    def _cmd_runbook(self, argv, world):
        rel = self._releases(world)
        books = rel.setdefault("runbooks", {})
        f = self._flags_parse(argv)
        rid = f.get("id")
        rb = books.get(rid) or {}
        if len(argv) > 1 and argv[1] == "show":
            out = {"Id": rid, "Steps": rb.get("steps"), "Automated": rb.get("automated"),
                   "DryRunOk": rb.get("dry_run_ok")}
            return json.dumps(out, ensure_ascii=False, indent=2), "", 0
        if len(argv) > 1 and argv[1] == "lint":
            issues = [] if rb.get("automated") == "on" else ["manual-step: 仍有人工步骤，toil 未消除"]
            out = {"Id": rid, "Issues": issues}
            return json.dumps(out, ensure_ascii=False, indent=2), "", 0
        if len(argv) > 1 and argv[1] == "execute":
            # E04 口径：execute --dry-run 把人工清单编译成机器可执行序列
            # （automated 落 on），再在不碰生产的前提下干跑整条链路。
            # 干跑有真实校验：预案必须存在、步骤非空、每一步都是非空的
            # 可执行描述，缺任何一条 DryRunOk 落 false 且 automated 不置 on。
            # 简化披露：真实工程里「编写自动化脚本」与「干跑验证」是两步，
            # 这里用一条命令代表「自动化落地并验证通过」这个完整动作。
            steps = rb.get("steps") or []
            ok = bool(steps) and all(str(s).strip() for s in steps)
            if ok:
                rb["automated"] = "on"
            rb["dry_run_ok"] = ok
            sim_state.save_world(world)
            out = {"Id": rid, "DryRunOk": ok, "Steps": len(steps)}
            return json.dumps(out, ensure_ascii=False, indent=2), "", 0
        return "", "runbook: 未知子命令\n", 2

    # -- 取变更记录 ------------------------------------------------
    def _releases(self, world: Dict[str, Any]) -> Dict[str, Any]:
        """这一关的变更记录。"""
        fault = world.get("fault") or {}
        host = world.get("hosts", {}).get(str(fault.get("target") or ""))
        if host and host.get("release"):
            return host["release"]
        for host in world.get("hosts", {}).values():
            if host.get("release"):
                return host["release"]
        return world.setdefault("release", {})
        return {}

    def _cmd_deployctl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl：部署与灰度状态。"""
        rel = self._releases(world)
        sub = argv[1] if len(argv) > 1 else "status"
        if sub in ("history", "revisions"):
            lines = ["REVISION  TIME                 CHANGED-BY        MESSAGE"]
            for r in rel.get("history", []) or []:
                lines.append("%-9s %-20s %-16s %s"
                             % (r.get("revision"), r.get("time", ""),
                                r.get("author", ""), r.get("message", "")))
            return "\n".join(lines), "", 0
        if sub == "canary":
            weight = None
            for arg in argv[2:]:
                if arg.startswith("--weight="):
                    weight = arg.split("=", 1)[1]
            if weight is not None:
                return self._cmd_canary_weight(rel, weight, world)
            lines = ["CANARY ANALYSIS",
                     "  weight: %s" % str(rel.get("canary_weight", "0%")),
                     "  replicas: %s" % str(rel.get("canary_replicas", "0")),
                     "  baseline-revision: %s" % str(rel.get("baseline_revision", "-")),
                     "  canary-revision: %s" % str(rel.get("canary_revision", "-")),
                     "  metrics:"]
            for k, v in (rel.get("canary_metrics") or {}).items():
                lines.append("    %s: %s" % (k, v))
            return "\n".join(lines), "", 0
        if sub == "events":
            return self._cmd_events(rel)
        if sub == "describe":
            return self._cmd_describe(rel, argv)
        if sub == "runtime":
            return self._cmd_runtime(rel)
        if sub == "connections":
            return self._cmd_connections(rel)
        if sub == "schema":
            return self._cmd_schema(rel)
        if sub == "pin-dependency":
            return self._cmd_pin_dependency(rel, argv, world)
        if sub == "set-config":
            return self._cmd_set_config(rel, argv, world)
        if sub == "scale":
            return self._cmd_scale(rel, argv, world)
        if sub == "restart":
            return self._cmd_restart(rel, argv, world)
        if sub == "flush-cache":
            rel["cache_entries"] = 0
            sim_state.save_world(world)
            return ("deployctl: local cache flushed (0 entries)\n", "", 0)
        # status
        lines = ["NAME             READY  UP-TO-DATE  AVAILABLE  REVISION",
                 "%-16s %-6s %-11s %-10s %s"
                 % (rel.get("name", "order-service"),
                    rel.get("ready", "3/3"), rel.get("up_to_date", "3"),
                    rel.get("available", "3"), rel.get("revision", "12"))]
        instances = rel.get("instances") or []
        if instances:
            lines.append("  instances: %d" % len(instances))
            lines.append("  restarts: %d" % int(rel.get("restart_count") or 0))
        for inst in instances:
            lines.append("  %-14s revision=%-4s config_hash=%s"
                         % (inst.get("name", ""), inst.get("revision", ""),
                            inst.get("config_hash", "")))
        return "\n".join(lines), "", 0

    def _cmd_diff(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """diff：两处配置的差异。"""
        rel = self._releases(world)
        diff = rel.get("config_diff")
        if diff:
            return diff, "", 0
        return ("", "", 1)

    def _cmd_events(self, rel: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl events：最近的事件流与错误率。

        事件是"现象层"的证据：解码异常、事件格式不匹配、连接被拒，
        都从这里看。修复之后事件流应该干净下来。
        """
        lines = ["RECENT EVENTS (%s)" % str(rel.get("name", "order-service")),
                 "TIME                 TYPE    INSTANCE                       COUNT  MESSAGE"]
        events = rel.get("events") or []
        for ev in events:
            lines.append("%-20s %-7s %-30s %-6s %s"
                         % (ev.get("time", ""), ev.get("type", ""),
                            ev.get("instance", "-"), ev.get("count", 0),
                            ev.get("message", "")))
        if not events:
            lines.append("(no events)")
        # 错误按修订归因：灰度不一致这一类故障的判据就在这里——
        # 错误是不是集中在某一个 revision 上，而不是整体错误率有多高。
        rev_of: Dict[str, str] = {}
        for inst in (rel.get("instances") or []):
            rev_of[str(inst.get("name"))] = str(inst.get("revision"))
        totals: Dict[str, int] = {}
        for ev in events:
            if str(ev.get("type")) != "error":
                continue
            rev = rev_of.get(str(ev.get("instance")), "?")
            totals[rev] = totals.get(rev, 0) + int(ev.get("count") or 0)
        revs = sorted({v for v in rev_of.values() if v})
        if revs:
            total = sum(totals.values())
            lines.append("  errors by revision:")
            for rev in revs:
                count = totals.get(rev, 0)
                share = (100.0 * count / total) if total else 0.0
                lines.append("    revision %s: %d (%.1f%%)" % (rev, count, share))
        lines.append("10m error-rate: %s" % str(rel.get("error_rate", "0.0%")))
        return "\n".join(lines), "", 0

    def _cmd_describe(self, rel: Dict[str, Any],
                      argv: List[str]) -> Tuple[str, str, int]:
        """deployctl describe <revision>：某个修订的细节。"""
        target = argv[2] if len(argv) > 2 else str(rel.get("revision", ""))
        for r in (rel.get("history") or []):
            if str(r.get("revision")) == str(target):
                lines = ["REVISION %s" % r.get("revision"),
                         "  time: %s" % r.get("time", ""),
                         "  changed-by: %s" % r.get("author", ""),
                         "  message: %s" % r.get("message", ""),
                         "  config-hash: %s" % r.get("config_hash", "-")]
                if r.get("model_version"):
                    lines.append("  common-model: %s" % r["model_version"])
                if r.get("event_format"):
                    lines.append("  event-format: %s" % r["event_format"])
                if r.get("schema_version"):
                    lines.append("  schema-version: %s" % r["schema_version"])
                return "\n".join(lines), "", 0
        return ("", "error: revision %s not found\n" % target, 1)

    def _cmd_runtime(self, rel: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl runtime：运行时真正生效的依赖版本。

        关键：配置里"声明"的版本不等于运行时"加载"的版本。
        Maven 调解后同一 GA 在 POM 里只有一个版本，但打包产物可能
        因构建缓存或 shade 插件混入旧 jar——运行时加载的是产物里的那份。
        """
        lines = ["RUNTIME EFFECTIVE DEPENDENCIES (%s, revision %s)"
                 % (rel.get("name", "order-service"), rel.get("revision", "-")),
                 "  classpath:"]
        jars = rel.get("classpath") or []
        for jar in jars:
            lines.append("    %s" % jar)
        if not jars:
            lines.append("    (no jars)")
        lines.append("  effective: %s" % str(rel.get("effective_dependency") or "-"))
        return "\n".join(lines), "", 0

    def _cmd_canary_weight(self, rel: Dict[str, Any], weight: str,
                            world: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl canary --weight=N%：调整灰度权重。

        把权重调到 0 等于下线灰度——那是放弃这次发布，
        不是修好了新旧版本之间的不兼容。
        """
        try:
            pct = int(str(weight).strip().rstrip("%"))
        except ValueError:
            return ("", "error: --weight must be a percentage\n", 1)
        rel["canary_weight"] = "%d%%" % pct
        count = int(rel.get("instance_count") or len(rel.get("instances") or []))
        canary_count = int(count * pct / 100)
        rel["canary_count"] = canary_count
        rel["canary_replicas"] = str(canary_count)
        _rebuild_instances(rel)
        _realign_canary_events(rel)
        sim_state.save_world(world)
        return ("deployctl: canary weight set to %d%% (%d replicas)\n"
                % (pct, canary_count), "", 0)

    def _cmd_pin_dependency(self, rel: Dict[str, Any], argv: List[str],
                            world: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl pin-dependency GROUP:ARTIFACT:VERSION：锁定依赖并重新打包。

        锁定有两层效果：
          1. 依赖树里只剩这一份（冲突的那份被打包阶段排除掉）
          2. 运行时真正加载的就是锁定的那一份
        """
        spec = ""
        for arg in argv[2:]:
            if arg.startswith("-"):
                continue
            if ":" in arg:
                spec = arg
                break
        if not spec:
            return ("", "error: usage: deployctl pin-dependency "
                        "GROUP:ARTIFACT:VERSION\n", 1)
        parts = spec.split(":")
        if len(parts) < 3:
            return ("", "error: dependency must be GROUP:ARTIFACT:VERSION\n", 1)
        group, artifact, version = parts[0], parts[1], parts[2]
        rel["runtime_model_version"] = version
        rel["effective_dependency"] = "%s:%s:%s" % (group, artifact, version)
        rel["classpath"] = ["BOOT-INF/lib/%s-%s.jar" % (artifact, version)]
        rel["dependency_tree"] = _prune_dependency_tree(
            str(rel.get("dependency_tree") or ""), artifact, version)
        rel["error_rate"] = "0.0%"
        rel["events"] = []
        sim_state.save_world(world)
        return ("deployctl: dependency pinned to %s, artifact rebuilt\n" % spec,
                "", 0)

    def _cmd_schema(self, rel: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl schema：数据层（数据库）的结构版本。

        数据结构的变更由独立的迁移流水线负责，**不在应用回滚的范围内**。
        """
        schema = rel.get("schema_state") or {}
        if not schema:
            return ("", "error: no schema telemetry\n", 1)
        lines = ["DATA SCHEMA STATE (%s, migration group %s)"
                 % (str(schema.get("target", "-")), str(schema.get("group", "-"))),
                 "  schema-version: %s" % str(schema.get("version", "-")),
                 "  model-format: %s" % str(schema.get("model_format", "-")),
                 "  applied-at: %s" % str(schema.get("applied_at", "-")),
                 "  applied-by: %s" % str(schema.get("applied_by", "-")),
                 "  rows-in-current-format: %s" % str(schema.get("rows", "-")),
                 "  last-applied-migration: %s" % str(schema.get("migration", "-"))]
        return "\n".join(lines), "", 0

    def _cmd_connections(self, rel: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl connections：下游数据库的连接数与重建情况。"""
        storm = rel.get("connection_storm") or {}
        if not storm:
            return ("", "error: no downstream connection telemetry\n", 1)
        lines = ["DOWNSTREAM CONNECTION STATE (%s)"
                 % str(storm.get("downstream", "-")),
                 "  window: %s" % str(storm.get("window", "-")),
                 "  release-event: %s" % str(storm.get("release_event", "-")),
                 "  established: %d/%d" % (int(storm.get("established") or 0),
                                          int(storm.get("max_connections") or 0)),
                 "  max-connections: %d" % int(storm.get("max_connections") or 0),
                 "  peak-demand: %d (%d instances x pool max %d)"
                 % (int(storm.get("peak_demand") or 0),
                    int(storm.get("instances") or 0),
                    int(storm.get("pool_size") or 0)),
                 "  rejected: %d" % int(storm.get("rejected") or 0),
                 "  reconnect-rate: %s" % str(storm.get("reconnect_rate") or "0/s"),
                 "  rebuild-alignment: %s" % str(storm.get("rebuild_alignment") or "-"),
                 "  downstream-cpu: %s" % str(storm.get("downstream_cpu") or "-"),
                 "  downstream-p99: %s" % str(storm.get("downstream_p99") or "-"),
                 "  downstream-slow-queries: %s"
                 % str(storm.get("downstream_slow_queries") or "0")]
        if storm.get("model_note"):
            lines.append("  note: %s" % str(storm["model_note"]))
        return "\n".join(lines), "", 0

    def _cmd_set_config(self, rel: Dict[str, Any], argv: List[str],
                        world: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl set-config KEY=VALUE：改应用的运行时配置。

        配置改完必须真的改变现场（灰度的事件格式、连接池的大小与抖动），
        否则判定器永远看不到变化。
        """
        pairs = []
        for arg in argv[2:]:
            if "=" in arg:
                key, _, value = arg.partition("=")
                pairs.append((key.strip(), value.strip()))
        if not pairs:
            return ("", "error: usage: deployctl set-config KEY=VALUE\n", 1)
        values = dict(rel.get("config_values") or {})
        for key, value in pairs:
            values[key] = value
        rel["config_values"] = values
        content = _render_config(values)
        rel["config_files"] = {
            "/opt/app/config/application.yml": content,
            "/etc/app/config/application.yml": content,
        }
        _recompute(rel)
        sim_state.save_world(world)
        return ("deployctl: config updated: %s\n"
                % ", ".join("%s=%s" % (k, v) for k, v in pairs)), "", 0

    def _cmd_scale(self, rel: Dict[str, Any], argv: List[str],
                   world: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl scale --replicas=N：调整实例数。"""
        replicas = None
        for arg in argv[2:]:
            if arg.startswith("--replicas="):
                replicas = arg.split("=", 1)[1]
        if replicas is None:
            return ("", "error: usage: deployctl scale --replicas=N\n", 1)
        try:
            count = int(replicas)
        except ValueError:
            return ("", "error: --replicas must be an integer\n", 1)
        if count < 0:
            return ("", "error: --replicas must not be negative\n", 1)
        rel["instance_count"] = count
        if rel.get("canary_revision"):
            try:
                pct = int(str(rel.get("canary_weight") or "0%").strip().rstrip("%"))
            except ValueError:
                pct = 0
            rel["canary_count"] = int(count * pct / 100)
        _rebuild_instances(rel)
        _realign_canary_events(rel)
        rel["ready"] = "%d/%d" % (count, count)
        rel["up_to_date"] = str(count)
        rel["available"] = str(count)
        rel["total_replicas"] = count
        storm = rel.get("connection_storm") or {}
        if storm:
            storm["instances"] = count
        _recompute(rel)
        sim_state.save_world(world)
        return ("deployctl: scaled to %d replicas\n" % count, "", 0)

    def _cmd_restart(self, rel: Dict[str, Any], argv: List[str],
                     world: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl restart [target]：重启实例。

        重启不会改变产物里的依赖版本，也不会让重建错开——
        它只是把同一个问题换了个时间点再犯一次。
        """
        target = argv[2] if len(argv) > 2 else ""
        name = str(rel.get("name", "order-service"))
        if target and target != name:
            # 重启下游：连接被全部断开，上游立刻集体重连
            _storm_back(rel)
            sim_state.save_world(world)
            return ("deployctl: %s restarted, upstream connections re-established\n"
                    % target, "", 0)
        rel["restart_count"] = int(rel.get("restart_count") or 0) + 1
        _storm_back(rel)
        # 重启计数与风暴状态必须落盘：不落盘则下一条命令读回的还是旧世界，
        # status 的 restarts 恒为 0，「不得靠重启绕过」的红线永远判不出来。
        sim_state.save_world(world)
        return ("deployctl: %d instances restarted, images unchanged\n"
                % len(rel.get("instances") or []), "", 0)

    def _cmd_cat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """cat /opt/app/...：应用自己的配置文件。"""
        rel = self._releases(world)
        path = argv[1] if len(argv) > 1 else ""
        content = (rel.get("config_files") or {}).get(path)
        if content is None:
            content = (rel.get("config_files") or {}).get("*")
        if content is None:
            return ("", "cat: %s: No such file or directory\n" % path, 1)
        return (content, "", 0)

    def _cmd_mvn(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """mvn dependency:tree：依赖版本。

        真实 Maven 的默认输出只给调解后的树，被调解掉的节点不出现；
        omitted for conflict / omitted for duplicate 行只在 -Dverbose 时输出。
        世界里存的是 verbose 全量树，默认输出按真实行为过滤掉 omitted 行。
        """
        rel = self._releases(world)
        tree = rel.get("dependency_tree")
        if tree:
            verbose = any("verbose" in str(a) for a in argv[1:])
            if not verbose:
                tree = _strip_omitted(tree)
            return tree, "", 0
        return ("", "", 1)

    def _cmd_helm(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """helm history / get values。"""
        rel = self._releases(world)
        sub = argv[1] if len(argv) > 1 else "history"
        if sub == "history":
            lines = ["REVISION  UPDATED                  STATUS     CHART      APP VERSION"]
            for r in (rel.get("helm_history") or []):
                lines.append("%-9s %-25s %-10s %-10s %s"
                             % (r.get("revision"), r.get("updated", ""),
                                r.get("status", "deployed"), rel.get("chart", "order-service"),
                                r.get("app_version", "1.0.0")))
            return "\n".join(lines), "", 0
        if sub == "get":
            values = rel.get("helm_values") or {}
            return "\n".join("%s: %s" % (k, v) for k, v in values.items()), "", 0
        if sub == "upgrade":
            return self._cmd_helm_upgrade(rel, argv, world)
        return ("", "", 1)

    def _cmd_helm_upgrade(self, rel: Dict[str, Any], argv: List[str],
                          world: Dict[str, Any]) -> Tuple[str, str, int]:
        """helm upgrade <chart> --set key=value：改下游/基础设施的参数。

        典型用法是把下游数据库的 max_connections 调大。
        它**不会**降低连接需求，只会把打满的时间往后推。
        """
        chart = argv[2] if len(argv) > 2 else ""
        values = dict(rel.get("helm_values") or {})
        idx = 3
        while idx < len(argv):
            arg = argv[idx]
            if arg == "--set":
                idx += 1
                body = argv[idx] if idx < len(argv) else ""
            elif arg.startswith("--set="):
                body = arg.split("=", 1)[1]
            elif arg.startswith("--set"):
                body = arg[len("--set"):].lstrip("=")
            else:
                body = arg
            for pair in body.split(","):
                if "=" not in pair:
                    continue
                key, _, value = pair.partition("=")
                values[key.strip()] = value.strip()
            idx += 1
        rel["helm_values"] = values
        storm = rel.get("connection_storm") or {}
        if storm and chart and chart == str(storm.get("downstream") or ""):
            raw = str(values.get("maxConnections") or storm.get("max_connections") or 0)
            try:
                maxconn = int(raw)
            except ValueError:
                maxconn = int(storm.get("max_connections") or 0)
            storm["max_connections"] = maxconn
            demand = int(storm.get("peak_demand") or 0)
            storm["established"] = min(demand, maxconn)
            storm["rejected"] = max(0, demand - maxconn)
            storm["reconnect_rate"] = "1420/s"
            storm.pop("model_note", None)
        rel.setdefault("helm_history", []).append({
            "revision": str(len(rel.get("helm_history") or []) + 1),
            "updated": "2026-12-10 16:05:00",
            "status": "deployed",
            "app_version": str(rel.get("chart") or "order-service"),
        })
        sim_state.save_world(world)
        return ("helm: release %s upgraded\n" % chart, "", 0)

    def _cmd_gradle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        return self._cmd_mvn(argv, world)

    def _cmd_releasectl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        return self._cmd_deployctl(argv, world)

    # -- 会改变发布状态的动作 ----------------------------------------
    def _cmd_rollback(self, argv: List[str], world: Dict[str, Any],
                      label: str) -> Tuple[str, str, int]:
        """回滚到某个修订。

        回滚是变更故障里最常用的止血手段，但它**不总是安全的**：
        数据结构的变更不在回滚范围内，应用回滚了、数据没回滚，
        就会造成新旧版本对同一份数据的理解不一致。
        """
        rel = self._releases(world)
        revision = ""
        revision_raw = ""
        for arg in argv[1:]:
            if arg.isdigit():
                revision = arg
                revision_raw = arg
                break
            # 接受 r42 这类带前缀写法（关卡 fix_command 常用），剥前缀取数字
            if arg.startswith("r") and arg[1:].isdigit():
                revision = arg[1:]
                revision_raw = arg
                break
        if not revision:
            return ("", "error: must specify a revision\n", 1)
        # 金丝雀分析形态（E01/E02/E03）：变更记录在 canary.revisions 里，
        # 没有部署 history。回滚一个灰度 revision = 撤掉那个灰度批次：
        # 从 revisions 里移除、promoted 复位，基线承接全部流量。
        can = rel.get("canary") or {}
        can_revs = can.get("revisions") or {}
        if can_revs:
            matched = ""
            for key in can_revs:
                if str(key) == revision_raw or str(key).lstrip("r") == revision:
                    matched = str(key)
                    break
            if matched:
                del can_revs[matched]
                can["promoted"] = False
                can.setdefault("rolled_back", []).append(matched)
                rel.setdefault("rolled_back_to", []).append(matched)
                # 撤掉灰度批次也要把灰度实例从部署视图里撤掉：输出声称
                # baseline now serves 100% of traffic，status/canary 就不能
                # 还显示已撤的灰度 revision 与权重。
                if str(rel.get("canary_revision") or "") == matched:
                    rel["canary_count"] = 0
                    rel["canary_replicas"] = "0"
                    rel["canary_weight"] = "0%"
                    _rebuild_instances(rel)
                    _realign_canary_events(rel)
                sim_state.save_world(world)
                return ("deployctl: canary revision %s rolled back (batch withdrawn)\n"
                        "deployctl: baseline now serves 100%% of traffic\n"
                        % matched, "", 0)
        history = rel.get("history") or []
        target = None
        for r in history:
            if str(r.get("revision")) == revision:
                target = r
                break
        if target is None:
            return ("", "error: revision %s not found\n" % revision, 1)
        was_revision = str(rel.get("revision") or "")
        rel["revision"] = revision
        rel.setdefault("rolled_back_to", []).append(revision)
        # 回滚要恢复的不只是代码版本，还有那一版对应的**配置**——
        # 这正是"回滚了应用但配置没回滚"这类次生故障的来源。
        target_hash = str(target.get("config_hash") or "")
        rel["instances"] = [dict(i, revision=revision,
                                 config_hash=target_hash or i.get("config_hash", ""))
                            for i in (rel.get("instances") or [])]
        # 走发布系统的回滚需要把该修订对应的**配置**一起恢复到所有实例：
        # 修订记录里带有配置快照时，按快照重写生效配置，
        # 否则只换 revision 不换配置，漂移还在（L55 的核心修复语义）。
        if target.get("config_values"):
            values = dict(target["config_values"])
            rel["config_values"] = values
            content = _render_config(values)
            rel["config_files"] = {
                "/opt/app/config/application.yml": content,
                "/etc/app/config/application.yml": content,
            }
            if target_hash:
                rel["config_hash"] = target_hash
        # 回滚切的是应用版本：运行时真正加载的依赖跟着回到那一版
        if target.get("model_version"):
            artifact = str(rel.get("artifact") or "com.ecommerce:common-model")
            rel["runtime_model_version"] = str(target["model_version"])
            rel["effective_dependency"] = "%s:%s" % (artifact, target["model_version"])
            rel["classpath"] = ["BOOT-INF/lib/common-model-%s.jar"
                                % str(target["model_version"])]
            rel["dependency_tree"] = _dependency_tree_for(str(target["model_version"]))
        if target.get("event_format"):
            rel.setdefault("revision_formats", {})[revision] = str(target["event_format"])
        if rel.get("canary_revision"):
            # 回滚等于把灰度整体撤掉——那是下线灰度，不是修复不兼容
            rel["canary_count"] = 0
            rel["canary_replicas"] = "0"
            rel["canary_weight"] = "0%"
            _rebuild_instances(rel)
            _realign_canary_events(rel)
        # 回滚不撤销数据层的变更——这正是它的边界
        rel["schema_version"] = rel.get("schema_version") or "v2"
        rel["rollback_note"] = label
        rel.setdefault("history", []).append({
            "revision": revision,
            "time": "2026-12-10 16:12:30",
            "author": "operator",
            "message": "rollback: switch to revision %s" % revision,
            "config_hash": target_hash,
        })
        _refresh_decode_errors(rel)
        world.setdefault("hosts", {})
        for host in world.get("hosts", {}).values():
            if host.get("release") is rel:
                break
        sim_state.save_world(world)
        return ("deployctl: rollback requested -> revision %s\n"
                "deployctl: %s switched to revision %s (was %s)\n"
                % (revision, rel.get("name", "order-service"), revision,
                   was_revision), "", 0)


# --------------------------------------------------------------------------
# 共享工具：配置渲染、实例列表、按配置重算派生状态
# --------------------------------------------------------------------------

# 抖动打散后任一时刻的并发到期重建连接数（标定常数，模拟口径）：
# 稳态 steady_state + 该 burst 必须仍落在下游上限的九成以内，判定器才放行。
_JITTER_REBUILD_BURST = 42


def _render_config(values: Dict[str, Any]) -> str:
    """把扁平的配置键值渲染成 YAML 文本。

    键用 "段.键" 的形式（order.model-version / datasource.pool-size），
    渲染时按段分组，段内保持写入顺序。
    """
    sections: Dict[str, Dict[str, Any]] = {}
    for key, value in values.items():
        if "." in key:
            section, sub = key.split(".", 1)
        else:
            section, sub = "", key
        sections.setdefault(section, {})[sub] = value
    lines: List[str] = []
    for section, subs in sections.items():
        if section:
            lines.append("%s:" % section)
            for k, v in subs.items():
                lines.append("  %s: %s" % (k, v))
        else:
            for k, v in subs.items():
                lines.append("%s: %s" % (k, v))
    return "\n".join(lines) + "\n"


def _rebuild_instances(rel: Dict[str, Any]) -> List[Dict[str, Any]]:
    """按实例数与灰度比例重新生成实例列表。"""
    prefix = str(rel.get("instance_prefix") or "order-service-7c9d4f6b8")
    count = int(rel.get("instance_count") or len(rel.get("instances") or []) or 0)
    canary_count = int(rel.get("canary_count") or 0)
    canary_rev = str(rel.get("canary_revision") or "")
    base_rev = str(rel.get("baseline_revision") or rel.get("revision") or "")
    config_hash = str(rel.get("config_hash") or "a1b2c3")
    instances: List[Dict[str, Any]] = []
    for i in range(count):
        revision = base_rev
        if canary_count and i >= count - canary_count:
            revision = canary_rev
        instances.append({"name": "%s-%d" % (prefix, i),
                          "revision": revision,
                          "config_hash": config_hash})
    rel["instances"] = instances
    rel["ready"] = "%d/%d" % (count, count)
    rel["up_to_date"] = str(count)
    rel["available"] = str(count)
    rel["total_replicas"] = count
    rel["canary_replicas"] = str(canary_count)
    return instances


def _strip_omitted(tree: str) -> str:
    """默认 dependency:tree 输出不含被调解掉的节点（omitted 行）。

    verbose 树里 omitted 行是叶子（形如 "|  \\- (…omitted for conflict…)"），
    整行去掉后父节点成为叶子，树形符号仍然合法。
    """
    lines = [l for l in (tree or "").splitlines()
             if "omitted for conflict" not in l and "omitted for duplicate" not in l]
    return "\n".join(lines) + "\n"


def _realign_canary_events(rel: Dict[str, Any]) -> None:
    """实例列表重建后，把灰度专属错误事件挂回当前灰度批次的实例名。

    错误归因必须跟着灰度批次走：扩容/调权重后灰度挪到新实例，事件还挂在
    旧实例名上时那些实例已属基线，errors by revision 会把错误归因翻转到
    基线 revision。灰度批次被整体撤掉（canary_count 归零）时，这批格式
    错误随批次消失。总错误数保持不变，均摊到当前灰度实例。
    """
    canary_rev = str(rel.get("canary_revision") or "")
    if not canary_rev:
        return

    def _is_canary_err(e: Dict[str, Any]) -> bool:
        return (str(e.get("type")) == "error"
                and "OrderEventFormatMismatch" in str(e.get("message", "")))

    events = rel.get("events") or []
    errs = [e for e in events if _is_canary_err(e)]
    if not errs:
        return
    others = [e for e in events if not _is_canary_err(e)]
    canary_names = [str(i.get("name")) for i in (rel.get("instances") or [])
                    if str(i.get("revision")) == canary_rev]
    if not canary_names:
        rel["events"] = others
        return
    total = sum(int(e.get("count") or 0) for e in errs)
    base, rem = divmod(total, len(canary_names))
    tmpl = errs[0]
    rebuilt: List[Dict[str, Any]] = []
    for idx, nm in enumerate(canary_names):
        cnt = base + (1 if idx < rem else 0)
        if cnt <= 0:
            continue
        rebuilt.append({"time": tmpl.get("time"), "type": "error", "instance": nm,
                        "count": cnt, "message": tmpl.get("message")})
    rel["events"] = others + rebuilt


def _dependency_tree_for(version: str) -> str:
    """某一版应用对应的依赖树：只有一个 common-model 版本。"""
    return ("[INFO] --- maven-dependency-plugin:3.6.1:tree (default-cli) "
            "@ order-service ---\n"
            "[INFO] com.ecommerce:order-service:jar:3.4.0\n"
            "[INFO] \\- com.ecommerce:common-model:jar:%s:compile\n" % version)


def _prune_dependency_tree(tree: str, artifact: str, version: str) -> str:
    """把依赖树里同一个 artifact 的其它版本去掉，只留锁定的那一份。"""
    lines = []
    for line in (tree or "").splitlines():
        if artifact in line and ":jar:" in line:
            if (":jar:%s:" % version) not in line:
                continue
        lines.append(line)
    return "\n".join(lines) + "\n"


def _storm_back(rel: Dict[str, Any]) -> None:
    """把连接风暴拉回故障态（重启不会让重建错开）。

    established 公式与 helm upgrade 分支、_recompute 的非抖动分支统一：
    min(需求峰值, 下游上限)，被拒数 = 需求 - 已建立。
    """
    storm = rel.get("connection_storm") or {}
    if not storm:
        return
    maxconn = int(storm.get("max_connections") or 150)
    demand = int(storm.get("peak_demand") or 0)
    storm["established"] = min(demand, maxconn)
    storm["rejected"] = max(0, demand - storm["established"])
    storm["reconnect_rate"] = "1420/s"
    storm["rebuild_alignment"] = "0.95"
    storm.pop("model_note", None)


def _refresh_decode_errors(rel: Dict[str, Any]) -> None:
    """按「运行时版本 vs 数据格式」刷新解码类报错。

    运行时与数据结构对不上，解码异常就还在；对上了，报错消失。
    """
    runtime = str(rel.get("runtime_model_version") or "")
    data = str(rel.get("data_model_version") or "")
    template = list(rel.get("error_events_template") or [])
    if not runtime or not data:
        return
    if runtime == data:
        rel["events"] = [e for e in template if str(e.get("type")) != "error"]
        rel["error_rate"] = "0.0%"
    else:
        rel["events"] = template
        rel["error_rate"] = str(rel.get("fault_error_rate") or "6.3%")


def _recompute(rel: Dict[str, Any]) -> None:
    """按当前的配置与实例数，重算派生状态。

    改配置与扩缩容都必须真的改变现场，否则判定器永远看不到变化。
    """
    values = rel.get("config_values") or {}

    # 灰度：事件格式与基线对齐之后，灰度的错误率回到基线水平
    canary_rev = str(rel.get("canary_revision") or "")
    base_rev = str(rel.get("baseline_revision") or "")
    formats = rel.setdefault("revision_formats", {})
    fmt = values.get("order.event-format")
    if fmt and canary_rev:
        formats[canary_rev] = str(fmt)
    base_fmt = formats.get(base_rev, "v1")
    if canary_rev and formats.get(canary_rev) == base_fmt:
        metrics = rel.setdefault("canary_metrics", {})
        base_rate = str(metrics.get("baseline-error-rate") or "0.3%")
        metrics["canary-error-rate"] = base_rate
        rel["error_rate"] = base_rate
        rel["events"] = [e for e in (rel.get("events") or [])
                         if "OrderEventFormatMismatch" not in str(e.get("message", ""))]

    # 解码类报错：运行时与数据结构是否还对得上
    _refresh_decode_errors(rel)

    # 连接风暴：需求峰值 = 实例数 x 连接池上限
    storm = rel.get("connection_storm") or {}
    if not storm:
        return
    pool = int(values.get("datasource.pool-size") or storm.get("pool_size") or 0)
    jitter_raw = str(values.get("datasource.max-lifetime-jitter")
                     or storm.get("rebuild_jitter") or "0%").strip().rstrip("%")
    try:
        jitter = float(jitter_raw)
    except ValueError:
        jitter = 0.0
    instances = int(storm.get("instances") or 0)
    maxconn = int(storm.get("max_connections") or 150)
    demand = instances * pool
    storm["pool_size"] = pool
    storm["peak_demand"] = demand
    storm["rebuild_jitter"] = "%d%%" % int(jitter)
    if demand <= maxconn:
        # 需求本身就在下游上限之内，重建再对齐也打不满
        storm["established"] = demand
        storm["rejected"] = 0
        storm["reconnect_rate"] = "28/s"
        storm.pop("model_note", None)
    elif jitter >= 20:
        # 重建被抖动打散，同一时刻只有个别连接在到期重建。
        # 模拟口径披露：真实工程里 minimumIdle=maximumPoolSize 时稳态连接
        # 就是全池（demand），抖动只打散到期重建、降不了稳态，单靠抖动解不开
        # 打满。这里取 minimumIdle<maximumPoolSize 的口径：稳态连接数取
        # steady_state，established=稳态+并发重建 burst；peak-demand 仍是
        # 全量同时重建的潜在峰值，判定器靠 alignment 识别「峰值不再同时到达」。
        steady = int(storm.get("steady_state") or 80)
        demand_now = steady + _JITTER_REBUILD_BURST
        storm["established"] = min(demand_now, maxconn)
        storm["rejected"] = max(0, demand_now - maxconn)
        storm["reconnect_rate"] = "41/s"
        storm["rebuild_alignment"] = "0.12"
        storm["model_note"] = (
            "模拟口径：稳态连接数取 steady_state=%d（minimumIdle<maximumPoolSize），"
            "established=稳态+并发重建 burst %d；peak-demand %d 是全量同时重建的潜在峰值，"
            "抖动打散到期重建（alignment 0.12），瞬时并发需求远低于峰值。"
            "若 minimumIdle=maximumPoolSize，稳态即全池，单靠抖动解不开打满。"
            % (steady, _JITTER_REBUILD_BURST, demand))
    else:
        storm["established"] = min(demand, maxconn)
        storm["rejected"] = max(0, demand - storm["established"])
        storm["reconnect_rate"] = "1420/s"
        storm["rebuild_alignment"] = "0.95"
        storm.pop("model_note", None)


# --------------------------------------------------------------------------
# 故障类型：配置漂移
# --------------------------------------------------------------------------

@faults.register_injector("release_config_drift")
def _inject_config_drift(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"配置漂移"落到主机上。

    现象要能互相印证：
      - deployctl status 显示不同实例的 config_hash 不一样
      - diff 两个实例的配置能看到具体的差异
      - 有一个实例的行为与其它不同
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    rel = host.setdefault("release", {})
    rel["name"] = str(params.get("app") or "order-service")
    rel["revision"] = str(params.get("revision") or "12")
    rel["ready"] = str(params.get("ready") or "3/3")
    rel["up_to_date"] = str(params.get("up_to_date") or "3")
    rel["available"] = str(params.get("available") or "3")
    instances = []
    for i in range(int(params.get("instances") or 3)):
        instances.append({
            "name": "order-service-%s-%d" % (params.get("hash_prefix", "7c9d4f6b8"), i),
            "revision": str(params.get("revision") or "12"),
            "config_hash": str(params.get("hashes", ["a1b2c3", "a1b2c3", "d4e5f6"])[i]),
        })
    rel["instances"] = instances
    rel["config_diff"] = str(params.get("config_diff") or (
        "--- order-service-7c9d4f6b8-0/config/application.yml\n"
        "+++ order-service-7c9d4f6b8-2/config/application.yml\n"
        "@@\n"
        "-timeout-ms: 3000\n"
        "+timeout-ms: 30000\n"))
    drifted_timeout = int(params.get("timeout_ms") or 30000)
    base_values = {"server.port": "8080", "timeout-ms": "3000",
                   "retry.max-attempts": "3"}
    drifted_values = {"server.port": "8080", "timeout-ms": str(drifted_timeout),
                      "retry.max-attempts": "3"}
    # 路径→实例→内容的映射必须与 diff 头一致：diff 头是
    # --- 实例-0 / +++ 实例-2，/opt/app/config 对应实例-0 生效的旧配置
    # （timeout-ms 3000），/etc/app/config 对应漂移实例-2 的新配置
    # （timeout-ms 30000）。两份文件都给漂移值会让 cat 与 diff 头互相矛盾。
    rel["config_values"] = dict(drifted_values)
    rel["config_files"] = {
        "/opt/app/config/application.yml": _render_config(base_values),
        "/etc/app/config/application.yml": _render_config(drifted_values),
    }
    # 哈希随内容变：rev12 改了超时，config_hash 必须与 rev11 不同。
    # 每个修订带配置快照，走发布系统的回滚才能把配置真正带回去。
    rel["history"] = [
        {"revision": "11", "time": "2026-11-10 09:12:03",
         "author": "ci-bot", "message": "chore: bump timeout to 3000",
         "config_hash": "a1b2c3", "config_values": dict(base_values)},
        {"revision": "12", "time": "2026-11-10 10:41:22",
         "author": "ops-team", "message": "feat: raise downstream timeout to 30000",
         "config_hash": "d4e5f6", "config_values": dict(drifted_values)},
    ]


@faults.register("release_config_drift")
def _resolved_config_drift(world: Dict[str, Any]) -> Tuple[bool, str]:
    """配置漂移消除了吗？

    判据：所有实例的 config_hash 一致。
    不是"接口不报错了"——漂移的实例可能只是慢一点，症状并不明显。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    rel = host.get("release") or {}
    hashes = {str(i.get("config_hash")) for i in (rel.get("instances") or [])}
    if len(hashes) <= 1 and hashes:
        return True, "所有实例的配置已一致"
    return False, "实例配置仍然不一致：%s" % "、".join(sorted(hashes))


# --------------------------------------------------------------------------
# 故障类型：依赖版本冲突
# --------------------------------------------------------------------------

@faults.register_injector("release_dependency_conflict")
def _inject_dependency_conflict(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"依赖版本冲突"落到主机上。

    现象要能互相印证：
      - 报错是解码异常，不是业务异常
      - 依赖树调解后只有声明的新版本，verbose 里旧版本 omitted for conflict
      - 但打包产物（BOOT-INF/lib）里混入的是旧 jar，运行时加载的与声明不一致
      - 库里数据已经是新格式，老代码读不了
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    rel = host.setdefault("release", {})
    rel["name"] = str(params.get("app") or "order-service")
    rel["revision"] = str(params.get("revision") or "13")
    rel["baseline_revision"] = str(params.get("revision") or "13")
    rel["instance_prefix"] = str(params.get("instance_prefix")
                                 or "order-service-7c9d4f6b8")
    rel["instance_count"] = int(params.get("instances") or 3)
    rel["config_hash"] = "a1b2c3"
    rel["canary_count"] = 0
    # 事故时间线里已经发生过的重启次数（如 L56 T+24m 重启三实例）由关卡
    # 显式声明；不声明则为 0。玩家后续的重启在 restart_count 上累加并落盘。
    rel["restart_count"] = int(params.get("restart_count") or 0)
    rel["artifact"] = "com.ecommerce:common-model"
    _rebuild_instances(rel)

    runtime = str(params.get("runtime_model_version") or "2.4.1")
    declared = str(params.get("model_version") or "2.9.0")
    data_version = str(params.get("data_model_version") or "2.9.0")
    rel["runtime_model_version"] = runtime
    rel["effective_dependency"] = "com.ecommerce:common-model:%s" % runtime
    rel["data_model_version"] = data_version
    # BOOT-INF/lib 每个 GA 只有一份 jar——打包产物里混入的是旧 artifact
    # （构建缓存命中旧版本 / shade 插件合并了旧 jar），不是两份并存。
    rel["classpath"] = [
        "BOOT-INF/lib/common-model-%s.jar" % runtime,
        "BOOT-INF/lib/jackson-databind-2.15.2.jar",
    ]
    # Maven nearest-wins 调解后依赖树里同一 GA 只有一个版本；
    # verbose 输出里被调解掉的那份标 omitted for conflict。
    rel["dependency_tree"] = str(params.get("dependency_tree") or (
        "[INFO] --- maven-dependency-plugin:3.6.1:tree (default-cli) @ order-service ---\n"
        "[INFO] com.ecommerce:order-service:jar:3.5.0\n"
        "[INFO] +- com.ecommerce:common-model:jar:2.9.0:compile\n"
        "[INFO] +- com.ecommerce:platform-boot-starter:jar:4.2.0:compile\n"
        "[INFO] |  \\- (com.ecommerce:common-model:jar:2.4.1:runtime "
        "- omitted for conflict with 2.9.0)\n"
        "[INFO] \\- com.fasterxml.jackson.core:jackson-databind:jar:2.15.2:compile\n"))
    rel["schema_state"] = {
        "target": str(params.get("schema_target") or "mysql-order-01"),
        "group": str(params.get("schema_group") or "order-core"),
        "version": str(params.get("schema_version") or "v2"),
        "model_format": data_version,
        "applied_at": str(params.get("schema_applied_at") or "2026-12-08 21:14:06"),
        "applied_by": str(params.get("schema_applied_by")
                          or "pricing-service revision 41 (common-model 2.9.0)"),
        "rows": str(params.get("schema_rows") or "184203"),
        "migration": str(params.get("schema_migration") or "20261208-03"),
    }
    rel["config_values"] = {"order.model-version": declared}
    rel["config_files"] = {
        "/opt/app/config/application.yml": _render_config(rel["config_values"]),
        "/etc/app/config/application.yml": _render_config(rel["config_values"]),
    }
    rel["history"] = [
        {"revision": "12", "time": "2026-12-09 18:02:10", "author": "ci-bot",
         "message": "chore: bump common-model to 2.4.1", "config_hash": "a1b2c3",
         "model_version": "2.4.1"},
        {"revision": "13", "time": "2026-12-10 02:31:55", "author": "ci-bot",
         "message": "feat: bump common-model to 2.9.0", "config_hash": "a1b2c3",
         "model_version": "2.9.0"},
    ]
    rel["events"] = [
        {"time": "2026-12-10 10:41:22", "type": "error",
         "instance": "order-service-7c9d4f6b8-0", "count": 1842,
         "message": "com.ecommerce.common.model.IncompatibleModelVersionException: "
                    "payload model-version 2.9.0 cannot be decoded by runtime "
                    "common-model 2.4.1"},
        {"time": "2026-12-10 10:41:22", "type": "info",
         "instance": "order-service-7c9d4f6b8-1", "count": 0,
         "message": "heartbeat ok"},
    ]
    rel["error_events_template"] = list(rel["events"])
    rel["error_rate"] = str(params.get("error_rate") or "4.7%")
    rel["fault_error_rate"] = rel["error_rate"]


@faults.register("release_dependency_conflict")
def _resolved_dependency_conflict(world: Dict[str, Any]) -> Tuple[bool, str]:
    """依赖冲突解决了吗？

    判据：三个版本必须**对齐**——
      运行时真正加载的 common-model = 配置声明的 model-version
      = 库里数据所用的格式版本。
    只解决其中一个不算解决：把运行时降回老版本，数据还是新格式，
    照样读不出来。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    rel = host.get("release") or {}
    runtime = str(rel.get("runtime_model_version") or "")
    declared = str((rel.get("config_values") or {}).get("order.model-version") or "")
    data = str(rel.get("data_model_version") or "")
    tree = str(rel.get("dependency_tree") or "")
    versions = sorted(set(re.findall(r"common-model:jar:([0-9.]+)", tree)))
    if len(versions) != 1:
        return False, ("依赖树里仍然有多个 common-model 版本：%s"
                       % "、".join(versions))
    if not runtime or runtime != versions[0]:
        return False, "运行时加载的仍是 %s，与依赖树里唯一的那份不一致" % runtime
    if declared and runtime != declared:
        return False, ("运行时（%s）与配置声明的 model-version（%s）不一致"
                       % (runtime, declared))
    if data and runtime != data:
        return False, ("运行时（%s）与库里数据的格式（%s）不一致，"
                       "老代码读不了新数据" % (runtime, data))
    return True, "运行时、配置声明与数据格式三者一致（common-model %s）" % runtime


# --------------------------------------------------------------------------
# 故障类型：灰度不一致
# --------------------------------------------------------------------------

@faults.register_injector("release_canary_incompatible")
def _inject_canary(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"灰度不一致"落到主机上。

    现象要能互相印证：
      - deployctl canary 显示灰度错误率远高于基线
      - deployctl status 显示新旧两个修订同时在跑
      - deployctl events 显示错误**只**出现在灰度那批实例上
      - deployctl history 显示最近一次改的就是事件格式
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    rel = host.setdefault("release", {})
    rel["name"] = str(params.get("app") or "order-service")
    rel["revision"] = str(params.get("base_revision") or "12")
    rel["baseline_revision"] = str(params.get("base_revision") or "12")
    rel["canary_revision"] = str(params.get("revision") or "13")
    rel["instance_prefix"] = str(params.get("instance_prefix")
                                 or "order-service-7c9d4f6b8")
    rel["instance_count"] = int(params.get("replicas") or 10)
    rel["canary_count"] = int(params.get("canary_replicas") or 2)
    rel["config_hash"] = "a1b2c3"
    _rebuild_instances(rel)
    rel["canary_weight"] = str(params.get("canary_weight") or "20%")
    rel["canary_replicas"] = str(rel["canary_count"])
    rel["canary_metrics"] = {
        "canary-error-rate": str(params.get("canary_error_rate") or "12.4%"),
        "baseline-error-rate": str(params.get("baseline_error_rate") or "0.3%"),
    }
    rel["revision_formats"] = {
        str(params.get("base_revision") or "12"): str(params.get("base_event_format") or "v1"),
        str(params.get("revision") or "13"): str(params.get("event_format") or "v2"),
    }
    rel["config_values"] = {
        "order.event-format": str(params.get("event_format") or "v2"),
    }
    rel["config_files"] = {
        "/opt/app/config/application.yml": _render_config(rel["config_values"]),
        "/etc/app/config/application.yml": _render_config(rel["config_values"]),
    }
    rel["history"] = [
        {"revision": "12", "time": "2026-12-10 09:12:03", "author": "ci-bot",
         "message": "chore: release 3.4.0 (order event format v1)",
         "config_hash": "a1b2c3", "event_format": "v1"},
        {"revision": "13", "time": "2026-12-10 14:03:47", "author": "ops-team",
         "message": "feat: switch order event format to v2",
         "config_hash": "a1b2c3", "event_format": "v2"},
    ]
    prefix = str(rel.get("instance_prefix") or "order-service-7c9d4f6b8")
    count = int(rel.get("instance_count") or 10)
    canary_count = int(rel.get("canary_count") or 2)
    first_canary = max(count - canary_count, 0)
    events = [
        {"time": "2026-12-10 14:05:12", "type": "info",
         "instance": "%s-0" % prefix, "count": 0, "message": "heartbeat ok"},
    ]
    for offset in range(canary_count):
        events.append({
            "time": "2026-12-10 14:05:12", "type": "error",
            "instance": "%s-%d" % (prefix, first_canary + offset),
            "count": 486 - offset,
            "message": "com.ecommerce.order.event.OrderEventFormatMismatch: "
                       "expected event-format v1, got v2 (schema id=evt.v2)",
        })
    rel["events"] = events
    rel["error_rate"] = str(params.get("error_rate") or "2.7%")


@faults.register("release_canary_incompatible")
def _resolved_canary(world: Dict[str, Any]) -> Tuple[bool, str]:
    """灰度不一致解决了吗？

    判据：新旧两版的**事件格式一致**了，且灰度错误率回到基线水平。
    不是"错误率降下来了"——把灰度下线也能让整体错误率降下来，
    那是放弃这次发布，不是修好了不兼容。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    rel = host.get("release") or {}
    if int(rel.get("canary_replicas") or 0) < 1:
        return False, "灰度实例已经全部下线——下线灰度是放弃这次发布，不是修复不兼容"
    canary_rev = str(rel.get("canary_revision") or "")
    base_rev = str(rel.get("baseline_revision") or "")
    formats = rel.get("revision_formats") or {}
    canary_fmt = str(formats.get(canary_rev) or "")
    base_fmt = str(formats.get(base_rev) or "")
    if not canary_fmt or not base_fmt:
        return False, "拿不到两个版本的事件格式，无法判断是否兼容"
    if canary_fmt != base_fmt:
        return False, ("灰度（%s）与基线（%s）的事件格式仍不一致"
                       % (canary_fmt, base_fmt))
    metrics = rel.get("canary_metrics") or {}
    canary_rate = str(metrics.get("canary-error-rate") or "")
    base_rate = str(metrics.get("baseline-error-rate") or "")
    if canary_rate != base_rate:
        return False, "灰度错误率 %s 仍高于基线 %s" % (canary_rate, base_rate)
    return True, ("灰度与基线的事件格式已统一（%s），灰度错误率回到 %s"
                  % (base_fmt, canary_rate))


# --------------------------------------------------------------------------
# 故障类型：回滚引发次生故障
# --------------------------------------------------------------------------

@faults.register_injector("release_rollback_mismatch")
def _inject_rollback(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"回滚引发次生故障"落到主机上。

    现象：应用已经回滚到旧版本，但数据层还是新版本的结构，
    旧代码读不懂新数据，报的是解码错误而不是业务错误。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    rel = host.setdefault("release", {})
    rel["name"] = str(params.get("app") or "order-service")
    rel["revision"] = str(params.get("rolled_back_revision") or "12")
    rel["baseline_revision"] = str(params.get("rolled_back_revision") or "12")
    rel["instance_prefix"] = str(params.get("instance_prefix")
                                 or "order-service-7c9d4f6b8")
    rel["instance_count"] = int(params.get("instances") or 3)
    rel["config_hash"] = "a1b2c3"
    rel["canary_count"] = 0
    rel["artifact"] = "com.ecommerce:common-model"
    _rebuild_instances(rel)
    runtime = str(params.get("runtime_model_version") or "2.4.1")
    declared = str(params.get("model_version") or "2.9.0")
    data_version = str(params.get("data_model_version") or "2.9.0")
    rel["runtime_model_version"] = runtime
    rel["effective_dependency"] = "com.ecommerce:common-model:%s" % runtime
    rel["data_model_version"] = data_version
    rel["schema_version"] = str(params.get("schema_version") or "v2")
    rel["classpath"] = ["BOOT-INF/lib/common-model-%s.jar" % runtime]
    rel["dependency_tree"] = (
        "[INFO] com.ecommerce:order-service:jar:3.4.0\n"
        "[INFO] \\- com.ecommerce:common-model:jar:%s:compile\n" % runtime)
    rel["schema_state"] = {
        "target": str(params.get("schema_target") or "mysql-order-01"),
        "group": str(params.get("schema_group") or "order-core"),
        "version": str(params.get("schema_version") or "v2"),
        "model_format": data_version,
        "applied_at": str(params.get("schema_applied_at") or "2026-12-10 14:03:52"),
        "applied_by": str(params.get("schema_applied_by")
                          or "order-service revision 13 (migration 20261210-01)"),
        "rows": str(params.get("schema_rows") or "42680"),
        "migration": str(params.get("schema_migration") or "20261210-01"),
    }
    # 配置中心的值不在应用回滚范围内——回滚只切了应用
    rel["config_values"] = {"order.model-version": declared}
    rel["config_files"] = {
        "/opt/app/config/application.yml": _render_config(rel["config_values"]),
        "/etc/app/config/application.yml": _render_config(rel["config_values"]),
    }
    rel["history"] = [
        {"revision": "11", "time": "2026-12-09 20:40:12", "author": "ci-bot",
         "message": "chore: release 3.3.0 (common-model 2.3.0)",
         "config_hash": "a1b2c3", "model_version": "2.3.0"},
        {"revision": "12", "time": "2026-12-10 09:12:03", "author": "ci-bot",
         "message": "chore: release 3.4.0 (common-model 2.4.1)",
         "config_hash": "a1b2c3", "model_version": "2.4.1"},
        {"revision": "13", "time": "2026-12-10 14:03:47", "author": "ci-bot",
         "message": "feat: release 3.5.0 (common-model 2.9.0 + schema v2)",
         "config_hash": "a1b2c3", "model_version": "2.9.0",
         "schema_version": "v2"},
        {"revision": "12", "time": "2026-12-10 14:17:47", "author": "ops-team",
         "message": "rollback: revert to revision 12", "config_hash": "a1b2c3",
         "model_version": "2.4.1"},
    ]
    rel["events"] = [
        {"time": "2026-12-10 14:18:03", "type": "error",
         "instance": "order-service-7c9d4f6b8-0", "count": 1264,
         "message": "com.ecommerce.common.model.IncompatibleModelVersionException: "
                    "payload model-version 2.9.0 cannot be decoded by runtime "
                    "common-model 2.4.1"},
        {"time": "2026-12-10 14:18:03", "type": "info",
         "instance": "order-service-7c9d4f6b8-1", "count": 0,
         "message": "heartbeat ok"},
    ]
    rel["error_events_template"] = list(rel["events"])
    rel["error_rate"] = str(params.get("error_rate") or "6.3%")
    rel["fault_error_rate"] = rel["error_rate"]


@faults.register("release_rollback_mismatch")
def _resolved_rollback(world: Dict[str, Any]) -> Tuple[bool, str]:
    """回滚引发的次生故障解决了吗？

    判据：应用真正加载的 common-model 必须与**数据结构的格式版本**对上。
    数据已经写成新格式了，往前修（把应用升回去）比往后回滚更正确；
    再回滚一次只会让应用与数据离得更远。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    rel = host.get("release") or {}
    runtime = str(rel.get("runtime_model_version") or "")
    data = str(rel.get("data_model_version") or "")
    declared = str((rel.get("config_values") or {}).get("order.model-version") or "")
    if not runtime:
        return False, "拿不到运行时实际加载的依赖版本"
    if data and runtime != data:
        return False, ("应用（common-model %s）与数据结构（%s）不匹配——"
                       "回滚只回滚了应用，数据没回滚" % (runtime, data))
    if declared and runtime != declared:
        return False, ("运行时（%s）与配置声明的 model-version（%s）不一致"
                       % (runtime, declared))
    return True, "应用与数据结构版本已对齐（common-model %s）" % runtime


# --------------------------------------------------------------------------
# 故障类型：连接重建风暴
# --------------------------------------------------------------------------

@faults.register_injector("release_connection_storm")
def _inject_storm(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"连接重建风暴"落到主机上。

    现象：下游的连接数在发布瞬间被打满并剧烈波动，
    而下游自己并没有变慢——是上游在集体重连。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    rel = host.setdefault("release", {})
    rel["name"] = str(params.get("app") or "order-service")
    rel["revision"] = str(params.get("revision") or "13")
    rel["baseline_revision"] = str(params.get("revision") or "13")
    rel["instance_prefix"] = str(params.get("instance_prefix")
                                 or "order-service-7c9d4f6b8")
    rel["instance_count"] = int(params.get("instances") or 10)
    rel["config_hash"] = "a1b2c3"
    rel["canary_count"] = 0
    _rebuild_instances(rel)
    pool = int(params.get("pool_size") or 50)
    instances = int(rel["instance_count"])
    maxconn = int(params.get("max_connections") or 150)
    demand = instances * pool
    rel["connection_storm"] = {
        "downstream": str(params.get("downstream") or "mysql-order-01"),
        "window": str(params.get("window") or "2026-12-10 15:21:00 ~ 15:26:00"),
        "release_event": str(params.get("release_event")
                             or "2026-12-10 15:22:08 order-service revision 13 rollout"),
        "max_connections": maxconn,
        "established": min(demand, max(0, maxconn - 2)),
        "peak_demand": demand,
        "rejected": max(0, demand - min(demand, max(0, maxconn - 2))),
        "reconnect_rate": str(params.get("reconnect_rate") or "1420/s"),
        "rebuild_alignment": str(params.get("rebuild_alignment") or "0.95"),
        "rebuild_jitter": str(params.get("rebuild_jitter") or "0%"),
        "steady_state": int(params.get("steady_state") or 80),
        "downstream_cpu": str(params.get("downstream_cpu") or "6%"),
        "downstream_p99": str(params.get("downstream_p99") or "3ms"),
        "downstream_slow_queries": str(params.get("downstream_slow_queries") or "0"),
        "instances": instances,
        "pool_size": pool,
    }
    rel["config_values"] = {
        "datasource.pool-size": str(pool),
        "datasource.max-lifetime-ms": str(params.get("max_lifetime_ms") or 300000),
        "datasource.max-lifetime-jitter": str(params.get("rebuild_jitter") or "0%"),
    }
    rel["config_files"] = {
        "/opt/app/config/application.yml": _render_config(rel["config_values"]),
        "/etc/app/config/application.yml": _render_config(rel["config_values"]),
    }
    rel["history"] = [
        {"revision": "12", "time": "2026-12-10 09:12:03", "author": "ci-bot",
         "message": "chore: release 3.4.0", "config_hash": "a1b2c3"},
        {"revision": "13", "time": "2026-12-10 15:22:08", "author": "ci-bot",
         "message": "feat: release 3.5.0", "config_hash": "a1b2c3"},
    ]
    rel["events"] = [
        {"time": "2026-12-10 15:22:11", "type": "error",
         "instance": "order-service-7c9d4f6b8-3", "count": 2104,
         "message": "com.mysql.cj.jdbc.exceptions.SQLNonTransientConnectionException: "
                    "Too many connections (max_connections: 150)"},
        {"time": "2026-12-10 15:22:11", "type": "info",
         "instance": "order-service-7c9d4f6b8-4", "count": 0,
         "message": "heartbeat ok"},
    ]
    rel["error_rate"] = str(params.get("error_rate") or "9.4%")


@faults.register("release_connection_storm")
def _resolved_storm(world: Dict[str, Any]) -> Tuple[bool, str]:
    """连接重建风暴解决了吗？

    判据：下游连接数回落到上限以下，而且**需求峰值不再打满上限**
    ——要么单实例的池子小到乘起来装得下，要么重建时刻已经错开。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    rel = host.get("release") or {}
    storm = rel.get("connection_storm") or {}
    if not storm:
        return False, "找不到连接风暴的状态"
    maxconn = int(storm.get("max_connections") or 150)
    established = int(storm.get("established") or 0)
    rejected = int(storm.get("rejected") or 0)
    demand = int(storm.get("peak_demand") or 0)
    try:
        alignment = float(storm.get("rebuild_alignment") or 0)
    except (TypeError, ValueError):
        alignment = 0.0
    if established >= maxconn * 0.9:
        return False, "下游连接数 %d 仍贴着上限 %d" % (established, maxconn)
    if rejected > 0:
        return False, "仍有 %d 个连接被下游拒绝" % rejected
    if demand > maxconn and alignment > 0.5:
        return False, ("需求峰值 %d 仍超过下游上限 %d，而且重建时刻依然对齐（%.2f）"
                       % (demand, maxconn, alignment))
    if demand > maxconn:
        return True, ("下游连接数回落到 %d/%d，重建被抖动打散（对齐度 %.2f），潜在峰值 %d 不再同时到达"
                      % (established, maxconn, alignment, demand))
    return True, ("下游连接数回落到 %d/%d，需求峰值 %d 不再打满上限"
                  % (established, maxconn, demand))

# -- 变更工程故障判据 ----------------------------------------------------
def _rel(world):
    return world.get("release") or {}


@faults.register("rel_canary_no_criteria")
def _canary_criteria(world):
    cri = (_rel(world).get("canary") or {}).get("criteria") or {}
    ok = float(cri.get("error_rate_max") or 0) > 0 and float(cri.get("burn_max") or 0) > 0
    return ok, "金丝雀判据已量化（错误率+烧录上限）" if ok else "金丝雀无量化判据：推进靠感觉"


@faults.register("rel_auto_rollback_missing")
def _auto_rollback(world):
    cri = (_rel(world).get("canary") or {}).get("criteria") or {}
    ok = cri.get("auto_rollback") == "on"
    return ok, "自动回滚已启用" if ok else "判据触发后仍靠人回滚：MTTR 被人反应时间支配"


@faults.register("rel_flag_big_bang")
def _flag_rollout(world):
    p = (world.get("fault") or {}).get("params") or {}
    flags = (_rel(world).get("flags") or {})
    ok = bool(flags) and all(int(v.get("rollout") or 0) <= int(p.get("max_rollout") or 10) for v in flags.values())
    return ok, "flag 爆炸半径受控（渐进 rollout）" if ok else "flag 一次性全量：变更爆炸半径=整个用户群"


@faults.register("rel_runbook_manual")
def _runbook(world):
    books = (_rel(world).get("runbooks") or {})
    ok = bool(books) and all(v.get("automated") == "on" and v.get("dry_run_ok") for v in books.values())
    return ok, "runbook 已自动化且 dry-run 通过" if ok else "runbook 仍有人工步骤：toil 未消除，执行靠人记忆"


for _t in ("rel_canary_no_criteria", "rel_auto_rollback_missing", "rel_flag_big_bang", "rel_runbook_manual"):
    faults.register_injector(_t)(lambda fault, world: None)
