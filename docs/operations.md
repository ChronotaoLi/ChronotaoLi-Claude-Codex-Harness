# 跨仓库操作、操作记录与观察网页

本文说明对其他项目执行任务的统一入口（各命令读哪份配置）、外层 agent 的操作边界与它可加载的 skill、自动操作记录与人工补充模板、问题报告模板、证据归属、run 目录的文件布局、本地只读观察网页、角色工具接口、依赖副本、单次监督和真实账号联调。日常命令见 [README](../README.md)，停止后的出口见[恢复与操作者出口](recovery.md)，观察层边界见[设计：不变量](design.md#不变量)。

- [统一入口](#统一入口)
- [外层 agent 操作说明](#外层-agent-操作说明)
- [操作记录与记录模板](#操作记录与记录模板)
- [报告模板](#报告模板)
- [文件布局](#文件布局)
- [证据归属](#证据归属)
- [观察网页用法与限制](#观察网页用法与限制)
- [角色工具参考](#角色工具参考)
- [worker 结果与审阅问题](#worker-结果与审阅问题)
- [依赖副本清单](#依赖副本清单)
- [单次监督](#单次监督)
- [真实账号联调](#真实账号联调)

## 统一入口

editable 安装（见 [README](../README.md#安装入口)）之后在目标项目里直接调用 `harness`；在 Harness 源码目录里调用时用 `python3 -m harness` 并写 `--repo`，两者等价：

```bash
cd /abs/project
harness doctor
harness run "目标描述" --scope 'src/**' --scope 'tests/**'
harness resume RUN
harness constrain RUN FILE
harness status
harness watch RUN
harness dashboard --port 8765

cd <Harness 源码目录>
python3 -m harness --repo /abs/project run "目标描述" --scope 'src/**'
```

无论哪种方式都固定使用同一个解释器：`doctor` 与操作记录的 `harness.python`／`harness.executable` 记录实际解释器，换解释器可能加载另一份安装的 `harness` 包。

- `--config`、`--repo` 是全局参数，必须写在子命令之前；写在子命令之后会被 argparse 当作未识别参数拒绝。`--repo` 默认是当前目录，指向仓库里的任何目录都按它的 Git 根目录处理。
- `--config` 只选操作者配置，不传时是 Harness 源码目录的 `harness.toml`；项目配置固定在 `<目标仓库 Git 根目录>/.harness/project.toml`，没有参数能改。两份配置的内容与合并规则见 [README](../README.md#两份配置)。各命令读取的文件：

| 命令 | 操作者配置 | 项目配置 |
| --- | --- | --- |
| `run`、`resume`、`permission-diagnostics` | 读 | 读，必须存在 |
| `abandon`、`constrain` | 读 | 不读 |
| `doctor` | 读 | 读取并校验，只为报告顶层的 `project` 字段，不进入 `doctor` 的有效配置 |
| `demo`、`smoke`、`sync`，以及 `python3 -m harness.permission_smoke`、`python3 -m harness.tool_smoke` | 读 | 不读 |
| `status`、`watch`、`dashboard`、`memory`、`prepare-run`、`cleanup-run`、`supervise` | 不读 | 不读 |

- 项目配置不存在时，`run`、`resume`、`permission-diagnostics` 拒绝：退出码 2，停止类型 `invalid_input/cli_arguments`，`data.option` 为 `--repo`，错误信息给出期望的绝对路径并指向 `examples/project.toml`。这个拒绝在任何写入之前：没有操作记录，不安装 `.harness/` 的忽略保护，不创建 run、分支或工作树，不调用模型。找不到操作者配置时同样退出 2，`data.option` 为 `--config`。两份配置的内容不合格（编码、TOML、嵌套、节、键、取值或命令形状）与 `run` 的验证命令为空都报 `invalid_input/config_file`（退出码 2）；逐文件校验的 `data.file` 指明是哪份，合并后的校验应核对两份。文件读不出（权限、设备）报 `runtime_failure/io`（退出码 1）。这些拒绝都在写入之前。
- `abandon` 只读操作者配置，先只读核对 run ID、台账存在性和版本，再初始化运行时；锁内重新加载并核对恢复链接。项目配置缺失或损坏时仍可使用。`demo`、`smoke` 与两个独立联调入口自己设置验证命令和 worker 命令，目标仓库里即使有项目配置也不读取、不执行其中的命令。`supervise` 把 `--config` 原样传给它启动的子进程。
- `run` 启动时在 stderr 依次回显三条：`[harness] config=<操作者配置路径>`、`[harness] project=<项目配置路径>`、`[harness] verification=<验证命令>`。`verification` 这一条的值是缩进排版的 JSON，可以跨多行（续行没有 `[harness]` 前缀）。项目配置显示的总是固定位置：它是符号链接时也不显示链接目标。
- 共享资源（rules、skills、mcp）相对操作者配置所在目录解析；复制操作者配置到其他位置时同步修正这些路径。`doctor` 的 `shared` 字段显示解析后的绝对路径。
- 启动前用 `doctor` 核对实际加载的包与配置：`harness.package`（包目录）、`harness.revision`（包目录上级是 Git 检出根时的 HEAD，否则 null）、`harness.runtime_modified`（`harness/` 下有已修改或未跟踪文件时为 true）、`config`、`project`（见下）、`asset_digest`（共享资产摘要；失败为 null 并另给 `asset_error`）。同名模块、site-packages 中的另一份安装或改过的工作副本都会在这里显现。`doctor` 的退出码仍只取决于配置引用的 CLI 是否已登录，项目配置缺失或无效不会让它失败。
  - `config` 是 `{path, sha256, project}`，字段含义与[操作记录](#自动记录的字段)相同；`doctor` 不把项目配置当作有效配置，所以这里的 `config.project` 总是 null。
  - `project` 报告 `--repo`（默认当前目录）对应的项目配置：`{path, exists, sha256, error}`，`path` 总是期望的绝对路径；`--repo` 不在 Git 仓库里时整个字段为 null。文件不存在：`exists=false`，`sha256` 与 `error` 为 null。存在且能与当前操作者配置一起加载：`exists=true`，有摘要，`error=null`。存在但读不出：`exists=true`，`sha256=null`，`error` 是错误首行。读得出但不是合法 TOML 或内容不合格：`exists=true`，有摘要，`error` 是错误首行。摘要与错误来自同一次读取，描述的是同一份字节。
- 启动前核对目标仓库：已有提交，已跟踪文件与暂存区没有未提交修改，`verification.commands` 与依赖在工作树中可用，每条验证命令的 `cwd` 在 HEAD 中存在、每条准备命令的 `cwd` 在 HEAD 中存在或由前面的准备命令创建（命令带目录 `{cwd, argv}`，目录不存在不是配置错误，执行时这条命令不启动），生成产物已忽略。这些要求见 [README](../README.md#执行)。
- `memory add` 先核对静态字段。指定 `--run RUN` 时，在绑定来源文件前只读预检台账：ID 不合格、台账缺失或来源的 ID、状态、项目不符，报 `invalid_input/cli_arguments`（退出 2，`data.option` 为 `--run`）；台账版本不支持，报 `unsupported_ledger/ledger_version`（退出 2）；台账损坏或文件类型被拒，报 `evidence/runtime_integrity`（退出 1）；本地读取出错，报 `runtime_failure/io`（退出 1）。预检不取运行锁，拒绝时不打开或创建记忆库，也不修改 Git 的 `info/exclude`。库内冲突在事务里判断。
- `sync` 先验证共享 MCP 配置并预先序列化 Codex 的 TOML，再初始化私有状态和写生成配置。
- 每次 `run`／`resume` 自动写一份操作记录，可用 `--operation-id ID` 指定记录 ID；见[操作记录与记录模板](#操作记录与记录模板)。
- `constrain RUN FILE` 在停点为一个未接受的任务登记、替换或撤回任务约束，只登记：不派发模型，不改变 run 的状态、停止与预算，不写操作记录；之后用普通 `resume` 继续（`budget/task_attempts` 停止时用 `resume RUN --limit task_attempts.TASK=VALUE` 提高该任务的上限）。它与 `abandon` 一样只读操作者配置：先只读预检 run ID、台账与版本，再读文件并做静态检查（最多 64 KiB 的严格 JSON，恰好 `task_id` 与 `summary` 两个键；`task_id` 是任务 ID 的格式（字母或数字开头，只含字母、数字、`_`、`-`，最长 64 字符）；`summary` 是该任务完整的当前约束，非空白、最多 4,000 字符、不含 NUL，替换此前的全文，`null` 表示撤回），之后才初始化运行时（会打开公共 Git 目录下的私有状态锁文件，不存在时创建），在 run 锁内先拒绝终态，再核对全部已发布的计划版本，然后检查首版是否已发布、是否已结算与任务阶段。登记先写不可变记录 `task-constraints/<id>.json`，再一次保存追加台账 `task_constraints` 的一行；该任务有指挥写下而尚未派发的指令时，先按 worker 派发前的同一核对检查它（与当前值相同的提交也经过这道核对），值确实改变时同次作废它。与当前值相同的提交不写台账、约束记录与事件，返回 `changed: false`。stdout 是 `{run_id, task_id, changed, constraint, voided_directive, status}`（`constraint` 是该任务最后一条记录，撤回的记录 `summary` 为 null；该任务没有任何记录时为 null），退出 0。被拒时不写台账：`invalid_input/run_state`（退出 2）的 `data.stage` 是 `terminal`、`plan_unpublished`、`unsettled`、`unknown_task`、`task_accepted` 或 `pending_acceptance`；首版尚未发布（包括等待批准或首版提案被持有）时报 `plan_unpublished`。首版发布后遇到 `unsettled`（留有回执、未确认的退出、未发布的修订或持有的修订提案）时先用下一条结算；运行锁被占为 `busy/run_lock`（运行中的 run 要先中断），指令与计划或候选不符为 `workspace_mismatch/*`，指令不符合作废副本要求的形状为 `evidence/runtime_integrity`。可登记的阶段与约束的效力见[任务约束](recovery.md#任务约束)。
- `resume RUN --no-dispatch` 照常做恢复的预检与结算（配置比较、退出确认、回执结算与重放、已返回决定的落地、修订发布、验证命令、待接受任务的接受）和派发之前的调度门禁（例如全部就绪任务缺命令授权、当前任务的环境检查）；下一步需要一次新的模型派发时，在派发入口暂停为 `paused`（退出 0，与 `--step` 的暂停相同），派发入口之内的检查不做。结算之后已经满足完成门时（例如与 `--accept-review` 同用、放行整体批准），结果是 `completed`。途中遇到门禁就报告那个门禁，与普通 `resume` 相同。它不调用模型（操作记录照常查询 `claude`／`codex` 的 `--version`），但会跑验证命令、可能接受任务并提交，所以按下文“长任务与受限沙箱”的规则启动。暂停之后用 `status RUN --full` 看实际阶段。
- 放行门：同一候选上有读得出但不合格的审阅否决、之后又没有合格的否决解除它，而这个候选上合格的批准晚于这样的每一份否决时，这份批准不直接提交任务或完成 run，而以 `review_conflict/unresolved_veto`（退出 3）停止，停止前写报告 `review-conflicts/<摘要>.json`（`stop.source.artifact`）；批准早于其中一份否决时不停在冲突（见[审阅冲突](recovery.md#审阅冲突)）。所有者读过报告后用 `resume RUN --accept-review CONFLICT_ID`（取 `stop.source.request_id`）接受这份批准，其余接受门照常检查；或用 `resume RUN --reject-request FILE`（`{request_id, reason}`）附理由退回，之后由指挥带着理由重新决定。两种选择都不能与 `--confirm-exited` 同给（`invalid_input/incompatible_options`）。选择写在 `review-conflicts/choices/<sha256>.json`，由批准的审阅派发条目引用；过期的选择以 `invalid_input/stale_request` 拒绝，不改 run 台账（何时有效、几道检查的先后与已保存接受的重交见[审阅冲突](recovery.md#审阅冲突)的“选择何时有效”）。已保存的接受在放行之前被中断时，普通 `resume` 在放行门重放它。没有选择时普通 `resume` 只重报同一停止。处理办法见[恢复与操作者出口](recovery.md#阻塞状态与操作者出口)的 `review-conflict` 行。

## 外层 agent 操作说明

外层 agent 指替所有者调用上述入口的自动化会话（例如在目标项目里打开的另一个 Claude Code 或 Codex 会话）。本节的规则另有可加载的形式，即[外层 skill](#外层-skill)，两者内容一致；停止后的出口以[恢复与操作者出口](recovery.md)为准。

**首次在一个项目里使用。** `harness` 不在 `PATH` 上时，外层会话不自己安装，把 `uv tool install --editable <Harness 源码目录>` 交给所有者。先运行 `doctor`（不调用模型），核对 `harness.package`、`harness.revision` 是预期的 Harness，`checks.<cli>.logged_in` 为 true，再看 `project`。`project.exists` 为 false 时，外层会话以 `examples/project.toml` 为起点起草完整的项目配置，把完整内容和绝对路径（`project.path`）给所有者看，所有者确认后才写入（Git 根目录下还没有 `.harness/` 时先建这个目录）：其中的验证命令与 worker 命令授权就是授予 worker 的执行能力。所有者已经明确给出内容时不必再问。`project.error` 非空时，把错误给所有者看，经同意修好之后再 `run`。不要 `git add` 或提交 `.harness/`（见 [README](../README.md#两份配置)）。

它在已有授权内可以：

- 启动 `run`，并为每次 `run`／`resume` 指定可追溯的 `--operation-id`；启动前先与所有者确认允许改动的区域（目录级）、必要的测试与夹具、生成文件的位置，再用 `run --scope` 提交为范围边界（没有声明时 `status RUN` 的 `scope.note` 会写明首版不受约束）；启动后核对 stderr 回显的两份配置与验证命令；
- 用 `status`、`status RUN`、`status RUN --full`、`watch RUN` 和 `dashboard` 观察，读取目标项目 `.harness/` 下的台账、事件、dispatch 产物与操作记录；`status` 的三种形式把检出与状态目录写在 stderr 第一行（条件与格式见[页面](#页面)），这一行不进 stdout，需要知道一份结果来自哪个检出时保留这份 stderr；
- 使用[阻塞状态与操作者出口](recovery.md#阻塞状态与操作者出口)中明确适用于当前状态的恢复出口，例如 `--approve-plan REQUEST_ID`、加入精确命令授权后的普通 `resume`、`--environment-update`、带着所有者答复的 `--operator-decision`；
- `provider_failure/transport`（与供应商的连接失败）之后不问所有者执行 `stop.exits` 里的普通 `resume`，同一 run 连续至多 3 次：只依据本会话自己运行的调用返回的停止（stderr 里 `event` 为 `stop` 的那一行，或它的操作记录），不依据 `status RUN` 显示的台账停止；每次用新的、唯一的 `--operation-id`，按下面“长任务与受限沙箱”的规则启动，交给所有者在终端运行的那次 `resume` 不算外层自己的；第一次这样恢复的传输停止算第 1 次，本会话运行的调用返回同一 run 的其他停止、或所有者作出决定时清零，`busy/run_lock` 不清零，也从不作为再次恢复的理由（另一个进程可能仍持有该 run）；计数只在本会话里，新会话从零开始；第 4 次连续的传输停止不再恢复，报告所有者检查网络或代理。

完成时把 stdout 中的 `result.commit`、`branch` 与 `worktree` 交给所有者；验证模式见 `result.verification_mode`，交接与台账不一致时以台账为准。随报告列出 `result.finding_waivers` 对应的范围、原问题位置和陈述、所有者的理由，按 `finding_waivers` 状态视图核对。清理分支工作树前，把 `result.ignored_files` 中的完成时观察交给所有者，供其另存所需文件。

**长任务与受限沙箱。** `run` 和需要继续执行的 `resume` 可能运行很久：用外层工具自己的后台任务启动，再用 `status RUN`、`watch RUN` 观察。`&`、`nohup` 不保证进程存活，不要依赖它们。外层工具没有可靠的后台任务，或者它的沙箱不允许联网、写 `.git`、启动 `claude`／`codex` 子进程时，这两类命令都交给所有者在普通终端里运行：外层会话给出完整命令，自己负责观察、准备输入文件（操作者决定、环境更新、请求拒绝、任务约束、问题裁定）和提出下一条命令。普通 `resume RUN` 在退出证据齐全时会直接继续执行，所以中断（130）之后的它也按这条规则启动；`resume RUN --no-dispatch` 不调用模型，但会跑验证命令、可能接受任务并提交，同样按这条规则启动。沙箱里公共 Git 目录不可写时（链接工作树里的 `.git` 只是一个指针文件），`constrain` 和 `waive` 也交给所有者运行。两者都会打开公共 Git 目录下的私有状态锁文件，不存在时创建。`dashboard` 在启动时打开一个状态目录，直到停止都不换，并在打印地址之前把它与检出写在 stderr，页眉显示同样的检出与状态目录：启动时用 `--repo` 指向 run 所在的检出，把地址交给所有者时说明它显示的是哪个检出；默认端口可能已被另一个 `dashboard` 占用时用 `--port 0`，端口被占用是启动错误，不会改用别的端口。

读停止时用退出码与 `stop.kind` 分流，不解析文字：3 按 `stop.exits` 中适用于当前状态的出口处理，涉及新增权限或需求选择时请示所有者；2 修正本次调用的输入（例如补上缺失的项目配置）；1 停下报告（证据或现场不符、Harness 自身失败、未分类）；0 读结果 JSON 的 `status`（`completed`、`paused` 或待批准）；130 是中断（要先登记任务约束或问题裁定时，用 `resume RUN --no-dispatch` 结算：下一步需要新的模型派发时才暂停，结算之后已满足完成门时直接完成）。本次调用失败时先读它自己的停止，即 stderr 里以 `[harness-json] ` 开头、`event` 为 `stop` 的那一行；`status RUN` 显示的是台账里的停止，标“（操作）”的拒绝不改台账，所以那里可能还是更早的停止，没有创建 run 的拒绝则根本没有台账。供应商额度类停止（`provider_quota/*`）与 `provider_failure/{overloaded,authentication}` 都是 3：等额度恢复，或由所有者修好认证与权限（`doctor` 只检查、不修复）之后，按 `stop.exits` 普通 `resume`，worker 的这次调用不计工作尝试；不要用正则匹配错误文字判断额度。Claude 角色的额度用尽默认由 Harness 在进程内等待（`runtime.quota_wait_max_seconds`，见[额度等待](recovery.md#额度等待)）：外层不要自己睡眠后循环 `resume`；停在 `provider_quota/usage_limit` 时先读 `stop.data.wait_reason`。`resume`／`abandon` 返回 `busy/run_lock` 可能是那个进程正在等额度：看 `status RUN` 的 `quota_wait`（等到何时、哪个窗口），记录不证明进程仍在；要取消就中断那个进程。

先请示所有者，不自行代答：

- 新增权限：项目配置 `permissions.worker_commands` 里的命令授权（每条是 `{cwd, argv}`；恢复时只能加入，已有条目可以重排，不能删除或改目录）、范围扩展、提高预算、超时、轮数或上下文上限（向所有者展示 `stop.exits` 中含 run ID、键和绝对值的命令）；
- 需求选择：答复 `pending_decisions`、是否接受风险、是否放弃；
- 指挥提案被持有（`scope_extension/*`）时，`resume --scope` 扩大边界与 `--reject-request` 拒绝提案：边界是持续、跨任务的授权，停止给出的建议条目可能比缺口宽（`data.widened`），完整缺口在 `status RUN` 的 `scope.held`；
- 创建或修改 `.harness/project.toml`，以及启动前的范围；两次调用之间对任一份配置的修改只能是[通用规则](recovery.md#通用规则)允许的那些。
- 任务约束（`constrain RUN FILE`，文件 `{"task_id": …, "summary": …}`，`summary` 为 `null` 是撤回）：措辞是所有者的决定。外层会话按所有者的原话起草，给出完整文件，所有者认可这份原文之后才运行命令。被拒为 `unsettled` 时先 `resume RUN --no-dispatch` 结算；为这次登记结算期间，每次 `resume` 都带 `--no-dispatch`：结算停在门禁上时，所走的出口也加上它（退出核实之后的 `--confirm-exited`，经所有者同意的 `--scope` 或 `--reject-request`），因为只走列出的出口会在约束登记之前派发模型。之后读 `status RUN --full`，阶段允许时再登记。已经不能登记时（未封存的 worker 结果只能放弃、结算中任务已被接受、首版提案被拒之后还没有任务），停下告诉所有者原因：不带约束继续是所有者的决定，之后所有者要求的 `resume` 不带 `--no-dispatch`。首版提案被拒之后所有者要求继续时，启动那次 `resume` 之前先说明它会推进到哪里：run 没有以 `--pause-after-plan` 启动时，没有门禁拦下的一次普通 `resume` 会依次规划、实施、审阅并跑完整体审阅直到完成，新计划与它的第一个 worker 之间没有停顿，所以同意重新规划不等于同意新任务在没有约束的情况下执行；问清所有者是否要推进到那一步。以 `--pause-after-plan` 启动的 run 停在新计划上等待批准，可以在那里登记约束。
- 问题裁定（`waive RUN FILE`）：由所有者选定身份和理由。外层会话从 `status RUN` 的 `open_findings` 核对每条的位置与陈述，把它们连同完整输入文件给所有者确认，获准后执行该文件并一起核对回显。撤回也须所有者决定，命令是 `waive RUN --withdraw WAIVER_ID`。登记后如要继续，再按现场执行 `resume`。阶段、绑定与重审条件见[问题裁定](recovery.md#问题裁定)。
- 审阅冲突（`review_conflict/unresolved_veto`）：`resume RUN --accept-review ID` 与 `resume RUN --reject-request FILE` 都要所有者决定；把 `stop.source.artifact` 的报告给所有者看。

不能做的事：

- 循环 `resume` 直到通过。同一快照上的拒绝与停止不会因重复恢复而改变；指挥读不出否决的无效输出与审阅没有通过完整契约的输出由新调用重做（每次请求最多重做一次）；重复恢复只消耗派发预算。唯一的例外是上面 `provider_failure/transport` 之后有次数上限的恢复。
- 自动增加预算、超时、轮数或上下文上限来“解除”停止。
- 更换模型、供应商或 effort。
- 修改 `state.json`、`events.jsonl`、dispatch 产物或记忆库。
- 自行 merge／cherry-pick run 分支；最终集成由所有者完成。
- 代所有者回答操作者问题、登记任务约束、登记或撤回问题裁定，或对审阅冲突作接受或退回的选择。自行提出裁定来跨过停止也属于越权。

内部的 worker／reviewer 不调用该入口，也不使用外层 skill：它们在隔离工作树内完成一个任务或一次审阅，不启动新的 `run` 或 `resume`。

### 外层 skill

`operator/harness-operator/SKILL.md`（frontmatter 的 `name` 是 `harness-operator`）是上面这些规则的可加载形式，供 Claude Code 或 Codex 的外层会话使用：正文用英文（与 `shared/skills/` 下的角色 skill 相同），`description` 带中文触发词。分发方式是把这个目录链接进两家的用户级 skill 目录，没有安装子命令：

```bash
mkdir -p ~/.claude/skills ~/.codex/skills
ln -s <Harness 源码目录>/operator/harness-operator ~/.claude/skills/harness-operator
ln -s <Harness 源码目录>/operator/harness-operator ~/.codex/skills/harness-operator
```

它不放在 `shared/skills/` 下：那个目录会作为技能目录提供给内部角色（`skill_list`、`skill_read`），也计入共享资产摘要。它不替代本文与[恢复与操作者出口](recovery.md)。Harness 启动的角色在启动参数里关闭这份 skill：Claude 担任的角色带 `--disable-slash-commands`，Codex 担任的角色带 `-c 'skills.config=[{"name" = "harness-operator", "enabled" = false}]'`；保证与不保证见[设计的不变量 27](design.md#不变量)，不保证的部分与真实账号下的检查见[隔离与进程](design.md#隔离与进程)。

## 操作记录与记录模板

每次 `run`／`resume` 在加载两份配置之后、构造引擎之前，于 `<目标项目>/.harness/operations/<operation_id>.json` 独占创建一份记录。ID 默认自动生成（`op_` 加 16 位十六进制），也可用 `--operation-id ID` 指定：以字母或数字开头，只含 `A-Za-z0-9_.-`，最长 64 字符。ID 形式不合格或同名记录已存在时以 `invalid_input/cli_arguments`（`data.option` 为 `--operation-id`）拒绝，退出码 2，不覆盖已有记录，也不写台账、不创建 run、不改 `.git/info/exclude`；重复 ID 检查在公共 Git 锁内、保护规则变更前完成。stderr 输出 `[harness] operation_id=<id> record=<路径>`；stdout 仍是单个 JSON，新增 `operation_id` 键。

记录不是第二套执行真相：它不取 `run.lock`、不写 run 台账，也不参与任何恢复判断。记录更新失败只在 stderr 打印 `[harness] 警告：...`，不改变运行、保存顺序或退出码。

### 自动记录的字段

| 字段 | 含义 |
| --- | --- |
| `operation_id`、`kind` | 记录 ID；`run` 或 `resume` |
| `status` | `prepared`（已创建）→ `running`（已关联 run）→ `finished`（CLI 结束） |
| `started_at`、`started_at_utc`、`finished_at`、`finished_at_utc` | epoch 秒与 ISO 8601 UTC |
| `arguments` | `run`：`goal`、`plan`（路径或 null）、`commander`、`pause_after_plan`、`step`、`scope`（列表）；`resume`：`run_id`、`approve_plan`、`step`、`no_dispatch`、`reverify`、`confirm_exited`、`environment_update`、`reject_request`（这两项为路径或 null）、`operator_decision`（路径列表）、`accept_review`（冲突 ID 或 null）、`scope`（列表）、`limit`（原样参数字符串列表）。文件型选项只记路径 |
| `repo`、`repo_head` | 目标项目绝对路径与当时 HEAD；取不到为 null |
| `harness` | `package`、`revision`、`runtime_modified`、`python`、`executable`，与 `doctor` 回显相同 |
| `config` | `path`、`sha256`：操作者配置的路径与字节摘要；`project`：本次加载读了项目配置时是 `{path, sha256}`（路径是固定位置），否则 null（`run`／`resume` 总会读）。摘要都来自加载时解析的那一份字节，记录时不再读文件，所以加载之后文件再被改写，记录里仍是当时的摘要 |
| `asset_digest` | 共享资产摘要；失败为 null |
| `models` | 配置中 commander／fable／worker／reviewer 的 `cli`、`model`、`effort` 原样 |
| `cli` | `claude`、`codex` 的 `path`（PATH 查找结果）与 `version`（`--version` 首个非空行，5 秒超时，失败为 null）；这是创建记录时的读取，与额度探测无关 |
| `run_id`、`run_linked_at` | run 持久登记后立即写入；创建 run 前失败时为 null |
| `exit_status`、`result_status`、`error`、`stop`、`error_omitted` | CLI 退出码（0／2／3／1／130，见[退出码](recovery.md#退出码)）、最终 JSON 的 `status`、错误首行与停止投影（`kind`、`reason`、标题、退出码、出口命令、`data`、`source`、诊断摘录 `detail`；结束时 run 停在待批准上时也有）。本次调用含文件型输入（计划或恢复 JSON，包括请求拒绝 `--reject-request`）且出错时，`error` 为 null 并写 `error_omitted: "file inputs present; see stderr"`，`stop` 去掉 `detail`、保留其余字段，因为校验错误可能引用文件中的字段值；错误全文仍输出到 stderr。无文件输入时 `error_omitted` 为 null |

记录不保存环境变量值、凭据、计划或恢复 JSON 的文件内容或生成的 MCP 配置。

run 身份的关联：`run` 的首次台账保存随同写入可选字段 `created_by_operation`（不是额外一次保存），保存成功后追加 `run_created` 事件（带 `operation_id`）、在 stderr 输出一行 `[harness-json] {"event":"run_created","run_id":"...","operation_id":"..."}`，并立即把 `run_id` 写进记录，长时间运行或被强制终止时也能关联。`resume` 在自身预检门禁（含计划批准）通过后、进入 `execute()` 前同样追加 `run_resumed` 事件与通知。

有效提高保存之后发出 `limits_raised`，带 `sequence` 与 `changes`，stderr 同时报出提高的键及新旧值。完整的批次记录可从 `status RUN --full` 的 `limit_raises` 查阅。

`run_resumed` 不表示已经派发模型：缺少命令授权、等待操作者决定等执行阶段门禁仍可使它紧接一条 `run_stopped`（携带停止投影 `stop`）。CLI 报告有类型的停止时，stderr 通常先写 `harness: ` 加错误全文，然后写原因链，最后尽力写一行 `[harness-json] {"event":"stop","run_id":…,"operation_id":…,"stop":…}`（与 `status RUN` 的 `stop` 同一投影，省略 `detail` 与人读原因链）；写这一行失败不改变退出码与操作记录。没有通知时按退出码处理，例如参数解析错误只给用法和退出 2，`cleanup-run` 的单项阻断可通过 stdout 的逐资源结果退出 1。这两部分之前有 `[harness] config=…`、`[harness] project=…`、`[harness] operation_id=…`、运行事件与 `run_created` 通知等行，之后还可能有输出（例如 `supervise` 的监督回执），所以外层脚本应找以 `[harness-json] ` 开头、`event` 为 `stop` 的那一行，不按行号读。恢复未进入执行时不发布 `run_resumed`。已保存的退出确认审计仍保留；前置门禁失败不会采纳本次配置放宽。前置门禁通过后若仍等待计划批准，已采纳的配置放宽和命令授权检查记录也保留。已完成 run 的普通 resume 不写运行事件，台账与事件文件保持不变。旧版台账拒绝同样保留 run 证据，但 `resume` 在加载版本之前仍可写本次操作记录和查询 CLI 的 `--version`，不派发模型。操作记录缺失、损坏或与台账不一致都不影响 resume、abandon 或清理。

上述拒绝或已完成返回只要对应台账文件存在，操作记录结束时仍关联参数中的 run ID。加载配置失败时没有记录，包括项目配置缺失或无效、`run` 的 `verification.commands` 为空。记录在配置加载与这些检查通过之后才创建；创建 run 之前失败（仓库基线不满足、计划非法等）时记录保留但没有 `run_id`；resume 在预检阶段被强制终止时记录也可能没有 `run_id`。

限制：非 Git 检出或包目录上级不是检出根时 `revision`／`runtime_modified` 为 null；`runtime_modified` 也会因 `harness/` 下的未跟踪文件为 true；`cli.version` 是启动时 PATH 中的 CLI，不证明派发实际使用了同一个二进制。

多行错误的续行与原因行均以两个空格开头。单个外来值（如路径、ID 与参数）的控制字符用 `\n`、`\x1b` 等形式转义。原因最多显示 3 行，每行转义并截取到至多 500 字符；遇到显示深度上限时另写「（更深的原因未显示）」。程序错误的 Python 回溯有自己的格式。用换行符分行并从行首识别 `[harness-json] `，不要依赖与人读行相邻。原因行写入或刷新失败时，CLI 会先尽力补一个换行，再尝试写通知。首条 `harness:` 诊断只写出一部分就失败时，通知可能接在残留文本之后。找不到从行首开始的通知时（例如 stderr 持续不可写），按退出码处理。

### 人工补充（人工核实）

自动记录只覆盖调用事实。做实测或排障时，另写一份以 `operation_id` 命名的说明（放在目标项目 `.harness/` 或汇总索引里，不写进记录 JSON）。以下字段都标注“人工核实”：

| 字段 | 内容 |
| --- | --- |
| 任务目的 | 这次操作要验证或完成什么；不是 `goal` 的复述 |
| 人工干预 | 每次手工动作：时间、命令或编辑、依据哪条恢复出口；没有则写“无” |
| 结论 | 任务层面（accepted／未接受／放弃）与 Harness 层面（是否暴露缺陷、缺陷 ID）分开写 |
| CLI 版本核对 | 记录中的 `cli.*.version` 与实际派发使用的 CLI 是否一致（不同 shell 的 PATH 可能不同）；不一致时写明实际版本与依据 |

项目专用的环境处理（例如某个项目需要清除某个代理变量）只记录具体条件、变量名与证据路径，不保存变量值或秘密；也不把它推广为“删除全部 `CODEX_*`／`CLAUDE_*`”之类的通用措施。

## 报告模板

实测或排障报告中的每个问题使用一个稳定 ID（例如 `P-01`），后续轮次沿用，不重新编号。

| 字段 | 内容 |
| --- | --- |
| ID | 稳定 ID |
| 现象 | 实际观察到什么，引用原文或日志行 |
| 预期 | 依据哪条文档或规则应当发生什么 |
| 首次位置 | 首次出现的文件与行、事件或页面区块 |
| run／task／dispatch | 相关 run ID、任务 ID、dispatch ID；缺失写“未知” |
| 证据 | 目标项目 `.harness/` 下的路径（台账、事件、dispatch 日志、操作记录）或有界摘录 |
| 人工干预 | 为复现或绕过做过什么；没有则写“无” |
| 恢复结果 | 采用了哪个恢复出口、结果如何；未尝试写“未尝试” |
| 可信度 | 高（证据直接支持）／中（部分推断）／低（仅猜测） |
| 类别 | 见下表，只填一项；无法归类用“尚未定位” |

| 类别 | 含义 |
| --- | --- |
| Harness 运行时 | 编排器自身的错误、门禁误判、台账或恢复问题 |
| 角色协议／模型表现 | 模型未遵守输出契约或角色规则、工作质量不足 |
| 供应商 CLI | Claude Code／Codex CLI 的行为、版本或登录问题 |
| 配置／环境 | 配置、共享资源、PATH、依赖或权限 |
| 目标项目缺陷 | 被操作项目自身的 bug 或测试问题 |
| 尚未定位 | 证据不足以归类 |

任务状态（accepted／blocked／abandoned）与 Harness 缺陷状态（已确认／已修复／不复现）分开记录：任务失败不等于 Harness 缺陷，Harness 缺陷也可能出现在任务成功的 run 中。

## 文件布局

```text
<project>/.harness/
  project.toml             # 项目配置（操作者维护，运行时只读）
  memory.sqlite3           # 项目记忆
  generated/               # sync 生成的 MCP 客户端配置
  operations/<op_id>.json  # 每次 run/resume 的自动操作记录
  supervision/<id>.json    # supervise 回执
  runs/<run_id>/
    state.json             # 台账：状态、预算、进程、阶段与证据引用
    events.jsonl           # 追加事件
    handoff.json           # 任务边界交接检查点
    worktree-cleanup.json  # cleanup-run 对分支工作树的删除意图与完成记录
    dispatches/<uuid>/     # 一次调用：输入（worker 的 packet.json、schema.json，审阅冻结的请求 request.json）、CLI 输出与进程记录、结果、封存、commands/
    verification/          # 验证命令、日志、diff、快照；全新检出的 checkout.json 与 cleanup.json
    preflight/             # 候选预检结果
    plans/                 # 计划版本 revision-N.json；plans/rejected/ 归档被拒提案预写的计划文件
    proposal-rejections/   # 指挥提案的拒绝记录
    recovery/              # 修订归档的未接受修改
    continuations/ continuation-rejections/  # 续作类不可变记录
    task-constraints/      # 任务约束的不可变记录 <id>.json
    finding-waivers/       # 问题裁定登记与撤回原件 <id>.json
    review-conflicts/      # 审阅冲突报告 <摘要>.json；choices/ 下是所有者的选择
    environment/           # 环境更新与只读前置检查
    decisions/             # 来源绑定的请求与答复
    checkpoints/           # 检查点、批次与原始证据副本
    path-indexes/ input-indexes/  # 路径与输入的摘要索引（含过去审阅的处置、返工记录与裁定投影的索引）
    observations/quota/    # 额度样本（见“额度”）
    workspace-inputs*.json # prepare-run 的依赖副本清单与回执
  worktrees/<run_id>/      # 隔离分支中的代码
```

`operations/` 与 `supervision/` 只是观察信息，不参与恢复判断；台账的 `created_by_operation` 与 `run_created`／`run_resumed` 事件把 run 关联到操作记录。离线开发验证的产物放在 Harness 仓库的 `.harness/validation/<批次>/`，不进版本库。

## 证据归属

- 原始证据留在目标项目的 `.harness/`（台账、`events.jsonl`、dispatch 产物、操作记录），不复制进 Harness 仓库。
- Harness 仓库的 `.harness/field-tests/`（被 Git 忽略）只放汇总索引与引用：每条注明来源路径、来源是否仍存在、是否保全了副本及副本位置。
- 旧记录缺失的字段写“未知”，不补推。
- `docs/validation.md` 只记录已完成的 Harness 验证结果，不记录测试进度或外部项目的任务状态。

## 观察网页用法与限制

```bash
python3 -m harness --repo /abs/project dashboard            # 默认端口 8765
python3 -m harness --repo /abs/project dashboard --port 0   # 由系统分配端口
python3 -m harness.dashboard --state /abs/project/.harness --port 8765
```

与 `status` 一样不加载配置；`--repo` 必须是 Git 仓库。stdout 只打印一行 `http://127.0.0.1:<port>/`，必须用这个地址打开：Host 必须恰为 `127.0.0.1:<port>`，用 `localhost` 或其他主机名得到 403。Ctrl-C 或 SIGTERM 停止，退出码 0；其他信息走 stderr。

启动成功后、打印地址之前，stderr 先写一行位置 `harness dashboard: 检出 <检出>；状态目录 <状态目录>`。状态目录是给定路径解析（`Path.resolve()`，符号链接已解析）后的路径，服务在启动时打开它，直到停止都不换。`--repo` 入口的检出是 `--repo` 所在仓库的 Git 根（`git rev-parse --show-toplevel` 解析后的路径）。`python3 -m harness.dashboard --state` 不调用 Git：解析后的目录名是 `.harness` 时写 `检出（按状态目录路径推定，未核实）<上级目录>`，否则写 `检出 未知`。路径中的不可打印字符（含换行）与反斜杠按 Python `repr()` 的写法转义、不加引号，所以位置总是一行；JSON 里的 `observed` 保留原路径。状态目录不存在、不能以读权限打开（包括只有搜索权限）或路径无法解析时（符号链接环与含 NUL 字节的路径都在其中）拒绝启动：退出 1，stdout 为空，不写位置行。

它是只读、本机、单项目多 run 的视图：

- 不启动、恢复或修改 run，不取 `run.lock`，不写任何文件，不启动子进程，不探测进程；启动前只解析一次 `--repo` 的仓库根，服务开始后不调用 Git。额度只读 run 目录里已保存的样本，刷新不启动任何 CLI。
- 台账记为 `running` 不等于进程仍在工作；页面只显示 `process_state`、`exit_confirmed`、`pgid` 与最后事件时间。没有新日志不等于卡死；worker `completed` 不等于任务 `accepted`。额度等待期间状态仍是 `running`，详情首屏状态标记那一行之下多一块“额度等待记录：<窗口>”，写明等到何时、重置时刻、来源调用、记录时刻与取消方法；它是台账记录，不证明进程仍在等待（被强杀时遗留，下一次进入执行时清除），不在“需要处理”区，也不计入待处理数量。
- 各文件按请求逐个读取，显示采样时间而不是原子快照；运行中的 `events.jsonl` 最后一行可能未写完，页面标为未完成，不算错误。
- Claude 的结构化输出可能在调用结束才出现：运行中的 dispatch 还没有返回结果或用量是正常的。

### 页面

`run`、普通 `resume`、`demo` 和 `smoke` 的 stdout 在有保存的 `result` 时返回它。`status RUN` 摘要和网页详情单独核对整个 run 的完成结果。完成身份或任一范围的裁定来源无法核对时，省略 `result`，仍显示证据可核对的返工项。已写出的 `handoff.json` 也记录获批身份。结果对象 `result` 含 `commit`、`tree`、`snapshot_digest`、`attempts` 和 `verification_mode`（`run_worktree` 或 `fresh_checkout`）。`status RUN --full` 可查看台账中的原对象；详情页的运行信息显示提交、树、批准它的整体尝试及验证模式。运行时完成加载核验后返回保存的结果。观察器仅用台账核对完成结果，无需查看获批对象、分支或工作树。分支移动或对象已被回收时，仍显示当时获批的提交。CLI 入口仍先按常规发现仓库，`resume` 还执行私有状态检查和操作审计。

同一结果中的 `ignored_files` 在完成门放行时观察一次，包含 `worktree`、UTC 时间 `observed_at` 与 `status`。状态为 `observed` 时，`entries` 按大小降序列出最多 100 条且紧凑 JSON 最多 8 KiB，同大小按路径排序。每条含 `path` 与 `bytes`。符号链接、嵌套仓库、特殊文件和无法读取元数据的路径大小为 `null`，排在最后。总数与未显示数见 `entry_count` 和 `omitted_count`。列出失败时保存 `unavailable` 和最多 500 字符的 `error`，run 照常完成。工作树删除后仍可读取记录。整体审阅收到按目录折叠的路径。清理使用实时预览。

run 列表 → run 详情 → 文件查看。列表按最近事件排序，以卡片显示台账状态、目标摘要、分支与最近事件时间，并汇总需要关注／进行中／已结束的数量。详情首屏只放判断所需的信息：目标摘要、状态标记与台账阶段（见下文 `ledger_stage`），额度等待期间另有额度等待记录；“需要处理”区（摘要或台账读取失败；停止的类型、诊断摘录、调用失败的结构化事实（停止的 `data` 里有这些事实时才显示）与出口命令，台账为 blocked 而没有停止投影时的阻断提示；运行中断或暂停；计划等待批准；等待操作者决定；当前环境阻断；缺失命令授权；续作请求；并附常用出口），没有这些项时不显示该区；有返工记录要显示的项时，其后是单独的“返工记录”区（见下文）；台账状态、已接受／总任务进度、当前任务、最近观测与待处理数量（只数“需要处理”区的项）；任务列表与最近活动。当前任务最近一次调用（不含验证命令）的记录带错误时，任务列表里这个任务的“最近调用”之下显示错误的首行与 dispatch ID；不论 run 状态，它都不单列为“需要处理”的项。长目标、决定问题和事件字段默认只显示有界摘要，“查看完整原文”展开后显示未截断的原文。

预算与额度、调用记录（逐行展开查看进程、用量与产物文件链接）、事件日志、操作记录、运行信息（工作树、台账版本、操作记录、worker 结果计数、历史环境阻断、续作绑定、任务约束、审阅批次等）和文件索引（可按路径筛选）收在标签页中，可用方向键、Home、End 切换；“如何理解这些状态”展开后给出台账与进程、完成与接受的区别。文件查看显示文本尾部，默认 64 KiB，最大 1 MiB，可调整。

同一 run 的事件刷新和手动刷新保留当前标签、已展开项、文件筛选、页面与原文框／标签栏／表格的滚动位置以及键盘焦点（隐藏标签或收起项中的位置在再次显示时恢复；同一文件的刷新保留阅读位置）；切换到其他 run 或文件时恢复默认。详情默认开启“跟随运行变化”，收到原生文件通知后刷新；列表与文件查看使用刷新按钮，不定时轮询。连接断开会显示提示，手动刷新可重新订阅。

界面为中文，跟随系统浅色／深色并适配窄屏；`status`（无 run ID）的列表与网页读同一份投影，stdout 字段不变。不是当前台账版本（22）的 run 目录不进入列表：列表页的台账诊断与 `status` 的 stderr 只给出它的路径、版本和“不支持”，不读其他字段；打开它的详情返回 409，页面显示同一句拒绝。

页眉写出本页读取的检出与状态目录：`检出 <路径>`（检出是按路径推定的写 `检出（按路径推定）<路径>`，未知的写 `检出 未知`）加 ` · 状态目录 <路径>`；浏览器标题是 `<name> · Harness 观察台`（`name` 见下面的 `observed`）。当前视图（列表、详情或文件查看）最新主请求返回带 `observed` 的 JSON（含错误体）时，页眉与标题换成它的 `observed`；纯文本错误、网络失败等没有 `observed` 的失败保留已显示的值，详情另取文件索引的请求也不改它们；收到首份带 `observed` 的响应之前，标题是 `Harness 观察台`，页眉为空。详情或文件查看得到 404 时，错误带 `observed` 就提示这个 run（或文件）不在页首所示的状态目录里（详情另说明它可能属于另一个检出），不带时只说没有找到。详情的文件索引由另一个请求取得：它的 `observed.state` 与详情的相同才显示并缓存；不同时（例如端口背后的服务换成了另一个状态目录）不显示，文件面板写出两边的状态目录并提示刷新，文件数显示“…”；缓存的索引与本次详情的状态目录不同时，在新索引到达之前也不显示。`status`、`status RUN`、`status RUN --full` 在 run ID 格式检查之后、读台账或列表之前，把位置写在 stderr 第一行（`harness: ` 加与 `dashboard` 相同格式的位置，检出总是 `--repo` 的 Git 根；状态目录没能打开时末尾加 `（无法打开）`），之后才是诊断或停止行；位置行不进 stdout。

**返工记录。** `status RUN` 的 `rework` 是 `{source: "ledger", tasks, final}`：`tasks` 按计划顺序给每个有已调用 worker 的任务（含已接受的）一条任务记录；`final` 在 `final_history` 至少有一条带审阅原文的条目（含整体尝试已批准的中间批）时是整体记录，否则为 null（例如整体尝试都还没有登记审阅，或只有只留来源的失效记录）。记录对一份审阅历史做一次折叠，与必需问题的待修状态用同一套规则（见[决定请求与审阅问题](#决定请求与审阅问题)），按问题身份（来源审阅 dispatch 加序号）与工作尝试结算，不按标签比较；另读台账的 worker 派发条目、`pending_task`、`pending_acceptance`、`accepted` 与工作尝试计数。`status` 只读台账副本，不读、不认证原件：带 `validation_error` 的记录不提出问题，它的处置也不计入。返工记录不批准、不关闭问题，不改变预算、范围、派发或接受条件，也不说明进程是否在执行（台账最后记录的步骤见下文 `ledger_stage`）。恢复加载、返工记录和预算投影共用台账形状检查，核对任务审阅历史与候选规模、整体历史、派发条目（含调用上限、指令来源及尝试豁免）、各任务的调用计数与连续尝试号、运行期上限及采纳的配置等。依赖受损台账记录的任务项或整体项显示 `{"unavailable": "<错误首行>"}`。能确定与整体重审无关的任务派发损坏仍可保留整体项；整体重审的来源、相关裁定绑定或共享时序无法核对时，整体项不可用。整个 run 的数据损坏（例如配置上限）时，`rework.unavailable` 显示首个原因，`tasks` 为空且 `final` 为 null。无主派发不直接归给某个任务；某个任务因此缺了调用时，由调用计数核对标记该任务。恢复加载也拒绝无主损坏。三个关联记录中，`accepted[T]` 损坏或无法指向 T 的可用批准，只影响 T；`pending_task` 或 `pending_acceptance` 的关联字段无法确定归属时，每个有记录的未接受任务都不可用。检查只核对台账里的形状和关联；例如，规模数字格式合格但测量值被改、引用改指另一个形状仍相符的对象，台账核对无法辨别，需要在消费有绑定的原件时发现。

任务记录是 `{accepted, work_attempts, attempts, findings, advisory}`。`work_attempts` 是 `{used, limit, remaining}`：`used` 是这个任务已用的工作尝试，`limit` 取该任务在台账中的有效上限，`remaining` 是上限减已用，最低为 0。`attempts` 给这个任务每个已调用的 worker 派发一行，按回执的尝试号 `attempt`（原始调用序号：被豁免的调用也占号，`exempt` 为 true）：`worker_dispatch_id`、`worker_outcome`、`termination_reason`（照录派发条目，没有记录时为 null）、`outcome`、`operator_choice`、`decision`、`snapshot_digest`、`size`、`change`、`reviews`，以及下面的计数。一次尝试的全部审阅记录（同一候选的各批）都在它的 `reviews` 里，每批是 `{batch, round, review_dispatch_id, approved, usable, status}`。`round` 从 1 起标记这次尝试内按快照与同范围裁定集合区分的审阅轮次。`approved` 按批准的规则（没有 blocking finding，且每个必需问题的处置都是 `resolved`）直接从台账里的审阅副本推导，不核对完整契约，只留来源、没有审阅原文的失效记录为 null；`usable` 表示这一批的 `resolved` 能否关闭问题（失效与离开的记录、带 `validation_error` 的记录都不能），所以失效的记录可以是 `approved` 为 true 而 `usable` 为 false；`status` 照录记录的状态。`outcome` 按下表从上到下取第一个成立的：

| `outcome` | 条件 |
| --- | --- |
| `running` | worker 派发条目的 `status` 为 `running` |
| `verifying`、`reviewing` | `pending_task` 是这次尝试，取它的 `stage` |
| `no_review` | 这次尝试没有留下审阅记录；台账没有可靠的原因来源（验证失败时 worker 派发仍是 `completed`，反馈会被覆盖），所以不给原因 |
| `rejected_by_operator` | 最后一条记录的批准被所有者在审阅冲突里退回 |
| `invalidated` | 最后一条记录的 `status` 为 `invalidated` |
| `rejected` | 最后一条记录不是批准，或它的处置不可用 |
| `approved` | 最后一条记录是可用的批准，并且 `pending_acceptance` 的尝试号与 `review_source` 指向它，或任务已接受、`accepted[T]` 的审阅原件就是它 |
| `approval_not_accepted` | 最后一条记录是可用的批准而不满足上一行（例如中间批批准后候选变了）；台账不区分原因 |

`operator_choice` 是这次尝试的记录上所有者对审阅冲突的最后一个选择 `{choice, review_dispatch_id, artifact, artifact_digest}`：`choice` 为 `accept` 或 `reject`，`review_dispatch_id` 是批准的审阅派发，`artifact` 是 `review-conflicts/choices/` 下的选择文件；退回另带 `conflict_id` 与所有者的 `reason`；没有选择时为 null。`decision` 照录 worker 派发条目的 `directive_source`：派发它的指令来自指挥决定时是 `{dispatch_id, action, reason}`（decide 派发、`implement` 或 `revise`、指挥写的理由），直接派发与续作拒绝写入的指令没有它，为 null。审阅退回或所有者退回任务的批准之后（任务触发的 `trigger.feedback` 含 `review` 或 `review_conflict`），`implement` 必须带非空 `reason`（写失败的出处，以及下一步为何保留、删除或重写相关内容，见指挥技能），否则是指挥的无效输出。`snapshot_digest` 取这次尝试最后一条审阅记录的，在途的验证或审阅阶段取 `pending_task` 的，都没有时为 null。

规模 `size` 是 `{added_lines, deleted_lines, diff_bytes, binary_files, base_commit}`：运行时写 `change.diff` 时对同一份字节的测量，与 `stage=reviewing` 同一次保存进 `pending_task.candidate_size`，并随每条任务审阅记录（含候选变化时保留的失效记录）复制；`base_commit` 是写差异时的 HEAD，是台账的声明，不经独立核对。一次尝试取它最后一条审阅记录的值，还在审阅阶段的尝试取 `pending_task` 的；候选没有留下审阅记录就离开时为 null，不继承上一次，不填零。计数按换行切行：以 `diff --git ` 开头的行开始一个文件段，以 `@@ ` 开头的行进入 hunk；hunk 里以 `+` 开头的行计新增、以 `-` 开头的计删除，其余不计（文件头的 `--- a/…`、`+++ b/…` 在第一个 hunk 之前，不计入）；hunk 之外的 `GIT binary patch` 或以 `Binary files ` 开头的行计一个二进制文件。未跟踪文件以新文件的差异计入。`binary_files` 大于 0 时行数只描述文本文件。`change` 是相对之前最近一次有规模、且 `base_commit` 相同的尝试之差 `{from_attempt, added_lines, deleted_lines, diff_bytes}`，没有这样的尝试时为 null（例如修订选中别的任务并接受之后回到这个任务，HEAD 已经变了）；修订归档并重置工作树之后，下一个候选从同一基线重新开始，照常比较。读者都取台账值、不重算；规模只给指挥与操作者看趋势，不参与任何验收，也不保证与之后审阅读到的 `change.diff` 字节相同。

对每个阻断问题与提出它之后的每次尝试，取这次尝试各条记录里关于它的行：有计入的 `open` 判为 `open`；否则有计入的 `resolved` 判为 `resolved`；有行而都没有计入（`not_checked`、不可用审阅的 `resolved`），或没有行（未入批、没有审阅、尝试还在途中），都是未判定：缺观测，不推成失败或解决。`findings` 按提出顺序列出全部阻断问题：身份 `review_dispatch_id`、`finding_index`，原件的 `label`、`location`、`message`、`basis`，提出它的审阅原件 `artifact`、`artifact_digest`，`raised_attempt`，`status`（`open`、`resolved` 或 `waived`，裁定项另带 `waiver_id`），`judgments`（提出之后每个有行的尝试一项 `{attempt, written, counted}`），`open_judgments`（判为 `open` 的候选数），`open_streak`（从最近一次尝试往回数判为 `open` 的候选，遇到 `resolved` 停，未判定的跳过）、`open_streak_since_attempt`（这一段里最早的 `open`）、`unobserved_in_streak`（这一段之内跳过的候选数），`reopened`（只看 `open` 与 `resolved` 时由 `resolved` 变回 `open` 的次数），`latest`（最后一个计入的判定 `{attempt, review_dispatch_id, written, evidence}`，没有时为 null）。提出它的那次尝试不算判定。`advisory` 单列 advisory finding：身份、`label`、`location`、`message`、`basis`、`raised_attempt`，不给状态（它从不进入必需问题）。每行尝试的计数针对提出于这次尝试之前的阻断问题：`resolved`（判为 `resolved`）、`reopened`（判为 `open`，之前最后一个计入的判定是 `resolved`）、`still_open`（判为 `open`，之前最后计入的是 `open` 或还没有）、`unobserved`（未判定）；`new_blocking` 是这次尝试的记录提出的阻断问题数，`new_by_basis` 按出处的 `kind` 计数；`waived` 按该次尝试第一份审阅绑定的裁定计数。`open_after` 是处理完这次尝试的记录后仍为 `open` 的问题数，去掉最后一份审阅已扣除的身份。

整体记录对 `final_history` 做同一次折叠（已批准的中间批计入），每次整体尝试一行 `{attempt, head, outcome, operator_choice, reviews, rereview_of}` 加同样的计数，`rereview_of` 给出直接重审的来源尝试号，普通尝试为 null；`outcome` 照录记录的 `status`（`running`、`verification_failed`、`approved`、`rejected`、`left_rejected`、`invalidated`），所有者退回的批准记为 `rejected`，由 `operator_choice` 标出来源。`findings` 与 `advisory` 的字段同任务记录。整体记录有 `final_rejections {used, limit, remaining}`。修正任务的候选规模与工作尝试各归相应任务记录。`status RUN` 把每条问题的 `message`、`location` 各截到 600 字符、`latest.evidence` 合计截到 600 字符，截断处带 `message_truncated`、`location_truncated` 或 `latest.evidence_truncated`；完整原文在 `status RUN --full` 与审阅原件里。

**问题裁定。** `status RUN` 的 `finding_waivers` 每条登记有 `id`、`sequence`、`scope`、`state`（`in_force` 或 `withdrawn`）、`withdrawn_by`、`bound_by`、`reason` 与 `findings`。后两项给出理由及各身份的标签、位置和陈述摘录。撤回记录由 `withdrawn_by` 指向，`bound_by` 是首次实际绑定的派发，两者没有时为 null。能否撤回还取决于当前阶段。该视图仅读台账，损坏的行可显示 `unavailable`，原件认证以登记与验收门为准。详情页单列“问题裁定”，返工记录单列已裁定问题。`watch` 的任务与整体返工摘要用 `waived_blocking` 显示裁定的问题数，`open_blocking` 排除它们。完成结果的 `result.finding_waivers` 总是存在，按登记顺序列出完成时仍有效的裁定 ID；无裁定时为 `[]`。完成页面按这些 ID 展示相应裁定。

详情页的“返工记录”区在“需要处理”区（没有该区时是首屏卡片）之后、概览之前，不计入待处理数量；run 为 completed 或 abandoned 时不显示。它给每个未接受、至少有一次尝试结论为 `rejected`、`invalidated`、`no_review` 或 `rejected_by_operator` 的任务一项，整体记录至少有一次 `rejected` 或 `left_rejected` 时另一项；算不出的项（已接受任务的除外）写“返工记录不可用：<原因>”；没有项时不显示该区。任务一项写：

- 标题行 `任务 <id> · 工作尝试 已用 U / 上限 L（剩余 R）`；
- 规模行 `候选规模（相对任务基线）：第 a 次 +x/−y → 第 b 次 +x/−y`：b 是最近一次有规模的尝试，a 是同一 `base_commit` 上最早的一次（只有一次时只写它，没有测量时写“无候选测量”）；之后逐个列出最近 5 次尝试，有二进制文件时注明“另有 N 个二进制文件”，基线不同处注明“基线变了，不比较”；
- 仍开着的问题，按 `open_streak` 从大到小：标签、出处的 `kind` 与 `ref`、原始陈述摘录、`第 N 次提出 · 连续 K 个候选判 open（自第 X 次；其间 M 个候选未判定）`（括号只在有连续 open 的起点、即 `open_streak_since_attempt` 不为 null 时出现）、重开次数、提出它的审阅原件与审阅 dispatch、最新判定（尝试、处置、判定它的审阅原件 `dispatches/<id>/returned-result.json` 与审阅 dispatch、证据摘录，没有时写“尚无计入的判定”）；有这个括号、最近一次尝试还在途中（`running`、`verifying`、`reviewing`）而这个问题在其中没有计入的判定时，括号里注明未判定的候选含台账中尚无结论的那一次；
- 尝试表（最近 10 行，更早的可展开）：尝试（注明是否豁免，以及已计入的调用是否被中断）、规模与差异字节数、相对变化（“相对第 a 次：新增 …，删除 …”，或“基线变了，不比较”）、新阻断（按出处）、解决、重开、仍 open、已裁定、未判定（在途的尝试注明“这次尝试尚无结论”）、结论（有所有者的选择时另写接受或退回、理由摘录与选择文件）、指挥决定（动作、理由摘录与 decide dispatch）。

整体一项的标题行给出 `整体否决 已用 U / 上限 L（剩余 R）`，下方写仍开着的问题与整体尝试表（整体尝试、HEAD、审阅批数、新阻断、解决、重开、仍 open、未判定、结论、已裁定、重审来源）。摘录都带来源、不展开全文，所有值按文本插入；区末写一句“只读台账；不改变预算、权限或验收。”“运行信息”标签的“审阅批次（只读台账）”表给每个任务每次尝试的每一批一行（任务、尝试、批、结论（批准、未批准或无审阅原文，附记录的 `status`）、可用性、审阅 dispatch、候选摘要、这一批提出的阻断问题数），终止的 run 也显示，算不出的任务记录在表下注明。同一标签的“任务约束（未接受任务的当前值）”列出 `status RUN` 的 `task_constraints`：每个未接受、有当前约束的任务的 `{id, sequence, summary}`（撤回的不列；没有时 `status` 不带这个键），正文默认显示摘要。

**预算。** `status RUN` 的 `budgets` 包含以下字段。网页从同一份投影显示任务表、整体否决和模型派发计量、其余上限的起始与当前值、提高次数和 worker 调用总数。

- `tasks` 按计划顺序列出每个已发布任务。行内的 `accepted` 表示是否已接受，`used` 是计入上限的工作尝试，`exempt` 是豁免调用数，二者之和为该任务调用数。`interrupted` 是计入 `used` 且派发的 `termination_reason` 为 `cancelled` 或 `interrupted` 的调用数。
- `final_rejections` 与 `agent_dispatches` 给出各自的 `used`。它们与任务行都有 `initial`、`added`（上限减起始值）、`limit` 和 `remaining`（上限减已用，最低为 0）。整体在裁定后重审时，否决计数可以超过上限。
- `limits` 给出上下文容量、模型与命令的时限、Claude 默认与各角色的 `initial` 和 `limit`。`raises` 是已登记的提高批数，`worker_invocations` 是所有任务的 worker 调用之和。
- 整个 run 的台账形状损坏（如上限起始值或提高记录损坏）时，预算块显示 `{"unavailable": "<错误首行>"}`。有归属的损坏只让相应的任务预算或整体否决行不可用。某个任务行不可用时，worker 调用总数也不可用。
- `watch` 的快照把预算投影缩到未接受任务、整体否决和模型派发各项的 `used`、`limit`、`remaining`，保留不可用的行或整块。整体返工摘要另带 `final_rejections`。

未终止 run 的 `remaining_model_calls` 表示如果之后全部一次通过至少还需多少次模型调用。已在待接受或任务审阅已开始的任务计 0，已有候选的计 1，其余未接受任务计 2。整体审阅计 1，全部已接受且同一 HEAD 已批准或整体审阅已开始时计 0。这个下界不逐批计入同一候选或整体快照的后续审阅，也不含指挥调用、返工、无效输出的重做与再规划。派发上限用尽时停止信息也给出下界。

`status RUN` 与详情 `summary` 里的 `ledger_stage` 是台账最后记录的步骤，只读台账，不读事件、文件或进程。run 的 `status` 不是 `planning`、`running` 时为 null；否则是七个键的对象 `{step, task_id, attempt, role, kind, dispatch_id, process_state}`，用不到的键为 null，按下面四步依次写，后一步成立时覆盖前面写过的键：

1. `step` 为 `between_steps`。
2. 取第一个成立的：`pending_task` 的 `stage` 为 `verifying`／`reviewing` 时为 `task_verification`／`task_review`；有 `pending_acceptance` 或 `pending_post_accept` 时为 `task_acceptance`；`final_history` 最后一条的 `status` 为 `running`、`phase` 为 `verifying`／`reviewing` 时为 `final_verification`／`final_review`，`task_id` 为 `final`。`task_id`、`attempt` 取自对应的记录（`pending_post_accept` 只给 `task_id`，取自它的 `payload`）。
3. `dispatches` 里最后一个 `status` 为 `running` 的条目：`step` 为 `dispatch`，`role`、`kind`、`task_id`、`process_state` 与 `dispatch_id`（条目的 `id`）取自条目；`attempt` 在 worker 条目上取 `worker_receipt.attempt`，其他角色的条目只在它的 `task_id` 与第 2 步的相同时沿用第 2 步的 `attempt`，否则为 null。验证命令的条目（`role` 为 `verification`，没有 `kind`）也在这一步。
4. 有 `quota_wait` 时 `step` 为 `quota_wait`，`role`、`dispatch_id` 取自它，`kind`、`process_state` 为 null，`task_id`、`attempt` 保留前面的值。

字符串键只取字符串，`attempt` 只取整数，其余记为 null。派发条目在本地准备时（`process_state` 为 `prepared`）就是 `running`，验证条目在进程启动之前也是，进程被杀后台账可能一直停在这些值上：`ledger_stage` 只说台账最后记录了什么，不证明进程仍在执行。详情首屏状态标记那一行（run ID 旁）显示它：`dispatch` 写“最后记录的派发”、角色、`kind`、进程记录（`prepared` 写“已登记，未启动”，`starting` 写“启动未确认”，`running` 写“已记录启动”，`exited` 写“已记录退出”，没有时写“不可用”）与短 dispatch ID；第 2 步的五种阶段写“记录的阶段：…”；`quota_wait` 写额度等待记录的窗口与等到何时（有 dispatch ID 时另加短 ID）；`between_steps` 写“台账未记录更具体的阶段”；之后有值时加任务 ID 与“第 N 次尝试”；值为 null 时不显示。角色、进程记录与步骤按固定的文字表显示，表里没有的值原样显示。

脚本可直接读 JSON 接口：`/api/runs`、`/api/runs/<run_id>`、`/api/runs/<run_id>/events?tail=`、`/api/runs/<run_id>/files`、`/api/runs/<run_id>/files/<相对路径>?tail=&format=json`。无效 ID 或参数 400，拒绝的路径与 Host 不匹配 403，不存在的 run 或文件 404，GET／HEAD 以外的方法 405；台账可读但摘要失败的 run 仍返回 200 并带 `summary_error`。这五个接口的 JSON 响应（文件内容在 `format=json` 时）与 JSON 格式的错误体 `{error, status, observed}`（400／403／404／409）都带同一份 `observed`，它在服务启动时算出，之后不变：`state` 是状态目录（解析后的路径），`checkout` 是检出（未知时为 null），`checkout_basis` 是 `git`（`--repo` 的 Git 根）、`path`（按状态目录路径推定，未核实）或 null，`name` 是检出（未知时取状态目录）去掉根之后的最后两段（一段也没有时是完整路径）。不是 JSON 的响应没有它：文件正文（不带 `format=json`）、页面与脚本，以及 Host 不匹配的 403、405、414、500、503 等纯文本错误；SSE 帧也没有。

`GET /api/runs/<run_id>/stream` 提供 SSE，HEAD 返回 405。`ready` 与 `change` 只发送 run ID、原生后端和采样时间，页面随后读取当前投影；`unavailable` 表示订阅不可用并关闭连接。每 15 秒的注释心跳仅用于连接维护，不读取台账，也不证明模型进程存活。默认最多 2 个订阅，占用总计 8 个连接额度；订阅使用服务持有的状态根，断连、写入超时和服务关闭都会释放订阅。

命令行 `watch RUN` 先订阅，再输出简短 JSONL 状态；之后每次读取台账，快照与上一次读到的不同时输出一行，两次读取之间的几次变化可能合并成一行，也可能不留下输出。快照带 `quota_wait`（额度等待记录的 `window`、`until`、`recorded_at`，没有时为 null）与 `task_constraints`（与 `status RUN` 的相同，没有时为 null）。 有待定首版时，快照包含与 `status RUN` 相同的 `pending_plan`，等待批准且范围摘要可计算时也带 `scope_summary`。指挥原件的读取或校验失败只使待定计划及依赖它的范围摘要不可用，观察仍继续。快照的 `rework` 是 `status RUN` 的 `rework` 的摘要：`tasks` 给每个有已调用 worker、未接受的任务一项 `{used, limit, remaining, latest_attempt, first_size, latest_size, open_blocking, longest_open_streak}`，`first_size`、`latest_size` 是第一次与最近一次有规模的尝试的 `{attempt, added_lines, deleted_lines}`（没有时为 null），`open_blocking` 是仍开着的阻断问题数，`longest_open_streak` 是其中最大的 `open_streak`；有整体记录时另给 `final: {attempts, final_rejections, open_blocking}`（`final_rejections` 给出 `used`、`limit`、`remaining`），没有整体记录时没有 `final`；不可用的项原样列出，已接受任务的也在内。摘要只有这些字段，一次审阅登记之后它不一定变化，快照也就不一定因此多一行。快照不带 `observed` 与 `ledger_stage`；等待期间状态仍是 `running`，`watch` 不退出。读到 completed、abandoned、blocked、interrupted、paused 或 awaiting_approval 时退出；`--follow` 可跨越这些状态继续等待，Ctrl-C 结束。`watch RUN --state /abs/archive/.harness` 可观察归档状态，不要求 Git 仓库或配置。macOS 使用 kqueue，Linux 使用 inotify 与 `/proc/self/fd`；平台不支持或订阅失败时明确报错，不回退到轮询。输出的 `process_observation=ledger_only` 表示进程信息取自台账而非探测。

### 调用阶段分类

每个模型 dispatch 先做矛盾检测再分类：

| 类别 | 含义 |
| --- | --- |
| `usage_recorded` | 已进入后端调用且台账有 `provider_usage` |
| `invoked_no_usage` | 已进入后端调用但 CLI 未留下用量（超时、CLI 失败、输出损坏等）；已消耗本地派发预算，不断言供应商是否计费 |
| `known_not_invoked` | 已知未进入调用：已通过本地准备门禁与预算检查的准备条目，包括随后发布角色输入时失败或调用登记前中断的条目 |
| `unknown` | `invoked` 字段缺失、不是布尔值，或与 `pgid`／`process_state` 矛盾；页面悬停显示原因 |
| `verification` | 验证进程，不是模型调用 |

`invoked=true` 在进程启动前写入，不证明 CLI 已启动或供应商已收到请求；`process_state=starting` 另标“启动未确认”，不覆盖上述分类。

事件日志里的派发事件：`dispatch_prepared` 在本地准备门禁与预算检查通过、准备条目保存后写入。在准备条目登记之前被本地门禁拒绝时，没有派发条目或派发事件。随后发布角色输入失败时可能留下准备条目，该条目仍为 `invoked=false`，未扣预算；`dispatch_started` 在台账保存 `invoked=true` 之后写入；`dispatch_finished` 带 `invoked`、`status` 和 `provider_usage`。事件追加没有丢失时，`dispatch_started` 条数等于 `agent_dispatches`；追加失败会被吞掉，run 照常完成而少一条事件。事件是尽力而为的观察：写入失败不影响调用，崩溃可能缺一条，恢复不补发。计数以台账为准。`quota_sampled`（页面显示“额度样本”）在每次额度采样之后追加，带 `provider`、`trigger`、`available`、`reason`、样本文件名 `sample`（写入失败时为 null 并带 `write_error`）与 `dispatch_id`。额度等待写 `quota_wait_started`（“开始等待额度”：`dispatch_id`、`role`、`window`、`resets_at`、`until`、`wait_seconds`、`limit_seconds`、`sample`）与 `quota_wait_finished`（“额度等待结束”：`dispatch_id`、`waits`、`woke_at`），都是尽力而为，等待被中断时没有 `finished`。恢复时调整了配置写 `resume_config_changed`（“恢复时调整配置”，字段 `changes`）。登记任务约束之后写 `task_constraint_registered`（`task_id`、`constraint_id`、`sequence`、`withdrawn`、`voided_directive`），所有者对审阅冲突的选择保存之后写 `review_conflict_chosen`（`conflict_id`、`choice`、`dispatch_id`、`artifact`，任务级另带 `task_id`）；两者都是尽力而为，页面按事件名原样显示。

### 额度

**样本。** 真实 `CLIBackend` 的 `run`／`resume` 在这些时刻各取一份账号额度快照（不调用模型）：本进程首次用到某供应商之前（`before_use`），额度失败之后、判断是否等待或停止之前（`quota_failure`），额度等待醒来之后（`wake`），以及停止、暂停、完成、等待批准确已保存之后，对本进程用过的供应商各一份（`stop`、`paused`、`completed`、`awaiting_approval`）；不计额度等待时每次至多 5 份，额度等待每等一次另加一份失败样本与一份醒来样本（受派发预算约束）。`demo` 与离线后端不采样。探测：Claude 是 `claude -p /usage --output-format stream-json --verbose --no-session-persistence --setting-sources "" --strict-mcp-config --max-turns 1`，必须读到零调用的结果行（`num_turns`、`total_cost_usd`、`duration_api_ms` 为 0，`local_command` 为 `usage`），读不到就在本进程停用 Claude 探测；Codex 是 `codex app-server` 的三条 JSON-RPC 消息（`initialize`、`initialized`、`account/rateLimits/read`）。两者都在空临时目录、用与模型调用相同的环境运行。查询时限 20 秒，从启动算到读到 Claude 的结果行或 Codex 的答复，读到即完成查询（依据 2026-11-17 的联调实测：结果行在启动后约 1.7–4.2 秒到达，Codex 的答复约 3.0–4.6 秒，冷启动超过 5 秒）。之后至多等 5 秒让 CLI 自行结束，再发任何信号：Claude 什么也不做，Codex 先关闭输入（实测 Claude Code 在结果行之后 1.0–2.0 秒自行退出；`codex app-server` 本身在输入关闭后约 2–18 毫秒退出，连同它派生的 `git` 在内的整个进程组 0.03–2.2 秒）；其间照旧读输出，受同一输出上限与检查点约束，Claude 这时写出的行照旧校验（第二条结果行、不是 JSON 的行、超出上限都与查询中相同），Codex 的只读掉；能不回收地看到领导进程已退出的平台以此为准提前结束，看不到的平台（没有 `os.waitid`，或调用失败）以输出关闭为准；只等领导进程，它派生的、到收尾时仍在运行的子进程由收尾的进程组信号结束；等满不算失败，样本照常可用。超时、输出超限、启动失败与中断不等，直接收尾。收尾时整个进程组 SIGTERM 后 SIGKILL；进程事实的 `exited_before_signal` 记收尾发出第一个信号时领导进程是否已经自己退出（null：未启动或无法观察；只描述领导进程，不说明它派生的子进程），为 false 时 `exit_code` 是 CLI 对收尾信号的结果，不表示它自己正常退出。一次探测的计时部分至多约 28 秒（查询 20 秒＋等待自行结束 5 秒＋收尾 3 秒）：不计额度等待时一次 `run`／`resume` 的探测合计最坏约 140 秒（至多 5 次），每次额度等待另加的失败与醒来两份最坏再加约 56 秒；Claude 探测超时一次就在本进程停用，所以 Claude 一侧每个进程至多一次超时。探测期间按 Ctrl-C，读写中的探测在约 0.1 秒内由检查点转为中断，其余时刻在收尾完成之后传播（收尾计时至多 3 秒），临时目录与进程组照样清理。

样本写在 `runs/<id>/observations/quota/`，文件名 `r<修订>-p<相位>-<进程启动时刻>-s<序号>-<供应商>-<触发>.json` 就是它们的顺序，排他发布、从不覆盖，只存归一化字段（窗口的已用百分比与重置时刻、Codex 的 credits 余额原样字符串、`extra_usage`、进程事实），不存 CLI 原始输出或错误文字。探测失败只记“不可用＋原因”：`not_installed`、`timeout`、`output_limit`、`exited`、`provider_error`、`shape_mismatch`、`not_zero_call`、`probe_disabled`、`internal_error`；从不改变调度、预算、回执与接受，用户中断照常传播。

**口径：运行期间账号额度的观测变化。** `status RUN` 的 `quota` 块与网页“预算与额度”标签里的额度区块是同一份投影，只读已保存的样本（最新 400 份），刷新从不启动任何 CLI：

- 这是账号级观测：包含本 run 以外的使用（含驱动 Harness 的会话），不是本 run 的消耗；样本里没有账号标识，换号认不出来。
- 每个额度桶分开：Claude 按 `kind` 与 scope（`weekly_all` 与各个 `weekly_scoped（模型显示名）` 各是一个桶，无关模型的周窗口到 100% 也只是它自己那一行）；Codex 按 limit、槽位与样本报告的窗口长度（不把 `primary` 当成固定的 5 小时窗口）。桶与桶不相加，两家不合成总数，输出里没有任何合计。单位是百分点。
- 每个桶写最近观测（不是“当前”）、观测时间与下次重置时刻，再按重置周期分段，只在同一周期内给首尾差：一段以首个观测的有效重置时刻为锚点；之后的观测时刻达到或越过 min(锚点, 上一份的重置时刻) 就是新周期，重置时刻与锚点相差超过容差也是新周期（与锚点比，连续的小漂移也会累积分段）。容差为 min(120 秒, 窗口长度的 1/60)，窗口长度未知（Claude）时 60 秒；三个取值是设计值，只在约 21 分钟的真实样本上核对过（同一周期内的抖动 Claude 是亚秒级、Codex 为 0，都在容差之内）。
- 一份观测报告的重置时刻只有晚于它自己的观测时刻才算有效：已经过期的值不作锚点、不参与同周期判断与差值，该段的变化为未知，标“报告的重置时刻已过期”。
- 不跨段相减，不假定旧周期用到 100%。有效重置时刻未知、有多个观测的段，变化写“变化未知”；只有一个观测的段写“只有一个观测”；两者都不当作 0。段内下降照算并标“下降（修正或异常）”；因重置时刻偏离锚点而分出的新段标“重置时刻在周期内改变”。
- 不完整的段写明原因：首个可用观测（之前的样本不可用或没有这个桶，不称“run 开始值”）、较早样本未读取（读取端截掉了更早的样本）、重置之后、重置之前、之后的样本不可用或未报告。不可用的样本不打断分段，只计入每家的不可用原因计数。
- Codex 的 credits 放在卡片第一行：最近观测的余额（原样十进制字符串），以及运行期间的净变化——连续的、有余额且不是 unlimited 的观测为一段，用独立的 64 位十进制上下文精确相减（对 Inexact、Rounded 等设陷阱，结果是字符串；陷阱触发时为 null，显示“变化未知”；一段只有一个余额观测时也为 null，显示“只有一个余额观测”）；净变化含充值、赠送、过期，不是消费账单，不加货币符号。unlimited 时不计算差值，余额未报告时写“余额未报告”（可用样本都没有报告 credits 时也这样写；`status` 的 JSON 里此时 `credits` 是空对象，不补造条目）；某份样本没有报告 credits 不断开一段。
- 样本时刻倒退（时钟回拨）时标出，先后仍按台账修订排序；损坏、超大或名实不符的样本计入 `damaged_count` 并跳过；截掉的较早样本计入 `omitted`，第一段的开头标为不完整。`--full` 只打印台账，不带 `quota`。

两个接口都是 experimental，2026-11-17 对真实账号运行过（Claude Code 2.1.325、codex-cli 0.169.0，见[验证记录](validation.md)）；自动等待仍然没有在真实的额度失败上运行过。这一口径不保证的事（每次调用的消耗、跨重置的缺口、换号、显示的新鲜度、容差取值）见[仍需明确的限制](design.md#额度探测统计与等待)。

**用量与名义费用。** 调用分类按台账 dispatch ID 计数，重复的 ID 只计一次并列出；事件里的用量不再相加。token 与 CLI 报告的 `reported_cost_usd`（Claude 的名义估算，不是账户账单，也不是订阅额度；Codex 不报告）只在调用记录里逐条显示原字段，不跨 dispatch 或供应商汇总。

### 文件访问

只能通过固定根读取 run 目录内的普通文件：顶层 `state.json`、`events.jsonl`、`handoff.json`、`worktree-cleanup.json`、`workspace-inputs.json`、`workspace-inputs-manifest.json`；目录 `plans/`、`dispatches/<uuid>/`（含 `commands/<32 位十六进制>/`）、`verification/`、`preflight/`、`recovery/`、`decisions/`、`environment/`、`checkpoints/`、`proposal-rejections/`、`continuations/`、`continuation-rejections/`、`task-constraints/`、`finding-waivers/`、`review-conflicts/`、`path-indexes/`、`input-indexes/`、`observations/`（额度样本），即[文件布局](#文件布局)里 run 目录下的全部证据。生成的 MCP 配置 `mcp.json`、空锁文件 `run.lock`、`store.lock`、`command-admission.lock` 与 `remove.lock`、`*.tmp` 与 `memory.sqlite3*` 按名排除；顶层其他条目在文件索引里计为“不可寻址”。离线套件在每个仓库用例结束时核对它留下的 run 目录：顶层的每个条目要么在上面的固定根里、要么按名排除，运行时新增顶层文件或目录而忘了登记会让用例失败。符号链接与非普通文件一律拒绝，中间目录在检查后被替换为符号链接也无法逃出根目录；路径深度不超过 8。文件接口与摘要以成功解析并持有的状态根为起点，拒绝根下的符号链接。只有 `status RUN` 摘要和网页详情按 run ID、dispatch ID 与固定文件名读取被持有提案的指挥原件（至多 16 MiB），记录的路径只核对末尾五级，并核对摘要。观察复制的 `.harness` 时读的是复制里的原件。缺失、拒读、超限或摘要不符时只在 `scope.held.error` 给出诊断；已判定的提问不显示为提案。`watch` 与 `abandon` 的摘要不读原件，也不显示 `scope.held`。文件内容永远以 `text/plain`（或 `format=json`）返回，日志不会作为 HTML 执行。

### 限制

- 只绑定 127.0.0.1，不开放远端访问；只接受 GET／HEAD（事件流仅 GET）；同时连接最多 8 个，超出返回 503；写入阻塞的慢客户端约 10 秒后断开。
- 服务在启动时固定持有状态目录的描述符；目录被删后重建时须重启服务才能观察新目录。状态根缺失或自身是无法解析的循环链接时，`status` 列表返回 `[]`，`dashboard` 启动失败。`status RUN` 的台账及额度样本、列表与文件接口都从各自持有的根逐级读取，拒绝链接与非普通文件。状态根与 `runs` 只有搜索权限时也可按名读取。`status` 列表枚举 `runs` 需要读与搜索权限；权限不足、`runs` 是链接或枚举遇 I/O 故障时报告 `runtime_failure/io`。`runs/<id>` 或 `state.json` 是链接，或 `state.json` 是 FIFO、设备等非普通文件时，`status RUN` 也按此类型停止。无法打开状态根（例如只有读权限，没有搜索权限）时，位置行带「（无法打开）」。
- `python3 -m harness.dashboard --state` 指向复制或归档的 `.harness` 时，检出只是按路径推定的上级目录，那里未必是 Git 检出；解析后的目录名不是 `.harness` 时检出未知。
- 端口被占用时启动失败、退出 1、不写位置行；不自动换端口，也不探测其他端口或检出。同一仓库的几个检出各开一个 `dashboard` 时用 `--port 0`。
- 首／末事件时间只在 `events.jsonl` 头／尾 64 KiB 内查找；dispatch 结束时间只取尾部 64 KiB 中的事件，较早调用可能显示不可用；`state.json` 超过 64 MiB 不解析；操作记录最多扫描 1000 个文件、每个 256 KiB；文件索引最多 2000 项。
- 无法解析的台账在列表中跳过并给诊断，详情仍尽量显示并标出 `ledger_error`；摘要失败标出 `summary_error`。解析成功但不是当前版本对象的台账（其他版本、缺版本、数组、`null`）只在网页列表和命令行列表的 stderr 诊断给出路径、版本和“不支持”；CLI 的 stdout 列表省略该项，网页详情返回 409。
- 不汇总多个项目，不按公开单价估算账单，观察结果不改变任何预算。平台、浏览器及通知的已完成验证见[验证记录](validation.md)。

## worker 结果与审阅问题

### 检查点

WORK 结果可以带可选的 `checkpoints`，每项为 `{id, summary, inputs, evidence, freshness, max_age_seconds}`，`inputs`、`evidence` 是 `{path, sha256}` 列表。运行时把 evidence 原文私有复制到 `checkpoints/<dispatch_id>/`，之后按声明的输入和有效期在角色输入中标为 `reusable` 或 `stale`；同一任务里，后一次 dispatch 的同名检查点（按折叠后的 ID 判断，`Build` 与 `build` 同名）取代前一次的成为当前项，前一次的转入 `checkpoint_history`（历史合计超过 4,000 字符时列表留空，只在 `checkpoint_history_omitted` 记条数）。

| 限制 | 值 |
| --- | --- |
| 每个结果的检查点 | 最多 16 项，ID 在本结果内唯一，折叠后（不区分大小写等）相同也算重复 |
| 每项 `inputs`／`evidence` | 各最多 8 个，`evidence` 至少 1 个 |
| 单个 evidence 文件 | 1 MiB |
| 一次结果的 evidence 副本合计 | 16 MiB |
| `summary` | 非空，最多 4,000 字符 |
| `max_age_seconds` | 0–86,400 |

- `freshness="content"` 必须绑定至少一个 input，且 `max_age_seconds=0`；任一输入的实际 SHA256 变化即为 stale。
- `freshness="volatile"` 的有效期从来源 worker 调用开始计时（dispatch 的 `invoked_at`），worker 自己的执行时间也算在内，结果落盘或恢复都不重新计时；`max_age_seconds=0` 表示每次都要重新检查；缺少有效调用时间的记录一律 stale。
- 路径不得含 `..` 或 `.git`、`.harness`、`.codex`、`.claude` 段（按折叠后的名称比较，`.CLAUDE` 这类别名写法同样算），不能是符号链接。唯一例外：evidence 可以引用当前 worker dispatch `commands/` 下的普通文件（broker 返回的 stdout／stderr 路径）。新的 worker 尝试是新的 dispatch，不能重新登记原 dispatch 的 broker 输出；旧证据也不能靠重新登记刷新有效期，需要时重跑可安全重复的检查。
- `reusable` 只表示声明的输入未变且未过期，不证明依赖完整、结论正确或任务已接受；检查点不替代验证、审阅或接受门禁。

声明被丢弃与证据损坏是两回事。检查点是可选产物，不参与 worker 结果的契约判定：单项的声明核对失败（字段缺失或超长、空 evidence、SHA256 格式非法、content 缺输入或有效期非零、路径不允许、实际摘要不符、超出大小）只丢弃该项，超过 16 项或重复 ID 丢弃整批；ID 是 `checkpoints/<dispatch_id>/` 下的文件名，所以按 `harness.util.fold_name` 比较，`Build` 与 `build` 这类折叠后相同的 ID 与完全相同的 ID 一样，在写出任何文件之前整批丢弃；结果、blocker 和其余有效项照常登记，写 `checkpoints_discarded` 事件，blocked 反馈带前 2,000 字符原因。无效的 worker 结果（见[无效输出与自动重做](recovery.md#无效输出与自动重做)）不登记检查点；交接请求非法的 completed 结果例外，它在检查点登记之后才被判为无效，合格的检查点保留给下一次 worker。原始结果、台账行、manifest、`checkpoints/batches/` 下的批次文件或私有副本被删改，以及私有写入失败，都直接停止并保留现场，不按丢弃处理。

### 决定请求与审阅问题

- 已满足本任务验收的 completed 结果可以附带最多 16 条 `decision_requests: [{id, task_id, question}]`，目标只能是传递依赖于本任务、尚未接受的任务；目标或问题不合法时本次尝试被拒绝，原因经 `worker_recovery` 交给后续调用。blocked 结果附带的 `decision_requests` 不登记，只写 `decision_requests_discarded` 事件和原结果摘要；该结果的 blocker、有效检查点和尝试豁免照常登记。
- 审阅输出没有结论字段，是否批准由运行时推导：没有 blocking finding，且每个必需问题的处置都是 `resolved`。每条 finding 是 `{id, severity, location, message, evidence, basis, suggestion}`：`message` 是一个固定、可证伪的陈述（在什么条件下，哪个应成立的事实或行为失败），建议的修法放在 `suggestion`，不约束任何人；blocking 必须有证据与出处 `basis {kind, ref, quote}`，`kind` 是 `goal`、`task`、`repository`、`baseline`、`protocol`、`operator`、`candidate` 之一（`ref` 与引文的写法见 `shared/RULES.md`）。运行时只核对出处存在、引文在其中：`ref` 在允许的集合里；`goal`、`task`、`repository`、`protocol`、`operator` 的引文按 NFC 规范化并折叠空白之后是所引来源的连续片段（长度要求见[设计的不变量 11](design.md#不变量)）；`baseline` 与 `candidate` 只核对 `ref`，`quote` 可以为空；`repository` 的路径是基线提交里不超过 4 MiB 的 UTF-8 普通文件，`baseline` 的路径在基线提交里存在（任何对象类型）。来源只取这次审阅派发冻结的请求 `dispatches/<id>/request.json`（任务定义、目标、协议文字、任务约束、`changed_files`、`base_commit`）与基线提交：基线里的路径按树条目逐级、按字节查找（与 `core.precomposeunicode` 无关），路径必须是规范写法。引文能否支持结论由审阅自己判断。处置的要求：`open` 与 `resolved` 都要证据，`not_checked` 只能与至少一条 blocking finding 或一个 `open` 同时出现。结构错误只报第一处。结构通过后，格式与界限错误按约束路径和原因归并，与上述语义错误一起报出。格式与界限全部通过后才核对出处，所得错误与语义错误一起报出。出处核对可能读 Git。读得出但不合格的审阅输出是无效输出：同一候选、同一批上自动重做一次，仍无效则停在 `invalid_output/redo_exhausted`（见[无效输出与自动重做](recovery.md#无效输出与自动重做)）；它不交给 worker，不扣工作尝试，不贡献待修问题；只在候选变化或整体尝试离开时作为 `invalidated` 记录（带 `validation_error`）留在审阅历史里，只作证据。其中可辨认的否决（陈述非空的 blocking finding，或冻结批次键上的 `open`；输出里的 `task_id`、`dispatch_id` 须与这次派发相符）留在这个候选上，直到之后同一候选上一份合格的否决解除它，期间这个候选上的合格批准不直接提交任务或完成 run，由放行门处理（见[统一入口](#统一入口)与[审阅冲突](recovery.md#审阅冲突)）。回执重放、失效与离开记录的重判和每次历史遍历都按同一份冻结请求重判同一份原件，结论与磁盘上的规则、技能或任务表此后是否改变无关。
- finding 的内部身份是（来源审阅 dispatch，该审阅原件 `findings` 数组中从 0 起的序号 `finding_index`）；审阅者写的 id 只是标签 `label`，可以重复，也不做别名。每次派发收到的 `required_findings` 每行是 `{key, review_dispatch_id, finding_index, label, location, message, basis, artifact}`，worker 的行另带 `suggestion`：`key` 为运行时生成的 `f1…fN`；`location`、`message`、`basis`（与 `suggestion`）是构造包时从已认证的原件投影的原陈述，不截短，超出 `runtime.context_chars` 时在派发前以 `budget/context_capacity` 停止；`artifact` 在更省字符时提到 `required_finding_sources[review_dispatch_id]`。台账里的对照副本只存身份字段 `{key, review_dispatch_id, finding_index, label, artifact}`。每个阻断问题有待修状态，按历史顺序更新：新报告的问题为未解决；可用审阅（原件在它的冻结请求下合格、状态不是 `invalidated` 或 `left_rejected`）的 resolved 设为已解决，只覆盖它审阅的那个候选；原件合格的审阅（含失效与离开的记录）的 open 设回未解决；not_checked 不改变；原件不合格的记录不报告问题、不重开，只作证据。worker 收到的是未裁定且待修状态为未解决的问题按来源顺序的前 60 条，与候选无关；审阅收到的是一批：当前候选和裁定集合的轮次内未裁定且还没有可用 resolved 的问题，超过 60 条时先选待修状态为未解决的、再按来源顺序补满 60 条（规则见设计的不变量 12）。同一候选的各批都是完整审阅：任何一批不批准即返工；一批批准而算上这一批之后这个候选上仍有缺可用 resolved 的问题时，登记这一批并换成下一批的对照，候选不变时下一步是下一批的派发，照常经过派发的各道门禁（例如派发预算用尽时停在 `budget/agent_dispatches`，不调用模型）；算上批准的这一批之后这个候选上不再缺时才进入待接受。审阅者技能要求：每行按它自己的陈述与出处判断，不按建议或更早审阅的证据；仍失败的行给 open 并附证据，不另报新 finding；同一位置上的另一种失败是带自己出处的新问题；运行时不判断是否重报。
- 键只在收到它的那次派发里有意义。审阅者的 `finding_dispositions` 与 worker 的 `repair_claims` 是以这次派发的键为属性的固定对象，字段出现时键全部必填、不许多余键，没有必需项时字段不出现；有必需项时审阅必须给出 `finding_dispositions`，worker 可以整个省略 `repair_claims`：blocked 的结果照常登记，completed 的结果缺这个字段时候选预检对每个必需问题产生一项 `repair_claim_missing`；审阅包里的 `repair_claims` 已按（来源，序号）换成本次审阅的键，只含两边清单都有的问题。包里过去审阅的处置一律是身份行 `{review_dispatch_id, finding_index, label, status, evidence}`（`review_dispatch_id` 与 `finding_index` 指被处置的问题），从这次组包认证过的派发映射投影，不带别的派发的键与对照副本；审阅原件仍按自己那次派发的键给出处置，键与问题的对照在它冻结请求的 `input.packet.required_findings` 里。包的 `latest_prior_review` 携带最近一次相关审阅与候选证据。`batch_count` 给出该审阅所属系列截至组包时的批数。其审阅正文只内联 `status=open` 的行（带完整证据），同行给 `disposition_counts {open, resolved, not_checked}`（该派发各状态的总数，零也写出）；反馈与指挥触发里所持的审阅同样投影。同一派发已在 `latest_prior_review` 内联时，正文换成 `review_ref: {dispatch_id}`。每份内联审阅独立使用 9,000 字符的整理预算。带 `review_content_sha256` 时它取自认证时读到的原件（什么时候带见[设计的不变量 33](design.md#不变量)）。这个包展示的历史包括 worker 与审阅自己的历史、包里所持审阅所属的历史和指挥的返工记录所读的历史。只要有已登记的审阅派发，包就发布 `prior_reviews_index: {input_index, count}`。`input_index` 是 `input_evidence_indexes` 的键，索引文件在 `input-indexes/<sha256>.json`，按派发先后每个审阅派发一条，包括只存来源的失效记录和同一候选的每一批。记录有 `dispatch_id`、`attempt`、`snapshot_digest`、`status`、审阅原件 `artifact` 与 `artifact_digest`，以及可用的候选证据 `diff_artifact`、`verification` 和 `worker_source`（任务）或 `head`（整体）。有处置时另带 `dispositions`，含全部状态的身份行与证据。要看某次审阅怎样核验某个问题，取 `dispatch_id` 为那次审阅的记录，再取 `review_dispatch_id` 与 `finding_index` 指向该问题的行。任务审阅拒绝的反馈带 `review_dispatch_id`；worker 修复声明的预检失败项只带问题身份 `{code, review_dispatch_id, finding_index}`（`repair_evidence_outside_candidate` 另带 `path`）；worker 返回 blocked 时它的修复声明不进之后的包。
- 截短的审阅摘录（`details_truncated`）的完整审阅在所在记录的 `artifact`。`latest_prior_review` 不带 `candidate_size`、`review_conflict` 与整体尝试的 `approved_batches`。所有者退回批准的理由按退回的层级与指挥的下一步出现在不同的字段：任务级的退回，指挥在 `trigger.feedback.review_conflict.reason` 读到；随后的 worker 在指挥直接实施时读 `feedback.review_conflict.reason`，在指挥先发布修订时收到的反馈是 `{revision, plan_artifact, trigger}`，原触发信息整个在 `feedback.trigger` 下，理由在 `feedback.trigger.feedback.review_conflict.reason`。整体级的退回，指挥在 `trigger.final_review.review_conflict.reason` 读到；指挥随后发布修订时，修正任务的 worker 同样在 `feedback.trigger` 下收到原触发信息，理由在 `feedback.trigger.final_review.review_conflict.reason`。指挥的返工记录在那次尝试上带 `operator_choice.reason`。任务证据由运行时按 `evidence_requirements` 直接检查候选文件，worker 不再声明，预检失败时 `evidence_invalid.reason` 为 `missing`、`symlink`、`not_regular_file`、`outside_candidate`、`unsafe_path` 或 `unreadable`。
- 返工记录进入指挥与 worker 的包，由这次组包认证过来源的同一次历史遍历推导（字段同上文[页面](#页面)里的返工记录，只是认证原件）；审阅包（任务与整体）不带 `rework`。指挥在 `task` 触发、当前任务未接受且有已调用的 worker 时收到这个任务的 `rework`，在 `final` 触发、整体历史有审阅条目时收到 `task_id` 为 `final` 的返工记录。共同字段为 `{task_id, candidates, open_findings, counts}`，任务另带 `work_attempts`，整体另带 `final_rejections`，两者都是台账有效上限下的 `{used, limit, remaining}`。`candidates` 是第一次有规模的尝试加最近 5 次尝试的行（去重，按尝试号，不带 `reviews`）；`open_findings` 是 `status` 为 `open` 的问题行，按 `open_streak` 从大到小、再按提出顺序，至多 10 条，不带 `judgments`；`counts` 是 `{open, resolved, waived, advisory}`。有尝试行不在内联中时另给 `candidates_index`（全部尝试行，含 `reviews`），有问题行不在内联中时另给 `findings_index`（全部阻断问题行，之后是 advisory 行），两者都是 `{input_index, count}`，读法同 `prior_reviews_index`。内联的 `decision.reason`、`operator_choice.reason` 与问题的 `location`、`message`、`latest.evidence` 合计超过 9,000 字符时，按同一份额截短这些文字（取截短后合计不超过 9,000 字符的最大份额），并置 `details_truncated`；身份、尝试号、计数与 `basis` 不截，也不计入这 9,000 字符，被截的文字都与原件引用同行，截短的最新证据经 `prior_reviews_index` 回读（用 `latest.review_dispatch_id` 找记录，再按问题身份找行）。只截文字时不给前两个索引；整个请求仍由台账的有效上下文容量把关。worker 在任务有审阅历史时收到 `rework: {size}`：`size` 是 `{base_commit, first, latest}`，`base_commit` 是最近一次有规模的尝试的基线，`first`、`latest` 是这个基线上最早与最近一次测量的 `{attempt, added_lines, deleted_lines}`；这个基线上不到两次测量时 `size` 为 null；worker 不拿已用与上限，也不拿连续 open 的次数。worker 包另带任务基线 `base_commit`（与同一任务审阅包里的相同）。
- 任务约束进入角色的包：worker 与任务审阅在这个任务有当前约束时带 `task_constraint: {id, summary}`；指挥（三种触发）与整体审阅带 `task_constraints: {<task_id>: {id, summary}}`，每个当前约束非空的任务一项，整体审阅时是各任务接受时有效的值。值总是内联，撤回后不带。约束在目标、验收与仓库规则之内高于指挥指令与审阅建议的修法，不放松这三者，也不是事实证据；任务审阅以约束记录为出处（`operator`）把偏离判为 blocking，整体审阅可以据某个任务接受时有效的约束阻断（范围由约束的正文与所属任务决定），验收、目标、仓库规则或缺陷修复要求偏离时改为 advisory 并写明冲突；约束不新增目标或验收义务，它要求删掉的内容不算缺口。规则原文见 `shared/RULES.md` 与审阅技能。

- 裁定进入角色包的 `finding_waivers`，内联行是 `{id, scope, reason, findings}`，`findings` 每行带 `review_dispatch_id`、`finding_index`、`label`、`location`、`message`、`basis {kind, ref, quote}`，陈述来自认证的审阅原件。任务裁定送给该任务的 worker 和任务审阅者、该任务未接受期间的每次指挥及每次整体审阅。整体裁定送给之后所有指挥、worker 和审阅者。包按计划任务顺序分组，最后是 `final`，组内按登记顺序。没有适用裁定时省略。理由、位置、陈述与 `basis.quote` 的文字预算共 9,000 字符，超出时给这些字段统一的长度上限，只给实际截短的行设置 `details_truncated: true`。此时 `finding_waivers_index: {input_index, count}` 按摘要找到 `input_evidence_indexes` 中的 `{artifact, artifact_digest, count}`，其中路径指向 `input-indexes/<sha256>.json`。索引文件是 `{version: 1, records}`，含这份包全部适用裁定。每条索引行保存内联四键的未截短内容及登记原件的 `artifact` 与 `artifact_digest`。身份、裁定 ID、范围、标签和出处的类型与引用始终内联。整个包仍受上下文容量约束。
- 运行时只扣除当前范围中明确点名的身份。协议要求角色按条件和失败本身识别裁定：相同条件下的同一失败只能列 advisory，即使引用另一条出处；同一位置的另一种失败仍可用自己的证据和出处阻断。指挥不得要求修理已裁定的失败；worker 仍要遵守原义务，若修一项必需问题会使另一项成立或破坏任务义务，应返回 `blocker_kind=operator`，逐项引用陈述并给出同条件下的具体冲突例子。裁定理由只解释点名的问题，不能用作出处，也不会增减义务。运行时按身份扣除，语义上是否属于同一失败由审阅者判断。批准仍须符合审阅契约及当前轮次的覆盖门。

## 依赖副本清单

`prepare-run RUN --manifest FILE` 先只读预检 run ID、台账和清单的静态形状，再初始化私有状态并取 run 锁。锁内核对主检出源文件、当前 HEAD、worktree Git 绑定、所有已登记派发和命令进程。仅接受当前台账版本（22）的 `paused` / `awaiting_approval` run，没有待消费候选、审阅、待发布的修订、未完成的整体验证或整体审阅等阶段（`resume --no-dispatch` 可能暂停在一次整体尝试中间；放进忽略目录的依赖不改变快照摘要，整体审阅会沿用缺依赖时的验证结果）；其他版本的台账被拒绝。已接受任务和预算不改变。

清单示例（HEAD 和 SHA256 必须替换为实际值，mode 是十进制 POSIX 权限）：

```json
{"schema_version":1,"run_id":"run_0123456789abcdef","head":"<current expected HEAD>","source_root":".","max_files":1,"max_bytes":1048576,"files":[{"source":"deps/input.dat","destination":"vendor/input.dat","sha256":"<64 lowercase hex>","mode":420,"type":"file","ownership":"input_copy"}]}
```

源为主检出中的普通独立文件；目标必须在隔离 worktree 中、被 Git 忽略且未跟踪。拒绝符号链接、硬链接、保留路径、隐式凭据路径、源目标重叠和未知已有目标。首次准备在锁内先探查实际目标布局，核对已存在目标、名称冲突及可观察的卷规则；从实际目标父目录查询规则；需要时在同设备且命名规则匹配的私有目录试探名称。规则未知而有潜在等价冲突时拒绝；规则未知但无冲突时按现有正式发布路径处理。目标工作树只在正式复制时创建副本。能在这一步确认的冲突可修正清单后重试。没有旧登记时，通过这些检查才把清单摘要写入台账，再写冻结清单与初始回执，然后开始正式复制；只有实际创建才暴露的拒绝仍可能在冻结后出现。已有发布回执时，只按已冻结的同一清单恢复，不重新冻结或换清单。

正式复制先记录意图与临时文件，再登记发布身份、发布目标并完成回执；源和副本不共享 inode。恢复和清理用登记的设备号、inode、大小、模式与 SHA-256 核对身份，不能只凭相同内容接管文件。文件系统复用 inode 且其余登记字段全等时，这些字段无法区分先后两代文件。resume 与派发前均核验登记副本；前置核验失败不新增 worker 次数。

清理默认只读预览。`cleanup-run RUN --remove --remove-input-copies` 在终态与进程退出、HEAD/Git 绑定门禁通过后，整批预检源和副本未改变，再逐项记录删除意图和结果。未知或改动的文件保留；未被忽略的遗留文件仍会阻止整个 worktree 删除，其他被 Git 忽略的文件只在同时加 `--remove-ignored` 时随工作树删除（`--remove-ignored` 不能代替 `--remove-input-copies`：登记的副本还在时照样阻止）。中断可能留下已删/未删回执，重复执行仅恢复同一意图。此机制不认领构建产物、不运行任意 setup，也不将忽略的可编辑源码导入任务。

## 单次监督

`supervise -- run ...` 或 `supervise -- resume RUN ...` 启动一次 Harness CLI（固定为当前解释器的 `-m harness`），独占一个 operation ID（可用 `supervise --operation-id ID` 指定），继承 stdio，并把真实的启动失败或 `wait()` 退出码写入 `.harness/supervision/<supervision_id>.json`；回执另输出到 stderr。`supervise` 的退出码等于子进程退出码（被信号终止时为 128 加信号值）。它不重启、不自动恢复；监督进程本身被强杀时回执可能没有更新；父进程退出不证明 broker 子进程已退出（回执的 `broker_processes` 固定为 `unknown`）。写回执失败时，若已有异常正在传播，失败只作为附注写到 stderr，原异常照常传播。

## 角色工具参考

### 只读 harness MCP

三种角色都能使用内置只读 `harness` MCP：`memory_search`（`query` 与 `key` 二选一）、`memory_read`、`skill_list`、`skill_read`、`run_status`，以及下面的文件工具和 `git_query`。它不写文件，没有记忆写入工具。

- `file_sha256({path})`：普通文件的 SHA256 与字节数，上限 1 GiB。
- `json_check({path})`：严格解析 UTF-8 JSON（上限 8 MiB），拒绝重复 key 与非有限数，返回 `valid`、根类型、值数量、摘要和可用的错误位置；非法内容是 `valid=false` 的证据。超出 Python 可表示范围的浮点数返回 `valid=false`；嵌套深度等解析能力限制返回工具错误。
- `file_diff({left,right})`：用 Python difflib 比较两个普通文件（各上限 8 MiB），返回两边摘要、差异与二进制标志，文本 diff 上限 24,000 字符并报告截断。

相对路径锚定 run 工作树，绝对路径可读工作树外的证据；解析符号链接后只读普通文件，不启动子进程、不运行 Git 过滤器。

### git_query

`git_query({argv})` 在 run 工作树上执行一条固定形式的只读 Git 查询，不经 shell、pager、网络，不写对象或索引。argv 必须整串匹配下表某一行，选项按所列顺序：

| 形式 | 实现 |
| --- | --- |
| `git ls-files [-z] [--deleted] -- <path>...` | `git ls-files` |
| `git ls-tree -r <rev> -- <path>...` | `git ls-tree` |
| `git rev-parse [--verify] <rev>` | `git rev-parse` |
| `git log -1 --format=%H -- <path>` | `git log`，附加 `--no-show-signature --no-ext-diff --no-textconv` |
| `git show <rev>:<path>` | `git cat-file blob`，返回原始 blob，不经 textconv |
| `git hash-object --no-filters -- <path>` | 不运行 Git 的 `hash-object`：先用 `git rev-parse --show-object-format` 确定对象格式，再从工作树根逐级 no-follow 打开文件，在 Python 中计算 blob 摘要，不写对象；最终项必须是普通文件，最大 1 GiB；拒绝链接、FIFO、设备和目录 |
| `git cat-file -e\|-t\|-s <rev>[:<path>]` | `git cat-file` |

参数规则：

- `<rev>` 整串匹配 7–64 位十六进制、`HEAD`、`HEAD~N` 或 `HEAD^N`（N 为 1–4 位十进制）；分支名、`@{…}`、`..`／`...` 范围、`HEAD~1junk` 都拒绝。
- 路径按字面解释（Git 字面 pathspec，`*`、`?`、`[`、`]` 不作通配，`:(…)` 魔法拒绝），必须是仓库相对路径，最多 128 个；拒绝空路径、空段、`.`／`..` 段、绝对路径、以 `-` 或 `:` 开头的路径、NUL 和看起来像 shell 运算符或重定向的参数。
- 含 `--` 的形式（`ls-files`、`ls-tree`、`log`、`hash-object`）中，`--` 必须恰好出现一次，且在规定位置，之后不能再有选项；`rev-parse`、`show`、`cat-file` 不接受 `--`。argv 最多 134 项，每项最多 4,096 字节。
- 执行时显式指定 git-dir／work-tree，固定 `--no-pager --literal-pathspecs`。表内是严格只读查询，使用 Harness 的 Git 固定设置（见[不变量 16](design.md#不变量)），关闭 fsmonitor、hook、签名显示与 Git 自身的网络传输，不运行内容过滤器。

输出有两个上限。**保留上限 1 MiB**：`stdout` 最多返回前 1 MiB（截断时按完整 UTF-8 字符，无法解码时用 base64 并设 `stdout_encoding`），超出时 `stdout_truncated=true`。**观测上限 64 MiB**：超过保留上限后继续读取并计入 `stdout_bytes` 与 `stdout_sha256`，直到输出结束、任一管道读满 64 MiB 或 30 秒超时。输出正常结束时 `observed_complete=true`，`stdout_bytes` 与 `stdout_sha256` 覆盖完整输出；读满观测上限（恰好 64 MiB 也算）或超时时终止整个进程组，`terminated` 为 `output_limit` 或 `timeout`，`exit_code=null`，`observed_complete=false`，字节数与摘要只覆盖已观测的前缀。其他字段：`form`、`implementation`（`git` 或 `python_blob_hash`）、`git_args`、`stdout_returned_bytes`、`retain_limit_bytes`、`observe_limit_bytes`、`stderr`（保留前 64 KiB）与 `stderr_truncated`；`hash-object` 另有 `object_format`、`file_bytes`、`file_sha256`。

表外的 argv 不执行，直接返回工具错误。**已覆盖**指以下四处把 `cwd` 为 `.`、argv 能被该函数解析的命令算作已满足：计划的 `required_commands` 与 `self_checks`、续作命令请求、环境更新的 `worker_command` 检查（只靠内置覆盖通过时，报告的这一项带 `coverage: "builtin_git_query"`；同一条命令已有显式授权时没有这个字段）、`permission-diagnostics` 的 `builtin_coverage`（`covered`、`form`，`meaning` 为 `capability_available_not_executed`）。`git_query` 只在工作树根执行，同一 argv 带其他目录不算已覆盖：`builtin_coverage` 此时是 `{"tool": "harness.git_query", "covered": false, "reason": "git_query runs only at the worktree root"}`，这样的命令需要显式授权，授权后经 broker 在那个目录执行。已覆盖只表示能力存在，不表示查询已执行或成功，也不是 Bash 或命令 broker 授权；管道、重定向和表外选项都不算已覆盖。`local_exact_command_match` 与 `configured_sources` 只表示配置里有目录与 argv 都相同的命令。`permission-diagnostics` 的 `--command-json` 一出现就比较，值必须是命令对象 `{"cwd": …, "argv": […]}`；`null`、空串与数组都被拒绝，不当作没给。

### worker 命令与删除

只有 worker 有 `harness_commands` MCP。配置条目只给 broker 授权，不生成 Bash 规则：Harness 为 Claude worker 生成的 `--settings` 里，以 `Bash(` 开头的放行规则恰好是只读前缀各自的 `Bash(<前缀> *)`（参数只能接在 `--` 之后），与配置里有哪些命令无关。broker 回执只记录经 broker 的执行，不记录 worker 经 Bash 执行的命令。argv 落在只读前缀里的配置命令（例如 `{"cwd": "app", "argv": ["ls", "--", "src"]}`）预期仍可经 Bash 执行。这项只读能力独立于项目配置，在 Bash 会话当时的目录里执行（可能与配置的 `cwd` 不同），不提供 OS 隔离。配置中其余命令应经 broker 执行。A4 的真实权限夹具核对了配置命令经 Bash 被拒与 `ls -- .` 获准，见[验证记录](validation.md#真实账号上的检查提交-b41c9ee)。

`list_commands` 列出每条已授权命令的 `command_id` 与 `command`（`{cwd, argv}`）；命令 ID 是（目录，argv）规范 JSON 的 SHA256，同一 argv 在两个目录有两个 ID。`run_command({command_id})` 在命令的目录里执行 `verification.commands` 和 `permissions.worker_commands` 中与 ID 对应的完整 argv，每次调用都是新的执行，不能附加参数或改目录、env，不经 shell。broker 在命令的环境中设置 `HARNESS_RUN_BASE`，使脚本可以引用 run 的起点提交。下面的结果都以单一故障为前提，见[设计：隔离与进程](design.md#隔离与进程)。准入时 broker 以 no-follow 打开工作树根，在这个已打开的根上核对 Git 绑定（根下的 `.git` 经同一个描述符读取），并要求它是建清单时记下的那个目录（清单的 `root_identity`）；任一项不符是工具错误，不写 journal 与回执，命令不启动。然后从这个根逐级以 no-follow 打开命令目录：某一段不存在、不是目录（例如普通文件）、是符号链接、没有权限（`EACCES`、`EPERM`）或名称过长，或者子进程进入已打开目录的 `fchdir` 失败（例如没有搜索权限）时，命令不启动，回执记 `exit_code: null`、`termination_reason: "start_failed"`、`exit_confirmed: true`、`evidence_complete: true`，原因写在 `error` 与 stderr 捕获里；这不是工具错误，同一派发里之后的调用照常准入。逐级打开时遇到其他本地 I/O 错误（例如 `EIO`）时命令同样不启动，但回执记 `termination_reason: "error"`、`evidence_complete: false`，同一派发里之后的调用在准入时因命令证据不完整被拒（工具错误）。回执的 `command` 等于清单里该 ID 的命令，不相等时之后的调用按命令证据不完整被拒。字面 `*` 和换行原样传递；管道或重定向需要显式授权完整的 `{"cwd": …, "argv": ["/bin/sh", "-c", "固定脚本"]}`，子目录写进 `cwd`，不要在脚本里 `cd`。正式 worker 派发的单条命令时限取该派发在台账中保存的 `call_limits.verify_timeout_seconds`，实际可用时间还受父派发剩余时间减去 2 秒收尾余量的约束。用 `resume RUN --limit verify_timeout_seconds=N` 提高本 run 的上限后，后续新派发采用提高后的值，已有派发沿用各自的快照，见[运行期上限](recovery.md#运行期上限)。没有关联 run 台账的独立工具联调才从有效配置的 `runtime.verify_timeout_seconds` 取单条命令时限。

`delete_path({path})` 只在 worker 派发有当前任务范围时出现，删除一个文件：`path` 是字面的仓库相对路径，必须精确等于 HEAD 中已跟踪的普通文件（模式 `100644` 或 `100755`），并匹配任务的 `allowed_paths`。路径最多 4,096 字符；拒绝绝对路径、空段、`.`／`..` 段、NUL、首段为 `.git`、`.harness`、`.codex`、`.claude` 或任一段为 `.git` 的路径（按折叠后的名称比较：不分大小写，并按 Unicode 规范化；与规划和接受时的受保护根判定是同一条规则），以及未跟踪文件、目录、符号链接和子模块；不删除目录或空的父目录，也不移动文件。

`delete_lines({path, start_line, end_line, sha256})` 同样只在有当前任务范围的 worker 派发中出现，沿用上述字面路径、受保护名、`allowed_paths` 与 no-follow 规则。文件须为 HEAD 中已跟踪的普通文件，或被 Git 枚举为候选新增的普通文件（索引中的新增文件，或未跟踪且未被忽略的文件）。使用 `harness.file_sha256` 取得编号所依据的原字节摘要，或使用同一文件上一次成功调用的 `result_sha256`。传入 64 位小写十六进制摘要和两个整数，满足 `1 <= start_line <= end_line`，两端都包含在内。摘要过期（`stale_sha256`）、越界或文本条件不符时，在改写前拒绝。同一文件有多段要删时，先删最靠近文件末尾的段，前面的行号仍然有效。

文件须为至多 8 MiB 的 UTF-8，拒绝 NUL 和未与 LF 配对的 CR。按 LF 划行，CRLF 随整行一起删除，末行可以没有 LF，文件末尾的 LF 不另算一行。开头的 BOM、保留行的原字节和文件权限位保留。完整替换文件在 dispatch 的私有调用目录准备，最后一次核对通过后以一次 `renameat` 换入，工作树里没有临时文件。跨文件系统的 `EXDEV` 记为 `failed`、`deleted: false`，原文件保持原状。

删除立即生效，审阅和接受门禁只决定候选能否被接受，不能撤销删除。保证见[设计的不变量 26](design.md#不变量)，不保证（并发改名）见[仍需明确的限制](design.md#隔离与进程)。

每次调用（命令或删除）都先在 dispatch 的 `command-staging/` 中准备目录并写好完整的 `process.json`，再一次原子改名进 `commands/<32 位十六进制>/`；发布之前不启动子进程、不删除或改写任何文件。发布失败或在发布前被杀时，`commands/` 里不会出现残缺目录，恢复不受影响；残留的准备目录不参与枚举，也不自动回收。命令记录包括 `output.stdout`、`output.stderr` 与 `receipt.json`。取消在回执发布前结算，回执只发布一次。broker 在回执写完后才送达仍挂起的信号，此时结束连接而不向调用方返回本次响应，磁盘回执仍用于准入与封存。写入报告错误时读回核对，字节相同则认作已发布，确认没有写入则返回证据不完整；无法确认则结束连接并在 stderr 诊断。

删除记录的 journal 命令 ID 为 `delete_path`，在最后一次核对前写入 `delete-intent.json`（路径、HEAD、原文件 SHA256 与字节数、时间），结束后写入 `receipt.json`，其 `outcome` 为 `deleted`、`refused`、`failed` 或 `concurrent_change`，并带 `deleted`、`sha256`、`bytes`、`concurrent_change`。只有 `deleted` 不是工具错误。`delete_lines` 使用 journal 命令 ID `delete_lines`，在最后核对前写入 `delete-lines-intent.json`，记录路径、HEAD、行区间、原文／删去部分／替换结果的 SHA256 与字节数、文件权限位和时间。回执沿用四种 `outcome`，保留这些摘要并记录给定的 `expected_sha256`、原行数 `line_count`、删去部分首末行各最多 200 个字符（去掉行尾）、拒绝原因 `refusal` 和意图文件摘要。应结合 `deleted` 判断替换是否已发生，例如改名之后出错仍可记为 `failed`。两个删除工具没有命令子进程，journal 自发布起为 `exited`、`exit_confirmed: true`。

每个派发的命令清单 `commands.json` 是 manifest 版本 4，含起点提交 `run_base`（绑定 run 时每次调用与台账核对，未绑定时为 `null`）、工作树根 `worktree`、建清单时根目录的身份 `root_identity`（`[st_dev, st_ino]`，`run_command` 与两个删除工具共用）、命令条目 `{command_id, command}` 与由两个删除工具共用的任务范围 `delete_scope`；broker 拒绝其他版本与不合格的命令条目。准入锁随清单创建，broker 只打开已有锁；发布 journal 前的准入拒绝不留证据文件。三种操作共用既有证据检查，先前任一调用的回执有 `evidence_complete: false` 时，三种操作的后续调用都会被拒。所有恢复和清理都核对这些子进程记录，父 dispatch 退出不能证明命令已退出。

## 真实账号联调

以下入口使用配置中的真实模型与账号额度，与离线测试分开记录；离线测试不能证明这些调用已执行或通过。

```bash
python3 -m harness smoke
python3 -m harness smoke --commander fable
python3 -m harness.permission_smoke --repo /abs/project
python3 -m harness.tool_smoke --repo /abs/project
```

这四个入口都只读操作者配置（`--config`，默认是源码目录的 `harness.toml`），不读项目配置，验证命令与 worker 命令由各自设置。

- `smoke` 在临时 Git 仓库由真实指挥生成计划，再调用执行者、任务审阅者和整体审阅者，运行真实测试；不改动本仓库。它用真实的 `CLIBackend`，所以也运行两家的额度探测（见[额度](#额度)）；离线测试只用桩可执行文件，不证明探测在真实 CLI 上可用。
- `permission_smoke` 在 `--repo` 的 `.harness/permission-smoke/` 建立专用现场，检查工作树内读写、已配置命令经 Bash 被拒（配置命令不是 Bash 规则）、额外参数、只读前缀与配置命令的交集（同样被配置的 `ls -- .` 经只读前缀允许）、工作树外读写和 `.git` 修改。每个用例该放行还是拒绝，由 `prepare_fixture` 记录。A4 于 2026-11-25（PST）在 Claude Code 2.1.332 上使用真实账号通过了这套夹具的 20／20 项检查，见[验证记录](validation.md#真实账号上的检查提交-b41c9ee)。通过要求实际工具调用、工具结果、对应的 `permission_denials` 和文件内容一致，模型自称“已拒绝”不算证据。专用命令替换项目命令，外部 MCP 关闭。默认超时 180 秒、最多 16 轮、预算参数 1 美元，可用 `--timeout`、`--max-turns`、`--max-budget-usd` 调整。
- `tool_smoke` 让配置的 Claude worker 调用 broker（根目录命令、显式管道、子目录 `sub` 里的命令，以及目录不存在、得到未启动回执的命令）、文件工具、`git_query`（`ls-tree`、`hash-object` 与一条被拒绝的 argv）和 `delete_path`（范围内删除与范围外拒绝），核对工具结果与文件；默认最多 20 轮。按行删除夹具要求 Claude 对已跟踪的三行文件 `lines.txt` 先以错误摘要调用 `delete_lines`（`delete_lines_stale`），得到 broker 工具错误与 `stale_sha256`；再以正确摘要调用同一工具（`delete_lines_in_scope`），删除第 2 行。检查核对每次传入的路径、整数行号和摘要、工具结果与磁盘回执一致、每次调用各一条记录，以及替换结果的 SHA256 和最终文件内容。通过这组真实调用可确认实际 Claude CLI 能把整数行号交给工具并完成这两条路径。夹具指定具体调用，worker 在日常任务中是否主动选择该工具须由任务回放验证；夹具没有测试并发写入或改名。

结果只覆盖这组现场和实际 CLI 版本，不证明完整命令白名单或 OS 隔离。已执行的联调记录在[验证记录](validation.md)。在 Claude Code 会话里运行这些入口（或 `run`／`resume`）时，会话的环境变量照常传给子进程（见[限制](design.md#额度探测统计与等待)），建议在普通终端里运行。
