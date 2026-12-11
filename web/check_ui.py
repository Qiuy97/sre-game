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

    边界用**下一个任意 id= 标记**：同 id 只出现一次时旧写法会截到文件尾，
    把后面所有面板的文字都算进来，造成假 PASS（fixCmd 空内容曾因此漏报）。
    """
    m = re.search(r'id="%s"[^>]*>' % tag_id, html)
    if not m:
        return ""
    start = m.end()
    nxt = re.search(r'id="', html[start:])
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
            levels = _json.loads(_r.read().decode())["levels"]
        n_levels = len(levels)
        # 页面上只渲染**有��卡的幕**，所以要对的是"有��卡的幕数"，
        # 不是服务端定义的总幕数（后面几幕还没写关卡）。
        n_acts = len(set(int(lv.get("act") or 0) for lv in levels))
    except Exception:
        n_levels = 13
        n_acts = 4
    n_cards = len(re.findall(r'class="qrow', html))
    check(n_cards == n_levels,
          "%d 行事故工单与服务端一致" % n_levels, "实际 %d" % n_cards)
    check(len(re.findall(r'class="shift"', html)) == n_acts,
          "%d 个班次分组" % n_acts,
          "实际 %d" % len(re.findall(r'class="shift"', html)))
    check(visible(html, "list"), "队列页可见")
    check("值班" in html and 'id="dutyCallsign"' in html, "wordmark 与队列生涯线已渲染")
    check('id="btnDaily"' in html, "今日值班单入口已渲染")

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
    check(len(re.findall(r'<tr[^>]*class="(?:bad|warn)"', m.group(1))) >= 1 if m else False,
          "集群总览标出了异常服务")
    check("impactBox" in html and "疑似源头" in html, "影响面已渲染")
    term = re.search(r'id="termOut"[^>]*>(.*?)</pre>', html, re.S)
    check(term is not None and "kubectl" in term.group(1),
          "终端区有命令输出")
    # 标红必须视觉生效：DOM 有 span 且 CSS 有规则，两者缺一都是假绿。
    # 曾发生 span 包了而样式表没有规则，DOM 计数全过、玩家看到的却是纯文本。
    css = subprocess.run(["curl", "-s", BASE + "static/style.css"],
                         capture_output=True, text=True).stdout
    check(".term-out .hl " in css or ".term-out .hl{" in css,
          "终端核心判据标红 CSS 规则存在")
    check(".hl-focus" in css and ".hl-focus-line" in css,
          "焦点标红 CSS 规则存在（hl-focus/hl-focus-line）")
    check(term is not None and 'class="hl-focus-line"' in term.group(1),
          "焦点行整行加粗标记已渲染")
    check(term is not None and 'class="hl-focus"' in term.group(1),
          "焦点字段朱红标记已渲染")
    check(len(re.findall(r'id="progressList".*?</ol>', html, re.S)) == 1,
          "排查进度列表已渲染")
    check(len(re.findall(r'class="step-badge"', html)) == 1, "步骤标识已渲染")
    # 干扰项必须是「方向错但命令合法」：缺对象名的 describe pod/logs 是坏命令
    check(not re.search(r'kubectl (describe pod|logs) -n', html),
          "候选动作无缺对象名的坏命令")
    # --- 决策时刻推理链（结构断言；authored 断言在作者化后生效） ---
    check('id="whyBox"' in html and 'hidden' not in
          re.search(r'id="whyBox"([^>]*)>', html).group(1), "whyBox 渲染且默认展开")
    check(len(text_of(html, "whyBox")) > 60, "whyBox 有实质内容")
    check('data-authored="1"' in html and "推理链" in html, "L01 推理链已作者化")
    check(len(re.findall(r'class="know-chip"', html)) >= 1, "知识点 chip 已渲染")
    check('data-topic=' in html, "chip 带 data-topic")
    m = re.search(r'id="readBox"([^>]*)>', html)
    check(bool(m) and 'hidden' not in m.group(1), "readBox 渲染且非 hidden")
    check('data-step="d2"' in html, "readBox 锚定停步前一步 d2")
    check(len(text_of(html, "readBox")) > 40, "readBox 有实质内容")
    check(html.find('id="termOut"') < html.find('id="readBox"') < html.find('id="noticeLine"'),
          "DOM 序 termOut→readBox→noticeLine")
    css = subprocess.run(["curl", "-s", BASE + "static/style.css"],
                         capture_output=True, text=True).stdout
    check(all(s in css for s in (".why-box", ".read-box", ".know-chip", "body.blind #whyBox")),
          "推理链 CSS 规则真实存在（防假绿）")
    check('id="knowDrawer"' in html, "knowDrawer 容器存在")
    whytext = text_of(html, "whyBox") + text_of(html, "readBox")
    check("正确选项" not in whytext and "参考答案" not in whytext, "推理链不泄露选项对错")
    h2 = dump(BASE + "?probe=play&level=L01&open_know=1")
    m = re.search(r'id="knowDrawer"([^>]*)>', h2)
    check(bool(m) and 'hidden' not in m.group(1), "open_know 探针打开知识点抽屉")
    check("是什么" in text_of(h2, "knowDrawer"), "抽屉渲染知识点四层摘要")
    check("第" in text_of(html, "termMeta"), "终端元信息已渲染")
    check('id="tensionBar"' in html and "资损累计" in html, "常驻状态条已渲染")
    check('id="slaElapsed"' in html, "SLA 已用时标记已渲染")

    # ---- 复盘页 ----
    print("\n[复盘页 L01]")
    html = dump(BASE + "?probe=review&level=L01")
    check(visible(html, "review"), "复盘页可见")
    check("故障复盘报告" in html and 'id="paperWrap"' in html, "复盘公文已渲染")
    fields = text_of(html, "reviewFields")
    check("100/100" in fields, "得分正确", "实际 %r" % fields)
    m = re.search(r'id="sealGrade"[^>]*>(.*?)</div>', html, re.S)
    grade = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else ""
    check(grade == "S", "满分盖 S 章", "实际 %r" % grade)
    check(len(text_of(html, "reviewTimeline")) > 40, "处置时间线已渲染")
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

    # ---- 第零幕观察关 ----
    print("\n[第零幕观察关]")
    html = dump(BASE + "?probe=play&level=Z01")
    check(len(re.findall(r'class="choice"', html)) >= 3, "Z01 候选动作已渲染")
    check(not re.search(r'kubectl (describe pod|logs) -n', html),
          "Z01 候选动作无缺对象名的坏命令")
    check("cmd-line" in html, "Z01 点开即有初始现场输出")
    check('data-step="d4"' in html, "Z01 readBox 锚定 d4")
    check('data-authored="1"' in html, "Z01 推理链已作者化")
    check(len(re.findall(r'class="know-chip"', html)) >= 1, "Z01 知识点 chip 已渲染")
    # 全量作者化后无兜底关：L14 断言作者化态；兜底机制保留在代码里供未来新关缺字段时降级
    h3 = dump(BASE + "?probe=play&level=L14")
    check('data-authored="1"' in h3, "L14 推理链已作者化")
    check("推理链" in h3, "L14 头部为推理链")
    check(not any(w in h3 for w in ("未编写", "占位", "TODO", "敬请期待")),
          "推理链卡不标占位字样")
    check("观察" not in text_of(html, "stepBadge") and "诊断" in text_of(html, "stepBadge"),
          "Z01 为观察步骤而非修复步骤")
    html = dump(BASE + "?probe=review&level=Z02")
    check("100/100" in text_of(html, "reviewFields"), "Z02 观察关满分结算")
    m = re.search(r'id="fixHead"([^>]*)>', html)
    check(bool(m) and "hidden" in m.group(1), "观察关公文隐藏处置动作节")

    # ---- 云平台幕 ----
    print("\n[云平台幕 C04]")
    html = dump(BASE + "?probe=play&level=C04")
    check(len(re.findall(r'class="choice"', html)) >= 3, "C04 候选动作已渲染")
    check("aliyun" in html, "C04 云命令进入候选")
    html = dump(BASE + "?probe=review&level=C04")
    check("100/100" in text_of(html, "reviewFields"), "C04 满分结算")
    html = dump(BASE + "?probe=knowledge")
    check("云平台" in html, "知识库含云平台分类")

    # ---- SRE 能力轴 ----
    print("\n[SRE 能力轴 S04/I02/R01/E01]")
    for lid in ("S04", "I02", "R01", "E01"):
        html = dump(BASE + "?probe=play&level=" + lid)
        check(len(re.findall(r'class="choice"', html)) >= 3, lid + " 候选动作已渲染")
        html = dump(BASE + "?probe=review&level=" + lid)
        check("100/100" in text_of(html, "reviewFields"), lid + " 满分结算")
    html = dump(BASE + "?probe=knowledge")
    for g in ("可靠性预防", "故障指挥", "架构韧性", "变更工程与自动化"):
        check(g in html, "知识库含「" + g + "」分类")

    # ---- 依赖图与韧性配置 dep ----
    print("\n[依赖图与韧性配置 D01/D02/D06]")
    html = dump(BASE + "?probe=play&level=D01")
    check(len(re.findall(r'class="choice"', html)) >= 3, "D01 候选动作已渲染")
    check("dep graph" in html, "D01 dep 命令进入候选")
    html = dump(BASE + "?probe=review&level=D01")
    check("100/100" in text_of(html, "reviewFields"), "D01 观察关满分结算")
    m = re.search(r'id="fixHead"([^>]*)>', html)
    check(bool(m) and "hidden" in m.group(1), "D01 观察关公文隐藏处置动作节")
    for lid in ("D02", "D06"):
        html = dump(BASE + "?probe=play&level=" + lid)
        check(len(re.findall(r'class="choice"', html)) >= 3, lid + " 候选动作已渲染")
        html = dump(BASE + "?probe=review&level=" + lid)
        check("100/100" in text_of(html, "reviewFields"), lid + " 满分结算")

    # ---- 控制器原理幕 K01-K03 ----
    print("\n[控制器原理 K01/K02/K03]")
    html = dump(BASE + "?probe=play&level=K02")
    check("kubectl delete" in html, "K02 delete 命令进入候选")
    for lid in ("K01", "K02", "K03"):
        html = dump(BASE + "?probe=play&level=" + lid)
        check(len(re.findall(r'class="choice"', html)) >= 3, lid + " 候选动作已渲染")
        html = dump(BASE + "?probe=review&level=" + lid)
        check("100/100" in text_of(html, "reviewFields"), lid + " 满分结算")

    # ---- 云网络新关 C16-C19 ----
    print("\n[云网络 C16/C17/C18/C19]")
    for lid in ("C16", "C17", "C18", "C19"):
        html = dump(BASE + "?probe=play&level=" + lid)
        check(len(re.findall(r'class="choice"', html)) >= 3, lid + " 候选动作已渲染")
        html = dump(BASE + "?probe=review&level=" + lid)
        check("100/100" in text_of(html, "reviewFields"), lid + " 满分结算")

    # ---- 架构设计决策关 G01 ----
    print("\n[架构设计 G01]")
    html = dump(BASE + "?probe=play&level=G01")
    # 决策末步（验收/再看设计）只有两个选项，≥3 不适用；观察步才要求 ≥3
    check(len(re.findall(r'class="choice"', html)) >= 2, "G01 候选动作已渲染")
    check("决策" in text_of(html, "stepBadge"), "G01 决策步徽标渲染")
    html = dump(BASE + "?probe=review&level=G01")
    check("100/100" in text_of(html, "reviewFields"), "G01 参考链满分结算")
    check("参考决策链" in html, "G01 参考决策链小节渲染")

    # ---- 设计/混沌/机制决策关抽查 ----
    print("\n[决策关 G02/G03/H01/H02/M01/M02]")
    for lid in ("G02", "G03", "H01", "H02", "M01", "M02"):
        html = dump(BASE + "?probe=play&level=" + lid)
        check(len(re.findall(r'class="choice"', html)) >= 2, lid + " 候选动作已渲染")
        html = dump(BASE + "?probe=review&level=" + lid)
        check("100/100" in text_of(html, "reviewFields"), lid + " 参考链满分结算")
        check("参考决策链" in html, lid + " 参考决策链小节渲染")

    # ---- 案例工坊 ----
    print("\n[案例工坊]")
    html = dump(BASE + "?probe=case")
    check(visible(html, "case"), "案例屏可见")
    check("时间线与判断" in html, "案例时间线渲染")
    check("STAR 叙事模板" in html, "STAR 模板渲染")
    check("模拟面试官追问链" in html, "追问链面板渲染")
    m = re.search(r'id="caseDrillPanel"[^>]*>(.*?)</div>\s*</div>', html, re.S)
    drill = m.group(1) if m else html
    check(len(re.findall(r'class="choice"', drill)) >= 3, "追问选项已渲染")
    raw = subprocess.run(["curl", "-s", BASE + "api/case?id=A01"],
                         capture_output=True, text=True).stdout
    check('"answer"' not in raw, "案例详情不泄漏追问答案")
    check('"explain"' not in raw, "案例详情不泄漏追问解析")
    raw = subprocess.run(["curl", "-s", BASE + "api/case/list"],
                         capture_output=True, text=True).stdout
    check('"total": 10' in raw or '"total":10' in raw, "案例列表 10 个案例（7 公开+3 脱敏）")
    detail = subprocess.run(["curl", "-s", BASE + "api/case?id=A07"],
                            capture_output=True, text=True).stdout
    blob = raw + detail
    check(not any(w in blob for w in ("阿里", "猫超", "天猫", "百补", "千问", "百炼", "钉钉")),
          "案例响应无具体公司/产品名（严格脱敏）")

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
