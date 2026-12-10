# k8s-quest

产品显示名《值班》ON CALL（SRE 故障排查实战训练游戏）；k8s-quest 仅作工程标识。
架构与踩坑见 README.md 与 ~/.claude/projects/-Users-admin/memory/k8s_quest_game.md。

硬约束：
- Web 层不重新实现判定逻辑，一切判定来自 tools/engine.py
- 零外部依赖：Python 标准库 server + 原生 JS/CSS，无框架
- 代码与 UI 严禁 emoji，图标用几何形状与文字
- 服务器 python3.8 在 /opt/python3.8/bin/；线上地址不入库，见私有记忆 k8s_quest_game.md
- 验证用真实 headless Chrome（web/check_ui.py），"接口能用"不等于"网站能用"

## Skill routing

When the user's request matches an available skill, invoke it via the Skill tool. When in doubt, invoke the skill.

Key routing rules:
- Product ideas/brainstorming → invoke /office-hours
- Strategy/scope → invoke /plan-ceo-review
- Architecture → invoke /plan-eng-review
- Design system/plan review → invoke /design-consultation or /plan-design-review
- Full review pipeline → invoke /autoplan
- Bugs/errors → invoke /investigate
- QA/testing site behavior → invoke /qa or /qa-only
- Code review/diff check → invoke /review
- Visual polish → invoke /design-review
- Ship/deploy/PR → invoke /ship or /land-and-deploy
- Save progress → invoke /context-save
- Resume context → invoke /context-restore
- Author a backlog-ready spec/issue → invoke /spec

## Design System
Read DESIGN.md before visual or UI work: it defines the fonts, colors, spacing, and
aesthetic direction. Ask the user before departing from it. When reviewing or QA-ing
UI, flag code that doesn't match DESIGN.md.