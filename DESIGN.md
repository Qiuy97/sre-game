---
# gstack: design-md-format=spec
name: 值班 ON CALL
description: SRE 故障排查实战训练游戏。真实内部值班工具的物质语言：暖灰白纸面、深墨字、朱红印章；界面结构本身就是值班现场，不挂主题招牌。
colors:
  bg: "#E9E6DE"
  surface: "#F4F1E8"
  raised: "#FBF9F3"
  line: "#D8D2C2"
  text: "#1C1A17"
  text-muted: "#6B6558"
  text-faint: "#9A948A"
  primary: "#FFB000"
  on-primary: "#1C1A17"
  primary-text: "#A06E00"
  accent: "#0F7A8A"
  alarm: "#C8321E"
  alarm-wash: "#F5E3DF"
  success: "#1E7A4A"
  success-wash: "#E2EFE6"
  warning: "#A06E00"
  warning-wash: "#F6EBD2"
  error: "#C8321E"
  seal: "#C8321E"
  desk: "#E0DCD0"
typography:
  display:
    fontFamily: Barlow Condensed
    fontWeight: 700
    fontSize: clamp(1.25rem, 2vw, 2.5rem)
    letterSpacing: 0.02em
  body:
    fontFamily: Noto Sans SC
    fontWeight: 400
    fontSize: 1rem
    lineHeight: 1.65
  reading:
    fontFamily: Noto Sans SC
    fontWeight: 400
    fontSize: 0.9375rem
    lineHeight: 1.85
  label:
    fontFamily: Noto Sans SC
    fontWeight: 500
    fontSize: 0.8125rem
    letterSpacing: 0.02em
  mono:
    fontFamily: JetBrains Mono
    fontWeight: 400
    fontFeature: tnum
  serif:
    fontFamily: Noto Serif SC
    fontWeight: 600
    fontSize: 1.0625rem
    lineHeight: 1.95
  wordmark:
    fontFamily: Noto Serif SC
    fontWeight: 600
    fontSize: 1.0625rem
    letterSpacing: 0.12em
rounded:
  sm: 2px
  md: 2px
  lg: 0px
  full: 0px
spacing:
  xs: 4px
  sm: 8px
  md: 16px
  lg: 24px
  xl: 32px
  2xl: 48px
components:
  button-primary:
    backgroundColor: "{colors.primary}"
    textColor: "{colors.on-primary}"
    rounded: "{rounded.sm}"
  button-primary-hover:
    backgroundColor: "#FFB900"
  button-ghost:
    backgroundColor: transparent
    borderColor: "{colors.line}"
    textColor: "{colors.text-muted}"
    rounded: "{rounded.sm}"
  input:
    backgroundColor: "{colors.raised}"
    borderColor: "{colors.line}"
    textColor: "{colors.text}"
    rounded: "{rounded.sm}"
  queue-row:
    backgroundColor: "{colors.surface}"
    borderColor: "{colors.line}"
    rounded: "{rounded.lg}"
  queue-row-hover:
    backgroundColor: "{colors.raised}"
  severity-badge:
    size: 20px
    fontFamily: JetBrains Mono
    rounded: "{rounded.lg}"
  stamp:
    borderColor: "{colors.seal}"
    borderWidth: 3px double
    textColor: "{colors.seal}"
    fontFamily: Noto Serif SC
    rotate: -6deg
  paper:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.text}"
    shadow: 0 2px 0 rgba(28,26,23,.18), 0 24px 60px rgba(28,26,23,.22)
    rounded: "{rounded.lg}"
---

# 值班 ON CALL

## Overview

**Creative North Star:** 界面结构本身就是值班现场——开场即待认领的工单队列，修复成功时界面安静下来，复盘是一份盖朱红章的公文。fiction 靠结构与真实运维工件词（班次/值班单/通报/复盘报告/印章），不靠主题招牌；界面命名一律功能词：队列 › 简报 › 处置 › 复盘。
**Product context:** 《值班》ON CALL，中文 SRE 故障排查实战训练游戏（工程标识 k8s-quest），78 关十二幕（含第零幕观察关与云平台幕）；玩家是中国电商公司的值班 SRE；同类参照是真实 NOC 大促值班现场与 SOC 应急控制台，不是西方 sci-fi 黑客终端。
**Mode per surface:** 队列首页 Experience / 处置 Operate / 原理与知识库 Read / 复盘公文 Read。
**Reference sites:** 无外部竞品调研；参照系为用户真实工作中的 NOC 大促值班现场、Grafana 水位大盘与 SOC 应急控制台。
**顶栏纪律:** 顶栏只留 wordmark、导航与功能按钮（释义/音效/分数/重来）；时钟与交易流速 ticker 按用户要求移除；生涯信息（代号/职级/连值/通报入口）放在队列页顶部一条细线，不占顶栏。
**Key characteristics:**
- 开场没有 hero、没有欢迎语、没有卡片网格
- 单一浅色表面：暖灰白底 + 纸白面板 + 深墨字（用户定稿：暗色累眼）
- 颜色语义独占：朱红=故障资损与印章，琥珀=警告与主按钮，青=信息，绿=恢复
- 圆角 0-2px，severity 方章、6px 方点、几何 CSS 图标，零 emoji
- 奖励语言是中国公文印章，不是星星撒花
- 命名无「台/房/室」类主题招牌；保留词仅限真实运维工件

## Colors

**Strategy:** Restrained 语义色板——装饰性颜色为零，每个色相只承担一种状态。
**Light or dark:** 单一浅色。使用场景是白天办公室的长会话阅读，光线决定表面；此为用户明确定稿决策，推翻早期的夜战暗色方向。
中性色全部带暖灰倾向（与公文纸同族），避免冷蓝灰的"AI 仪表盘"味。wash 色（alarm-wash/success-wash/warning-wash）只用于行底与通报条，不做装饰填充。浅底上的琥珀文字用 #A06E00 保证对比度，#FFB000 只做按钮填充配墨字。朱红 #C8321E 同时承担故障语义与印泥语义——在中国运维文化里这两者本就是同一个颜色。

## Typography

四个角色全部 OFL、自托管 woff2 子集进仓库（大陆服务器不可达 Google Fonts CDN）：
- **Barlow Condensed 600/700**：大屏数字、班次编号、资损计数。DIN 路牌血统，控制室 signage 语气。latin 子集 14.8KB/权重。
- **JetBrains Mono 400/600**：终端输出、时间戳、表格数字、告警编号。tnum 必开。31KB/权重。
- **Noto Sans SC variable**：屏幕中文 UI 与长文。按游戏语料子集化 1,295 汉字 → 406KB。长文阅读模式 15px/1.85/720px 行宽（与界面正文同字号，只放宽行高；17px 实测偏大被用户否）。
- **Noto Serif SC variable**：公文纸面、盖章字与 wordmark「值班」。子集 528KB。回退 Songti SC/SimSun 反而更公文，成本近零。wordmark 配 Barlow Condensed 600 11px 的「ON CALL」拉丁小字。
首载合计约 1.06MB，`Cache-Control: immutable` + 内容指纹文件名，二次访问 0 字节。回退栈用 size-adjust/ascent-override 对齐度量，CLS < 0.02。新增文案若引入子集外汉字，需重新子集化（fonttools + brotli，语料取自 levels/ knowledge/ web/ 全量文本）。

## Layout

- 队列首页：单列工单行，grid `44px 148px minmax(0,1fr) 200px 128px`，行高 ≥64px；幕 = 班次隔条；<980px 折叠为 `32px 1fr 110px`。
- 处置：双栏 `minmax(0,1fr) minmax(440px,40%)`，左候选动作右集群/终端；顶部常驻状态条 44px。
- 原理/知识库：阅读模式单列 860px 行宽。
- 复盘：desk 表面上居中 960px 公文，padding 44px 60px。
- 流式全宽（max-width: none，左右 28px 留白），充分利用宽屏；间距基数 4px；处置模式密集（panel 16px），阅读模式放宽。
- 中屏自适应：<1500px 队列固定列收窄（40/110/1fr/150/120）、处置右栏 minmax(360px,36%)，避免固定列之和挤占标题列。
- 字号尺度：界面正文 16px、队列标题 16px、终端 13px、集群表 13px、状态条 13px、资损数字 24px；阅读列 860px 行宽、15px/1.85（长文行宽舒适区不随屏宽拉伸）。

## Elevation & Depth

深度只靠偏移投影与抬升色：公文 `0 2px 0 + 0 24px 60px` 抬离 desk；其余表面 1px line + raised 色阶。零辉光、零渐变、零零偏移彩色 halo。

## Shapes

圆角全站 0-2px（按钮/输入 2px，行/面板/公文 0）。severity 20×20 方章、状态 6px 方点、印章双线方框。无药丸、无圆角卡片汤。

## Components

- 按钮：primary 琥珀填充墨字，hover #FFB900；ghost 1px line + dim 字，hover 琥珀；danger 朱红填充纸白字。focus-visible 2px 琥珀 outline。
- 工单行：open 行 2px 状态轨（朱红/琥珀）+ 脉冲方点；done 行降对比 + 已复盘章 + 评级章；locked 行 faint 不可点。hover raised + 「认领处置 →」120ms 滑入。状态轨是状态指示元素，不是卡片装饰边。
- 状态条：alarm-wash 底，SLA 已用时标记 + 资损累计（Barlow 700 朱红）；止损后转 success-wash、计数落定「已止损」。
- 通报行：bad/warn/ok 三态 wash 底 + 语义字色。
- 印章：3px double 朱红框、宋体、-6deg（已复盘）/-8deg（评级）。

## Do's and Don'ts

- Do: 每个数字标口径（模拟口径/引擎口径）；资损速率从关卡 incident.impact 真实文本解析。
- Do: 长文一律阅读模式 15px/1.85/720px；公文节用宋体。
- Do: 状态用方章/方点/状态轨/wash 底表达，不用彩色卡片边。
- Don't: 不做暗色模式（用户定稿累眼）；不做 CRT 扫描线/磷光/霓虹。
- Don't: 不做撒花/飘分/星星爆开/升级弹窗；奖励是印章与界面安静下来。
- Don't: 不做滴答倒计时压迫；时钟只造氛围，永远不进分数。
- Don't: 不做 emoji/icon font/图标库；不做框架/build step/CDN 字体。
- Don't: 不做「台/房/室」类主题招牌命名；界面命名用功能词。

## Motion

- **Approach:** intentional
- **Easing:** 进出 ease-out `cubic-bezier(0.16,1,0.3,1)`；移动 ease-in-out `cubic-bezier(0.65,0,0.35,1)`；盖章 `cubic-bezier(.2,1.4,.4,1)` 180ms scale 1.6→1。
- **Duration:** hover/press 120ms；行状态转换 240ms；红晕撤场 600ms；通报逐字 18ms/字。
- **The one authored moment:** 修复成功 = 界面安静下来：集群按引擎影响面依赖序叶子先根后逐行转绿（45ms stagger）→ t+800ms 资损冻结落定已止损 → t+1100ms 红晕 600ms 撤场 → t+1400ms 恢复通报逐字打出 → 复盘入口浮现，不自动跳转。
- `prefers-reduced-motion` 下脉冲/级联/盖章/逐字全部降级为即时状态切换。

## 游戏层（代价与手感，判定引擎之外）

训练口径与游戏代价分离：引擎按集群状态计分不变；游戏层另有一套会疼的资源与可感知的反馈。
- 代价：声誉初始 100，误判 -8、提示 -5、SLA 超时 -15；误判另跳增 30 秒资损；SLA 半程触发升级事件（资损速率 ×1.5），超时 ×2。事件进馈送条（最多 4 行）。
- 手感：终端逐行打字机（6-18ms/行）、选对绿脉冲、选错红震、声誉 chip 闪红、资损 bump、连击计数（≥2 显示）、步骤进度条与「还差 N 步」、可选音效（默认关，WebAudio 合成无资产）。
- 关末公文增「值班表现」节：声誉终值/升级次数/连击峰值/表现评级（S≥90/A≥75/B≥60/C），与处置评级相互独立；声誉最佳值进 career。
- 全部客户端实现，prefers-reduced-motion 下动画降级。

## Progression & Hooks（localStorage，判定引擎零改动）

键 `kq-career-v1`，读时兼容迁移 `k8s-quest-done`/`k8s-quest-last`：
`{ v, callsign, xp, rank, levels:{id:{best,grade,attempts,firstClearAt,lastAt}}, streak:{days,lastDay,shields}, daily:{date,levelId,done}, inbox:[{id,deliverAt,read,text}], stats:{recovered,lossStopped,perfect} }`
- 今日值班单：日期种子选关（偏向最久未玩），经验 ×1.5，每天一单，错过不罚。
- 连续值班 + 调休卡：每满 7 天发一张 shields，漏一天自动消耗保连值。
- 未读通报：首通写入 deliverAt=+1 天的后续通报（模板 + 关卡 lesson 摘录），次日队列顶栏未读方点。
- 职级五档：见习值班 → 值班工程师 → 高级值班 → 值班长 → 大促总指挥；XP 只来自引擎 score（含 daily 加成）。
- 评级章 S/A/B/C 映射引擎分数（满分 S / ≥80% A / ≥60% B / 其余 C），只做展示映射；零提示/零误判作章边注记；「S 级 n/78」收集账本进过滤签。

## Decisions Log
| Date | Decision | Rationale |
|------|----------|-----------|
| 2026-12-10 | 方向 A 战争房机制 + 全套钩子 | 用户三抱怨：无代入/AI 味/无钩子；代价可见比视觉贴纸更真实 |
| 2026-12-10 | 印章取代星星、调休卡 forgiving streak | 中国运维文化符号，用户是真实 NOC 负责人 |
| 2026-12-10 | 不做 SLA 滴答倒计时，改已用时标记 | 引擎按状态计分不按速度，倒计时是对玩家撒谎（独立设计声音提出，采纳） |
| 2026-12-10 | 单一浅色表面 | 用户实测反馈暗色累眼；使用场景是白天办公室 |
| 2026-12-10 | 字体自托管语料子集 | 大陆服务器不可达 Google Fonts CDN；1295 汉字子集 406KB |
| 2026-12-10 | 去除主题化命名（台/房） | 用户反馈"太 low"；fiction 留在内容与真实工件词，界面命名用功能词 |
| 2026-12-10 | 产品显示名《值班》ON CALL | 用户：k8s-quest 是组件名不是游戏名；《值班》是用户亲口说的 fiction 原词。仓库目录名保留作工程标识 |