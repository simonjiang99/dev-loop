# Dev-Loop 项目开发准则与工程约定

本文档约束开发与演进 `dev-loop` 仓库本身的工程实践，适用于在本仓工作的所有 AI 编码代理（Antigravity/Gemini、Claude Code、Codex、OpenCode）。面向业务仓的运行期规则以 `SKILL.md` 与 `scripts/loop.py` 为准，本文档不重复定义。

## 1. 沟通与多代理协作

- **简洁中文沟通**：汇报进展、讨论方案、输出决策卡用直接的中文；代码符号、CLI 参数、状态枚举与配置键保留英文原名。代码、门禁或上下文已表达清楚的信息不再复述。
- **宿主与模型解耦**：本仓服务于多宿主编排（Antigravity、Claude Code、Codex），角色映射、推理档位与配额策略统一由 `roles.json` 驱动（`quota_sources` 双轨计量：`subscription` 订阅窗口 + `balance` API/中转站余额）。引擎与模板中不硬编码宿主或模型。
- **委派默认免审批**：自举开发或拉起异构代理（`delegate_task`）时继承全自动执行权限，不传 `runtimeMode: "approval-required"` 等受限模式（用户显式要求逐步审批时除外），以免权限弹窗打断无人值守闭环。
- **重大设计先做异构辩证**：涉及状态机跃迁、门禁语义、配额调度或信任机制的非平凡设计，编码前先把完整背景与约束交给异构家族的高推理档位模型（从 `roles.json` 的 `claude`/`gpt`/`gemini` 家族选取）做圆桌评估或架构把关（Adviser），确认正收益后再落地。代码审查执行异构交叉评审：实施者所属家族不审自己的产出。

## 2. 全局软链与自举隔离

- **软链实时生效**：`~/.config/magpie/library/skills/dev-loop`（及 Claude / Gemini 全局技能目录）软链指向本仓根目录，外部项目的在途 `/dev-loop` 会话实时读取并执行主工作区的 `SKILL.md`、`roles.json`、`prompts/` 与 `scripts/loop.py`。主工作区 `main` 上的任何半成品改动都会立即作用于这些外部会话。
- **在独立分支与 worktree 中自举**：引擎、策略、提示词模板或 Schema 变更一律在独立分支的独立 `git worktree` 中通过 `/dev-loop`（`python3 scripts/loop.py`）完成，`.devloop/manifest.json` 门禁与异构审查全部收敛后再 fast-forward 合入 `main`；根工作区 `main` 不留存未完成的改动。
- **并行工作树互不干扰**：不修改、不清理其他会话正在使用的兄弟 `worktree` 及分支；挂载在主仓目录下的临时链接工作树须加入 `.git/info/exclude`，否则会污染工作区状态并触发 `TAMPERED_WORKTREE`。

## 3. 产品演进与机制设计原则

- **北极星：减少人工介入，治本不调参**：`dev-loop` 的核心目标是减少无价值的人工打断，向工程化、插件化与高自治演进。复审超限或反复弹卡时，从根因做结构性收敛（前置零 Token 静态拦截、轮次漏斗、影响门禁、跨模型委员会仲裁、未授权改动退回 `REWORK` 自愈），不通过调大重试/复审次数或放宽质量阈值来临时妥协。
- **门禁不得造成死锁**：新增校验或阻断分支时，同步闭合确定性的恢复路径。实现者能在 `FIX_PREFLIGHT`、`FIX_CHECKS` 或 `REWORK` 内自行修复的问题，不升级为 `NEEDS_DECISION`；人工决策卡只留给不可逆风险、安全/受保护路径越权、预算耗尽或委员会投票分裂。
- **确定性信任金字塔优先于提示词自觉**：防 Slop 与“多代理互相附和”靠确定性工程约束（契约与 Schema 校验、冻结的 `red -> green` 验收测试、词法/AST 级抑制与借口代码扫描、测试/Lint Harness 漂移检测、Git tree/blob 哈希绑定），不靠提示词劝导。账本与证据报告严格区分**引擎实证结果**与 **Agent 口头自证（`--attest`）**。
- **外部经验辩证吸收，零初始化侵入**：借鉴外部实践或开源方案时，只吸收契合本仓目标的机制，舍弃冲突或过度工程化的设计。对目标业务仓坚持零 `init` 侵入：不强依赖 `.trellis/` 等重脚手架，不改动业务仓受控文件。
- **Context、KV Cache 与 Attention 协同设计**：演进 `prompts/*.md`、上下文拼装逻辑或席位降级策略时，同时满足三项约束：
  1. **Context（补足非显式定位上下文）**：提供无状态子代理仅凭 diff 无法推断的结构锚点：`Non-goal:` 排除范围；`design.md` 定位图（`path:symbol` 调用链、受影响上下游、状态不变量）；增量返工轮的全量影响面与并行同行修复目标；带完整定位链（`file:line`、`caller_of`、`evidence_ref`、`fix`，仲裁时附有界代码摘录）的 Finding；实现者的确定性门禁与禁改边界。
  2. **KV Cache（静态前缀稳定）**：静态系统规则与冻结基线置顶，动态轮次状态与差异置后。评审席位只在任务边界（`round=0`）选定或静态降级，`R1 -> R2 -> R3` 轮次中途不切换评审模型，因为中途切换会同时击穿前缀缓存与 `covered` 审查基线。
  3. **Attention（尾部聚焦）**：本轮须逐条回应的 Finding ID 核销清单、待决焦点与输出 JSON 骨架紧贴提示词末尾，减轻长上下文中段遗忘。

## 4. 架构边界、兼容性与代码约束

- **确定性内核与薄 CLI 适配层**：`scripts/devloop/` 保持确定性，零 LLM 调用、零子进程（`git`/`subprocess`）：`kernel.py`、`policy.py` 为纯函数，`ledger.py` 只做账本文件读写。其余外部命令执行与文件读写收敛在 `scripts/loop.py`；`scripts/probe/` 是目标仓 pytest 以 `-p devloop_probe` 加载的运行探针，与内核分离。
- **在途状态向后兼容与崩溃幂等**：对 `<git-common-dir>/dev-loop/`、旧版 `.trellis/.runtime/dev-loop/`、`schema_version` 3/4 配置（v3 保持旧版策略与 legacy 布局）及存量 `state.json` 保持端到端兼容，新增字段读取提供安全默认值，本仓升级不得让外部在途的睡眠或复审任务报错中断。关键写操作（检查前失效旧凭据、`finish-task` 收尾时 `close_guard` 重验、归档与租约释放）须可中断恢复、可重入幂等。
- **Python 3.9 兼容与必过门禁**：`scripts/` 下代码须兼容 macOS 自带 `/usr/bin/python3`（3.9）：使用类型注解的模块声明 `from __future__ import annotations`，不使用 3.10+ 才支持的运行时语法。每次变更须通过 `.devloop/manifest.json` 的 `gate`：
  - `/usr/bin/python3 -m compileall -f -q scripts`
  - `python3 -m unittest discover -s scripts -q`
- **受保护核心与零未授权抑制**：`roles.json` 与 `scripts/devloop/kernel.py` 列于 manifest `protect`，修改须经 `sensitive:<tree>` 显式批准。不新增未登记的 `noqa`、`type: ignore`、测试跳过（`skip`/`xfail`/`importorskip`）、静默吞异常的 `except` 或 `FIXME`/`HACK` 借口注释；确需放行的规则只登记在 `.devloop/manifest.json` 的 `suppressions.allow`。
- **契约同步与回放/实跑验证**：变更 CLI 参数、返回 Action、门禁判定或模板字段时，同步更新 `SKILL.md` 与 `prompts/*.md`，防止代码与文档契约漂移。调整评审/门禁策略时，除单测外还须运行 `python3 scripts/loop.py replay --runtime-dir <dir>` 对历史真实运行账本做无损回放对比，并在真实仓库或本仓自举流程中实跑验证。
