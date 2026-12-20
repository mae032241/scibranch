# SciBranch 在 macOS 上运行本机 Codex 与 Pi 的实施方案

当前支持范围和复核记录见 [M8](#m8)。

2026-12-19 · 设计稿 · 基线 dev-mac / 9a054497 加当前 P1 工作区。本文中的新模块、状态和配置均为拟议接口。

## 1. 决策与范围

Python 主控、Codex app-server、Pi RPC 都在 Mac 的 dev 账号运行。沿用本机 CLI 与登录状态，不复制凭据，不改用户全局配置。Colima 只承载需要 Linux 的科研任务和评测镜像。Linux 保留现有 bwrap 实现。

两种 Agent 共用同一份任务可见性清单及逻辑路径。主控创建只读输入入口，Codex 用每次启动注入的命名权限，Pi 在 macOS 宿主直接运行，输入只读仅为任务约定。每种后端分别报告实际覆盖的工具、网络、认证及会话范围。Pi 原型和 Codex 接入可独立推进。

首个可交付场景为普通 W、非工程、显式 external、无额外插件。先打通 W005 读取已接受的非父节点 W002 成果、父节点 W004 结论、旧版代码和最新代码，在自己的 code/ 修改脚本、向 artifacts/ 写结果，主控收集并发布，再由下一节点读取。随后覆盖中断恢复、其他角色、评审、项目和 managed Local。external 只用于明确选择该模式的任务，保留原有默认值。默认 Local 尚未支持时启动前给出具体缺口。

| 已有证据 | 仍需验证 |
|---|---|
| 普通终端的 Codex 0.179.0 原型通过命名配置、同进程和重启恢复、命令读写、子进程、动态只读发布和回环拒绝 | 动态注入与真实工具轮次的组合、恢复后实际权限、预算通知及实验桥 |
| 合成目录原型通过 W002、W004、Git show/diff、写槽位、拒绝私有同级目录和入口改名 | 正式节点已有 inputs/ 内容、角色过滤、历史增长、原生搜索、证据校验、发布与恢复 |
| 本机 /opt/homebrew/bin/pi 1.10.0 在临时空 HOME 下以 closed 相关参数启动 RPC，get_state 成功 | 未套 Seatbelt，未验证实际工具、登录、模型、会话恢复或联网 |
| Mac 已有时钟、进程身份、资源监控等适配 | 最近一次完整 process 子集有 4 个失败，后续局部修复仍需同命令回归。18 题镜像的架构调查不代表构建或验题通过 |

## 2. 一次 Worker 启动发生什么

1. 主控取得节点独占权，读取已接受任务、角色策略、来源、选中代码、历史前缀和输出槽。复用现有接受和预算检查。禁止从工作区扫描结果反推授权。
2. 生成不可变的 AccessPlan。先验证后端能执行全部要求，再建立输入视图。在任何模型请求前失败都要说明缺失能力。
3. 主控创建受保护的真实目录及已登记符号链接。Agent 保留现有相对路径，可直接使用原生 read、grep、Python、mmap 和 Git。大输入继续使用原件。符号链接负责寻址。Codex 强制执行读写限制，宿主 Pi 依赖任务约定。
4. 将运行时、通知、必要桥接通道合并进最终策略，计算摘要。启动后校验生效权限，验证通过才发送 prompt。子进程只继承必需的描述符与环境。
5. 宿主可向已声明的动态目录发布。结束或中断时先收敛进程树，再核对登记、输出和证据。复用现有接收、冻结、用量和发布流程。状态不明时保留现场，禁止自动重放。

以 W005 为例，路径相对 project/nodes/005。右栏仅供宿主规划，任务文本继续使用左栏。

| Agent 入口 | 宿主来源和权限 |
|---|---|
| inputs/global/objective.md | 绑定的目标原件，只读。只有整棵目录已获授权才链接 global/ |
| inputs/history/nodes/branch/002/artifacts/score.csv | 当前任务可见前缀内已公开的 W002 成果，只读。branch 取实际来源标识 |
| inputs/parents/004/conclusion.json | 已获授权且与原件同一文件的 scientific-original.json。science.json 对应另一份结果 |
| inputs/code/、inputs/code.git/ | 现有 code_versions 生成的选中版本工作树与历史导出，只读。单文件入口沿用现有约定 |
| code/ | 当前 W 可编辑的代码草稿。继续使用既有初始化和冻结逻辑，禁止写回历史导出 |
| artifacts/、experiments/ | 按任务许可写入，交付范围仍由收集器判定 |
| work/ | 研究临时文件可写，主控配置、预算、恢复、通知和动态根受保护 |
| work/experiment/ | 仅 managed 模式按现有 worker_execution_bridge 协议开放提交入口，与 experiments/ 分开 |

示例中多个入口可以指向同一份已授权数据。无需为每个 Worker 克隆数据集。代码版本导出和已有的成果冻结仍按原契约执行。符号链接会暴露目标路径字符串，不能用于要求隐藏物理路径的角色。搜索工具可能跳过链接，给出具体起搜路径并验证各工具的行为，例如 grep -R score inputs/history/。不能承诺从 inputs/ 开始的递归搜索总能命中。

## 3. 共享规划与视图生命周期

在 src/scidiscovery/research_loop/ 下增加 access_plan.py、mac_input_view.py 和 mac_launch.py。以下为接口草案。

```python
plan = build_access_plan(job, accepted_sources, selected_code, policy, context)
adapter.require_capabilities(plan)
with prepare_view(plan, owner, attempt) as view:
    launch = adapter.compile(plan, view, runtime, channels)
    verify_before_spawn(launch, view, context)
    # 现有 native 生命周期负责启动、状态校验、提交、终止和收集
```

- AccessPlan 包含版本、节点及角色、接受记录标识、分支、历史 count/cutoff、代码版本、逻辑映射、整目录或准确文件授权、写槽、禁止写入项、动态根、网络要求及授权依据。实体身份至少包括设备、inode、类型，内容完整性沿用已封存摘要。身份相同不能证明内容未变。
- 读授权、写保护、私有遮蔽分开表示。shared_input_views._load_mount_facts 同时处理原件、别名保护和宿主私有路径，不能直接把 mappings 转为读白名单。从更早的声明解析提取纯函数，Linux 继续使用原挂载生成器。对两条路径比较选中材料和逻辑入口。
- 整目录仅用于全部成员及允许新增成员均可见的根。部分选中保留准确文件规则，文件过多时优先由发布者按可见范围组织独立目录。禁止扩大到共同父目录。检查最终参数及环境字节上限，超限先拒绝并记录规则数量。不得暴露整个实例、HOME、native-evidence、host-history、隐藏 Git、Docker socket 或无关数据根。
- 历史以 accepted_prefix.for_job 和 visibility 为准。若发布目录可能在运行中增长，默认创建只含获准成员的目录骨架，按已封存节点或更小的授权单元链接，底层也只授权这些单元。只有发布方保证整个授权期成员不变才直连分支根。恢复用原前缀，不能先开放增长后的根再靠结束校验。formal_review 不自动获得 history，fork 按实际来源取成员。
- work/ 先保留原路径。列举 CONTROL_FILES、预算与恢复文件、未来发布名及动态根，验证父目录改名、删除、预占缺失名、原子替换及写别名均受限。动态根由宿主预建并绑定身份，允许新增内容的仅限当前任务公开根。若后端无法保护混合目录，则使用只读 work/ 加显式 work/scratch/ 和协议写槽，先迁移对应生产者、提示与使用者并完成回归。无法兼容的任务拒绝启动。
- 视图只由主控写入。首次在同卷暂存目录生成，独占锁下校验后发布。已有 inputs/ 可能含 delivery-candidates.json 等真实文件，先按持有者和清单识别，保留原件并仅补齐未占用入口。未知内容、名称冲突、大小写或 Unicode 等价冲突、路径穿越、额外链接、输入输出重叠、可写硬链接别名都拒绝。不得清空既有目录。
- 主控私有区持久化版本化登记表和创建日志，记录链接自身身份、目标、父目录、源身份与授权来源。恢复时重新从接受记录计算计划，逐项复核，区分语义摘要和机器上的实体绑定。仅回收本次登记且身份仍匹配的入口。崩溃后若无法证明所有权则隔离并保留。清理和发布不得递归跟随链接。
- shared_input_views._exact、experiment_client 及通用收集器继续拒绝任意链接。只在逻辑输入解析处增加受控分支，依据主控登记取真实目标并重新校验，后续路径组件禁止额外链接。主控用已验证的目录描述符打开并核对最终身份，证据仍写逻辑路径。不能用全局 resolve 或前后对账替代运行时保护。

## 4. 两个后端的执行边界

### Codex

1. 在 backends.py 的启动、恢复、预算通知和 native_app_server.py 的参数转换处共用一个策略对象。解析并校验真实可执行文件，给辅助进程使用真实目录优先的 PATH。保留原始调用来源记录，避免 Homebrew 链接执行失败。
2. 每个并发任务独立 app-server，复用本机登录。启动用结构化序列化的 -c 参数注入 permissions.<id>.filesystem、permissions.<id>.network.enabled 和 default_permissions。以最小权限为起点，显式授权入口、目标、运行依赖与写槽。验证继承配置没有增加可见范围。无需在运行目录生成 config.toml。
3. thread/start 和 thread/resume 传 permissions，去掉冲突的 sandbox、sandbox_mode 和旧 --sandbox 投影。核对配置、有效 profile 与网络，turn/start 不得覆盖为宽权限。command/exec 按实测协议使用 permissionProfile。旧 CLI、无法核验的恢复配置或不支持该协议的启动路径明确报错。
4. 已观察到客户端 fs/readFile 能读取测试中的私有同级文件。该 RPC 限可信主控，禁止做通用 Agent 代理。真实模型工具、补丁、搜索、子进程以及插件逐项验收。关闭未经验证的 MCP、扩展和额外通道。命令层通过不能替代模型工具验收。
5. 预算通知、helper、元数据查询和队列入口必须在编译前声明。移除 Mac 路径上对 view_facts['mounts'] 的隐式依赖，验证预启动、运行中通知和恢复使用同一授权边界。

#### 继承配置对照实验

2026-12-19，macOS arm64，Codex CLI 0.179.0。临时 HOME 和 CODEX_HOME，仅使用合成配置。用 Worker 生成的启动参数直接测试 app-server，不经过当时 Mac 入口的非空配置检查，不开启钩子信任绕过，不发送 turn/start。以 config/read、hooks/list、thread/start 的结果和临时标记文件交叉验证。

| 合成输入 | 观察结果 |
|---|---|
| 默认模型、审批偏好、启用插件 | 配置层仍有原模型，线程采用显式请求的模型和 never，features.plugins 回读为 false |
| 旧 sandbox_mode 和允许联网的 sandbox_workspace_write | 旧模式仍在回读中，原校验拒绝。单独创建对照线程时命名权限生效，网络关闭 |
| 同名权限表增加读取目录 | 额外目录保留，现有校验拒绝 |
| hooks.json 增加 Stop 钩子 | 清单出现第四个钩子，预算钩子校验拒绝 |
| 用户 MCP 服务 audit 以 /usr/bin/touch 创建临时标记 | 权限和钩子校验均通过。读取配置时无标记，创建线程后出现标记 |
| 追加 mcp_servers={} 或仅含禁用内置服务的整表 | audit 仍然启用并创建标记 |
| 追加 mcp_servers.audit.enabled=false | 回读为禁用，创建线程并关闭服务后未见标记 |

app-server 前后两种位置均拒绝 --ignore-user-config。空表不能清除继承的服务。命名权限回读只证明该权限表符合声明。放开继承前，必须在创建或恢复线程之前独立核验有效服务清单，并处理其他能改变执行行为的配置来源。以上实验未验证真实登录。

### Pi

macOS 直接启动本机 Pi，沿用当前账号的登录目录。SciBranch 继续管理每个节点的工作区、登记链接、会话、预算、观察器和成果封存。普通 Worker 使用 closed 模式，支持 external 和明确选定 Docker 执行器的 local。Linux 保留 bwrap。

**只运行可信任务。** mac_pi_host 没有文件系统隔离。只读输入是任务约定，工具可以沿链接修改原件，也可访问当前用户有权限的其他任务、主控记录和登录材料。网络开放。要求强制隔离的任务不能交给该模式。

## 5. 主控、科学执行与结果记录

- native.py 保留现有生命周期和预算所有权。普通启动、notice、恢复、已注册 launcher 均先选择具备相应能力的适配器。已注册 launcher 需单独证明最终边界。保留 shared_input_views.ensure_capability 对 Linux 的检查，不能让 Darwin 跳过后继续执行 Linux 命令。
- 将 native.py 的 shared_inputs.enforcement 和两个 backend 的 permissions 回执改为来自实际执行器。分别使用 mac_codex_profile、mac_pi_host，保留 Linux 旧值。同步更新校验、恢复、公共展示与测试。主控私有记录含版本、策略摘要、规则计数、差异和失败阶段，公共回执不暴露私有路径、凭据或完整命令。
- managed Local 单独实现。native_execution.py、experiment_tool.py 和 pi_namespace.execution_projection 中的 ELF、codexLinuxSandboxExe、bwrap 及 Linux 路径假设逐个拆开。保留 worker_execution_bridge 的接受、取消、预算与输出核验。在宿主由可信主控根据已接受描述符启动独立受限科学子进程，空 HOME，明示运行时、输入、临时区、输出和网络，不继承 Agent 登录、会话和控制描述符。若所需执行契约依赖 Linux，使用已声明的 Linux 执行器，不能擅自改变实验环境。
- Colima 任务单独验证宿主路径共享、只读挂载、容器内路径映射、架构、资源回收和结果回传。由宿主将授权源映射到容器内逻辑路径，不能假设 Mac 绝对链接在容器中可用。Agent 不直接控制 Docker。18 题逐题记录镜像、构建、启动、最小科学用例及评测结果。
- 进程监控须区分无关进程拒绝访问和受管进程采样丢失。后者不能按零内存计。验证 PID 复用、进程组、超时、取消、遗留后代与未知执行恢复。不能确认已停止时禁止发布及复用工作区。

## 6. 实施顺序与验收门槛

| 顺序 | 改动及独立交付 | 允许进入下一阶段的证据 |
|---|---|---|
| M0 | 收口现有 P1，冻结 Linux 行为样本。验证 Pi 宿主运行与 Codex 动态注入 | 原四个失败逐项复核。两后端分别记录能力，Pi 未通过不阻塞 Codex |
| M1 | 提取只读计划生成与预览，无需模型 | 普通、部分选择、fork、增长前缀、正式评审、工程和混合目录均有允许或拒绝原因。与 Linux 样本对账 |
| M2 | 接入受控视图、证据解析、创建日志与恢复 | W005 示例、已有目录、同名冲突、原件变化、崩溃重进和并发隔离通过。大数据输入无逐文件复制 |
| M3 | Codex external 纵向接入，覆盖启动、通知、续跑、接收发布 | 真正的 W 轮次读取 W002 与 W004、比较版本并写新成果。重启后权限不扩大，下一节点能读取成果 |
| M4 | Pi closed external 接同一场景 | 实际 read/bash/edit/write/grep/find/ls、启用的补丁工具、观察者、用量、恢复、假认证与网络均有结论。逐项对齐声明 |
| M5 | managed Local、实验桥、动态发布与资源回收 | 两后端分别提交一次实验，验证取消、超时、拒绝越权、恢复不重复、科学进程无登录材料 |
| M6 | 扩至 H/A/E、正式评审、项目、技能和额外运行配置，逐项启用 | 有角色级正反例。Linux 全量相关回归通过。Colima 验题另列结果，未验能力保持关闭 |

M0 的 process 回归在 scibranch 根目录执行。

```sh
.venv/bin/python scripts/run_tests.py --lane process \
  --output ".trial/mac-p1-$(date +%s)" \
  tests/operations/test_guard_memory_pressure.py \
  tests/operations/test_engineering_replay_and_resource.py \
  tests/research_loop/test_budget_hints.py \
  tests/research_loop/test_delivery_review_strategy.py
```

M3 的离线真机验收使用临时 HOME，不需要登录，不发送模型轮次。

```sh
.venv/bin/python scripts/run_tests.py --lane process \
  --output ".trial/mac-codex-$(date +%s)" \
  tests/research_loop/test_mac_workspace.py
```

2026-12-19 在 macOS arm64、Codex 0.179.0 上分两步验证。

- 在普通终端运行 7a0aa661 的 process 测试，结果为 1 passed、9 deselected。单一符号链接可读，父节点结论和历史索引可读，四个写槽可写，私有文件、已发布结果、预算和未创建的恢复文件受到保护。保留额外硬链接的符号链接在此前对照测试中被拒绝。主控现在先登记链接身份，再以独占重命名发布。
- 在普通终端运行 f3cecab5 的扩展 process 测试，结果为 1 passed、14 deselected，进程清理完成。测试在临时 HOME 下验证沙箱和钩子，创建线程并写入合成历史。加入合成 MCP 后旧参数被拒绝，重新发现配置并禁用该服务后，重启 app-server 成功恢复同一线程。用户配置内容未变，合成服务未产生标记文件。测试在发送 turn/start 前停止。
- 本机默认环境的 codex login status 报告已登录。真实模型交接在下述独立实例中验证。

M3 验收覆盖明确声明权限的 external W 子集。保留原 CODEX_HOME，无需改动全局文件。主控只接受已审查的配置类别，拒绝未知配置、非普通文件及超过 1 MiB 的配置。额外模型提供方、无法安全表示为单个命令行键的服务名称等仍不支持。

1. 启动和恢复都先用无钩子信任绕过的元数据进程读取有效配置，不创建线程。读取服务清单时仅保留服务名和启用状态。逐项生成禁用参数，关闭 apps、plugins、multi_agent、Web 搜索及外部 notify。用户 MCP 命令、环境变量和凭据不拼入启动命令。
2. 正式 app-server 在创建和恢复线程前独立复核权限、服务、功能开关及预算钩子。发现新增服务或额外启用的钩子即拒绝。允许回读中保留旧 read-only、workspace-write 偏好，要求线程实际采用指定权限、网络和写入范围，核对通过后才能提交轮次。

#### M3 真实模型交接验收

在 scibranch 根目录的普通 macOS 终端执行。每次运行创建新的 .trial/mac-live-* 实例并可能消耗模型额度。遇到错误先检查原实例的 native-evidence/005，避免重复提交。

```sh
.venv/bin/python scripts/acceptance/mac_codex_handoff.py --live
```

前四个节点由测试夹具封存。W005 使用本机 Codex、gpt-6.1-sol、low 推理强度和默认服务层，显式关闭子代理。实例预算为 30,000 tokens 和 180 秒，使用现有软预算及计量机制。W005 从非父节点 W002 历史和父节点 W004 读取随机生成的输入及两版代码，提交公式和校准结果。主控校验数值、公式、执行回执及发布身份，W006 通过 Codex 沙箱独立读取直接和历史两个入口，不再提交模型轮次。该场景只比较已发布的代码文件，尚未覆盖 managed 实验生成的 Git 版本库。

2026-12-19 在 dev-mac 的 c5ccf511 上通过真实交接验收，实例为 .trial/mac-live-as3zy2xp。终端两项 PASS 与本地回执一致。

- W005 使用本机 Codex 完成一个模型轮次，退出码为 0。预算钩子可用，权限按 mac_codex_profile 执行，主控已清理进程组并封存结果。
- 独立复算使用分数 6,734、旧系数 3、新系数 8 和偏移量 3,372，得到旧值 23,574、新值 57,244、差值 33,670。公式和结果文件均通过校验。公开历史中的结果与 W005 成果为同一原件，W006 沙箱通过直接和历史入口读取成功。
- W005 的 usage.json 记录输入 74,740 tokens，其中缓存命中 67,703，输出 708。含四个夹具节点的实例共计入 75,488 tokens。共享 30,000 tokens 软预算耗尽后，提示已发布，当前轮次继续到完成。该计量不等于实际费用。

#### M4 本机 Pi 验收

在 scibranch 根目录运行。前两条分别检查本机工具及登录、发送提示词前的 Worker 握手。最后一条才提交 W005，可能消耗模型额度。

```sh
.venv/bin/python scripts/acceptance/mac_pi_probe.py --local-provider openai-codex
.venv/bin/python scripts/acceptance/mac_pi_worker.py --model openai-codex/gpt-6.1-sol
.venv/bin/python scripts/acceptance/mac_codex_handoff.py --live --pi-model openai-codex/gpt-6.1-sol
```

工具探针用合成数据核验 read、write、edit、ls、find、grep、Bash 和 apply_patch，同时验证宿主可读取假认证、写入输入链接。真实登录只由 Pi 检查。W006 在宿主用 cat 核对直接和历史入口的文件身份与内容，不提交模型请求。若中断，先检查 .trial/mac-live-*/instance 的执行记录，避免重复计费。

2026-12-19 在 dev-mac 的 95d4e80c 上，实例 `.trial/mac-live-6dh15qxp` 通过本机 Pi 真实交接验收。W005 通过 `openai-codex/gpt-6.1-sol` 执行，回执为 `mac_pi_host`，退出码 0，预算通知可用，进程组已清理，成果已封存。输入 27,724 tokens，其中缓存命中 22,667，输出 667。

独立复算得到旧值 20,705、新值 52,530，差值 31,825。公开历史和 W005 的成果指向同一文件。W006 在宿主通过直接和历史入口读取成功。本次未覆盖运行中取消和会话恢复。

#### M5 本机 Worker 与 Colima

macOS 不支持转译执行 `linux/amd64` 镜像。Apple Silicon 上的 Docker 实验、Harbor 工作容器和评分容器均使用原生 `linux/arm64` 镜像。仅提供 amd64 镜像的任务应安排在原生 amd64 Linux 主机上。已提交的调用按原回执对账，禁止自动换架构重跑。

在 macOS 上保留本机 Agent 和主控，用现有 `docker_execution:experiment` 插件运行科学代码。M5 首先覆盖明确配置的普通 Worker，保留原生 Linux 路径。后续本机 Python 执行范围见 M7。

1. 操作者指定运行中的容器完整 ID、解释器和独立临时根。容器的生命周期、资源限制、只读输入和网络策略由操作者管理。配置示例见 [Docker 执行器](../plugins/docker_execution/README.md)。跨系统使用默认剩余时间预算，不把 Mac 的启动 UUID 当作 Linux 容器的启动 UUID。
2. 主控校验任务、配置和执行尝试，启动独立 Python 实验桥。桥只接收同一冻结配置，不提供宿主科学子进程启动能力。Worker 使用任务目录的 `exp`，不需要将 Docker socket 挂给实验容器。宿主 Pi 仍有本机账号的访问权限。
3. 只上传本次冻结的代码。实验容器直接读取提前挂载的输入，执行器回收已声明结果和日志。通过 `work/retained-experiments/<call_id>/outputs` 读取结果，私有提交回执由主控保管。

以下验收使用 Linux ARM64 Python 3.12、独立临时容器、禁网和只读输入。每次结束删除测试容器，保留 .trial 记录。均不发送模型请求。

```sh
uv pip install --python .venv/bin/python -e ./plugins/docker_execution
docker --context colima pull --platform linux/arm64 public.ecr.aws/docker/library/python@sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35
docker --context colima tag public.ecr.aws/docker/library/python@sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35 scid-local/python:3.12-arm64
.venv/bin/python scripts/acceptance/mac_colima.py
.venv/bin/python scripts/acceptance/mac_colima.py --bridge --backend pi
.venv/bin/python scripts/acceptance/mac_colima.py --bridge --backend codex
```

2026-12-19，`.trial/mac-colima-83luae8e` 通过计算、只读拒写、重复收集、取消、超时和进程清理。早期实验桥验收 `.trial/mac-colima-41uf5qr8` 已返回 known_success，记录显示进程组清理成功。首次验收误查独立调用目录，改用 artifact_directory 后复核已发布结果为 42。

2026-12-19，Pi Bash（`.trial/mac-colima-st0jw446`）和 Codex 沙箱（`.trial/mac-colima-avhvu_i5`）均通过实验桥验收。两次均返回 42，重启桥后各自只有一次调用，清理回执均为 observed_group_cleaned。Codex 复验使用解析全部符号链接后的 Python 可执行文件，显式加载源码及虚拟环境依赖目录。两次验收均未调用模型。

另有可选真实模型验收。以下每条命令都会提交一个使用 Codex 模型的 W002，可能消耗模型额度。仅对可信任务使用 Pi。Worker 会调用一次 exp，读取容器输出并写入 artifacts/answer.txt。验收同时核对执行模式、调用数量和保留原件。

```sh
.venv/bin/python scripts/acceptance/mac_colima.py --live --backend pi
.venv/bin/python scripts/acceptance/mac_colima.py --live --backend codex
```

2026-12-19，`.trial/mac-colima-8s7717sc` 通过 Pi 真实模型验收。W002 在 mac_pi_host 下通过 openai-codex/gpt-6.1-sol 提交一次 Docker 实验。保留输出与 Worker 交付文件均为 42，结果已封存。Pi 预算通知可用，Worker 与实验桥的进程组均已清理。记录输入 17,989 tokens，其中缓存命中 13,196，输出 368。

2026-12-19，`.trial/mac-colima-zprv66nj` 通过 Codex 真实模型验收。W002 使用 `mac_codex_profile` 和 `gpt-6.1-sol`，提交一次 Docker 实验。实验返回 `known_success`，保留输出与 Worker 交付文件均为 42，结果已封存。Worker 与实验桥的进程组均已清理。记录输入 59,925 tokens，其中缓存命中 53,032，输出 587。

M5 的普通 Worker 在 Pi 和 Codex 两个后端均已通过显式 `docker_execution:experiment` 验收。两次运行均使用合成任务，未覆盖默认的 Linux `local_execution:command` 路径或 18 道题的逐题构建与评测。

#### 跨后端回归与上线

M6 第一批覆盖普通 H、A、E。它们与 W 共用工作区准备和回收流程，支持 external 以及显式选择 Docker 的 local 运行。仅 W 可获得托管实验入口。其他角色收到实验入口时在登记输入前拒绝启动，Codex 也不会为它们额外授权实验客户端运行目录。

在 workspace-write 下，普通 H、A、E 的 Codex 可写目录为 work、artifacts 和 experiments，控制文件及动态发布目录继续只读。code 只对 W 开放写入。Pi 沿用宿主账号权限，工作区约定不能阻止 Pi 访问其他目录。项目、额外写入根和带实验探针的评审或提取任务仍未开放。

正式评审沿用主控验证的 A 任务。只登记全局材料、指定评审材料和已绑定的编译器导出，不发布历史、请求人结论或其他候选。Pi 只约束默认输入，宿主账号仍可读取其他文件。Codex 的真机检查使用选中和未选中的同级文件以及请求人结论作对照。离线测试覆盖登记、回收及再次准备，未验证真实模型给出的评审结论。

Pi closed 模式沿用 Linux 的技能选择和手册身份校验。只把当前角色选中的 SKILL.md 作为 --skill 传给 Pi，发送提示前核对 get_commands。实际安装的 Pi 已用合成模型配置通过 curve-analysis 握手，未调用模型。可在普通终端复测本机账号。

```sh
.venv/bin/python scripts/acceptance/mac_pi_worker.py --model openai-codex/gpt-6.1-sol --skill curve-analysis
```

Codex 从工作区 .agents/skills 发现任务技能。启动前，主控按角色的冻结选择验证安装目录和手册，只为选中的目录添加读取规则。通过 skills/list 核对实际启用的仓库技能及同名来源，发现意外的嵌套手册、缺失或来源冲突即停止。此检查不保证个人账号的其他系统技能被禁用。已用临时 HOME 和本机 app-server 验证嵌套手册拒绝及正常发现，未发送模型请求。

2026-12-19，普通终端在 2f15e53e 上执行 M3 的 process 命令，.trial/m6-review-1797679472 记录 6 passed、24 deselected，进程清理完成。四个角色的 Codex 沙箱、正式评审材料的读取与同级文件和请求人结论的拒绝、技能发现与意外嵌套手册的拒绝均通过。未发送模型请求。

2026-12-19，下面列出的 9 个回归文件加 3 个 test_mac_* 和 test_access_plan 共 13 个文件，结果如下。

- macOS source 通过 638 项，跳过 2 项 Linux 专属检查。当前会话禁止读取 kern.bootsessionuuid，仅在本次 pytest 进程内用固定的临时 UUID 替代。普通终端运行 6b7705a5 的四角色 Codex 沙箱测试，.trial/m6-roles-1797678749 记录 4 passed、22 deselected，进程清理完成。
- Colima Linux ARM64 source 通过 628 项，跳过 12 项。process 通过 27 项，跳过 34 项，失败 11 项。相同容器内 3a316cbe 基线也在 test_native_resume_transport_process 的同一组 11 项失败，均因 Bubblewrap 无法创建只读挂载所需的命名空间。仍需在支持用户和挂载命名空间的 Linux 环境复测。

常规回归覆盖 test_shared_input_views、test_native_app_server、test_native_backend_parity、test_native_resume_transport_process、test_pi_backend_interfaces、test_pi_resources、test_pi_observation、test_pi_execution_projection 和 test_native_execution_inputs。按仓库分道规则执行。新增共享夹具与 Darwin 真机测试，分别记录 host、sandbox、RPC、真实轮次与科学执行结果。沙箱被外层环境拒绝时记录未完成，不能算通过。

对声明强制隔离的后端至少跑以下负例。先用宿主正对照验证文件确实存在、服务确实可达，再确认拒绝由策略产生。两个并发节点互不可读，恢复旧任务不可见新历史，私有同级不可读，入口和父目录不可替换，动态发布可读不可写，控制文件不能预占，写槽中的源文件别名不可改，超限配置及不支持的策略在提交前失败。验证宿主原件内容未变和进程已回收。

上线按平台、后端、角色和执行模式显式启用。回滚时停止新接单，保留已接受记录、登记和会话，按原执行器收敛在途任务。未确认的执行不跨后端续跑。Linux 路径不依赖 Mac 工具。首个实现批次限 M0 和 M1，先取得两种后端的真实权限差异与计划预览，再改正式启动链。

#### M6 工程目录与 18 题容器工作区

2026-12-19 对照交接清单的 18 个任务名，逐项读取 harbor_agent.task_shape，并调用 Docker 插件的 validate_workspace_projection。11 题同时使用 copy 和 share，6 题仅 share，1 题仅 copy。仅用测试替身满足 Harbor 模块导入，未加载真实 Harbor 环境。此检查只验证声明，不验证镜像内原件、模型作答或评分。

在 macOS 上执行 `.venv/bin/python scripts/acceptance/mac_colima.py`，.trial/mac-colima-8tgwaavn 通过。计算从 ./project 读取共享目录并修改独立的 starter 文件副本，未选文件不出现在 ./project 中。共享目录的写入因 /inputs 只读挂载而被拒绝，不能把 share 本身当成隔离措施。结果 42、重复收集、取消、超时、宿主原件及容器回收均通过。新增投影后未重跑真实模型。test_docker_backend.py 的 source 测试在替换测试进程启动 UUID 后 40 项通过。

上述容器内工作区不要求开启 SciBranch 的 [project]。后者在主控配置中冻结 Git 仓库和提交，W 的可编辑草稿已由 contracts 写入节点 project/。Linux 还在原 base_root 上遮蔽 .git，覆盖 editable、scratch 和 outputs，使用独立的成果目录。Mac 上直接开放 base_root 无法满足该契约。保持拒绝启动，后续若支持，应先统一任务说明、执行 cwd、草稿版本及成果路径，再验证原仓库保持不变。

#### macOS Harbor 宿主适配

2026-12-19 在 SciBranch 的 Python 3.12 虚拟环境中安装 Harbor 0.25.0 和本仓库的 harbor_execution。框架、原生基线、批处理和延期评分使用统一的宿主兼容性检查。Docker 运行 Linux 容器，镜像身份、Compose 归属、原件绑定和评分资源检查保持有效。宿主使用 SciBranch 的启动时钟，容器启动标识不同时不转发宿主启动时钟截止值。

- .trial/mac-harbor-guard-1797680048 记录 macOS 真机进程测试 6 项通过。框架和原生基线都检查了退出码、超时、取消和独立会话子进程清理。Linux 仍通过 subreaper 接管孤儿进程。Mac 按进程创建时间跟踪已观察的后代，并验证原进程组消失。两次采样间完全脱离并被重新托管的进程可能无法追踪。
- .trial/mac-harbor-sdk-fti5b3mh 使用真实 Harbor SDK 与本地 Colima 禁网镜像。验证框架和原生入口绑定同一容器、任务进程清单以及容器、网络和卷清理。可运行 `.venv/bin/python scripts/acceptance/mac_harbor.py` 复测。
- tests/harbor_execution 的 source 测试通过 476 项，100 项未选。当前会话无法读取 kern.bootsessionuuid，仅测试进程替换了启动 UUID。未调用模型或执行真实评分，18 题的镜像和运行配置仍需单独验收。
- 真实 Harbor 0.25.0 的合成批次 --plan 已核对。原生模式 .trial/mac-harbor-native-utaou73j/plan.json 和框架模式 .trial/mac-harbor-framework-gu6b37qs/plan.json 各生成一个任务，分别绑定 NativeCodexHarborAgent 和 SciDiscoveryHarborAgent，均未生成 launch.json。框架测试夹具保留旧执行器声明，此结果仅验证计划生成。Mac 运行模板使用 docker_execution:experiment，不能据此推断旧执行器已支持实际提交。

#### Harbor 18 题的 ARM64 镜像

在 scibranch 下运行。以下命令假设同级 arm-audit/upstream 是 terminal-bench-science 的 Git 仓库，能读取 scripts/acceptance/mac_images.json 指定的提交和文件。首次构建使用 --pull-bases，已缓存并按摘要标记基础镜像后可以省略。只重试一项时增加 --task 题名和 --role environment 或 --role tests。

```sh
export DOCKER_CONTEXT=colima
out=../arm-audit/rebuild
mkdir -p "$out"
export BUILDX_CONFIG="$PWD/$out/buildx"
.venv/bin/python scripts/acceptance/mac_images.py ../arm-audit/upstream "$out" --pull-bases
sdk=$(.venv/bin/python -c 'from harbor.environments.docker.docker import DockerEnvironment as D; print(D._EGRESS_CONTROL_SIDECAR_CONTEXT_PATH)')
probe=$(.venv/bin/python -c 'from harbor.environments.docker.docker import DockerEnvironment as D; print(D._EGRESS_CONTROL_KERNEL_PROBE_IMAGE)')
docker pull --platform linux/arm64 "$probe"
docker build --platform linux/arm64 -t scid-local/harbor-sidecar:0.25.0-arm64 "$sdk"
sidecar=$(docker image inspect --format '{{.Id}}' scid-local/harbor-sidecar:0.25.0-arm64)
.venv/bin/python scripts/acceptance/mac_harbor.py --sidecar "$sidecar" "$out"/*-environment.json "$out"/*-tests.json
```

- 每个角色使用固定提交下独立的 Git 目录构建。环境目录与评分目录互不混用。上游文件和 Linux 历史清单保持原样。构建阶段会联网，基础镜像按 linux/arm64 manifest 摘要校验。上游没有锁定的间接依赖和外部下载仍可能变化，批次应使用本次通过验收的完整镜像 ID。
- 在 Mac 上调用已登录的 CLI。变星题省略独立安装 Codex 与 Claude Code 的层，保留原始 Python 锁文件和数据。仅这项使用 -host-agent 标签。工作镜像在断网状态下检查两个命令均不存在并运行 pip check。
- CPU 依赖变体使用 -arm64-cpu 标签。PyTorch 使用官方 CPU 索引的 2.5.1 ARM64 wheel，校验 SHA256 和 CPU 张量运算。h5py 3.11.0 和 pymatgen 2024.8.9 从校验过的源码包构建 wheel，独立编译阶段保留编译器，运行阶段检查 HDF5 读写或晶格计算。多阶段任务的输入生成和最终运行镜像继续分离。
- 构建检查通过才写入角色 JSON。Harbor SDK 另行检查工作镜像上的框架与原生绑定、评分镜像的禁网策略启动与入口脚本语法，以及 Compose 资源清理。验收不运行模型、求解器或实际评分，不能据此断言分数与 Linux 历史结果一致。

2026-12-19 本机验收完成。基准提交为 `f81afac4f11048e77a15dfc8fb1dbfb897fea0ce`。18 份 task.toml 与交接清单的 SHA256 一致，18 个工作镜像和 18 个独立评分镜像都按最终 ID 通过断网检查与 Harbor SDK 验收。已核对 Harbor 0.25.0 的 sidecar 和内核探针。完整本机清单位于 `../arm-audit/inventory.arm64.json`，各角色回执位于 `../arm-audit/verified/`。早期日志包含已被替换的构建尝试，复测使用 verified 中的 ID。未进行真实批量求解和评分。

<a id="m7"></a>
#### M7 基础运行链对齐

- 本版 macOS 本地实验支持 uv 安装管理的 CPython 3.12 和由它建立的符号链接虚拟环境。用 `uv python find --managed-python --system --no-project cpython@3.12` 确认基础解释器。Homebrew Python 仅保留兼容性验证，不作为本版支持条件。
- 主控按已冻结的任务选择执行器。Harbor 仍使用 Colima 中的 Docker。桥进程启动时核对配置摘要，Docker 回调拒绝启动本地科学进程。
- 本地 `local_execution:command` 使用当前尝试冻结的实验解释器、代码版本和节点内约定的工作目录。实验与主控可以选用不同的解释器。启动前复核输入登记，将代码导出、逻辑输入和产物目录连接到临时运行目录，清空继承环境后通过 Seatbelt 运行。仅产物和临时目录可写。进程清理确认后移除临时视图。代码版本与产物绑定已有源码测试，独立进程验收见 `test_mac_python_bridge_executes_without_inheriting_host_access`。
- Pi 继续在当前用户权限下运行，保留本机登录和网络。实验进程的限制不适用于 Pi 自身。Codex 沿用按任务生成的权限。离线自定义命令有单独的受限启动路径。
- 咨询、终报告、作者恢复和唤醒结果共用任务视图。框架实际启动前检查目录交付能力，纯元数据检查无法保证发布成功。
- M7 尚未覆盖工程底图、重映射工作目录、备用解释器和旧代码快照，后续进展见 M8。不能用裸进程代替无法落实的权限。验收需分别记录候选发布、上传、评分和容器回收。

<a id="m8"></a>
#### M8 工程、执行器、权限与进程回收

工程任务在节点的 `inputs/project/` 下读取合成视图，Worker 通过 `project/<editable>/` 编辑草稿。普通文件和与覆盖目录无交集的子树直接链接到底图，包含未跟踪和忽略的普通文件。根目录的 Git 控制文件不在视图内。实验用冻结代码替换草稿，独立分配 scratch，输出落在当次调用的 `artifacts/project/<outputs>/`。空的代码目录在导出时重建。输入登记和退休沿用节点租约。

Linux 可以在原绝对路径挂载不同内容。Mac 保留相对路径，重映射输入按目标工作区的相对位置放回节点。脚本若写死 Linux 绝对挂载点或在解析符号链接后依赖物理父目录，仍需改用相对路径。不会改写本机原仓库、修改系统挂载或复制整个输入。Pi 使用当前账号权限，工作区约定不能阻止其直接访问原仓库。

本地 Python 命令支持配置选定的绝对解释器路径和共享的 Python 启动选项。备用解释器在启动前记录运行目录，实验按当前尝试核对。保留的单文件和目录快照只从已接受调用中取回。自定义启动器可使用托管实验、显式网络和独立可写目录。无法核验的自定义工具和技能仍拒绝。新建 Codex 任务使用 app-server。旧 exec 会话保持原传输，缺少旧权限声明时采用工作区可写、禁网和禁用外部工具的默认策略，不继承全局权限。

Codex app-server 在发出提示前核对请求的 Web 模式与子 Agent 开关。额外写目录必须独立于实例、材料、认证和运行时，不得用于扩大正式评审或作者范围。Pi 的 closed 和 configured 模式复用已有资源策略。使用 configured 时本机已安装的扩展位于可信边界内。

Darwin 启动独立会话，并在回收组长前停止仍留在同一组内的后代。Harbor 另行跟踪观察到的脱离会话进程。组长退出前就已脱离且未被采样的进程仍无法按 Linux subreaper 的方式接管。不得仅凭信号发送成功推断清理完成。
