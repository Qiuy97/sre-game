# 推理链作者化指南（决策时刻「为什么是这条命令」）

> 第四十轮建立机制与首批（Z01-Z09、L01-L13，98 步）。本文是后续轮续写的唯一依据。
> 目标：教判别，不是报答案。引擎判定逻辑零改动；推理链是纯教学层。

## 1. 目标与非目标

- 目标：玩家在做决策的那一刻看到「现象→竞争假设→这条命令判别什么→输出怎么读→结论→下一步为什么」，并能一键链到知识点全文。
- 非目标：不泄露选项对错（why/read 先于选择展示，禁「正确选项/参考答案/应该选第 X 个」）；不替代盲诊（blind 模式隐藏全部推理链容器）。

## 2. Schema

### check 级（诊断步）
```yaml
checks:
- id: l01_exit_code
  description: "诊断依据：<观察>，<含义>"   # 原有判据句，兜底素材
  command: kubectl describe pod <pod> -n <ns>
  expect: "contains:Exit Code:  1"
  category: diagnosis
  why: |
    <引用上一步真实输出的具体读数> → <≥2 竞争假设，各自指向不同修法> →
    <本命令哪个字段/段判别它们>。80-220 字。
  read: |
    <引用本命令真实输出的行/字段> → <结论裁掉哪个假设> →
    <下一步为什么是那条命令>。末诊断步桥接到 fix 选择。
  knowledge: [topic-id-1, topic-id-2]   # 1-3 个，与本步判别相关
```

### 同命令多 check 组
组内**仅第一条 check 写 why**（一条命令只有一个「为什么」）；每条 check 各写自己的 read（判读各自断言、互补不重复）；knowledge 服务端取并集。

### fix 步（顶层新键，normalize 浅拷贝免费透传）
```yaml
fix_reasoning:
  why: |
    <诊断链闭合后的竞争修法对比：各自为什么不行或治本>
  read: |
    <fix_command 执行后输出 + 验证命令应看到的读数（回到健康基线）；任一读数没回来=改错层>
  knowledge: [ids]
```

### decision 步（G/H/M 决策关，条目级）
```yaml
decisions:
- id: zone
  why: |
    <现象/约束 → 竞争方案 → 本决策判别什么原则>
  read: |
    <选后输出怎么读 → 终态验收看什么>
  knowledge: [ids]
```
缺省兜底：why=prompt、read=参考项 tradeoff。

### 字段语义与陷阱
- why/read 为多行字符串（`|`），前端按 `\n` 分段。
- knowledge 为 topic id 列表，必须存在于 knowledge/topics.yaml；字符串误写会被引擎包成单元素列表（不拆字符）。
- **normalize_level_doc 的 checks 段是白名单重建**：加任何 check 级新字段必须同步 engine 三处（Check dataclass / normalize checks / parse_level 构造），否则被静默吞掉。fix_reasoning 走顶层透传不需要。

## 3. 工作流（铁律先行）

1. **先 replay 捕获真实输出，再写 read**。本地起服务后：
   ```python
   import json, urllib.request
   B = "http://127.0.0.1:8770"
   def post(p, d):
       r = urllib.request.urlopen(urllib.request.Request(B+p, json.dumps(d).encode(),
           {"Content-Type": "application/json"}), timeout=20)
       return json.loads(r.read().decode())
   s = post("/api/session", {"level_id": "L01", "probe": True})
   print(s["initial_observation"])          # d0 预跑输出
   # 逐步推进捕获：cur=s["current"]; pick=correct 项; r=post("/api/action",{sid,command}); s=r["state"]
   # 自由命令：post("/api/run", {"sid":..., "command":...})
   ```
   fakek8s 措辞与真 kubectl 有差异，凭常识写 read 必错（历史多次返工根源）。
2. 按 **build_steps 真实步序**写桥接（why 的「上一步」、read 的「下一步」）。步序由 `_group_by_command` 排序决定，不要凭 check 书写顺序猜。
3. read 引稳定 token（Exit Code: 1、CrashLoopBackOff、<none>、列名、holderIdentity），不引时间戳/随机 IP/AGE。
4. 选 knowledge id：与本步判别相关，不是整关 level_map 倾倒。
5. 自检：yaml 可解析 + engine.load_level 过 + `tools/reasoning_coverage.py --levels <ids>` 100% + `--lint` 零问题。
   **不要跑 regress.sh / game.py play**（progress 文件共享，并行会冲突）；全量回归由 Lead 合并后跑。

## 4. 质量 bar 与禁用词

- why 三段一体：现象读数 → ≥2 竞争假设（真实鉴别诊断，各指向不同修法）→ 判别字段。80-220 字。
- read 三扣：真实输出行 → 裁掉哪个假设 → 下一步为什么。fix 步桥接回健康基线读数；观察关末步桥接结算/复盘。
- **遮名测试**：把对象名/读数遮掉后句子仍成立 = 水词，重写。
- 禁用词：综上所述 / 值得注意的是 / 这一步很重要 / 仔细观察输出 / 首先其次最后空架子 / 正确选项 / 参考答案 / 未编写 / 占位 / TODO / 敬请期待。
- 跨关卡不得有完全相同的句子（coverage --lint 做重复句检测）。
- 特殊教学契约：L13 脑裂关集群层完全健康——why/read 教「Pod 全绿往协调层 Lease 查」，不得引 Pod 异常当判据。

## 5. 兜底机制（未作者化步）

服务端 `_reasoning_fields` 先算 `authored=bool(why and read)` 再注兜底：
why→description 判据句 join；read→`deep_content._split_judgement` 含义段 join；knowledge→`knowledge_api.level_map()[level][:4]`。
前端同构同色卡，头部「推理链」降为「本步判据」；**绝不标占位/未编写**。authored 只进 data-authored 供测试与覆盖度。

## 6. 覆盖度追踪

- `python3 tools/reasoning_coverage.py`：每关 authored/total + 总计 + 首批小计。
- `--lint`：knowledge 存在性 / 组内 why≤1 / 禁用词 / 跨关重复句。
- `--gate-first-batch`：首批 <100% exit 1。
- selftest「推理链 schema 与覆盖守卫」：透传断言 + 首批 22 关 authored==total（防后续轮误删字段）。
- 每轮续写目标建议 20-30 关；轮次日志记在下表。

## 7. Lead 复核清单

1. 改动文件 load_level 全过 + validate_levels 全绿。
2. regress.sh + regress_web 全关卡满分（判定零改动证明）。
3. coverage 目标批 100% + lint 零问题。
4. read↔真实输出 replay 抽查（每作者≥2 关全步）：引用 token 命中捕获输出 + 人工语义复核。
5. 跨关重复句=0；竞争假设语义复核（是真鉴别诊断不是凑数）；read 下一步与真实步序一致。
6. check_ui 全过 + 浏览器实测（默认展开/折叠/read 跟随/chip 抽屉不切屏/blind 隐藏/reset 清空）。

## 8. 轮次日志

| 轮次 | 日期 | 关卡集 | 新增作者化步 | 累计覆盖率 |
|---|---|---|---|---|
| 40 | 2026-12-11 | Z01-Z09、L01-L13 | 98 | 98/610 |
| 41 | 2026-12-11 | L14-L66、C01-C19、S/I/R/E、D/K/G/H/M（10 代理并行） | 512 | 610/610（100%） |

## 9. 已知边界

- freeRun 命令不命中步表 → 不显示 read（宁缺勿造）；决策关非参考项无 read（后续轮可按 option 级扩展）。
- probe=play 的 readBox 恒为停步前一步（L01=d2、Z01=d4）；fix 步 read 靠浏览器实测核对，check_ui 不对其假断言。
- blind 模式隐藏 whyBox/readBox/knowDrawer；no-gloss 不隐藏推理链（实质教学内容）。