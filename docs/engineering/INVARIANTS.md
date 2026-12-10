# Engineering Invariants

这些是不随具体功能变化的高影响约束。完整领域规则仍以 `AGENTS.md`、产品/领域文档和 Core 实现为准。

## 验证

### MUST

- 只有实际执行并成功的 gate 才能写 `PASS`。
- 失败要记录失败层级；未执行写 `NOT RUN`。
- 修改前后以当前变更分支的具体 commit 及目标 `main` 基线为验证对象，不能继承旧证据。
- 产品可用性和自动测试是两类证据：CI green 不能替代真实工作流可用性验收。

### MUST NOT

- 删除/弱化必要测试来制造绿灯。
- 用源码审阅、旧 CI 或历史报告冒充当前执行结果。
- 用“contract 都通过”替代真实用户主链验收。

## Authority

```text
evidence → proposal → human confirmation → authority
```

### MUST NOT

- 让 AI proposal、Audit、semantic score 或 Team Web opinion 自动写入 Final Editorial Decision、Review placement 或 Rust Timeline authority。
- 让 React/TypeScript 成为第二套业务 truth。
- 让 Python 绕过 command bridge 直接修改 Rust Timeline authoritative state。

## Product workflow boundaries

Desktop 项目内一级工作区固定为：

```text
素材 / 剧本 / 时间线 / 审阅
```

它们分别拥有不同用户工作和写权限：

- 素材：媒体、Take、人物、场记与本机素材治理；
- 剧本：Script 主画布、Coverage projection、Review placement / mapping 修正；
- 时间线：唯一 authoritative local editor；
- 审阅：Viewer、人工 Editorial Decision、团队意见与需关注 projection。

### MUST

- **共享对象，不共享工作流。** canonical renderer / primitive 可以跨工作区复用；workspace orchestration、主动作和写权限必须分别拥有 owner。
- 一个能力只有一个主要“家”；其它工作区只能通过 read-only context、快捷入口或携带 selection 的 deep-link 打开它。
- 跨工作区跳转必须尽量保留当前 project / Take / ScriptBlock / Timeline item 上下文，不能要求用户重新找对象。
- 历史 Swift V1 不是实现 authority，但旧五步工作流仅作历史可用性回归；当前 P0 必须先实现同步、音画核对、导出多轨/多机位工程并在外部 NLE 验收。

### MUST NOT

- 用一个大型 Workbench 的 `surface` / `mode` / 大量条件分支同时承担素材、剧本、审阅等多个一级工作区。
- 因为复用方便，把素材治理、Review placement、Editorial Decision、Timeline edit 控制塞进同一页面控制面。
- 为 Coverage、Attention、Overview、Binding、Rough Cut、Assembly、Audit 等派生能力建立新的平级主工作台，除非它真的形成新的稳定用户工作类型并更新产品 authority。
- 让 Inspector / drawer 重新成为第二套路由或第二套控制中心。
- 在 Script 域外新增 placement/exclusion 写面。当前唯一具名豁免：场记视图内的 `golden-slate-placement-pools`（`source_surface=golden-slate-placement-pools`），由 `check:ui-authority` 的全树 allowlist 强制；新豁免必须先落本文档再改 allowlist。
- 把 Review 排除（placement 轴卫生事实）写成 legacy 创意 state（keep/best/reject）。排除经 `set_group_exclusion`/`clear_group_exclusion` 存入 review.json 独立 `exclusions`；legacy `/review` 边界拒绝创意 state 写入，创意评分只能走 Editorial 意见/决定接口。

## Read path / durable work

### MUST

- GET、page open、object switch、Inspector expand 只消费 cache/snapshot/lightweight read model。
- scan/hash/FFmpeg/model/index rebuild 等重工作由显式动作提交 durable task。
- Status Center 是 project/device durable task 的唯一全局控制面。
- 取消尽可能传递到资源等待、下载和外部子进程。

### MUST NOT

- 在普通读取路径偷偷执行分钟级工作或 provider/network inference。
- 在具体页面复制第二套完整任务控制器。

## Repository / device data

### MUST

- 测试项目只使用 `tests/fixtures/` 的最小合成/脱敏数据。
- `clip_id` 表示项目 occurrence；`media_id` 表示与路径无关的物理媒体身份。
- 测试、冒烟与 Agent 本地验收必须显式注入隔离的 `MIRRORORDER_DATA_DIR`、`MIRRORORDER_DEVICE_STATE_DIR` 与临时 workspace 目录；Rust/Python 临时目录必须通过 RAII `Drop` / `tmp_path` / `trap` 自动回收。
- Codex 或临时分支创建的 `git worktree` 在合并或放弃后必须立即执行 `git worktree remove` 与 `git worktree prune`。
- 本机可重建重缓存（音频提取中间工作区、抽帧缩略图、渲染临时图等）与权威项目事实/用户密钥分离，禁止无限累积且无清理边界；设备状态统一归口单一应用目录，避免多目录分裂。

### MUST NOT

- 提交真实 production `projects/*`、媒体输入、cache/output、review/tasks/locks。
- 把 `/Volumes/...`、`/Users/...`、Windows 盘符等设备绝对路径写入共享 artifact、源码 Git 或 durable task target。
- 把模型 API key/secret 写进 workspace/project/review/audit/editorial 或同步产物。
- 为单次 UI/QA 验收捏造一次性 macOS Bundle ID（如 `com.mirrororder.*qa*`），污染 `~/Library/WebKit`、`Preferences`、`Caches` 与 `$TMPDIR`（验收统一复用固定 QA ID 或隔离 `HOME`）。
- 在测试、冒烟脚本或 Agent 操作中直接读写正式 `~/Library/Application Support/com.mirrororder.desktop` 或 `~/Movies/镜序`。
- 在家目录 `~` 下直接运行 `pytest` / `ruff` 或落临时截图/脚本；覆盖安装 `.app` 时不得遗留 `.mirrororder-update.*` / `mirrororder.previous.*.app` 等临时目录。

## Production UI implementation authority

### MUST

- 同一 Product Surface 内，同一制作对象只消费一个 canonical renderer；页面只组合对象或适配数据。
- A/B/C/AUX 固定槽位和排序从共享 camera presentation 定义读取；缺少 B 时仍保留 B 空槽，C 不得左移。
- `MediaCard`、`TakeCard` / `TakeListRow`、`SlateRow`、`ScriptBlock`、人物候选/已确认人物等 canonical renderer 必须可独立 import，并有对应 contract test 或 authority gate。
- CSS ownership 迁移必须收缩旧层：替换 consumer 后删除失去 owner 的覆盖或兼容样式。
- Workspace stylesheet 只负责 pane/grid/toolbar/context layout；canonical object anatomy 由对象自己的 stylesheet owner 管理。

### MUST NOT

- 在 Workbench 内再声明第二个同语义 `MediaCard` / `TakeCard` / `SlateRow` / `ScriptBlock` / 人物行实现。
- 在 feature 内复制 A/B/C/AUX slot 常量、相同对象的排序规则或状态位置规则来制造局部变体。
- 为修一个页面继续向 `desktop/src/main.tsx` 叠加新的全局 theme/redesign/frozen/recovery CSS 层；需要新视觉时应修改现有 owner 或完成替换后移除旧 owner。
- 用 page-specific CSS 覆盖 canonical 对象的核心 anatomy、固定尺寸、slot 顺序和 selection geometry。
- 通过 CSS 隐藏错误的信息架构或残留 Workbench，而不删除错误结构本身。

## Python package

- `src/script_organizer/` flat namespace 只作为历史兼容区，不继续无限扩张。
- 新 coherent engine/store/runtime/support 组优先进入明确 domain package。
- compatibility facade 只能 re-export，不得在 import 时注册 route、安装 runtime、写磁盘、加载模型或修改全局 registry。
- `runtime_stack.py` 保持显式 composition root；domain import 不得触发全栈安装。
- 当前同步优先重制期间不进行无关的大规模 package migration；需要迁移时以真实 caller / authority 重新确定边界，不继承旧迁移计划。

## Documentation

- 当前产品定义只由 `docs/product/REBUILD_2026-11-17.md` 拥有；`docs/app-information-architecture.md` 仅映射既有代码，README 只能摘要和链接。
- 当前状态、计划、长期硬约束分别由 `STATUS.md`、`BACKLOG.md`、`INVARIANTS.md` 拥有。
- 一次性阶段报告、verification、closeout、聊天 handoff 不作为当前 authority 文档保留；Git history / Actions 保存历史证据。
