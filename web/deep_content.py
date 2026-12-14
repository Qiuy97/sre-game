"""深度内容模型：把一关从"一段散文"变成"一套可以照着做的判断系统"。

## 用户反馈的原文

> 内容太少了，有点泛泛而谈的感觉。

问题不在字数，在**结构**。一段 2000 字的原理讲完之后，
玩家知道了很多概念，但不知道**看到什么就该得出什么结论**。
真正的排障知识是判据链，不是知识条目。

所以这里把一关的内容拆成五层：

1. **认知清单**（concepts）：这一类故障涉及哪些概念，各自的一句话定义；
2. **机制推导**（mechanism）：为什么会这样，按因果链展开，不是罗列现象；
3. **观察判据表**（criteria）：看到什么 → 意味着什么 → 下一步做什么；
   这一张表是整个关卡的核心，它是**可执行的**；
4. **误判排除表**（exclusions）：哪些看起来对的判断其实是错的，为什么；
5. **证据层**（evidence）：真实的 YAML 片段、命令、输出——
   把抽象的概念落到具体的一行配置上。

## 判据从哪来

**不是新写的**，是从关卡已有的 checks 里抽出来的。
每条 check 的 description 本身就是一句判据
（"诊断依据：三个副本全部 Running、READY 1/1……问题不在 Pod"），
拆成"观察 / 含义 / 下一步"三段即可。

这样做的好处是**判据表与判定永远一致**——
判定引擎用的就是这些 check，网页上展示的也是这些 check，
不会出现"讲的和考的不是一回事"。
"""

from __future__ import annotations

import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

import yaml

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(_ROOT, "tools") not in sys.path:
    sys.path.insert(0, os.path.join(_ROOT, "tools"))

import engine  # noqa: E402

import cluster_base  # noqa: E402
import levels_api  # noqa: E402


def _root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _original_doc(level: Any) -> Dict[str, Any]:
    """读出关卡 YAML 的原始文档。

    走 engine.load_yaml_file —— 它按 (路径, mtime, size) 缓存解析结果。
    之前这里每次都自己 open + yaml.safe_load，而一次 /api/level 请求会调用
    本函数 4 次（deep_briefing / exclusion_table / concept_list / evidence_blocks），
    于是同一个文件被解析 4 遍。实测这是 /api/level 慢到 194ms 的主因。
    """
    path = getattr(level, "path", None)
    if not path or not os.path.isfile(path):
        return {}
    try:
        data = engine.load_yaml_file(path)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------
# 判据表的措辞
#
# 每一类故障，判据的"下一步"该指向哪里是固定的——
# 这正是教学要传递的东西：看到这个现象，就该往这个方向走。
# ---------------------------------------------------------------------
NEXT_STEP = {
    "pod_not_ready": "看 Pod 详情确认容器状态：是拉不到镜像、探针失败、还是容器起来就崩",
    "image_pull": "看事件里的错误码：NotFound 是 tag 写错，Unauthorized 是凭据问题",
    "crash": "看容器日志的最后几行和 exit code，分清是应用崩的还是被杀的",
    "probe": "对比探针配的路径与容器实际提供的路径",
    "oom": "算一下容器实际需要多少内存，对比 limits.memory",
    "pending": "看事件里的 FailedScheduling 原因，分清是配额、污点、亲和性还是资源不足",
    "no_endpoint": "对比 Service 的 selector 与 Pod 的 labels",
    "config": "确认是整个对象不存在，还是对象在但 key 缺了",
    "dns": "看容器的 resolv.conf 与 ndots，确认解析请求的实际形态",
    "port": "对照三组数字：Service 的 targetPort、容器的 containerPort、探针的 port",
    "quota": "用 describe resourcequota 读出 Used 与 Limit，算还剩多少",
    "coordination": "看 Lease 的 Holder Identity 与 Renew Time，确认租约是否过期、谁该持有",
    "exclude": "这一条是在划掉一层可能（Pod、事件、调度），继续往更上层的机制查",
    "unknown": "继续往上层看：事件、Pod 详情、Deployment 模板",
}

# 每种故障类型对应的现象分类
SYMPTOM_CLASS = {
    "image_pull_backoff": "pod_not_ready",
    "crash_loop_backoff": "crash",
    "oom_killed": "oom",
    "readiness_probe_failure": "probe",
    "liveness_probe_failure": "probe",
    "pending_unschedulable": "pending",
    "pending_insufficient_cpu": "pending",
    "pending_insufficient_memory": "pending",
    "pending_pvc_pending": "pending",
    "service_no_endpoints": "no_endpoint",
    "configmap_missing": "config",
    "secret_missing": "config",
    "wrong_port": "port",
    "node_not_ready": "pending",
    "quota_exceeded": "quota",
    "dns_failure": "dns",
    "leader_election_split_brain": "coordination",
}


# 判据的措辞是课程作者写的，每种措辞归到哪一类现象，是固定的。
#
# 顺序很重要：**先匹配更具体的词**，再匹配宽泛的。
# 比如"重启次数全为 0"里没有"崩溃"两个字，但它显然属于 crash 类；
# 而"事件流里没有任何异常 reason"属于"排除性判据"，
# 它的下一步不是去查某样东西，而是"排除掉一层，去查更上层的"。
#
# 归错类的后果很实际：玩家照着"下一步"做，会走到错的分支上去。
# 所以这里宁可多写几条规则，也不要用宽泛的关键词去猜。
_OBS_RULES: List[Tuple[str, str]] = [
    # --- 排除性判据优先 ---
    ("没有任何异常", "exclude"),
    ("没有 killing", "exclude"),
    ("没有 failedscheduling", "exclude"),
    ("容器从未", "exclude"),
    ("事件流里没有任何", "exclude"),
    ("集群层完全健康", "exclude"),
    ("集群层没有留下", "exclude"),
    # --- 再匹配专有特征 ---
    ("acquired leadership", "coordination"),
    ("holder identity", "coordination"),
    ("租约", "coordination"),
    ("leader", "coordination"),
    # 退出码先于 137/oom：描述「退出码 143…被强杀(137)」是对比，主体是退出码
    ("退出码", "crash"),
    ("exit code", "crash"),
    # 准入/配额先于调度：「准入阶段…而不是调度阶段」主体是配额（FailedCreate）
    ("准入", "quota"),
    ("failedcreate", "quota"),
    ("配额", "quota"),
    ("quota", "quota"),
    # 环境变量先于 endpoint：「环境变量里查不到 XXX_ENDPOINT」主体是缺 env
    ("环境变量", "config"),
    ("configmap", "config"),
    ("secret", "config"),
    ("env", "config"),
    ("oom", "oom"),
    ("137", "oom"),
    ("insufficient memory", "oom"),
    ("memory", "oom"),
    ("内存", "oom"),
    ("errimagepull", "image_pull"),
    ("imagepullbackoff", "image_pull"),
    ("拉取", "image_pull"),
    ("镜像", "image_pull"),
    ("探针", "probe"),
    ("probe", "probe"),
    ("unhealthy", "probe"),
    ("failedscheduling", "pending"),
    ("调度", "pending"),
    ("端点", "no_endpoint"),
    ("endpoint", "no_endpoint"),
    ("selector", "no_endpoint"),
    ("标签", "no_endpoint"),
    ("dns", "dns"),
    ("解析", "dns"),
    ("resolv", "dns"),
    ("targetport", "port"),
    ("端口", "port"),
]


def _classify_observation(text: str) -> str:
    """从一条判据的描述里，看它属于哪一类现象。

    判据的措辞是课程作者写的，这里按关键词归类，
    目的是把"下一步该做什么"对上去。
    """
    t = (text or "").lower()
    # 先剥掉对比/否定子句（审计 GK-13）：「而不是调度阶段」「不是 137」
    # 里的词是被排除的对象，不能拿来归类，否则下一步指向错误分支。
    t = re.sub(r"(而不是|不是|并非)[^，。；,;、]*", "", t)
    for kw, cls in _OBS_RULES:
        if kw in t:
            return cls
    return "unknown"


def _split_judgement(desc: str) -> Tuple[str, str]:
    """把一句判据拆成"观察"与"含义"。

    关卡里的措辞是"诊断依据：<观察>，<含义>"或"诊断依据：<观察>，说明<含义>"，
    这里按中文标点与常见连接词切。
    """
    text = (desc or "").strip()
    for prefix in ("诊断依据：", "修复依据：", "诊断依据:", "修复依据:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    # 按逗号/分号切开，最后一段通常是"含义"
    parts = [p.strip() for p in re.split(r"[，,；;]", text) if p.strip()]
    if len(parts) >= 2:
        return "，".join(parts[:-1]), parts[-1]
    return text, ""


def criteria_table(level: Any) -> List[Dict[str, Any]]:
    """观察判据表：看到什么 → 意味着什么 → 下一步做什么。"""
    ftype = (level.fault or {}).get("type", "")
    default_class = SYMPTOM_CLASS.get(ftype, "unknown")
    rows: List[Dict[str, Any]] = []
    seen = set()
    for check in level.checks:
        if check.category != "diagnosis":
            continue
        observation, meaning = _split_judgement(check.description or check.name)
        if not observation or observation in seen:
            continue
        seen.add(observation)
        cls = _classify_observation(check.description or "")
        if cls == "unknown":
            cls = default_class
        rows.append({
            "observation": observation,
            "meaning": meaning,
            "next": NEXT_STEP.get(cls, NEXT_STEP["unknown"]),
            "check_id": check.id,
        })
    return rows


def exclusion_table(level: Any) -> List[Dict[str, Any]]:
    """误判排除表：这个方向为什么不对。"""
    doc = _original_doc(level)
    raw = (doc.get("incident", {}) or {}).get("red_herrings") or []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            out.append({"what": str(item), "why": ""})
            continue
        what = str(item.get("what", "")).strip()
        why = str(item.get("why_wrong", "")).strip()
        if not what:
            continue
        out.append({"what": what, "why": why})
    return out


def concept_list(level: Any) -> List[Dict[str, str]]:
    """认知清单：概念 + 一句话定义。"""
    doc = _original_doc(level)
    concepts = doc.get("concepts") or level.raw.get("concepts") or []
    out = []
    for c in concepts:
        if isinstance(c, dict):
            out.append({"name": str(c.get("name", "")), "note": str(c.get("note", ""))})
        else:
            out.append({"name": str(c), "note": ""})
    return out


def evidence_blocks(level: Any) -> List[Dict[str, Any]]:
    """证据层：真实的清单片段。

    关卡自己的 manifest 就是最好的证据——
    它里面写着故障的根因（错的镜像 tag、缺的 env、错的 selector）。
    把相关片段摘出来，玩家就能把"现象"和"配置"对上。
    """
    doc = _original_doc(level)
    out: List[Dict[str, Any]] = []
    root = _root()
    for entry in (doc.get("lab", {}) or {}).get("manifests", []) or []:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not path:
            continue
        full = path if os.path.isabs(path) else os.path.join(root, path)
        if not os.path.isfile(full):
            continue
        try:
            docs = [d for d in engine.load_yaml_file_all(full) if isinstance(d, dict)]
        except Exception:
            continue
        for d in docs:
            kind = d.get("kind", "")
            name = ((d.get("metadata") or {}).get("name", ""))
            out.append({
                "title": "%s / %s" % (kind, name),
                "path": path,
                "purpose": str(entry.get("purpose", "")),
                "yaml": _trim_yaml(d),
            })
    return out


def _trim_yaml(doc: Dict[str, Any], max_lines: int = 46) -> str:
    """摘出最相关的清单片段。

    全量清单太长，看不下去。挑出：容器配置、探针、挂载、污点、端口、selector——
    这些是"配置类故障"的根因所在。
    """
    lines: List[str] = []
    kind = doc.get("kind")
    spec = doc.get("spec", {}) or {}

    if kind == "Service":
        lines.append("spec:")
        lines.append("  selector:")
        for k, v in (spec.get("selector") or {}).items():
            lines.append("    %s: %s" % (k, v))
        lines.append("  ports:")
        for p in spec.get("ports", []) or []:
            lines.append("    - port: %s" % p.get("port"))
            lines.append("      targetPort: %s" % p.get("targetPort"))
    elif kind in ("Deployment", "StatefulSet"):
        tmpl = (spec.get("template") or {}).get("spec") or {}
        lines.append("spec:")
        lines.append("  template:")
        lines.append("    spec:")
        for c in tmpl.get("containers", []) or []:
            lines.append("      containers:")
            lines.append("        - name: %s" % c.get("name"))
            lines.append("          image: %s" % c.get("image"))
            if c.get("ports"):
                lines.append("          ports:")
                for p in c["ports"]:
                    lines.append("            - containerPort: %s" % p.get("containerPort"))
            if c.get("env"):
                lines.append("          env:")
                for e in c["env"]:
                    if "value" in e:
                        lines.append("            - name: %s" % e.get("name"))
                        lines.append("              value: %s" % e.get("value"))
                    elif "valueFrom" in e:
                        vf = e["valueFrom"] or {}
                        if "configMapKeyRef" in vf:
                            ref = vf["configMapKeyRef"]
                            lines.append("            - name: %s" % e.get("name"))
                            lines.append("              valueFrom:")
                            lines.append("                configMapKeyRef:")
                            lines.append("                  name: %s" % ref.get("name"))
                            lines.append("                  key: %s" % ref.get("key"))
            for probe_key in ("readinessProbe", "livenessProbe", "startupProbe"):
                pr = c.get(probe_key)
                if not pr:
                    continue
                hg = pr.get("httpGet") or {}
                lines.append("          %s:" % probe_key)
                lines.append("            httpGet:")
                lines.append("              path: %s" % hg.get("path"))
                lines.append("              port: %s" % hg.get("port"))
                lines.append("            initialDelaySeconds: %s" % pr.get("initialDelaySeconds"))
                lines.append("            periodSeconds: %s" % pr.get("periodSeconds"))
                lines.append("            timeoutSeconds: %s" % pr.get("timeoutSeconds"))
            r = c.get("resources") or {}
            if r:
                lines.append("          resources:")
                for side in ("requests", "limits"):
                    if r.get(side):
                        lines.append("            %s:" % side)
                        for k, v in r[side].items():
                            lines.append("              %s: %s" % (k, v))
            # volumeMounts 在 container 级（审计 GK-17：原先从 template.spec
            # 级读，恒为空，证据层静默丢挂载点）。
            vms = c.get("volumeMounts") or []
            if vms:
                lines.append("          volumeMounts:")
                for vm in vms:
                    lines.append("            - name: %s" % vm.get("name"))
                    lines.append("              mountPath: %s" % vm.get("mountPath"))
        if tmpl.get("volumes"):
            lines.append("      volumes:")
            for v in tmpl["volumes"]:
                lines.append("        - name: %s" % v.get("name"))
                if v.get("configMap"):
                    lines.append("          configMap:")
                    lines.append("            name: %s" % v["configMap"].get("name"))
                if v.get("persistentVolumeClaim"):
                    lines.append("          persistentVolumeClaim:")
                    lines.append("            claimName: %s" %
                                 v["persistentVolumeClaim"].get("claimName"))
        if tmpl.get("tolerations"):
            lines.append("      tolerations:")
            for t in tmpl["tolerations"]:
                lines.append("        - key: %s" % t.get("key"))
                lines.append("          operator: %s" % t.get("operator"))
                if t.get("value") is not None:
                    lines.append("          value: %s" % t.get("value"))
                lines.append("          effect: %s" % t.get("effect"))
    else:
        return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)[:1200]
    return "\n".join(lines[:max_lines])


def impact_section(level: Any) -> Dict[str, Any]:
    """影响面：从服务拓扑推出来，不是手写的一句话。"""
    target = (level.fault or {}).get("target_deployment") or ""
    if not target:
        return {}
    catalog = cluster_base.service_catalog()
    meta = catalog.get(target, {})
    upstream = list(meta.get("depends") or [])
    downstream = cluster_base.dependents_of(target)
    levels = cluster_base.impact_chain(target)
    return {
        "target": target,
        "role": meta.get("role", ""),
        "upstream": upstream,
        "downstream": downstream,
        "indirect": [x for lv in levels[1:] for x in lv],
        "all_services": len(catalog),
    }


def deep_briefing(level: Any) -> Dict[str, Any]:
    """原理页的完整深度内容。"""
    doc = _original_doc(level)
    br = doc.get("briefing") or {}
    if not isinstance(br, dict):
        br = {}

    def pick(key: str, default: str = "") -> str:
        for src in (br, doc, level.raw):
            val = (src or {}).get(key)
            if isinstance(val, str) and val.strip():
                return val
        return default

    inc = doc.get("incident", {}) or level.raw.get("incident", {}) or {}
    return {
        "id": level.id,
        "difficulty": level.raw.get("difficulty", 3),
        "severity": levels_api._level_severity(level),
        "observation": levels_api._level_observation(level),
        "decision": level.raw.get("mode") == "decision",
        "title": level.title,
        "concept": doc.get("concept", ""),
        "concepts": concept_list(level),
        "theory": pick("theory"),
        "mental_model": pick("mental_model"),
        "tools_intro": br.get("tools_intro") or doc.get("tools_intro") or [],
        "success_criteria": br.get("success_criteria") or [],
        "incident": {
            "title": inc.get("title", ""),
            "timeline": inc.get("timeline", []) or [],
            "impact": inc.get("impact", ""),
            "symptoms": inc.get("symptoms", []) or [],
            "sla_deadline_minutes": inc.get("sla_deadline_minutes", 30),
            "severity": inc.get("severity", ""),
        },
        # ---- 深度内容四件套 ----
        "criteria_table": criteria_table(level),
        "exclusion_table": exclusion_table(level),
        "evidence": evidence_blocks(level),
        "impact_graph": impact_section(level),
    }
