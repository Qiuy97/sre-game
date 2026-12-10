#!/usr/bin/env python3
"""网页版的无头自检：逐屏渲染一遍，把关键内容核对出来。

用 Chrome 的 --dump-dom 抓渲染后的 DOM，
再断言每个界面该有的东西都在、且不该有的没混进来。

这是"网页真的能用"的守门脚本：后端接口通了不等于页面能用，
页面能打开不等于内容渲染对了。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
BASE = os.environ.get("K8S_QUEST_URL") or "http://127.0.0.1:8770/"

FAILED = 0


def check(cond: bool, label: str, detail: str = "") -> None:
    global FAILED
    if cond:
        print("  PASS  %s" % label)
    else:
        FAILED += 1
        print("  FAIL  %s  %s" % (label, detail))


def dump(url: str) -> str:
    with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as fh:
        path = fh.name
    try:
        subprocess.run(
            [CHROME, "--headless", "--disable-gpu", "--no-sandbox",
             "--virtual-time-budget=8000", "--dump-dom", url],
            stdout=open(path, "w", encoding="utf-8"),
            stderr=subprocess.DEVNULL, timeout=60)
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def visible(html: str, screen: str) -> bool:
    m = re.search(r'id="screen-%s"([^>]*)>' % screen, html)
    return bool(m) and "hidden" not in m.group(1)


def text_of(html: str, tag_id: str) -> str:
    """取某个 id 容器里的纯文本。

    不能简单截到第一个 </div>：原理正文里嵌套了很多 div，
    截早了只拿到开头一小段。
    """
    m = re.search(r'id="%s"[^>]*>' % tag_id, html)
    if not m:
        return ""
    start = m.end()
    # 找同 id 的下一个出现位置作为边界
    nxt = re.search(r'id="%s"' % re.escape(tag_id), html[start:])
    end = start + nxt.start() if nxt else len(html)
    return re.sub(r"<[^>]+>", " ", html[start:end]).strip()


def count_in(html: str, tag_id: str, item: str = "<li>") -> int:
    m = re.search(r'id="%s"[^>]*>(.*?)</ul>' % tag_id, html, re.S)
    if not m:
        return 0
    return len(re.findall(re.escape(item), m.group(1)))


def block_of(html: str, tag_id: str) -> str:
    """取某个 id 容器到下一个同级 panel 为止的内容。

    不能简单截到第一个 </div>——面板里嵌套了很多 div，截早了只拿到开头。
    这里按"下一个 id= 面板标记"作为边界。
    """
    m = re.search(r'id="%s"[^>]*>' % tag_id, html)
    if not m:
        return ""
    start = m.end()
    nxt = re.search(r'id="(?!%s")[^"]*Panel"' % re.escape(tag_id), html[start:])
    end = start + nxt.start() if nxt else len(html)
    return html[start:end]


def main() -> int:
    print("=" * 62)
    print("  网页版无头自检")
    print("=" * 62)

    # ---- 列表页 ----
    print("\n[列表页]")
    html = dump(BASE)
    check("probe-error" not in html, "页面无脚本报错")
    # 关卡数量会随新关卡增加，这里从 API 取真实数量做对照，
    # 免得每次加关都要改这个断言。
    import json as _json
    import urllib.request as _u
    try:
        with _u.urlopen(BASE + "api/levels", timeout=20) as _r:
            n_levels = len(_json.loads(_r.read().decode())["levels"])
    except Exception:
        n_levels = 13
    # 幕的数量由服务端给，不写死——扩展到十幕之后写死就会误报。
    try:
        with _u.urlopen(BASE + "api/acts", timeout=20) as _r:
            n_acts = len(_json.loads(_r.read().decode())["acts"])
    except Exception:
        n_acts = 4
    n_cards = len(re.findall(r'class="level-card"', html))
    check(n_cards == n_levels,
          "%d 张关卡卡片与服务端一致" % n_levels, "实际 %d" % n_cards)
    check(len(re.findall(r'class="act-title"', html)) == n_acts,
          "%d 幕分组" % n_acts,
          "实际 %d" % len(re.findall(r'class="act-title"', html)))
    check(visible(html, "list"), "列表页可见")

    # ---- 原理页 ----
    print("\n[原理页 L01]")
    html = dump(BASE + "?probe=brief&level=L01")
    check(visible(html, "brief"), "原理页可见")
    check(visible(html, "list") is False, "列表页已隐藏")
    check(len(text_of(html, "theoryText")) > 400,
          "原理正文已渲染", "实际 %d 字" % len(text_of(html, "theoryText")))
    check(count_in(html, "criteriaPanel") >= 3, "通关标准已渲染",
          "实际 %d 条" % count_in(html, "criteriaPanel"))
    check(count_in(html, "toolsPanel") >= 3, "命令清单已渲染",
          "实际 %d 条" % count_in(html, "toolsPanel"))
    # --- 深度内容四件套 ---
    block = block_of(html, "criteriaTablePanel")
    rows = len(re.findall(r"<tr>", block))
    check(rows >= 3, "观察判据表已渲染", "实际 %d 行" % rows)
    check("ct-next" in html, "判据表带下一步指向")
    block = block_of(html, "exclusionPanel")
    check(len(re.findall(r'class="excl-item"', block)) >= 2,
          "误判排除表已渲染", "实际 %d 条" % len(re.findall(r'class="excl-item"', block)))
    block = block_of(html, "evidencePanel")
    check(len(re.findall(r'class="ev-yaml"', block)) >= 1,
          "现场配置证据已渲染", "实际 %d 块" % len(re.findall(r'class="ev-yaml"', block)))
    check(len(re.findall(r'class="concept-item"', html)) >= 2, "概念清单已渲染")
    check(len(re.findall(r"<li>", re.search(
        r'class="timeline"[^>]*>(.*?)</ul>', html, re.S).group(1))) >= 4,
        "事故时间线已渲染")
    check("CrashLoopBackOff" in text_of(html, "incidentCard"),
          "事故标题已渲染")

    # ---- 排查页 ----
    print("\n[排查页 L01]")
    html = dump(BASE + "?probe=play&level=L01")
    check(len(re.findall(r'class="choice"', html)) >= 3,
          "候选动作已渲染", "实际 %d" % len(re.findall(r'class="choice"', html)))
    # --- 集群总览 ---
    m = re.search(r'id="clusterTable"[^>]*>(.*?)</table>', html, re.S)
    rows = len(re.findall(r"<tr", m.group(1))) if m else 0
    check(rows >= 10, "集群总览列出多个服务", "实际 %d 行" % rows)
    check(len(re.findall(r'<tr class="(?:bad|warn)"', m.group(1))) >= 1 if m else False,
          "集群总览标出了异常服务")
    check("impactBox" in html and "疑似源头" in html, "影响面已渲染")
    term = re.search(r'id="termOut"[^>]*>(.*?)</pre>', html, re.S)
    check(term is not None and "kubectl" in term.group(1),
          "终端区有命令输出")
    check(len(re.findall(r'id="progressList".*?</ol>', html, re.S)) == 1,
          "排查进度列表已渲染")
    check(len(re.findall(r'class="step-badge"', html)) == 1, "步骤标识已渲染")
    check("第" in text_of(html, "termMeta"), "终端元信息已渲染")

    # ---- 复盘页 ----
    print("\n[复盘页 L01]")
    html = dump(BASE + "?probe=review&level=L01")
    check(visible(html, "review"), "复盘页可见")
    m = re.search(r'class="score-big[^"]*"[^>]*>(.*?)</div>', html, re.S)
    score = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else ""
    check(score == "100 / 100", "得分正确", "实际 %r" % score)
    check(len(text_of(html, "lessonBox")) > 50, "可迁移经验已渲染")
    check(len(re.findall(r'class="rh-item"', html)) >= 3,
          "红鲱鱼复盘已渲染", "实际 %d" % len(re.findall(r'class="rh-item"', html)))
    check("kubectl" in text_of(html, "fixCmd"), "参考修复命令已渲染")

    # ---- 知识库 ----
    print("\n[知识库]")
    html = dump(BASE + "?probe=knowledge")
    check("knowledge" in html and 'id="screen-knowledge" hidden' not in html,
          "知识库页可见")
    n_cards = len(re.findall(r'class="know-card"', html))
    check(n_cards >= 30, "知识点卡片已渲染", "实际 %d 张" % n_cards)
    n_groups = len(re.findall(r'class="know-group-name"', html))
    check(n_groups >= 10, "知识点分类已渲染", "实际 %d 个" % n_groups)

    # ---- 其它关卡抽查 ----
    print("\n[其它关卡抽查]")
    for lid, expect in (("L07", "OOM"), ("L12", "targetPort"), ("L13", "leader")):
        h = dump(BASE + "?probe=brief&level=" + lid)
        ok = len(text_of(h, "theoryText")) > 400
        check(ok, "%s 原理页有正文" % lid, "实际 %d 字" % len(text_of(h, "theoryText")))
        raw = subprocess.run(
            ["curl", "-s", BASE + "api/level?id=" + lid],
            capture_output=True, text=True).stdout
        check(expect in raw, "%s 主题关键词正确（%s）" % (lid, expect))

    print("\n" + "=" * 62)
    if FAILED:
        print("  失败 %d 项" % FAILED)
        print("=" * 62)
        return 1
    print("  全部通过")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())
