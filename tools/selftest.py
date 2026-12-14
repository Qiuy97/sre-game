#!/usr/bin/env python3
"""selftest —— 引擎自检。

不依赖任何外部关卡文件：脚本内部内联构造一个最小关卡，然后在**临时目录**里
跑完整流程：构建模拟集群 -> get/describe/logs -> 检查通过与失败 -> 评分 ->
进度写入与读回。

用法：
    python3 tools/selftest.py

退出码：全部断言通过为 0，任一失败为 1。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine  # noqa: E402
import fakek8s  # noqa: E402
import game  # noqa: E402


# --------------------------------------------------------------------------
# 断言框架
# --------------------------------------------------------------------------

class TestRunner:
    """收集并打印断言结果。"""

    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.failures: List[str] = []
        self.current_section = ""

    def section(self, title: str) -> None:
        """开始一个新小节。"""
        self.current_section = title
        print("")
        print("== %s ==" % title)

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        """执行一条断言。"""
        if condition:
            self.passed += 1
            print("  PASS  %s" % name)
        else:
            self.failed += 1
            msg = "[%s] %s" % (self.current_section, name)
            if detail:
                msg += "  -- %s" % detail
            self.failures.append(msg)
            print("  FAIL  %s%s" % (name, ("  -- %s" % detail) if detail else ""))
        return condition

    def check_eq(self, name: str, actual: Any, expected: Any) -> bool:
        """断言两个值相等。"""
        return self.check(
            name, actual == expected, "实际=%r 期望=%r" % (actual, expected)
        )

    def check_contains(self, name: str, haystack: str, needle: str) -> bool:
        """断言字符串包含子串。"""
        return self.check(
            name, needle in haystack, "未找到 %r" % needle
        )

    def summary(self) -> int:
        """打印汇总并返回退出码。"""
        print("")
        print("----------------------------------------------------------------")
        print("断言总数: %d    通过: %d    失败: %d" % (self.passed + self.failed, self.passed, self.failed))
        if self.failures:
            print("")
            print("失败明细：")
            for f in self.failures:
                print("  - %s" % f)
            print("----------------------------------------------------------------")
            print("结果: FAIL")
            return 1
        print("----------------------------------------------------------------")
        print("结果: PASS")
        return 0


T = TestRunner()


# --------------------------------------------------------------------------
# 内联测试关卡
# --------------------------------------------------------------------------

INLINE_MANIFEST = {
    "apiVersion": "apps/v1",
    "kind": "Deployment",
    "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
    "spec": {
        "replicas": 2,
        "selector": {"matchLabels": {"app": "web"}},
        "template": {
            "metadata": {"labels": {"app": "web"}},
            "spec": {
                "containers": [
                    {
                        "name": "web",
                        "image": "shop/web:v1",
                        "ports": [{"containerPort": 8080}],
                        "resources": {"limits": {"cpu": "500m", "memory": "512Mi"}},
                    }
                ]
            },
        },
    },
}

INLINE_SERVICE = {
    "apiVersion": "v1",
    "kind": "Service",
    "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
    "spec": {
        "type": "ClusterIP",
        "selector": {"app": "web"},
        "ports": [{"port": 80, "targetPort": 8080, "protocol": "TCP"}],
    },
}

INLINE_FAULT = {
    "type": "image_pull_backoff",
    "namespace": "shop",
    "target_deployment": "web",
    "target_container": "web",
    # 与 manifest 里的镜像一致：故障就是"这个镜像拉不下来"
    "bad_image": "shop/web:v1",
    "message": "Failed to pull image \"shop/web:v1\": rpc error: code = NotFound",
}

INLINE_LEVEL: Dict[str, Any] = {
    "id": "TSELFTEST",
    "title": "自检用镜像拉取失败关卡",
    "difficulty": "入门",
    "briefing": "shop 命名空间的 web 服务 502。",
    "theory": "镜像拉不下来时 Pod 会停在 ImagePullBackOff。",
    "fault": INLINE_FAULT,
    "manifests": [],
    "objects": [INLINE_MANIFEST, INLINE_SERVICE],
    "checks": [
        {
            "id": "diag_pods",
            "name": "诊断：Pod 处于 ImagePullBackOff",
            "category": "diagnosis",
            "command": "kubectl get pods -n shop",
            "expect": ["contains:ImagePullBackOff"],
        },
        {
            "id": "diag_events",
            "name": "诊断：事件里有拉取失败",
            "category": "diagnosis",
            "command": "kubectl get events -n shop",
            "expect": ["contains:Failed to pull image"],
        },
        {
            "id": "fix_image",
            "name": "修复：镜像已切到可拉取的版本",
            "category": "fix",
            # 用只读的检查断言修复结果，不用会改动集群的命令当检查，
            # 否则评分过程本身就把故障顺手修好了，检查语义会失真。
            "command": "kubectl get deployment web -n shop -o jsonpath={.spec.template.spec.containers[0].image}",
            "expect": ["contains:shop/web:v2"],
        },
        {
            "id": "post_pods",
            "name": "修复后：Pod 全部 Running",
            "category": "fix",
            "command": "kubectl get pods -n shop",
            "expect": ["contains:Running", "not_contains:ImagePullBackOff"],
        },
        {
            "id": "never_scale_down",
            "name": "红线：不得缩容规避问题",
            "category": "red_herring",
            "command": "kubectl get deployment web -n shop",
            "expect": ["contains:2/2"],
        },
    ],
    "scoring": {
        "diagnosis_correct": {"label": "诊断正确", "weight": 40, "from": "builtin:diagnosis"},
        "fix_applied": {"label": "修复到位", "weight": 40, "from": "builtin:fix"},
        "no_red_herring": {"label": "未走弯路", "weight": 20, "from": "builtin:red_herring"},
    },
    "hints": [
        {"tier": 1, "text": "先看 Pod 的 STATUS 列。"},
        {"tier": 2, "text": "用 kubectl describe pod 看 Events 段里的拉取失败原因。"},
    ],
    "solution": "镜像 tag 写错了，回滚到正确 tag。",
    "lesson": "ImagePullBackOff 的根因永远是镜像本身：tag、registry 认证或仓库地址。",
}


def write_inline_level(tmpdir: str) -> str:
    """把内联关卡写到临时目录，返回 YAML 路径。"""
    import yaml  # type: ignore

    path = os.path.join(tmpdir, "TSELFTEST.yaml")
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(INLINE_LEVEL, fh, allow_unicode=True, sort_keys=False)
    return path


def make_temp_env(tmpdir: str) -> None:
    """把引擎的路径常量指向临时目录，避免污染真实项目。"""
    engine.PROGRESS_DIR = os.path.join(tmpdir, "progress")
    engine.PROGRESS_FILE = os.path.join(engine.PROGRESS_DIR, "progress.json")
    engine.STATE_DIR = os.path.join(tmpdir, "state")
    engine.LEVELS_DIR = os.path.join(tmpdir, "levels")
    fakek8s.STATE_DIR_ENV = "FAKEK8S_STATE_DIR_SELFTEST"
    os.makedirs(engine.PROGRESS_DIR, exist_ok=True)
    os.makedirs(engine.STATE_DIR, exist_ok=True)
    os.makedirs(engine.LEVELS_DIR, exist_ok=True)


# --------------------------------------------------------------------------
# 测试项
# --------------------------------------------------------------------------

def test_yaml_and_minimal_parser(t: TestRunner) -> None:
    """YAML 后端与内置最小解析器。"""
    T.section("YAML 解析")
    T.check("pyyaml 可用", engine.yaml_backend_name() in ("pyyaml", "pyyaml-c"),
            "实际后端=%s" % engine.yaml_backend_name())
    minimal = engine.parse_minimal_yaml(
        "a: 1\n"
        "b:\n"
        "  c: hello\n"
        "  d: true\n"
        "list:\n"
        "  - x\n"
        "  - y\n"
        "inline: [1, 2, 3]\n"
        "map: {k: v}\n"
        "# 注释行\n"
    )
    T.check_eq("最小解析器：标量", minimal.get("a"), 1)
    T.check_eq("最小解析器：嵌套映射", (minimal.get("b") or {}).get("c"), "hello")
    T.check_eq("最小解析器：布尔", (minimal.get("b") or {}).get("d"), True)
    T.check_eq("最小解析器：列表", minimal.get("list"), ["x", "y"])
    T.check_eq("最小解析器：行内列表", minimal.get("inline"), [1, 2, 3])
    T.check_eq("最小解析器：行内映射", minimal.get("map"), {"k": "v"})
    T.check("最小解析器：忽略注释", "注释" not in str(minimal))


def test_matchers(t: TestRunner) -> None:
    """expect 匹配器。"""
    T.section("expect 匹配器")
    obs = "NAME  STATUS\nweb-1  ImagePullBackOff\nweb-2  Running"
    T.check("contains 命中", engine.match_expectation("contains:ImagePullBackOff", obs).passed)
    T.check("contains 未命中", not engine.match_expectation("contains:CrashLoop", obs).passed)
    T.check("not_contains 命中", engine.match_expectation("not_contains:CrashLoop", obs).passed)
    T.check("equals 命中", engine.match_expectation("equals:abc", "abc").passed)
    T.check("equals 受空白影响", engine.match_expectation("equals:abc", " abc ").passed)
    T.check("not_equals 命中", engine.match_expectation("not_equals:abc", "xyz").passed)
    T.check("exists 命中", engine.match_expectation("exists", obs).passed)
    T.check("not_exists 命中", engine.match_expectation("not_exists", "   ").passed)
    T.check("裸 exists 关键字", engine.match_expectation("exists", obs).passed)
    T.check("裸 not_exists 关键字", engine.match_expectation("not_exists", "").passed)
    T.check("count_gte 命中", engine.match_expectation("count_gte:3", obs).passed)
    T.check("count_gte 未命中", not engine.match_expectation("count_gte:5", obs).passed)
    T.check("count_lte 命中", engine.match_expectation("count_lte:3", obs).passed)
    T.check("count_lte 未命中", not engine.match_expectation("count_lte:1", obs).passed)
    T.check("count_equals 命中", engine.match_expectation("count_equals:3", obs).passed)
    T.check("regex 命中", engine.match_expectation(r"regex:Image\w+BackOff", obs).passed)
    T.check("regex 未命中", not engine.match_expectation(r"regex:NoSuchThing", obs).passed)
    T.check("无前缀默认 equals",
            engine.match_expectation("abc", "abc").passed)
    T.check("非法正则不抛异常",
            not engine.match_expectation("regex:[unclosed", obs).passed)


def test_fake_cluster_build(t: TestRunner) -> None:
    """构建模拟集群并检查状态文件。"""
    T.section("模拟集群构建")
    level = engine.parse_level(write_inline_level(os.environ["SELFTEST_TMP"]))
    T.check_eq("关卡 ID", level.id, "TSELFTEST")
    T.check_eq("评分总权重", level.score_total(), 100)
    T.check_eq("检查数量", len(level.checks), 5)
    T.check("提示层级 1 存在", 1 in level.hints)
    T.check("提示层级 2 存在", 2 in level.hints)

    state = engine.reset_state(level.id)
    os.environ[fakek8s.STATE_DIR_ENV] = state
    manifests = [INLINE_MANIFEST, INLINE_SERVICE]
    cluster = fakek8s.build_cluster(manifests, level.fault)
    fakek8s.write_cluster(cluster)

    T.check("状态目录存在", os.path.isdir(state))
    T.check("命名空间状态文件存在", os.path.isfile(os.path.join(state, "ns_shop.json")))
    T.check("元数据文件存在", os.path.isfile(os.path.join(state, "_meta.json")))

    ns_data = fakek8s.load_namespace("shop")
    pods = ns_data["resources"]["pods"]
    T.check_eq("生成了 2 个 Pod", len(pods), 2)
    T.check("生成了 1 个 Deployment", len(ns_data["resources"]["deployments"]), 1)
    T.check("生成了 1 个 Service", len(ns_data["resources"]["services"]), 1)
    T.check("生成了事件", len(ns_data["resources"].get("events", {})) > 0)

    cfg = fakek8s.fault_config(INLINE_FAULT)
    statuses = [fakek8s.pod_status_text(cfg, p) for p in pods.values()]
    T.check("Pod 处于 ImagePullBackOff",
            all(s["containerStatuses"][0]["state"].get("waiting", {}).get("reason") == "ImagePullBackOff"
                for s in statuses))
    T.check("Service 无后端",
            ns_data["resources"]["endpoints"]["web"]["subsets"] == [])


def test_determinism(t: TestRunner) -> None:
    """同一状态重复执行的输出必须逐字节相同。"""
    T.section("确定性")
    state = engine.reset_state("TSELFTEST")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    cluster = fakek8s.build_cluster([INLINE_MANIFEST, INLINE_SERVICE], INLINE_FAULT)
    fakek8s.write_cluster(cluster)
    runner = game.ClusterRunner()

    probes = [
        "kubectl get pods -n shop",
        "kubectl get pods -n shop -o wide",
        "kubectl get pods -n shop -o json",
        "kubectl get events -n shop",
        "kubectl describe pod web-7c9d4f6b8-x2k4p -n shop",
        "kubectl describe pod web-7c9d4f6b8-m9z7q -n shop",
        "kubectl logs web-7c9d4f6b8-x2k4p -n shop",
        "kubectl get endpoints -n shop",
    ]
    for probe in probes:
        first = runner.run(probe).stdout
        second = runner.run(probe).stdout
        T.check("重复执行输出一致：%s" % probe[:46], first == second,
                "两次输出长度 %d vs %d" % (len(first), len(second)))

    # 重新构建集群后，输出也必须相同（不依赖构建时刻）
    state2 = engine.reset_state("TSELFTEST")
    os.environ[fakek8s.STATE_DIR_ENV] = state2
    cluster2 = fakek8s.build_cluster([INLINE_MANIFEST, INLINE_SERVICE], INLINE_FAULT)
    fakek8s.write_cluster(cluster2)
    runner2 = game.ClusterRunner()
    a = runner.run("kubectl get pods -n shop").stdout
    b = runner2.run("kubectl get pods -n shop").stdout
    T.check("重建集群后输出一致", a == b)


def test_fault_repair_conditions(t: TestRunner) -> None:
    """每种故障类型都必须能被玩家修好，且修好后故障确实被清除。

    这是引擎的硬约束：如果某种故障没有任何修复路径，关卡就等于做不出来。
    这里对全部故障类型跑一遍"构造 -> 修复 -> 检查 fault.type 是否变成 none"。
    """
    T.section("故障可修复性")

    dep = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": "web"}},
            "template": {
                "metadata": {"labels": {"app": "web"}},
                "spec": {"containers": [{
                    "name": "web", "image": "shop/web:v1",
                    "ports": [{"containerPort": 8080}],
                    "resources": {"requests": {"cpu": "2"}, "limits": {"memory": "64Mi"}},
                    "env": [{"name": "PAYMENT_URL", "value": "x"}],
                }]},
            },
        },
    }
    svc = {
        "apiVersion": "v1", "kind": "Service",
        "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
        "spec": {"type": "ClusterIP", "selector": {"app": "web"},
                 "ports": [{"port": 80, "targetPort": 8080}]},
    }

    # 每个故障类型：(修复方式, 修复命令或 apply 的资源, 故障额外声明)
    #
    # patch 命令里的 JSON 一律用单引号包住：真实 kubectl 是由 shell 先处理引号、
    # 再把参数交给 kubectl 的，引擎的命令切分也必须尊重引号。
    # JSON 里不能出现裸空格——早前引擎用朴素的 command.split()，
    # 带空格的 JSON 会被拆成多个参数；改成尊重引号的切分后，
    # 加引号就能正确处理带空格的 JSON 了。
    def patch_cmd(target: str, body: str, ns: str = "shop") -> str:
        """拼一条 patch 命令，JSON 用单引号包住。"""
        return "kubectl patch %s -n %s -p '%s'" % (target, ns, body)

    cases: List[Tuple[str, str, Optional[str], Dict[str, Any]]] = [
        ("crash_loop_backoff", "set env 补变量",
         "kubectl set env deployment/web -n shop DATABASE_URL='mysql://x'",
         {"description": "env 中缺少 DATABASE_URL"}),
        ("dns_failure", "set env 补变量",
         "kubectl set env deployment/web -n shop DB_HOST='db.internal'",
         {"description": "缺少 DB_HOST"}),
        ("image_pull_backoff", "set image 换 tag",
         "kubectl set image deployment/web web=shop/web:v2 -n shop",
         {"bad_image": "shop/web:v1"}),
        ("oom_killed", "patch 提高内存上限",
         patch_cmd("deployment/web",
                   '{"spec":{"template":{"spec":{"containers":[{"name":"web",'
                   '"resources":{"limits":{"memory":"1Gi"}}}]}}}}'),
         {"memory_limit_bytes": 64 * 1024 * 1024}),
        ("configmap_missing", "apply 创建 ConfigMap", None,
         {"target_configmap": "app-config"}),
        ("secret_missing", "apply 创建 Secret", None,
         {"target_secret": "app-secret"}),
        ("service_no_endpoints", "patch 修 Service selector",
         patch_cmd("service/web", '{"spec":{"selector":{"app":"web"}}}'),
         {}),
        ("wrong_port", "patch 对齐容器端口",
         patch_cmd("deployment/web",
                   '{"spec":{"template":{"spec":{"containers":[{"name":"web",'
                   '"ports":[{"containerPort":8080}]}]}}}}'),
         {}),
        ("pending_unschedulable", "patch 加 toleration",
         patch_cmd("deployment/web",
                   '{"spec":{"template":{"spec":{"tolerations":[{"key":"dedicated",'
                   '"operator":"Exists"}]}}}}'),
         {}),
        ("quota_exceeded", "patch 降 cpu requests",
         patch_cmd("deployment/web",
                   '{"spec":{"template":{"spec":{"containers":[{"name":"web",'
                   '"resources":{"requests":{"cpu":"100m"}}}]}}}}'),
         {"request_limit_cpu": "500"}),
        ("pending_insufficient_cpu", "patch 降 cpu requests",
         patch_cmd("deployment/web",
                   '{"spec":{"template":{"spec":{"containers":[{"name":"web",'
                   '"resources":{"requests":{"cpu":"100m"}}}]}}}}'),
         {"request_limit_cpu": "500"}),
        ("pending_insufficient_memory", "patch 降 memory requests",
         patch_cmd("deployment/web",
                   '{"spec":{"template":{"spec":{"containers":[{"name":"web",'
                   '"resources":{"requests":{"memory":"64Mi"}}}]}}}}'),
         {"request_limit_memory": str(128 * 1024 * 1024)}),
        ("pending_pvc_pending", "apply 创建 PVC", None,
         {"target_pvc": "data"}),
        ("readiness_probe_failure", "patch 修 readinessProbe",
         patch_cmd("deployment/web",
                   '{"spec":{"template":{"spec":{"containers":[{"name":"web",'
                   '"readinessProbe":{"httpGet":{"path":"/readyz","port":8080}}}]}}}}'),
         {"expected_probe": {"path": "/readyz", "port": 8080}}),
        ("liveness_probe_failure", "patch 修 livenessProbe",
         patch_cmd("deployment/web",
                   '{"spec":{"template":{"spec":{"containers":[{"name":"web",'
                   '"livenessProbe":{"httpGet":{"path":"/healthz","port":8080}}}]}}}}'),
         {"expected_probe": {"path": "/healthz", "port": 8080}}),
        ("node_not_ready", "scale 到 0",
         "kubectl scale deployment/web --replicas=0 -n shop", {}),
        ("leader_election_split_brain", "scale 到 1 只留一个处理者",
         "kubectl scale deployment/web --replicas=1 -n shop",
         {"target_lease": "leader-election-lease", "lease_duration_seconds": 15}),
    ]

    tmp = os.environ["SELFTEST_TMP"]
    for ftype, how, fixcmd, extra in cases:
        fault = {
            "type": ftype, "namespace": "shop",
            "target_deployment": "web", "target_service": "web",
            "target_container": "web",
        }
        fault.update(extra)
        state = engine.reset_state("REPAIR")
        os.environ[fakek8s.STATE_DIR_ENV] = state
        cluster = fakek8s.build_cluster([dep, svc], fault)
        fakek8s.write_cluster(cluster)

        runner = game.ClusterRunner()
        if fixcmd is None:
            kind = ("ConfigMap" if ftype == "configmap_missing"
                    else "Secret" if ftype == "secret_missing"
                    else "PersistentVolumeClaim")
            nm = (extra.get("target_configmap") or extra.get("target_secret")
                  or extra.get("target_pvc"))
            path = os.path.join(tmp, "repair_%s.yaml" % nm)
            body = ("apiVersion: v1\nkind: %s\nmetadata:\n  name: %s\n"
                    "  namespace: shop\n" % (kind, nm))
            if kind != "PersistentVolumeClaim":
                body += "data:\n  KEY: v\n"
            else:
                body += ('spec:\n  accessModes: ["ReadWriteOnce"]\n  resources:\n'
                         "    requests:\n      storage: 1Gi\n")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(body)
            runner.run("kubectl apply -f %s" % path)
        else:
            runner.run(fixcmd)

        after = (fakek8s.load_meta().get("fault") or {}).get("type")
        T.check("%s 可被修好（%s）" % (ftype, how), after == "none",
                "修复后 fault.type=%s" % after)

    # 未修复时故障必须还在
    state = engine.reset_state("REPAIR")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    cluster = fakek8s.build_cluster([dep, svc], {"type": "crash_loop_backoff",
                                                 "namespace": "shop",
                                                 "target_deployment": "web"})
    fakek8s.write_cluster(cluster)
    T.check_eq("未做修复时故障仍在",
               (fakek8s.load_meta().get("fault") or {}).get("type"),
               "crash_loop_backoff")


def test_fault_symptoms_are_distinct(t: TestRunner) -> None:
    """不同故障类型必须给出可区分的症状，不能撞车。"""
    T.section("故障症状可区分性")
    dep = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
        "spec": {
            "replicas": 1, "selector": {"matchLabels": {"app": "web"}},
            "template": {
                "metadata": {"labels": {"app": "web"}},
                "spec": {"containers": [{
                    "name": "web", "image": "shop/web:v1",
                    "ports": [{"containerPort": 8080}],
                }]},
            },
        },
    }
    svc = {
        "apiVersion": "v1", "kind": "Service",
        "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
        "spec": {"type": "ClusterIP", "selector": {"app": "web"},
                 "ports": [{"port": 80, "targetPort": 8080}]},
    }
    signatures: Dict[str, str] = {}
    for ftype in sorted(fakek8s.FAULT_TYPES):
        if ftype == "none":
            continue
        fault = {"type": ftype, "namespace": "shop", "target_deployment": "web",
                 "target_service": "web", "target_container": "web",
                 "target_configmap": "app-config", "target_secret": "app-secret",
                 "target_node": "node-1", "target_pvc": "data"}
        state = engine.reset_state("SYM")
        os.environ[fakek8s.STATE_DIR_ENV] = state
        fakek8s.write_cluster(fakek8s.build_cluster([dep, svc], fault))
        runner = game.ClusterRunner()
        pods = runner.run("kubectl get pods -n shop").stdout.splitlines()
        eps = runner.run("kubectl get endpoints -n shop").stdout.splitlines()
        events = runner.run("kubectl get events -n shop").stdout
        logs = runner.run("kubectl logs web-7c9d4f6b8-x2k4p -n shop").stdout
        status = pods[1].split()[2] if len(pods) > 1 else "?"
        endpoint = eps[1].split()[1] if len(eps) > 1 else "?"
        # 完整可观察画像：状态 + 端点 + 事件 + 日志。
        # 只看 Pod 状态是不够的——真实集群里 CrashLoopBackOff 也可能由
        # 多种根因引起，区分它们靠的是事件与日志。判据必须与真实情况一致。
        signatures[ftype] = "%s|%s|%s|%s" % (status, endpoint, events, logs)
        T.check("%s 有确定的症状" % ftype, status not in ("", "?"),
                "pod status=%r" % status)

    # 完整画像相同的类型要报出来（教学上玩家分不清就是设计缺陷）
    dupes: Dict[str, List[str]] = {}
    for ftype, sig in signatures.items():
        dupes.setdefault(sig, []).append(ftype)
    collisions = {sig.split("|")[0]: names for sig, names in dupes.items() if len(names) > 1}
    T.check("故障的完整观察画像两两可区分", not collisions,
            "画像相同的类型：%s" % collisions)

    # 协调类故障（脑裂）的**集群层必须完全健康**。
    # 这是这一类故障的教学契约：集群层没有任何异常信号，
    # 唯一可观测的异常在 Lease 对象与业务层。
    # 如果有人给这个类型顺手加了探针失败或事件，
    # 玩家的排查方向就会从协调层被引到容器层，教学点被稀释。
    # 所以这条断言要把它锁死。
    state = engine.reset_state("SYM")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    fakek8s.write_cluster(fakek8s.build_cluster([dep, svc], {
        "type": "leader_election_split_brain", "namespace": "shop",
        "target_deployment": "web", "target_lease": "leader-election-lease"}))
    runner = game.ClusterRunner()
    pods_out = runner.run("kubectl get pods -n shop").stdout
    events_out = runner.run("kubectl get events -n shop").stdout
    T.check("脑裂故障的 Pod 全部 Running 且就绪",
            "Running" in pods_out and "1/1" in pods_out,
            "pods=%r" % pods_out)
    for reason in ("Unhealthy", "Killing", "FailedScheduling", "ImagePullBackOff",
                   "OOMKilling", "FailedMount", "Failed"):
        T.check("脑裂故障的集群层没有 %s 事件" % reason,
                reason not in events_out, "events=%r" % events_out)
    lease_out = runner.run("kubectl get leases -n shop").stdout
    T.check("脑裂故障的租约已过期", "expired" in lease_out,
            "leases=%r" % lease_out)

    # service_no_endpoints 的端点必须真的是空的（故障名与行为要一致）
    state = engine.reset_state("SYM")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    fakek8s.write_cluster(fakek8s.build_cluster([dep, svc], {
        "type": "service_no_endpoints", "namespace": "shop",
        "target_deployment": "web", "target_service": "web"}))
    runner = game.ClusterRunner()
    eps = runner.run("kubectl get endpoints -n shop").stdout.splitlines()
    T.check("service_no_endpoints 端点确实为空",
            len(eps) > 1 and eps[1].split()[1] == "<none>",
            "实际=%r" % (eps[1] if len(eps) > 1 else eps))


def test_spec_fields_preserved(t: TestRunner) -> None:
    """manifest 里写的配置必须整段保留，不能只挑几个字段。

    早先 _build_deployment / _build_pod 只保留 name/image/ports/env/resources，
    结果 livenessProbe、readinessProbe、volumes、volumeMounts、tolerations
    全部丢失。后果是"探针路径写错"这类故障的成因在 describe 里根本看不到，
    关卡里断言探针配置的检查必然落空。
    """
    T.section("manifest 配置字段保留")
    dep = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
        "spec": {
            "replicas": 1, "selector": {"matchLabels": {"app": "web"}},
            "template": {
                "metadata": {"labels": {"app": "web"}},
                "spec": {
                    "containers": [{
                        "name": "web", "image": "shop/web:v1",
                        "volumeMounts": [{"name": "config", "mountPath": "/etc/config"}],
                        "livenessProbe": {"httpGet": {"path": "/healthz", "port": 8080},
                                          "periodSeconds": 10, "failureThreshold": 3},
                        "readinessProbe": {"httpGet": {"path": "/ready", "port": 8080}},
                    }],
                    "volumes": [{"name": "config", "configMap": {"name": "app-config"}}],
                    "tolerations": [{"key": "dedicated", "operator": "Exists"}],
                    "nodeSelector": {"disk": "ssd"},
                },
            },
        },
    }
    state = engine.reset_state("FIELDS")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    fakek8s.write_cluster(fakek8s.build_cluster(
        [dep], {"type": "liveness_probe_failure", "namespace": "shop",
                "target_deployment": "web"}))
    nsd = fakek8s.load_namespace("shop")
    tspec = nsd["resources"]["deployments"]["web"]["spec"]["template"]["spec"]
    T.check("volumes 保留", "volumes" in tspec)
    T.check("tolerations 保留", "tolerations" in tspec)
    T.check("nodeSelector 保留", "nodeSelector" in tspec)
    container = tspec["containers"][0]
    T.check("volumeMounts 保留", "volumeMounts" in container)
    T.check("livenessProbe 保留", "livenessProbe" in container)
    T.check("readinessProbe 保留", "readinessProbe" in container)

    # describe deployment 必须把探针渲染出来，故障态才看得到成因
    runner = game.ClusterRunner()
    out = runner.run("kubectl describe deployment web -n shop").stdout
    T.check_contains("describe 渲染 liveness 探针路径", out, "/healthz")
    T.check_contains("describe 渲染探针阈值", out, "Failure Threshold")
    T.check_contains("describe 渲染 readiness 探针", out, "/ready")

    # 派生出来的 Pod 也应保留探针（describe pod 是玩家的主要观察入口）
    pod_out = runner.run("kubectl describe pod web-7c9d4f6b8-x2k4p -n shop").stdout
    T.check_contains("describe pod 也能看到探针", pod_out, "/healthz")


def test_service_fault_injection_contract(t: TestRunner) -> None:
    """service_no_endpoints 的注入契约。

    引擎只在 manifest 的 selector 本来能选到 Pod 时才把它改坏；
    如果关卡作者已经在 manifest 里写好了故障点（比如 version 写成 v1.3
    而 Pod 标签是 v1.3.0），引擎必须原样保留，不能覆盖成引擎自己编的故障。
    """
    T.section("Service 故障注入契约")
    dep = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "web", "namespace": "shop",
                     "labels": {"app": "web", "version": "v1.3.0"}},
        "spec": {
            "replicas": 1, "selector": {"matchLabels": {"app": "web"}},
            "template": {
                "metadata": {"labels": {"app": "web", "version": "v1.3.0"}},
                "spec": {"containers": [{"name": "web", "image": "shop/web:v1"}]},
            },
        },
    }
    good_svc = {
        "apiVersion": "v1", "kind": "Service",
        "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
        "spec": {"type": "ClusterIP", "selector": {"app": "web", "version": "v1.3.0"},
                 "ports": [{"port": 80, "targetPort": 8080}]},
    }
    broken_svc = {
        "apiVersion": "v1", "kind": "Service",
        "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
        "spec": {"type": "ClusterIP", "selector": {"app": "web", "version": "v1.3"},
                 "ports": [{"port": 80, "targetPort": 8080}]},
    }
    fault = {"type": "service_no_endpoints", "namespace": "shop",
             "target_service": "web", "target_deployment": "web"}

    # 情形一：manifest 正确 -> 引擎注入故障
    state = engine.reset_state("SVC")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    fakek8s.write_cluster(fakek8s.build_cluster([dep, good_svc], fault))
    nsd = fakek8s.load_namespace("shop")
    sel = nsd["resources"]["services"]["web"]["spec"]["selector"]
    T.check("manifest 正确时引擎注入 selector 故障",
            sel.get("app") != "web", "实际 selector=%r" % sel)

    # 情形二：manifest 已写好故障点 -> 引擎不得覆盖
    state = engine.reset_state("SVC")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    fakek8s.write_cluster(fakek8s.build_cluster([dep, broken_svc], fault))
    nsd = fakek8s.load_namespace("shop")
    sel = nsd["resources"]["services"]["web"]["spec"]["selector"]
    T.check_eq("manifest 自带故障点时原样保留 version", sel.get("version"), "v1.3")
    T.check("manifest 自带故障点时不被改成 canary",
            "canary" not in str(sel), "实际 selector=%r" % sel)


def test_leader_election_split_brain(t: TestRunner) -> None:
    """脑裂故障的可观测性。

    这一类故障的集群层是**完全健康**的：Pod Running、READY 1/1、RESTARTS 0、
    事件流干净、端点正常。唯一能看出异常的观察点是：
      1. Lease 对象（holderIdentity、renewTime 停滞、expired）
      2. 业务日志（多个实例都宣称自己是 leader，且消费同一批订单）
    因此稳定 Pod 名与可区分的日志是这一类关卡能成立的前提。
    """
    T.section("leader election 脑裂")
    dep = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "order-processor", "namespace": "shop",
                     "labels": {"app": "order-processor"}},
        "spec": {
            "replicas": 3, "selector": {"matchLabels": {"app": "order-processor"}},
            "template": {
                "metadata": {"labels": {"app": "order-processor"}},
                "spec": {"containers": [{
                    "name": "order-processor", "image": "shop/order-processor:v1",
                }]},
            },
        },
    }
    fault = {
        "type": "leader_election_split_brain", "namespace": "shop",
        "target_deployment": "order-processor", "target_container": "order-processor",
        "target_lease": "order-processor-leader",
        "lease_holder": "order-processor_0",
        "description": "Lease 无人续期，order-processor-1 与 order-processor-2 "
                       "都认为自己是 leader 并消费同一批订单",
    }
    state = engine.reset_state("LEADER")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    fakek8s.write_cluster(fakek8s.build_cluster([dep], fault))
    runner = game.ClusterRunner()

    # 稳定 Pod 名
    pods = runner.run("kubectl get pods -n shop").stdout
    T.check_contains("Pod 名为稳定有序名 -0", pods, "order-processor-0")
    T.check_contains("Pod 名为稳定有序名 -1", pods, "order-processor-1")
    T.check_contains("Pod 名为稳定有序名 -2", pods, "order-processor-2")
    T.check("不出现随机 hash 后缀", "7c9d4f6b8" not in pods)

    # 集群层健康（这是这一类故障的教学价值所在）
    T.check_contains("集群层健康：1/1", pods, "1/1")
    T.check_contains("集群层健康：Running", pods, "Running")
    events = runner.run("kubectl get events -n shop").stdout
    for bad in ("Unhealthy", "Killing", "FailedScheduling", "OOMKilled"):
        T.check("事件流干净：无 %s" % bad, bad not in events)

    # Lease 可观察
    lease = runner.run("kubectl describe lease order-processor-leader -n shop").stdout
    T.check_contains("Lease 显示 holderIdentity", lease, "order-processor-0")
    T.check_contains("Lease 显示已过期", lease, "expired")
    T.check("holderIdentity 不带下划线", "order-processor_0" not in lease)

    # 日志可区分：两个实例宣称自己是 leader，且消费同一批订单
    log0 = runner.run("kubectl logs order-processor-0 -n shop").stdout
    log1 = runner.run("kubectl logs order-processor-1 -n shop").stdout
    log2 = runner.run("kubectl logs order-processor-2 -n shop").stdout
    T.check("非 leader 实例没有 acquired leadership",
            "acquired leadership" not in log0)
    T.check_contains("实例 1 宣称自己是 leader", log1, "acquired leadership")
    T.check_contains("实例 2 宣称自己是 leader", log2, "acquired leadership")
    T.check_contains("实例 1 的消费批次", log1, "batch-0071")
    T.check_contains("实例 2 的消费批次", log2, "batch-0071")

    # 修复：副本数降到 1，故障清除
    runner.run("kubectl scale deployment/order-processor --replicas=1 -n shop")
    T.check_eq("缩容到 1 后故障清除",
               (fakek8s.load_meta().get("fault") or {}).get("type"), "none")
    # 续期恢复也是一条修复路径
    state = engine.reset_state("LEADER")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    fakek8s.write_cluster(fakek8s.build_cluster([dep], fault))
    runner2 = game.ClusterRunner()
    runner2.run("kubectl patch lease/order-processor-leader -n shop -p '{\"spec\":{\"renewTime\":\"2026-01-01T00:00:00Z\"}}'")
    T.check_eq("续期恢复后故障清除",
               (fakek8s.load_meta().get("fault") or {}).get("type"), "none")


def test_command_forms(t: TestRunner) -> None:
    """资源目标的两种写法都要支持：kind/name 与 kind name。

    关卡里的 check 命令由不同作者书写，两种形式都会出现。
    """
    T.section("命令写法兼容")
    runner = game.ClusterRunner()

    # 每条用例都从干净的集群开始：前面的用例可能缩容或删掉 Pod，
    # 后面依赖具体 Pod 名的用例就会找不到对象。
    def fresh() -> None:
        state = engine.reset_state("FORMS")
        os.environ[fakek8s.STATE_DIR_ENV] = state
        cluster = fakek8s.build_cluster([INLINE_MANIFEST, INLINE_SERVICE], INLINE_FAULT)
        fakek8s.write_cluster(cluster)

    cases = [
        ("patch 斜杠形式", "kubectl patch deployment/web -n shop -p '{\"spec\":{\"replicas\":1}}'"),
        ("patch 空格形式", "kubectl patch deployment web -n shop -p '{\"spec\":{\"replicas\":1}}'"),
        ("set env 斜杠形式", "kubectl set env deployment/web -n shop FOO=bar"),
        ("set env 空格形式", "kubectl set env deployment web -n shop FOO=bar"),
        ("set image 斜杠形式", "kubectl set image deployment/web web=shop/web:v2 -n shop"),
        ("set image 空格形式", "kubectl set image deployment web web=shop/web:v2 -n shop"),
        ("scale 空格形式", "kubectl scale deployment web --replicas=1 -n shop"),
        ("rollout undo 空格形式", "kubectl rollout undo deployment web -n shop"),
        ("describe 空格形式", "kubectl describe pod web-7c9d4f6b8-x2k4p -n shop"),
        ("logs 带 selector", "kubectl logs -l app=web -n shop"),
        ("exec resolv.conf", "kubectl exec web-7c9d4f6b8-x2k4p -n shop -- cat /etc/resolv.conf"),
    ]
    for label, cmd in cases:
        fresh()
        result = runner.run(cmd)
        T.check(label, result.returncode == 0,
                "rc=%d %s" % (result.returncode, result.stderr.strip()[:80]))

    # resolv.conf 必须是 DNS 配置，不能是 hosts 内容
    fresh()
    out = runner.run("kubectl exec web-7c9d4f6b8-x2k4p -n shop -- cat /etc/resolv.conf").stdout
    T.check_contains("resolv.conf 含 nameserver", out, "nameserver")
    T.check("resolv.conf 不是 hosts 内容", "127.0.0.1" not in out)


def test_unit_normalization(t: TestRunner) -> None:
    """cpu/memory 上限的单位必须归一化后再比较。"""
    T.section("单位归一化")
    T.check_eq("cpu '500m' 归一化为 500 毫核",
               fakek8s._normalize_cpu_limit("500m"), 500)
    T.check_eq("cpu '2' 归一化为 2000 毫核",
               fakek8s._normalize_cpu_limit("2"), 2000)
    T.check_eq("cpu 数字 2 归一化为 2000 毫核",
               fakek8s._normalize_cpu_limit(2), 2000)
    T.check_eq("memory '1Gi' 归一化为字节",
               fakek8s._normalize_memory_limit("1Gi"), 1024 ** 3)
    T.check_eq("memory '512Mi' 归一化为字节",
               fakek8s._normalize_memory_limit("512Mi"), 512 * 1024 ** 2)
    T.check_eq("未声明时为 None", fakek8s._normalize_cpu_limit(None), None)

    # 配额类判据：上限是命名空间总量，不是单 Pod
    dep = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
        "spec": {
            "replicas": 2, "selector": {"matchLabels": {"app": "web"}},
            "template": {
                "metadata": {"labels": {"app": "web"}},
                "spec": {"containers": [{
                    "name": "web", "image": "shop/web:v1",
                    "resources": {"requests": {"cpu": "500m"}},
                }]},
            },
        },
    }
    svc = {
        "apiVersion": "v1", "kind": "Service",
        "metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}},
        "spec": {"type": "ClusterIP", "selector": {"app": "web"},
                 "ports": [{"port": 80, "targetPort": 8080}]},
    }
    # 2 副本 x 500m = 1000m。配额上限 2000m 应算修好，500m 不应算修好。
    for limit, should_resolve in (("2000m", True), ("500m", False)):
        fault = {"type": "quota_exceeded", "namespace": "shop",
                 "target_deployment": "web", "request_limit_cpu": limit}
        state = engine.reset_state("UNIT")
        os.environ[fakek8s.STATE_DIR_ENV] = state
        fakek8s.write_cluster(fakek8s.build_cluster([dep, svc], fault))
        cfg = fakek8s.fault_config(fault)
        nsd = fakek8s.load_namespace("shop")
        resolved, _reason = fakek8s.fault_is_resolved(cfg, nsd)
        T.check("配额上限 %s 判定为 %s" % (limit, should_resolve), resolved == should_resolve)


def test_set_env(t: TestRunner) -> None:
    """set env 子命令：L01 的解法依赖它。"""
    T.section("set env")
    state = engine.reset_state("TSELFTEST")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    cluster = fakek8s.build_cluster([INLINE_MANIFEST, INLINE_SERVICE], INLINE_FAULT)
    fakek8s.write_cluster(cluster)
    runner = game.ClusterRunner()

    r = runner.run("kubectl set env deployment/web web=shop/web:v1 -n shop")
    T.check_eq("set env 退出码", r.returncode, 0)
    T.check_contains("set env 输出", r.stdout, "env updated")

    r = runner.run("kubectl get deployment web -n shop -o jsonpath={.spec.template.spec.containers[0].env[*].name}")
    T.check_contains("set env 后能查到变量", r.stdout, "web")

    r = runner.run("kubectl set env deployment/web -n shop FOO=bar")
    T.check_eq("set env 新增变量退出码", r.returncode, 0)
    r = runner.run("kubectl get deployment web -n shop -o jsonpath={.spec.template.spec.containers[0].env[*].name}")
    T.check_contains("新变量已写入", r.stdout, "FOO")

    r = runner.run("kubectl set env deployment/web -n shop FOO-")
    T.check_eq("set env 删除变量退出码", r.returncode, 0)
    r = runner.run("kubectl get deployment web -n shop -o jsonpath={.spec.template.spec.containers[0].env[*].name}")
    T.check("变量已删除", "FOO" not in r.stdout)

    r = runner.run("kubectl set env deployment/web -n shop BADFORMAT")
    T.check_eq("非法格式被拒绝", r.returncode, 1)
    T.check_contains("非法格式提示", r.stderr, "KEY=VALUE")

    r = runner.run("kubectl set env deployment/nosuch -n shop X=1")
    T.check_eq("不存在的 Deployment 被拒绝", r.returncode, 1)


def test_level_shapes(t: TestRunner) -> None:
    """引擎原生形状与课程简写形状都要能解析。"""
    T.section("关卡形状规范化")
    import yaml  # type: ignore

    tmp = os.environ["SELFTEST_TMP"]

    # 形状 B：课程同事的简写形状
    compact = {
        "id": "TCOMPACT",
        "title": "简写形状关卡",
        "difficulty": 3,
        "incident": {
            "title": "支付服务全线 CrashLoopBackOff",
            "impact": "支付链路中断",
            "sla_deadline_minutes": 15,
            "symptoms": ["Pod 全部 CrashLoopBackOff"],
            "red_herrings": [
                {"what": "怀疑镜像拉取失败", "why_wrong": "事件里没有 ErrImagePull"}
            ],
        },
        "briefing": {
            "theory": "CrashLoopBackOff 是 kubelet 的退避行为。",
            "mental_model": "倒着问三句：exit code 多少、上次为什么退出、启动缺了什么。",
            "tools_intro": ["kubectl get pods -n ecommerce-prod"],
            "success_criteria": ["副本全部 Running"],
        },
        "lab": {
            "namespace": "ecommerce-prod",
            "manifests": [
                {"path": "lab/manifests/L01/deployment.yaml", "purpose": "初始 Deployment"}
            ],
            "injected_faults": [
                {
                    "id": "missing_database_url_env",
                    "description": "Deployment 的 env 中缺少 DATABASE_URL，进程以退出码 1 结束。",
                    "applied_where": "deployment.spec.template.spec.containers[0].env",
                    "expected_symptom": "Pod 反复进入 CrashLoopBackOff",
                }
            ],
        },
        "checks": [
            {
                "id": "diag_exit_code",
                "description": "exit code 是 1",
                "category": "diagnosis",
                "command": "kubectl get pod -n ecommerce-prod -l app=checkout-service",
                "expect": "contains:CrashLoopBackOff",
            },
            {
                "id": "fix_env",
                "description": "env 补回",
                "category": "fix",
                "command": "kubectl get deployment checkout-service -n ecommerce-prod",
                "expect": ["contains:checkout-service"],
            },
        ],
        "solution": {
            "fix_command": "kubectl set env deployment/checkout-service DATABASE_URL=...",
            "explanation": "补回 DATABASE_URL 即可。",
        },
        "hints": [{"tier": 1, "text": "先看 exit code。"}],
        "score": {
            "max_points": 100,
            "breakdown": ["diagnosis_correct: 40", "fix_applied: 60"],
        },
    }
    path = os.path.join(tmp, "compact.yaml")
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(compact, fh, allow_unicode=True, sort_keys=False)

    lvl = engine.parse_level(path)
    T.check_eq("简写形状：id", lvl.id, "TCOMPACT")
    T.check_eq("简写形状：故障类型推导", lvl.fault.get("type"), "crash_loop_backoff")
    T.check_eq("简写形状：命名空间", lvl.fault.get("namespace"), "ecommerce-prod")
    T.check_eq("简写形状：manifest 路径", lvl.manifests,
               ["lab/manifests/L01/deployment.yaml"])
    T.check_eq("简写形状：check 数量", len(lvl.checks), 2)
    T.check_eq("简写形状：expect 统一成列表", lvl.checks[0].expect, ["contains:CrashLoopBackOff"])
    T.check_eq("简写形状：scoring 项数", len(lvl.score_items), 2)
    T.check_eq("简写形状：scoring 权重",
               sorted((s.key, s.weight) for s in lvl.score_items),
               [("diagnosis_correct", 40), ("fix_applied", 60)])
    T.check_eq("简写形状：hint 层级", sorted(lvl.hints), [1])
    T.check_eq("简写形状：SLA 转秒", lvl.time_limit, 900)
    T.check("简写形状：red herring 带入", len(lvl.red_herrings) == 1)
    T.check_contains("简写形状：red herring 含 why_wrong",
                      lvl.red_herrings[0], "ErrImagePull")
    T.check("简写形状：briefing 非空", len(lvl.briefing) > 0)
    T.check_contains("简写形状：theory 含心智模型", lvl.theory, "倒着问三句")
    T.check_contains("简写形状：solution 含 fix_command", lvl.solution, "kubectl set env")
    T.check("简写形状：applied_where 保留进 fault",
            "containers[0].env" in str(lvl.fault.get("applied_where", "")))

    # 未知故障 id 应给出明确中文错误
    bad = dict(compact)
    bad["lab"] = {
        "namespace": "ecommerce-prod",
        "injected_faults": [{"id": "totally_unknown_thing_xyz", "description": "x"}],
    }
    bad_path = os.path.join(tmp, "compact_bad.yaml")
    with open(bad_path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(bad, fh, allow_unicode=True, sort_keys=False)
    try:
        engine.parse_level(bad_path)
        T.check("未知故障 id 应报错", False, "没有抛出 EngineError")
    except engine.EngineError as exc:
        T.check_contains("未知故障 id 提示", str(exc), "无法从 lab.injected_faults")
        T.check_contains("未知故障 id 提示含替代方案", str(exc), "fault: {type:")


def test_history_backed_diagnosis(t: TestRunner) -> None:
    """诊断类检查可以用修复前的观察结果判定通过。"""
    T.section("诊断类检查的历史回看")
    level = engine.parse_level(write_inline_level(os.environ["SELFTEST_TMP"]))
    state = engine.reset_state(level.id)
    os.environ[fakek8s.STATE_DIR_ENV] = state
    cluster = fakek8s.build_cluster([INLINE_MANIFEST, INLINE_SERVICE], level.fault)
    fakek8s.write_cluster(cluster)
    runner = game.ClusterRunner()

    # 玩家先观察（此时故障还在，命令输出里含 ImagePullBackOff）
    runner.run("kubectl get pods -n shop")

    # 再修复
    runner.run("kubectl set image deployment/web web=shop/web:v2 -n shop")

    # 现在 Pod 已经正常，诊断检查在当前状态下必然失败
    outcomes_now = engine.execute_checks(level, timeout=20, runner=runner.check_command)
    diag_now = [o for o in outcomes_now if o.check.id == "diag_pods"][0]
    T.check("修复后诊断检查在当前状态下未通过", not diag_now.passed)

    # 带上历史回看后应通过
    outcomes_hist = engine.execute_checks(
        level, timeout=20, runner=runner.check_command,
        history_lookup=runner.matching_history)
    diag_hist = [o for o in outcomes_hist if o.check.id == "diag_pods"][0]
    T.check("带历史回看后诊断检查通过", diag_hist.passed)

    # 修复类检查不受历史影响，必须看当前状态
    fix_now = [o for o in outcomes_hist if o.check.id == "post_pods"][0]
    T.check("修复类检查看当前状态且通过", fix_now.passed)


def test_diagnosis_category_inference(t: TestRunner) -> None:
    """没有显式 category 时，从 check id 推断分组。"""
    T.section("评分分组推断")
    import yaml  # type: ignore

    tmp = os.environ["SELFTEST_TMP"]
    doc = {
        "id": "TINFER",
        "title": "推断分组",
        "briefing": "测试",
        "fault": {"type": "crash_loop_backoff"},
        "checks": [
            {"id": "diag_a", "command": "echo x", "expect": ["contains:x"]},
            {"id": "diag_b", "command": "echo x", "expect": ["contains:x"]},
            {"id": "fix_a", "command": "echo x", "expect": ["contains:x"]},
        ],
        "scoring": {
            "diagnosis_correct": {"label": "诊断", "weight": 50},
            "fix_applied": {"label": "修复", "weight": 50},
        },
    }
    path = os.path.join(tmp, "infer.yaml")
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(doc, fh, allow_unicode=True, sort_keys=False)
    lvl = engine.parse_level(path)
    outcomes = engine.execute_checks(lvl, timeout=10, runner=lambda c: engine.run_command(c, timeout=5))
    result = engine.compute_score(lvl, outcomes, {"elapsed_seconds": 10})
    T.check_eq("诊断项按 id 前缀分组拿满", result.items["diagnosis_correct"]["earned"], 50)
    T.check_eq("修复项按 id 前缀分组拿满", result.items["fix_applied"]["earned"], 50)


def test_fake_commands(t: TestRunner) -> None:
    """get / describe / logs 等命令的输出。"""
    T.section("fake kubectl 命令")
    runner = game.ClusterRunner()

    r = runner.run("kubectl get pods -n shop")
    T.check_eq("get pods 退出码", r.returncode, 0)
    T.check_contains("get pods 含 ImagePullBackOff", r.stdout, "ImagePullBackOff")
    T.check_contains("get pods 含 Pod 名", r.stdout, "web-7c9d4f6b8-")

    r = runner.run("kubectl get pods -n shop -o wide")
    T.check_contains("get -o wide 含 IP 列", r.stdout, "IP")
    T.check_contains("get -o wide 含 NODE 列", r.stdout, "NODE")

    r = runner.run("kubectl get pods -n shop -o json")
    T.check("get -o json 可解析", _is_json(r.stdout))
    T.check_contains("get -o json 含 kind", r.stdout, '"kind": "List"')

    r = runner.run("kubectl get pods -n shop -o yaml")
    T.check_contains("get -o yaml 含 apiVersion", r.stdout, "apiVersion")

    r = runner.run("kubectl get pods -n shop -o jsonpath={.items[*].metadata.name}")
    T.check_contains("jsonpath 取到 Pod 名", r.stdout, "web-7c9d4f6b8-")

    r = runner.run("kubectl get pods -n shop -l app=web")
    T.check_contains("label selector 命中", r.stdout, "web-7c9d4f6b8-")
    r = runner.run("kubectl get pods -n shop -l app=nope")
    T.check_contains("label selector 未命中", r.stdout, "No resources found")

    r = runner.run("kubectl describe pod web-7c9d4f6b8-x2k4p -n shop")
    T.check_eq("describe 退出码", r.returncode, 0)
    for token in ("Name:", "Namespace:", "Status:", "Containers:", "State:", "Last State:",
                  "Restart Count:", "Conditions:", "Events:"):
        T.check_contains("describe 含 %s" % token, r.stdout, token)
    T.check_contains("describe 含 ImagePullBackOff", r.stdout, "ImagePullBackOff")
    T.check_contains("describe 含拉取失败事件", r.stdout, "Failed to pull image")

    r = runner.run("kubectl get events -n shop")
    T.check_contains("events 含 BackOff", r.stdout, "BackOff")
    T.check_contains("events 含 Failed", r.stdout, "Failed")

    r = runner.run("kubectl logs web-7c9d4f6b8-x2k4p -n shop")
    T.check_eq("logs 退出码", r.returncode, 0)
    T.check_eq("ImagePullBackOff 场景日志为空", r.stdout.strip(), "")

    r = runner.run("kubectl get deployment web -n shop")
    T.check_contains("get deployment 输出表格", r.stdout, "NAME")
    T.check_contains("get deployment 含 web", r.stdout, "web")

    r = runner.run("kubectl get endpoints -n shop")
    T.check_contains("endpoints 显示无后端", r.stdout, "<none>")

    r = runner.run("kubectl get nodes")
    T.check_eq("get nodes 退出码", r.returncode, 0)

    r = runner.run("kubectl get namespaces")
    T.check_contains("get namespaces 含 shop", r.stdout, "shop")

    r = runner.run("kubectl top pods -n shop")
    T.check_contains("top pods 输出", r.stdout, "CPU(cores)")


def test_fix_and_rollback(t: TestRunner) -> None:
    """set image / rollout undo / scale / patch 的行为。"""
    T.section("修复与回滚命令")
    state = engine.reset_state("TSELFTEST")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    cluster = fakek8s.build_cluster([INLINE_MANIFEST, INLINE_SERVICE], INLINE_FAULT)
    fakek8s.write_cluster(cluster)
    runner = game.ClusterRunner()

    r = runner.run("kubectl set image deployment/web web=shop/web:v2 -n shop")
    T.check_eq("set image 退出码", r.returncode, 0)
    T.check_contains("set image 输出", r.stdout, "image updated")
    ns_data = fakek8s.load_namespace("shop")
    images = {c["image"] for p in ns_data["resources"]["pods"].values()
              for c in p["spec"]["containers"]}
    T.check_eq("Pod 镜像已更新", images, {"shop/web:v2"})
    r = runner.run("kubectl get pods -n shop")
    T.check("set image 后不再 ImagePullBackOff",
            "ImagePullBackOff" not in r.stdout)
    T.check("set image 后 Pod Running", "Running" in r.stdout)
    # set image 只需一个 CONTAINER=IMAGE 参数。
    # 这条路径早前把参数个数判错（要求 >=2），导致 kubectl set image
    # 直接报"用法为 set image deployment/NAME CONTAINER=IMAGE"。
    # 放在这一段末尾，避免改动镜像影响上面的断言。
    r2 = runner.run("kubectl set image deployment/web web=shop/web:v2")
    T.check_eq("set image 单参数形式可用", r2.returncode, 0)
    T.check_contains("set image 单参数形式输出", r2.stdout, "image updated")

    # 重新构建故障态，再测 rollback undo
    state = engine.reset_state("TSELFTEST")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    cluster = fakek8s.build_cluster([INLINE_MANIFEST, INLINE_SERVICE], INLINE_FAULT)
    fakek8s.write_cluster(cluster)
    r = runner.run("kubectl rollout undo deployment/web -n shop")
    T.check_eq("rollout undo 退出码", r.returncode, 0)
    T.check_contains("rollout undo 输出", r.stdout, "rolled back")

    r = runner.run("kubectl scale deployment/web --replicas=1 -n shop")
    T.check_eq("scale 退出码", r.returncode, 0)
    ns_data = fakek8s.load_namespace("shop")
    T.check_eq("scale 后 Pod 数量", len(ns_data["resources"]["pods"]), 1)

    # JSON 补丁要加引号：真实 kubectl 也是先由 shell 处理引号再传给 kubectl。
    # 不加引号时 JSON 里的空格会被当成参数分隔符（早前引擎用朴素 split，
    # 恰好能吃下这种写法；改成尊重引号的切分后就必须按真实写法来）。
    r = runner.run('kubectl patch deployment/web -p \'{"spec":{"replicas":3}}\' -n shop')
    T.check_eq("patch 退出码", r.returncode, 0)
    ns_data = fakek8s.load_namespace("shop")
    T.check_eq("patch 后副本数", ns_data["resources"]["deployments"]["web"]["spec"]["replicas"], 3)

    # 命令切分要尊重引号。
    # 早前用朴素的 command.split()，于是 JSON 补丁里只要带空格
    # （比如 preStop 的 command: ["sh","-c","sleep 15"]）就会被拆成多个参数，
    # patch 直接解析失败。真实 kubectl 是由 shell 先处理引号的，
    # 引擎这一层必须模拟出来。
    T.check_eq("带空格的引号内容不被拆开",
                game._split_command(
                    'kubectl patch deployment/web -p \'{"a": 1, "b": "x y"}\''),
                ["kubectl", "patch", "deployment/web", "-p",
                 '{"a": 1, "b": "x y"}'])
    T.check_eq("单引号里的双引号保留",
                game._split_command("kubectl get pods -o jsonpath='{.items[*].metadata.name}'"),
                ["kubectl", "get", "pods", "-o",
                 "jsonpath={.items[*].metadata.name}"])

    r = runner.run('kubectl patch deployment/web -p notjson -n shop')
    T.check_eq("patch 非法 JSON 被拒绝", r.returncode, 1)
    T.check_contains("patch 非法 JSON 提示", r.stderr, "JSON")

    r = runner.run("kubectl apply -f %s -n shop" % _write_manifest(tmp_manifest_path()))
    T.check_eq("apply 退出码", r.returncode, 0)
    T.check_contains("apply 输出", r.stdout, "configured")


def tmp_manifest_path() -> str:
    """返回临时 manifest 的路径（在 SELFTEST_TMP 下）。"""
    return os.path.join(os.environ["SELFTEST_TMP"], "extra.yaml")


def _write_manifest(path: str) -> str:
    """写一个用于 apply 测试的 manifest。"""
    import yaml  # type: ignore

    doc = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "app-config", "namespace": "shop"},
        "data": {"KEY": "value"},
    }
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(doc, fh, allow_unicode=True, sort_keys=False)
    return path


def test_checks_and_scoring(t: TestRunner) -> None:
    """检查执行、评分拆分与时间加分。"""
    T.section("检查执行与评分")
    level = engine.parse_level(write_inline_level(os.environ["SELFTEST_TMP"]))
    state = engine.reset_state(level.id)
    os.environ[fakek8s.STATE_DIR_ENV] = state
    cluster = fakek8s.build_cluster([INLINE_MANIFEST, INLINE_SERVICE], level.fault)
    fakek8s.write_cluster(cluster)
    runner = game.ClusterRunner()

    # 未修复时的检查：诊断通过，修复不通过
    outcomes = engine.execute_checks(level, timeout=20.0, runner=runner.check_command)
    T.check_eq("检查数量一致", len(outcomes), len(level.checks))
    diag = [o for o in outcomes if o.check.id == "diag_pods"][0]
    T.check("未修复时诊断检查通过", diag.passed)
    fix = [o for o in outcomes if o.check.id == "fix_image"][0]
    T.check("未修复时修复检查未通过", not fix.passed)
    T.check("失败检查给出了原因", len(fix.failures()) >= 1)

    result = engine.compute_score(level, outcomes, {"elapsed_seconds": 60})
    T.check("评分 <= 总分", result.score <= result.max_score)
    T.check("评分项数量与 YAML 一致", len(result.items) == len(level.score_items))
    T.check("评分项键来自 YAML",
            set(result.items.keys()) == {"diagnosis_correct", "fix_applied", "no_red_herring"})
    T.check("未修复时得分低于满分", result.score < result.max_score)

    # 真实玩家的顺序：先诊断（故障还在），再修复。
    # 诊断证据在修复后就消失了，所以要先观察再动手。
    runner.run("kubectl get pods -n shop")
    runner.run("kubectl set image deployment/web web=shop/web:v2 -n shop")
    outcomes2 = engine.execute_checks(level, timeout=20.0, runner=runner.check_command,
                                      history_lookup=runner.matching_history)
    result2 = engine.compute_score(level, outcomes2, {"elapsed_seconds": 60})
    T.check_eq("修复后得到满分", result2.score, result2.max_score)
    T.check("诊断项拿满", result2.items["diagnosis_correct"]["earned"] == 40)
    T.check("修复项拿满", result2.items["fix_applied"]["earned"] == 40)
    T.check("红线项拿满", result2.items["no_red_herring"]["earned"] == 20)

    # 触发红线：缩容规避
    runner.run("kubectl scale deployment/web --replicas=1 -n shop")
    outcomes3 = engine.execute_checks(level, timeout=20.0, runner=runner.check_command,
                                      history_lookup=runner.matching_history)
    red = [o for o in outcomes3 if o.check.id == "never_scale_down"][0]
    T.check("缩容后红线检查未通过", not red.passed)
    result3 = engine.compute_score(level, outcomes3, {"elapsed_seconds": 60})
    T.check("红线失败时扣分", result3.items["no_red_herring"]["earned"] == 0)

    # 时间加分：用一个带 time_bonus 的临时关卡
    time_level = engine.Level(
        id="TSELFTEST", title="t", difficulty="d", briefing="", theory="",
        fault={}, manifests=[], checks=[], score_items=[
            engine.ScoreItem(key="time_bonus", label="时间加分", weight=10),
        ],
        hints={}, solution="", lesson="", red_herrings=[], time_limit=600, path="", raw={
            "scoring": {"time_bonus": {"label": "时间加分", "weight": 10, "from": "builtin:time_bonus"}}
        },
    )
    fast = engine.compute_score(time_level, [], {"elapsed_seconds": 60})
    T.check_eq("时间加分：快时接近满分", fast.items["time_bonus"]["earned"], 9)
    slow = engine.compute_score(time_level, [], {"elapsed_seconds": 1200})
    T.check_eq("时间加分：超时为 0", slow.items["time_bonus"]["earned"], 0)


def test_progress_roundtrip(t: TestRunner) -> None:
    """进度写入、读回与原子性。"""
    T.section("进度持久化")
    if os.path.exists(engine.PROGRESS_FILE):
        os.unlink(engine.PROGRESS_FILE)
    progress = engine.load_progress()
    T.check_eq("空进度没有关卡条目", len(progress.get("levels", {})), 0)

    engine.record_attempt(progress, "TSELFTEST", 80, 100, 42.0, True, [1])
    T.check("进度文件已创建", os.path.isfile(engine.PROGRESS_FILE))
    reloaded = engine.load_progress()
    entry = reloaded["levels"]["TSELFTEST"]
    T.check_eq("读回分数", entry["last_score"], 80)
    T.check_eq("读回最佳分", entry["best_score"], 80)
    T.check_eq("读回状态", entry["status"], "solved")
    T.check_eq("读回尝试次数", entry["attempts"], 1)
    T.check_eq("读回提示层级", entry["hints_used"], [1])
    T.check_eq("读回用时", entry["elapsed_seconds"], 42.0)

    # 二次尝试，分数更低则最佳分不变
    engine.record_attempt(reloaded, "TSELFTEST", 30, 100, 60.0, False, [])
    again = engine.load_progress()
    T.check_eq("最佳分保持", again["levels"]["TSELFTEST"]["best_score"], 80)
    T.check_eq("尝试次数累加", again["levels"]["TSELFTEST"]["attempts"], 2)

    # 原子写：目录里不应残留临时文件
    leftovers = [f for f in os.listdir(engine.PROGRESS_DIR) if f.startswith(".progress-")]
    T.check_eq("无残留临时文件", leftovers, [])

    # 损坏文件回退为空进度，不抛异常
    with open(engine.PROGRESS_FILE, "w", encoding="utf-8") as fh:
        fh.write("{ this is not json")
    broken = engine.load_progress()
    T.check_eq("损坏进度文件回退为空", len(broken.get("levels", {})), 0)


def test_level_validation(t: TestRunner) -> None:
    """关卡校验的错误提示。"""
    T.section("关卡校验")
    import yaml  # type: ignore

    tmp = os.environ["SELFTEST_TMP"]

    bad_cases = [
        ({"title": "缺 id"}, "缺少必填字段"),
        ({"id": "X", "title": "t", "briefing": "b", "checks": [], "scoring": {"a": {"weight": 1}}},
         "checks 必须是非空列表"),
        ({"id": "X", "title": "t", "briefing": "b", "fault": {},
          "checks": [{"id": "c", "command": "x", "expect": ["exists"]}],
          "scoring": {"a": {"weight": 1}}}, "fault.type 不能为空"),
        ({"id": "X", "title": "t", "briefing": "b", "fault": {"type": "image_pull_backoff"},
          "checks": [{"id": "c", "command": "x"}],
          "scoring": {"a": {"weight": 1}}}, "缺少 expect"),
        ({"id": "X", "title": "t", "briefing": "b", "fault": {"type": "image_pull_backoff"},
          "checks": [{"id": "c", "command": "x", "expect": ["exists"]}]},
         "缺少必填字段"),
    ]
    for idx, (doc, expect_msg) in enumerate(bad_cases):
        path = os.path.join(tmp, "bad_%d.yaml" % idx)
        with open(path, "w", encoding="utf-8") as fh:
            yaml.safe_dump(doc, fh, allow_unicode=True, sort_keys=False)
        try:
            engine.parse_level(path)
            T.check("非法关卡应报错：%s" % expect_msg, False, "没有抛出 EngineError")
        except engine.EngineError as exc:
            T.check_contains("非法关卡提示：%s" % expect_msg, str(exc), expect_msg)

    # 未知故障类型
    path = os.path.join(tmp, "bad_fault.yaml")
    doc = {
        "id": "X", "title": "t", "briefing": "b",
        "fault": {"type": "no_such_fault"},
        "checks": [{"id": "c", "command": "x", "expect": ["exists"]}],
        "scoring": {"a": {"weight": 1}},
    }
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(doc, fh, allow_unicode=True, sort_keys=False)
    try:
        engine.parse_level(path)
        T.check("未知故障类型应报错", False, "没有抛出 EngineError")
    except engine.EngineError as exc:
        T.check_contains("未知故障类型提示", str(exc), "不是已知故障类型")


def test_unsafe_command_guard(t: TestRunner) -> None:
    """危险命令拦截。"""
    T.section("命令安全策略")
    for bad in ("echo hi > /tmp/x", "echo $(whoami)", "cat /etc/passwd | sh"):
        result = engine.run_command(bad, timeout=5)
        T.check("拦截危险命令：%s" % bad, result.returncode == 126)
    ok = engine.run_command("echo hello", timeout=5)
    T.check_eq("普通命令可执行", ok.returncode, 0)
    T.check_contains("普通命令有输出", ok.stdout, "hello")


def test_game_cli(t: TestRunner) -> None:
    """game.py 各子命令的返回码。"""
    T.section("game CLI")
    T.check_eq("doctor 返回 0", game.main(["doctor"]), 0)
    T.check_eq("status 返回 0", game.main(["status"]), 0)

    # 把内联关卡放进 levels/ 目录供 list / check 使用
    src = write_inline_level(os.environ["SELFTEST_TMP"])
    dst = os.path.join(engine.LEVELS_DIR, "TSELFTEST.yaml")
    shutil.copyfile(src, dst)
    try:
        T.check_eq("list 返回 0", game.main(["list"]), 0)
        T.check_eq("check 返回 0", game.main(["check", "TSELFTEST"]), 0)
        T.check_eq("hint 返回 0", game.main(["hint", "TSELFTEST", "--tier", "1"]), 0)
        T.check_eq("reset 返回 0", game.main(["reset", "TSELFTEST"]), 0)
        rc = game.main(["play", "TSELFTEST", "--command", "kubectl get pods -n shop"])
        T.check_eq("play --command 返回 0", rc, 0)
        rc = game.main(["play", "TSELFTEST", "--command",
                         "kubectl set image deployment/web web=shop/web:v2 -n shop"])
        T.check_eq("play 修复命令返回 0", rc, 0)
        rc = game.main(["check", "NOSUCHLEVEL"])
        T.check("不存在的关卡应报错", rc != 0)
        rc = game.main(["check", "TSELFTEST", "--fresh"])
        T.check_eq("check --fresh 返回 0", rc, 0)
    finally:
        if os.path.exists(dst):
            os.unlink(dst)


def test_check_state_reuse(t: TestRunner) -> None:
    """check 默认复用现存状态，--fresh 才重建。

    这是刻意设计：play 里 solve 判定的是玩家当前改出来的集群，
    单独跑 check 是"结算当前进度"。复用状态时输出里必须给出说明，
    否则玩家会以为 check 坏了。
    """
    T.section("check 的状态复用")
    import io
    import contextlib

    src = write_inline_level(os.environ["SELFTEST_TMP"])
    dst = os.path.join(engine.LEVELS_DIR, "TREUSE.yaml")
    shutil.copyfile(src, dst)
    try:
        # 先建立一份状态并修好故障
        game.build_fake_cluster(engine.load_level("TREUSE"))
        runner = game.ClusterRunner()
        runner.run("kubectl set image deployment/web web=shop/web:v2 -n shop")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            game.main(["check", "TREUSE"])
        reused_text = buf.getvalue()
        T.check_contains("复用状态时给出说明", reused_text, "--fresh")
        T.check_contains("复用状态时说明诊断证据", reused_text, "诊断证据不再存在")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            game.main(["check", "TREUSE", "--fresh"])
        fresh_text = buf.getvalue()
        T.check("重建状态时不显示复用说明", "--fresh 重置为故障态" not in fresh_text)
    finally:
        if os.path.exists(dst):
            os.unlink(dst)


def _is_json(text: str) -> bool:
    """判断文本是否是合法 JSON。"""
    try:
        json.loads(text)
        return True
    except ValueError:
        return False


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def test_sim_systems_registered(t: TestRunner) -> None:
    """所有技术栈模拟器都要注册成功。

    这一条守的是"某个技术栈悄悄消失"——
    模拟器模块加载失败时，_load_systems 会容错跳过，
    游戏照常跑照常发分，只是那个栈的命令全都不对了。
    这种问题没有断言就发现不了，所以这里显式守住。
    """
    T.section("多技术栈模拟器")
    try:
        import sim
        sim._load_systems()
    except Exception as exc:
        t.check("sim 包可导入", False, "%s" % exc)
        return
    registered = set(sim.SYSTEMS.keys())
    for name in sim.EXPECTED_SYSTEMS:
        t.check("技术栈 %s 已注册" % name, name in registered,
                "已注册的有：%s" % "、".join(sorted(registered)))
    types = sim.known_fault_types()
    t.check("已注册至少 %d 种故障类型" % len(sim.EXPECTED_SYSTEMS),
            len(types) >= len(sim.EXPECTED_SYSTEMS),
            "实际 %d 种" % len(types))


def test_decision_levels(t: TestRunner) -> None:
    """决策关（mode: decision）的结构守卫与参考链满分不变式。

    守四件事：
      1. 每个决策步选项 ≥2 且**恰好一个 reference**——漏标会让 regress_web
         试遍所有选项导致步数错乱，多标会让满分路径不唯一；
      2. 决策点 ≤10（加观察步总步数 ≤14，probeMode guard=15）；
      3. 参考链（先跑观察命令再跑 fix_command）终态满分——rubric 关的
         内容编写成本全在这条不变式上；
      4. chaos 关确定性（同序列两遍逐字节一致）且**评分不推进回合**
         （checks 只许只读命令，execute_checks 不能改变现场）。
    """
    t.section("决策关结构守卫")
    import sim
    from sim import state as simstate
    sim._load_systems()
    # selftest 的临时环境把 LEVELS_DIR 指空；守卫要读真实关卡，
    # 临时指回仓库 levels 并清解析缓存，用完还原。
    real_levels = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "levels")
    saved_levels = engine.LEVELS_DIR
    engine.LEVELS_DIR = real_levels
    engine._LEVEL_CACHE.clear()
    engine._LEVEL_ID_INDEX = None
    try:
        _decision_level_checks(t, sim, simstate)
    finally:
        engine.LEVELS_DIR = saved_levels
        engine._LEVEL_CACHE.clear()
        engine._LEVEL_ID_INDEX = None


def _decision_level_checks(t: TestRunner, sim, simstate) -> None:
    decision_levels = []
    for path in engine.list_level_files():
        lv = engine.load_level(os.path.splitext(os.path.basename(path))[0])
        if lv.raw.get("mode") == "decision":
            decision_levels.append(lv)
    t.check("存在决策关", len(decision_levels) >= 7, "实际 %d 关" % len(decision_levels))
    for lv in decision_levels:
        decs = lv.raw.get("decisions") or []
        t.check("%s 决策点数 1-10" % lv.id, 1 <= len(decs) <= 10, "实际 %d" % len(decs))
        obs_cmds = {c.command for c in lv.checks if c.category == "diagnosis"}
        t.check("%s 总步数 ≤14" % lv.id, len(obs_cmds) + len(decs) <= 14,
                "观察 %d + 决策 %d" % (len(obs_cmds), len(decs)))
        t.check("%s environment 含栈 %s" % (lv.id, lv.raw.get("stack")),
                bool((lv.raw.get("environment") or {}).get(lv.raw.get("stack"))))
        for d in decs:
            opts = d.get("options") or []
            refs = [o for o in opts if o.get("reference")]
            t.check("%s/%s 选项≥2 且恰一 reference" % (lv.id, d.get("id")),
                    len(opts) >= 2 and len(refs) == 1,
                    "选项 %d reference %d" % (len(opts), len(refs)))
        # 参考链满分：先跑观察命令（diagnosis 回看需要），再跑 && 参考链
        state = engine.reset_state(lv.id)
        os.environ[fakek8s.STATE_DIR_ENV] = state
        simstate.reset_world(lv)
        runner = game.ClusterRunner()
        for cmd in sorted(obs_cmds):
            runner.run(cmd)
        chain = lv.raw.get("fix_command") or ""
        runner.run(chain)
        outcomes = engine.execute_checks(lv, runner=runner.check_command,
                                         history_lookup=runner.matching_history)
        score = engine.compute_score(lv, outcomes, {})
        t.check("%s 参考链终态满分" % lv.id, score.score >= score.max_score,
                "%d/%d" % (score.score, score.max_score))
        if lv.raw.get("stack") == "chaos":
            turn_before = int((simstate.load_world().get("chaos") or {}).get("turn") or 0)
            engine.execute_checks(lv, runner=runner.check_command,
                                  history_lookup=runner.matching_history)
            turn_after = int((simstate.load_world().get("chaos") or {}).get("turn") or 0)
            t.check("%s 评分不推进回合" % lv.id, turn_before == turn_after,
                    "%d -> %d" % (turn_before, turn_after))
            # 确定性：两个全新世界同序列重放逐字节一致
            seq = sorted(obs_cmds) + [chain]
            outs = []
            for _ in range(2):
                st = engine.reset_state(lv.id)
                os.environ[fakek8s.STATE_DIR_ENV] = st
                simstate.reset_world(lv)
                rr = game.ClusterRunner()
                outs.append([rr.run(cmd).combined() for cmd in seq])
            t.check("%s 同序列重放逐字节一致" % lv.id, outs[0] == outs[1])
    # 超预算拒绝：M01 参考四笔 36 万后再投 12 万的大盘必须被拒
    m01 = engine.load_level("M01")
    state = engine.reset_state("M01")
    os.environ[fakek8s.STATE_DIR_ENV] = state
    simstate.reset_world(m01)
    runner = game.ClusterRunner()
    runner.run(m01.raw.get("fix_command") or "")
    res = runner.run("mech build --mechanism pretty-dashboard")
    t.check("M01 超预算 build 被拒", res.returncode != 0, "rc=%d" % res.returncode)


def test_reasoning_schema(t: TestRunner) -> None:
    """推理链字段透传守卫 + 首批作者化覆盖守卫。

    1. normalize_level_doc 的 checks 是白名单重建——why/read/knowledge
       必须显式在白名单里，否则被吞（历史踩坑模式）。临时关卡验证三字段
       与顶层 fix_reasoning 透传后仍在。
    2. 首批 22 关 authored==total：防后续轮误删字段把推理链静默降回兜底。
    """
    t.section("推理链 schema 与覆盖守卫")
    doc = {
        "id": "TREASON", "title": "推理链透传", "act": 1, "difficulty": 1,
        "concept": "x", "stack": "k8s",
        "incident": {"title": "x", "timeline": ["t"], "impact": "x",
                     "symptoms": ["x"], "red_herrings": []},
        "briefing": {"theory": "x" * 90, "tools_intro": ["x"],
                     "success_criteria": ["x"], "mental_model": "x"},
        "lab": {"namespace": "shop", "manifests": [], "injected_faults": []},
        "fault": {"type": "none"},
        "checks": [{"id": "c1", "description": "观察，含义", "command": "kubectl get pods",
                    "expect": "exists", "category": "diagnosis",
                    "why": "为什么查", "read": "怎么读", "knowledge": ["obj-pod-container"]}],
        "fix_reasoning": {"why": "fix 为什么", "read": "fix 怎么读", "knowledge": []},
        "scoring": {"d": {"label": "d", "weight": 100, "from": "diagnosis"}},
        "solution": {"fix_command": "", "explanation": "x"},
    }
    norm = engine.normalize_level_doc(doc)
    c0 = norm["checks"][0]
    t.check("normalize 保留 check.why", c0.get("why") == "为什么查")
    t.check("normalize 保留 check.read", c0.get("read") == "怎么读")
    t.check("normalize 保留 check.knowledge", c0.get("knowledge") == ["obj-pod-container"])
    t.check("normalize 透传 fix_reasoning", (norm.get("fix_reasoning") or {}).get("why") == "fix 为什么")
    import yaml as _yaml
    rpath = os.path.join(os.environ["SELFTEST_TMP"], "TREASON.yaml")
    with open(rpath, "w", encoding="utf-8") as fh:
        _yaml.safe_dump(doc, fh, allow_unicode=True, sort_keys=False)
    lv = engine.parse_level(rpath)
    t.check("parse_level Check.why/read/knowledge", lv.checks[0].why == "为什么查"
            and lv.checks[0].read == "怎么读" and lv.checks[0].knowledge == ["obj-pod-container"])
    t.check("knowledge 字符串误写不拆字符",
            engine._normalize_knowledge("abc") == ["abc"])
    # 首批覆盖守卫：读真实关卡（临时环境 LEVELS_DIR 指空，需指回）
    real_levels = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "levels")
    saved = engine.LEVELS_DIR
    engine.LEVELS_DIR = real_levels
    engine._LEVEL_CACHE.clear()
    engine._LEVEL_ID_INDEX = None
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web"))
        import levels_api
        bad = []
        for path in engine.list_level_files():
            lid = os.path.splitext(os.path.basename(path))[0]
            lv = engine.load_level(lid)
            steps = levels_api.build_steps(lv, "selftest")
            if any(not s.get("authored") for s in steps):
                bad.append(lid)
        t.check("全量关卡推理链全作者化", not bad, "未作者化：%s" % ",".join(bad[:10]))
    finally:
        engine.LEVELS_DIR = saved
        engine._LEVEL_CACHE.clear()
        engine._LEVEL_ID_INDEX = None


def test_same_command_quote_aware(t: TestRunner) -> None:
    """命令等价判断必须尊重引号。

    非 k8s 关卡的命令大量带引号包裹的 SQL。
    如果切分时忽略引号，同一条 SQL 的单引号写法与双引号写法
    会被判成两条不同的命令，诊断类检查回看历史就找不到证据，
    直接丢掉诊断分。
    """
    T.section("命令等价判断")
    cases = [
        ("单引号与双引号等价",
         'mysql -e "SHOW FULL PROCESSLIST"',
         "mysql -e 'SHOW FULL PROCESSLIST'", True),
        ("带空格的 SQL 等价",
         'mysql -e "select count(*) from orders"',
         "mysql -e 'select count(*) from orders'", True),
        ("参数顺序不同也算等价",
         "kubectl get pods -n ecommerce-prod",
         "kubectl get -n ecommerce-prod pods", True),
        ("jsonpath 引号写法不同也算等价",
         "kubectl get pod -o jsonpath='{.items[*].metadata.name}'",
         "kubectl get pod -o jsonpath={.items[*].metadata.name}", True),
        ("确实不同的命令不能判成等价",
         "mysql -e 'SHOW GLOBAL STATUS'",
         "mysql -e 'SHOW VARIABLES'", False),
    ]
    for name, a, b, expect in cases:
        t.check(name, game._same_command(a, b) == expect,
                "实际=%s 期望=%s" % (game._same_command(a, b), expect))


def test_fix_checks_fail_in_fault_state(t: TestRunner) -> None:
    """故障态下 fix 检查组必须拿不到满分（审计 C1 守门）。

    故障态就能全过的 fix 组是空判：玩家不修也拿满分。历史案例：
    L10 故障镜像含 v1.3.0-rc1 子串、K01 行数把表头计入、C17 ListenerPort 80 恒在、
    L55 timeout-ms: 30000 含子串 3000。
    口径：组内至少一条 FAIL（不修就拿不到 fix 满分）。单条在故障态通过
    不一定是缺陷——保持类不变量（如 E02「判据未被放宽」）设计上故障态也成立，
    这类检查列在详情里供人工裁决，不一票否决。
    决策关 rubric 检查（无 command）与观察关（无 fix 检查）不在守门范围。
    """
    T.section("fix 检查组故障态不得满分")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    real_levels = os.path.join(root, "levels")
    saved_levels_dir = engine.LEVELS_DIR
    engine.LEVELS_DIR = real_levels
    engine.clear_yaml_cache()
    try:
        ids = sorted({fn.split("-")[0].split(".")[0]
                      for fn in os.listdir(real_levels) if fn.endswith(".yaml")})
        runner = game.ClusterRunner()
        for lid in ids:
            try:
                level = engine.load_level(lid)
            except Exception as exc:
                t.check("%s 可加载" % lid, False, str(exc)[:80])
                continue
            fix_checks = [c for c in level.checks
                          if c.category == "fix" and c.command]
            if not fix_checks:
                continue
            # 决策关（含 chaos 回合关）的 fix 断言在终态回合评估，
            # 初始回合「核心链路尚未受损」通过是设计使然，不适用本守门；
            # 其判据由决策关结构守卫与 regress 的参考链验收覆盖。
            if level.raw.get("mode") == "decision":
                continue
            try:
                game.build_fake_cluster(level)
            except Exception as exc:
                t.check("%s 世界构建" % lid, False, str(exc)[:80])
                continue
            passed_ids = []
            for c in fix_checks:
                try:
                    result = runner.check_command(c.command)
                    observed = result.combined()
                    if all(engine.match_expectation(e, observed).passed
                           for e in c.expect):
                        passed_ids.append(c.id)
                except Exception:
                    pass
            t.check("%s fix 组故障态不得满分" % lid,
                    len(passed_ids) < len(fix_checks),
                    ("故障态仍通过（需裁决是否保持类不变量）: " + ", ".join(passed_ids))
                    if len(passed_ids) == len(fix_checks) else "")
    finally:
        engine.LEVELS_DIR = saved_levels_dir
        engine.clear_yaml_cache()


def main() -> int:
    """运行全部自检。"""
    print("=" * 64)
    print("k8s-quest 引擎自检")
    print("=" * 64)

    tmpdir = tempfile.mkdtemp(prefix="k8s-quest-selftest-")
    os.environ["SELFTEST_TMP"] = tmpdir
    try:
        make_temp_env(tmpdir)
        stages: List[Tuple[str, Callable[[TestRunner], None]]] = [
            ("YAML 解析", test_yaml_and_minimal_parser),
            ("expect 匹配器", test_matchers),
            ("关卡形状规范化", test_level_shapes),
            ("模拟集群构建", test_fake_cluster_build),
            ("fake kubectl 命令", test_fake_commands),
            ("确定性", test_determinism),
            ("故障可修复性", test_fault_repair_conditions),
            ("故障症状可区分性", test_fault_symptoms_are_distinct),
            ("Service 故障注入契约", test_service_fault_injection_contract),
            ("manifest 配置字段保留", test_spec_fields_preserved),
            ("leader election 脑裂", test_leader_election_split_brain),
            ("命令写法兼容", test_command_forms),
            ("单位归一化", test_unit_normalization),
            ("set env", test_set_env),
            ("修复与回滚命令", test_fix_and_rollback),
            ("检查执行与评分", test_checks_and_scoring),
            ("诊断类检查的历史回看", test_history_backed_diagnosis),
            ("评分分组推断", test_diagnosis_category_inference),
            ("进度持久化", test_progress_roundtrip),
            ("关卡校验", test_level_validation),
            ("命令安全策略", test_unsafe_command_guard),
            ("game CLI", test_game_cli),
            ("check 的状态复用", test_check_state_reuse),
            ("多技术栈模拟器", test_sim_systems_registered),
            ("决策关结构守卫", test_decision_levels),
            ("推理链 schema 与覆盖守卫", test_reasoning_schema),
            ("命令等价判断", test_same_command_quote_aware),
            ("fix 检查组故障态不得满分", test_fix_checks_fail_in_fault_state),
        ]
        for name, fn in stages:
            try:
                fn(T)
            except Exception as exc:
                T.section(name)
                T.check("阶段 %s 未抛异常" % name, False, "%s" % exc)
                T.check("异常详情", True, traceback.format_exc().splitlines()[-1])
        return T.summary()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
