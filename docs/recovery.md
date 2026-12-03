# 恢复与操作者出口

本文写给处理停止 run 的操作者：看到哪种停止信息，该做什么，用哪个命令。它只适用于台账版本 22 的 run。保存顺序、子状态的设置与清除见[设计：状态转换](design.md#状态转换)，日常命令见 [README](../README.md)。

- [通用规则](#通用规则)
- [恢复选项与互斥](#恢复选项与互斥)
- [阻塞状态与操作者出口](#阻塞状态与操作者出口)
- [恢复步骤](#恢复步骤)
- [不能自动恢复的窗口](#不能自动恢复的窗口)

## 通用规则

- 先看 `status RUN`：它给出状态、停止投影 `stop`（类型、标题、出口命令与诊断摘录）、预算（`budgets`、`budget_explanation`、`remaining_model_calls`）、worker 结局计数 `worker_outcomes`、待答决定 `pending_decisions`、续作 `continuation`、缺失命令 `missing_command_requirements`、范围边界 `scope`（有已判定合格而未落地的提案时含即时重算的 `scope.held`）、最近环境阻断 `last_environment_blocker`、未接受任务当前的任务约束 `task_constraints`（见[任务约束](#任务约束)）、返工记录 `rework`（按任务的 `rework.tasks.<task>` 与整体的 `rework.final`，只读台账，不批准、不关闭问题、不改变预算）、台账最后记录的步骤 `ledger_stage`（不证明进程仍在执行，见[页面](operations.md#页面)）、额度等待记录 `quota_wait`（等待期间）和运行期间账号额度的观测变化 `quota`（见[额度](operations.md#额度)）。`status RUN --full` 输出完整台账。run ID 格式有效时，`status RUN` 与 `status RUN --full` 都先在 stderr 第一行写出读取的检出与状态目录，这一行不进 stdout。
- 每个出口都沿用同一 run 的累计预算、证据和接受条件。读得出的拒绝、停止和阻断不会被丢弃；无效输出不是结果，由新调用重做，其中仍可辨认的否决照样有约束力（见[无效输出与自动重做](#无效输出与自动重做)与[审阅冲突](#审阅冲突)）。同一快照上重复 `resume` 只会得到同样的停止，或消耗新的调用。
- 出口可以是继续，也可以是保留现场后 `abandon`。`abandon` 与 `resume` 一样先经过 `load_run`：加载时核验的证据（见[证据损坏](#证据损坏)）被删改时，两者都被拒绝。
- `resume` 与 `run` 一样读操作者配置与项目配置（项目配置缺失时同样拒绝，见[统一入口](operations.md#统一入口)）。两份配置中的上限键只设置新 run 的起始值，两份文件仍完整校验，合法的上限改动不会改变已启动的 run。现有 run 通过 [`--limit`](#运行期上限)提高。项目配置的 `permissions.worker_commands` 可增加精确命令（以目录与 argv 为单位），可重排，保留所有已有条目及其重复次数。额度等待上限 `quota_wait_max_seconds` 可调高、调低或设 0 关闭。恢复对照台账上次采用的 `adopted_config`，采用变化时更新它并记录 `resume_config_changed`。模型与角色、共享资产、记忆和验证配置按创建时的 `config_snapshot` 与共享资产摘要核对。等价的有效配置可来自不同路径的操作者配置，台账的 `config_path` 始终记录创建时的路径。
- 恢复先核对共享资产与计划文件，记下 `--confirm-exited` 的确认，再确认旧进程退出、核对 Git 绑定、索引与 HEAD，之后才登记本次的其他恢复输入；这些检查失败时，答复、范围、配置采纳、上限提高、首版批准、环境更新、拒绝与对审阅冲突的选择都不写入，但同一条命令里已经保存的退出确认与审计照常保留。例外：已返回而未登记的指挥提问在 HEAD 门禁之前完成登记（见[指挥提问、修订与范围](#指挥提问修订与范围)），之后的回答与执行仍先过 HEAD 门禁。
- 外层自动化会话的权限边界见[外层 agent 操作说明](operations.md#外层-agent-操作说明)：新增权限、预算或需求选择要向用户请求；任务约束的措辞与对审阅冲突的选择都由所有者决定。

## 恢复选项与互斥

| 选项 | 用途 |
| --- | --- |
| `--approve-plan REQUEST_ID` | 批准这个请求对应的待定首版；从 `stop.source.request_id` 取身份，通过门禁后发布 |
| `--step` | 最多接受一个任务后暂停 |
| `--limit KEY=VALUE` | 按绝对值提高此 run 的上限，可重复，整批校验后保存（见[运行期上限](#运行期上限)） |
| `--no-dispatch` | 照常预检与结算，下一步要新派发模型时暂停为 `paused`，不调用模型（见[任务约束](#任务约束)） |
| `--confirm-exited DISPATCH_ID` | 记录操作者核实的退出确认，可重复 |
| `--environment-update FILE` | 登记环境事实与只读检查 |
| `--operator-decision FILE` | 回答决定请求，可重复，整批校验 |
| `--reject-request FILE` | 拒绝已判定合格而未落地的指挥提案（修订或首版）、当前续作请求，或审阅冲突里的合格批准；文件 `{request_id, reason}` |
| `--accept-review CONFLICT_ID` | 接受审阅冲突里的合格批准（`CONFLICT_ID` 取停止的 `source.request_id`）；只登记选择，其余接受门照常检查（见[审阅冲突](#审阅冲突)） |
| `--scope PATTERN` | 扩大 run 的范围边界，可重复（也可写成 `--scope=PATTERN`）；只接受具体路径、字面子树 `p/…/**` 或 `**`；与答复、上限提高、本次采用的配置在一次保存里生效 |
| `--reverify` | 本次恢复首次进入整体验收时重验失败快照；可与 `--operator-decision` 同用（答复先整批登记，再重验）；已返回的指挥决定存在时拒绝；不绕过整体审阅的拒绝 |
| `--operation-id ID` | 指定操作记录 ID |

互斥规则（违反时在写入台账与任何恢复输入之前拒绝；CLI 的操作记录照常记下这次拒绝）：

- `--reject-request` 不能与其他修改选项合用（`--confirm-exited`、`--step`、`--no-dispatch`、`--limit` 除外），也不与 `--accept-review` 同用。`--reject-request` 不与 `--scope` 同用：同一次调用里先扩大再拒绝与先拒绝再扩大结果不同。
- `--accept-review` 在修改选项里只能与 `--step`、`--no-dispatch`、`--limit` 同用。对审阅冲突的选择（`--accept-review`，或 `request_id` 以 `conflict_` 开头的 `--reject-request`）都不能带 `--confirm-exited`：先单独 `resume RUN --confirm-exited DISPATCH_ID` 结算退出，run 再次停在这次冲突时再选择。
- `--operator-decision` 不能与 `--environment-update` 合用；答复含 stop 时不能带 `--reverify`（stop 答复使本次恢复立即停止，重验不会发生）。`--operator-decision` 可以与 `--scope` 同用（一次保存）。
- `--environment-update` 不能与 `--reverify`、`--scope` 合用。
- `--approve-plan REQUEST_ID` 可与 `--step`、`--no-dispatch` 或 run 级 `--limit` 合用。批准、上限提高以及本次采用的配置同次保存。任务级上限在首版发布之后才可提高，事先提交会拒绝整个恢复输入批次。
- 已完成的 run 拒绝 `--confirm-exited`、`--scope`、`--environment-update`、`--operator-decision`、`--reject-request`、`--accept-review`、`--limit`；普通 `resume`（带 `--no-dispatch` 也一样）返回保存结果。已放弃的 run 拒绝 `resume`。

环境更新、操作者决定和续作拒绝只在安全边界接受（持有的指挥提案也有回执，所以持有期间它们都被拒绝；`--scope` 与提案拒绝不受这条限制）：以下待处理键都为空——`pending_task`、`pending_acceptance`、`pending_post_accept`、`pending_revision`、`pending_directive`、`worker_receipts`、`review_receipts`、`commander_receipts`。对审阅冲突的选择有自己的条件，见[审阅冲突](#审阅冲突)的“选择何时有效”；任务约束不经 `resume` 登记，见[任务约束](#任务约束)。

## 运行期上限

用 `harness resume RUN --limit task_attempts.TASK=6 --no-dispatch` 把尚未接受且当前上限低于 6 的任务提高到 6 次。提高先保存，随后照常结算。在下一次需要派发模型时暂停。结算遇到其他门禁时报告该门禁，达到完成门时直接完成。

- 支持 `task_attempts.TASK`、`final_rejections`、`max_agent_dispatches`、`context_chars`、`agent_timeout_seconds`、`verify_timeout_seconds`、`claude_max_turns` 和 `claude_max_turns_by_role.ROLE`。TASK 与计划的任务 ID 同格式：字母或数字开头，只含字母、数字、`_`、`-`，最多 64 字符。按已发布的 ID 原样匹配，区分大小写。首版未发布、任务不存在或已接受时分别以 `plan_unpublished`、`unknown_task`、`task_accepted` 拒绝。ROLE 为 `commander`、`worker` 或 `reviewer`。修订新增的任务从创建时的 `max_attempts` 起步。
- 值为一到九位十进制正整数，无前导零。可重复给出 `--limit KEY=VALUE` 或 `--limit=KEY=VALUE`。同键同值合并，同键异值或任何一项不合格时整批拒绝。CLI 的最大值为 999999999。TOML 上限键可以给新 run 配置更大的正整数。
- 降低当前有效值时整批以 `limit_below_current` 拒绝。轮数按整批合成，结果与参数顺序无关。已有角色覆盖只随该角色项提高。原来继承默认值的角色若指定为本批提高后的默认值，仍继续继承。若要在同批提高默认值的同时保留某个继承角色的旧值，可为这个角色显式给出旧值。
- 一批有效提高在 `limit_raises` 追加一行，含序号、当时的派发条目数和各键的旧值与新值。答复、范围、配置采纳和首版批准与提高同次保存。带审阅冲突选择时，提高与选择及其效果同次保存。提案拒绝、续作拒绝和环境更新在前述保存之后另行保存。
- 例如 `harness resume RUN --approve-plan REQUEST_ID --limit context_chars=160000 --no-dispatch` 同次保存首版批准与容量提高，随后结算并发布首版。首版尚未发布时，连同 `--approve-plan` 提交任何 `task_attempts.TASK` 会拒绝整个批次，批准与提高都不落账。
- 已登记的相同绝对值通常不再追加提高记录。唯一写入等值的情形是同批提高默认轮数时显式保留原先继承的角色旧值，重交该批次也不会再写一行。这个规则只适用于上限提高，其他恢复输入仍须符合各自的恢复条件。比如退回复审的冲突选择已经保存后，用普通 `resume` 或只带仍需提交的选项接续。再次带已失效的选择文件会按[审阅冲突](#审阅冲突)拒绝。
- 每次模型调用的 `call_limits` 在扣预算时保存，供该次后端与 worker 命令 broker 使用。之后提高上限不会改变已经开始的调用或已登记派发的失败依据，新派发才用当前值。

## 阻塞状态与操作者出口

“停止信息”是 `status RUN` 的 `stop.detail` 或 stderr 里 `harness: ` 开头的错误全文（节选；不含 `status` 写在第一行的位置行 `harness: 检出 …`）；CLI 报告有类型的停止时，通常先写错误全文和缩进的续行、原因行，再尽力写 `[harness-json]` 通知。按行首识别通知，其中省略 `detail` 与人读原因链。原因行也不进入操作记录。每个停止都有类型 `stop.kind/stop.reason`；外层按类型选择下表的行，`stop.exits` 给出可直接执行的出口命令，`data`、`source` 给出出口所需的身份（请求号、任务、派发、原件路径与摘要）。行标识是稳定的名字，`tests/test_stop_exits.py` 用它把行与走完出口的用例绑在一起；同一类型因情形不同（例如环境阻断的两条路由）分成几行。调用失败的停止（`provider_quota/*`、`provider_failure/*`、`budget/agent_timeout`、`budget/agent_turns`）在 `data` 里另给出只用于显示的事实，每项有自己的出现条件。取自原件的事实只在两份原件（`process.outcome.json`、`process.stdout`）都重新读到、且都与分类时的摘要相符时给出：`exit_confirmed` 在进程记录里是布尔值时给出，进程记录不完整时也给出；`api_error`、`terminal_reason`（符合标识符形状才给出）、`api_error_type`（CLI 的标准类型才给出）、存在而不能给出的标签字段名 `unrecognized_labels` 与 `http_status_state`（`missing`、`null`、`valid`、`invalid`）只在原件满足读信封的前提（见下一段）时给出；超时与启动失败只有 `exit_confirmed`。数值的 `http_status`（分类得到有效的 HTTP 状态时）与 worker 的 `attempt_charged`（这次调用是否计了工作尝试，取自台账）不取自重新读取，原件读不到或不符时仍保留。

`agent-turns` 与 `provider-quota` 到 `provider-failed` 这几行按 Claude 的错误信封分类，共同前提是：Claude 的调用正常结束，进程记录完整（退出已确认、有整数退出码、`evidence_complete` 为真、`cleanup_errors` 与 `errors` 为空），`process.stdout` 是显式的错误信封（能严格解码的 `type=result` 对象，`is_error=true` 或 `subtype` 以 `error_` 开头）。不满足这个前提时，这几行都不适用。满足前提时轮数用尽优先于标签分类：`subtype=error_max_turns` 是 `agent-turns`，不看标签字段（带 `api_error=connection_failed` 也一样）；其余信封才按各行的标签条件分类。

表的读法：类型后标“（操作）”的行是本次调用被拒或失败，停止值只在 stderr 与操作记录里，不写入台账（同一条命令里此前已保存的退出确认与审计照常保留）；其余行写入台账（`status RUN` 可见）。这个标记说的是该行的情形，同一类型在别的情形可能落在另一个边界（例如 `command-exit`、`head-changed`）。“出口命令”一列就是登记表给出的 `stop.exits` 模板：`RUN` 换成 run ID，`{dispatch_id}` 取自 `source.dispatch_id`，`{request_id}` 取自 `source.request_id`，`FILE`、`PATTERN` 由操作者填写；带〔`flag`〕的只在 `data.flag` 为真时列出，〔`!flag`〕只在为假时列出。“无命令出口”表示不给可执行的命令，按“操作者该做什么”处理；“非停止”的行不停止 run。

停止在落盘、上抛或重报之前会“定稿”：加载核验重跑一次，若此刻台账或加载核验的证据已不符，最终的停止就是那次加载失败（`evidence/load_integrity` 或 `runtime_failure/io`，`data.superseded` 记下原来的停止）。进入计划待批准的保存与普通 `resume` 对它的重报同样定稿：失败时本次调用以那次加载失败结束（退出 1），不是待批准、不是 0。

所以已落盘、已上抛或已重报的停止，在那一刻列出的 `resume`／`abandon` 不被加载核验挡住；加载核验失败时，`resume`、`abandon` 报告的是加载失败自己的类型，不列命令出口。出口不保证走到“操作者该做什么”预期的结果：别的门禁仍然生效，也可能得到新的停止（例如确认退出之后转到只能放弃的停止）；中断不做定稿。保证与不保证见设计的不变量 38 与[停止与出口](design.md#停止与出口)。

### 退出码

`run`、`resume`、`abandon`、`constrain`、`waive`、`status`、`watch`、`prepare-run`、`permission-diagnostics` 的退出码由停止类型查登记表得出，不解析文字：0 完成或操作者要求的暂停（`completed`、`paused`、计划待批准——包括未带 `--approve-plan` 的普通 `resume`，它返回 0 并重报同一停止）；3 run 自洽，有文档化的操作者动作或外部条件可解开；2 本次调用的输入不被接受（`invalid_input/*`、`config_mismatch/*`、`unsupported_ledger`，以及参数解析错误）；1 证据或现场与台账不符、Harness 自身失败、未分类；130 中断。`supervise` 自己拒绝参数时按登记表返回 2；子进程已启动并退出时沿用它的退出码。`cleanup-run` 仍按逐资源结果返回 0／1。0 不代表 `completed`，外层仍要读结果 JSON 的 `status`。缺少结构化通知时按退出码处理，例如参数解析错误给用法和退出 2，`cleanup-run` 一项受阻时可从 stdout 读逐资源结果。

上限停止的 `data.limit_key` 是 `--limit` 的键，`data.limit` 是本次比较的值（调用失败取派发条目的 `call_limits`），`data.limit_value` 是候选提高值。`data.limit_basis` 为 `next` 时再给一次额度，为 `lower_bound` 时按记录的剩余调用下界提高（后续审阅分批或返工仍可能需要更多），为 `required` 时取当前测得的最低需要值，为 `suggested` 时建议把时限或轮数翻倍。候选值最多为 999999999。只有候选值确实提高当前上限且足以通过这次门禁时，`stop.exits` 才列出提高命令。派发下界被截在最大值时，若还能放行一次调用，仍有提高出口。当前上限已达最大值、或这次门禁最低需要值超过最大值时，诊断说明原因并保留其他真实出口。

表中的 `limit_can_advance` 是投影条件。候选值须高于当前上限，而且须满足这次闸门已知的最小值，才会列为出口。缺少已知最小值的时限或轮数建议只比较当前上限。派发闸只检查下一次调用所需的额度，即使封顶后的剩余额度低于完工下界，也可能继续派发并在后来再次停止。未列出提高出口时，停止保留当前上限、候选值与原始证据，其他适用出口照常列出。

| 行标识 | 类型（`kind/reason`） | 退出码 | 停止信息或状态 | 操作者该做什么 | 出口命令（`stop.exits`） |
| --- | --- | --- | --- | --- | --- |
| `plan-file` | `invalid_input/input_schema`（操作） | 2 | `--plan` 文件被拒绝（此时没有创建 run） | 修正计划文件后重新 `run` | 无命令出口 |
| `plan-approval` | `plan_approval/initial_plan` | 0 | `计划等待明确批准` | 用 `status RUN` 核对待定计划与请求 ID。普通恢复重放同一原件，仍返回 0；批准后发布。也可明确退回或放弃 | `status RUN`；`resume RUN --approve-plan {request_id}`；`resume RUN --reject-request FILE`；`abandon RUN` |
| `supplied-plan-approval` | `plan_approval/supplied_plan` | 0 | `供给计划等待明确批准` | 核对这份供给首版并批准，或放弃 | `status RUN`；`resume RUN --approve-plan {request_id}`；`abandon RUN` |
| `plan-not-awaiting` | `invalid_input/plan_not_awaiting`（操作） | 2 | `首版计划未处于待批准状态` | 核对当前停止。首版持有时先处理范围或容量，进入待批准后再用请求 ID 批准 | `status RUN` |
| `plan-outside-scope` | `invalid_input/plan_outside_scope`（操作） | 2 | `--plan` 的模式无法证明在 `--scope` 声明的边界内（`data.gaps`、`data.suggested_scope`；此时没有创建 run、台账或工作树） | 修正计划，或调整 `--scope` 后重新 `run` | 无命令出口 |
| `scope-pattern` | `invalid_input/scope_pattern`（操作） | 2 | `--scope` 的条目不是具体路径、字面子树 `p/…/**` 或 `**`，或以受保护根开头（`.CLAUDE` 这类别名写法同样算；`data.patterns` 列出被拒的条目；整批拒绝，不创建或改写 run） | 改成合法形式后重试；一般 glob 的缺口用停止信息给出的建议条目 | 无命令出口 |
| `context-plan-lower-bound` | `budget/context_capacity` | 3 | 首次模型规划派发前，空任务表的整体审阅必要下界超限（`data.scope=final_review`、`data.empty_plan=true`） | 报告存台账，`--no-dispatch` 也会报告。容量足够后继续首版规划。列出的提高值只覆盖空表下界，计划本身还需空间 | 〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}`；`abandon RUN` |
| `commands-all-ready` | `missing_commands/all_ready_tasks` | 3 | `任务所需命令尚未授权`（全部就绪任务都缺），或 `missing_command_requirements` 非空 | 在项目配置的 `permissions.worker_commands` 加入精确命令（目录与 argv 都按 `data.missing` 里的原样）；`cwd` 为 `.` 的 `git_query` 形式表内的 Git 查询无需授权；停止期间不扣尝试与派发预算 | `resume RUN` |
| `commands-selected` | `missing_commands/selected_task` | 3 | 已选中的任务（待派发指令保留）在派发前缺少命令授权 | 同上；授权后同一指令派发，不重新决定 | `resume RUN` |
| `continuation-commands` | `continuation/commands_required` | 3 | `等待续作条件：{'kind': 'commands', …}` | 授权缺少的命令（`data.missing_commands`，每条带目录），或认为方案需修正时拒绝续作（交给同一任务的新 worker；`request_id` 取 `status RUN` 的 `continuation.request_id`）；要约束这个任务之后的做法时先 `constrain RUN FILE` 登记任务约束，续作 worker 也会收到 | `resume RUN`；`resume RUN --reject-request FILE`；`constrain RUN FILE` |
| `continuation-timeout` | `continuation/timeout_required` | 3 | `等待续作条件：TASK 请求单次时限至少 N 秒` | 把 `agent_timeout_seconds` 提高到请求下限，或拒绝续作；同样可先登记任务约束 | 〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}`；`resume RUN --reject-request FILE`；`constrain RUN FILE` |
| `environment-blocked` | `environment/worker_blocked`（`invalid_output=false`） | 3 | `worker 环境受阻：…（已截断…）。完整 worker 结果：PATH（SHA256 …）` | 读完整结果；修复环境；命令被拒时加入精确命令（目录与 argv）。合法的环境阻断不扣工作尝试。环境事实用环境更新说明；要约束这个任务之后的做法时用 `constrain RUN FILE` 登记任务约束 | `resume RUN`；`resume RUN --environment-update FILE`；`constrain RUN FILE` |
| `environment-checks` | `environment/checks_failed` | 3 | `环境前置检查未通过` | 让检查条件成立（本次没有启动 worker、没有扣尝试） | `resume RUN` |
| `operator-answer` | `operator_decision/answer_required` | 3 | `等待操作者决定：task_id=… request_id=…` | 从 `pending_decisions` 读问题与来源，做出选择；指挥提问（种类 `commander`）也是这一行，未答或答 stop 时不调度任何模型。所属范围仍有未裁定的阻断时，可从 `status RUN` 的 `rework` 取得问题身份，先裁定再答复 | `resume RUN --operator-decision FILE`；〔`reverify_available`〕`resume RUN --operator-decision FILE --reverify`；〔`findings_open`〕`waive RUN FILE` |
| `operator-answer-reverify` | `operator_decision/answer_required`（`reverify_available=true`） | 3 | 整体验证普通失败（不是超时）后指挥就此提问 | 修复环境后一次完成答复与同一快照重验；整体审阅的拒绝不给这条出口 | `resume RUN --operator-decision FILE`；〔`reverify_available`〕`resume RUN --operator-decision FILE --reverify`；〔`findings_open`〕`waive RUN FILE` |
| `operator-answer-waive` | `operator_decision/answer_required`（`findings_open=true`） | 3 | 发布停止时，问题所属范围仍有未裁定的阻断 | 用 `status RUN` 的当前返工记录核对身份，由所有者裁定，再另行答复问题。裁定后，若 `resume` 仍停在等待答复，会按最新台账重算 `findings_open` | `resume RUN --operator-decision FILE`；〔`reverify_available`〕`resume RUN --operator-decision FILE --reverify`；〔`findings_open`〕`waive RUN FILE` |
| `ask-head-changed` | `workspace_mismatch/head_changed`（`question_registered=true`） | 1 | 指挥提问期间 HEAD 被改：提问已登记，但恢复门禁先拒绝改动的 HEAD | 先恢复 HEAD（未恢复时答复被 HEAD 门禁拒绝），再答复 | `resume RUN`；`abandon RUN`；〔`question_registered`〕`resume RUN --operator-decision FILE` |
| `decision-conflict` | `invalid_input/conflicting_retry`（操作） | 2 | 提交多个决定时中断，之后换序重交出现 `immutable decision artifact conflict` | 用原来的文件、按原来的顺序重新提交（被拒的重交不写任何答复文件，也不登记答复） | 无命令出口 |
| `operator-stopped` | `operator_decision/operator_stopped` | 3 | `操作者已决定停止：request_id=…` | 要继续就对同一请求提交新的 continue | `resume RUN --operator-decision FILE` |
| `scope-revision` | `scope_extension/revision` | 3 | `指挥修订有模式无法证明在范围边界内（当前规则无法证明包含）：{…}；提案已持有，未调用模型` | 提案已判定合格、只缺范围：回执保留，普通 `resume` 只重报同一停止（同一 `request_id`，不调用模型）。核对 `data.gaps` 与 `data.suggested_scope`（建议条目可能比缺口宽，`data.widened` 标出；完整缺口见 `status RUN` 的 `scope.held`）后执行扩大命令，同一原件随后落地；或拒绝它（文件 `{request_id, reason}`，`request_id` 取 `source.request_id`），之后的指挥决定带 `rejected_proposals` | 〔`suggested_scope`〕`resume RUN {suggested_scope:scope_args}`；`resume RUN --reject-request FILE`；`status RUN` |
| `scope-initial-plan` | `scope_extension/initial_plan` | 3 | `指挥首版计划有模式无法证明在范围边界内…；提案已持有，未调用模型` | 同上；首版持有期间批准会被拒（`plan-not-awaiting`）。扩大范围并通过容量检查后，带 `--pause-after-plan` 的 run 进入待批准；拒绝时这份首版预写过的计划文件归档到 `plans/rejected/` | 〔`suggested_scope`〕`resume RUN {suggested_scope:scope_args}`；`resume RUN --reject-request FILE`；`status RUN` |
| `scope-supplied-plan` | `scope_extension/supplied_plan` | 3 | `供给的首版计划越出范围边界…；未发布、未调用模型`（`run --plan` 在首版登记之前中断，之后用 `resume --scope` 第一次声明或扩大了边界） | 供给计划没有回执可拒绝：扩大边界使计划在内，或放弃后用修正的计划重新 `run` | 〔`suggested_scope`〕`resume RUN {suggested_scope:scope_args}`；`abandon RUN` |
| `plan-evidence-ignored` | `plan_evidence/ignored_paths` | 3 | 供给首版的证据路径未跟踪且被 Git 排除（`data.paths` 按任务列出路径），尚未发布计划 | 修正命中的忽略规则后恢复，或放弃后用修正的计划重新 `run` | `resume RUN`；`abandon RUN` |
| `task-attempts` | `budget/task_attempts` | 3 | `<task> 已达工作尝试次数上限（已用 U，上限 N）；先看 status RUN 的 rework.tasks.<task>…`（`data.used`、`data.limit`、`source.task_id`） | 先看 `status RUN` 的 `rework.tasks.<task>`（或详情页的返工记录）：各次候选相对任务基线的规模、仍开着的问题的原始陈述、出处与连续 open 的候选数、指挥每次的理由。要改变做法时先 `constrain RUN FILE` 登记任务约束：只登记，不加预算，之后的普通 `resume` 仍停在这里；判断值得继续时用 `resume RUN --limit task_attempts.TASK=N` 为该任务再给一次额度，之后的调用都带着约束；下一次是指挥决定还是 worker 按台账推导（续作拒绝留下的指令仍在时，登记约束不作废它，`voided_directive` 为假，提高上限后第一次调用就是 worker）。当前任务有仍开着的合格阻断时，所有者可从 `rework.tasks.<task>.open_findings` 取身份，用 `waive RUN FILE` 登记裁定。裁定满足同候选重审条件时，普通 `resume` 可重新送审；否则继续返工仍须提高任务上限 | `status RUN`；〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}`；`constrain RUN FILE`；`waive RUN FILE`；`abandon RUN` |
| `final-rejections` | `budget/final_rejections` | 3 | `已达整体否决次数上限（已用 U，上限 N）；先看 status RUN 的 rework.final`（`data.used`、`data.attempt`、`data.limit`，以及 `source` 中的审阅原件） | 合格的整体否决已登记，下一次指挥决定尚未派发。核对 `status RUN` 的 `rework.final` 后，可以只为本 run 提高整体否决上限。整体仍有开着的合格阻断时，所有者可从 `rework.final.open_findings` 取身份，用 `waive RUN FILE` 登记裁定。裁定满足同候选重审条件时，普通 `resume` 可重新送审；否则继续返工仍须提高整体否决上限 | `status RUN`；〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}`；`waive RUN FILE`；`abandon RUN` |
| `dispatch-limit` | `budget/agent_dispatches` | 3 | `已达 run 模型派发次数上限（已用 N，上限 M）；如果之后全部一次通过，至少还需 K 次模型调用（下界…）` | 按 K 次（`data.minimum_remaining_calls`）的估算下界提高 `max_agent_dispatches`。封顶后仍有下一次的额度时，出口允许先继续派发。K 不逐批计入同一候选或整体快照的后续审阅，也不含指挥决定、返工与重做 | 〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}`；`abandon RUN` |
| `context-dispatch` | `budget/context_capacity` | 3 | `任务必要上下文 N 字符超过预算 M`（`data.scope=dispatch`） | 提高 `context_chars`（默认 120000）；看 `source.artifact` 指向的 `context-report.json`。必需问题行带原 finding 的完整陈述（`location`、`message`、`basis`，worker 另带 `suggestion`），不截短（任务审阅的一批最多 60 行）：陈述长、行多时也停在这里。超限发生在本地准备阶段，不产生 worker 尝试或反馈；唯一就绪、尚未尝试的任务在普通 `resume` 时仍直接派发 worker、不经过指挥（除非有待处理的反馈，或登记约束作废了指令而欠一次指挥决定），因此不能指望原 run 的指挥修订拆小它；无法提高时保留现场后放弃，用拆小后的计划另开新 run | 〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}`；`abandon RUN` |
| `agent-timeout` | `budget/agent_timeout` | 3 | 调用超时（进程记录的 `termination_reason=timeout`；worker 的这次调用已当场判定并计一次工作尝试） | 核对候选进展，再决定是否提高 `agent_timeout_seconds` | `resume RUN`；〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}` |
| `agent-turns` | `budget/agent_turns` | 3 | Claude 轮数用尽（信封 `subtype=error_max_turns`，worker 计一次工作尝试） | 核对候选进展，再决定是否提高该角色的 `claude_max_turns_by_role.ROLE` | `resume RUN`；〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}` |
| `final-timeout` | `verification/final_timeout` | 3 | `整体验证超时` | 修复环境或提高 `verify_timeout_seconds`；普通 `resume` 在同一快照重验 | `resume RUN`；〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}` |
| `dispatch-exit` | `process_unconfirmed/dispatch_exit` | 3 | `旧 dispatch … 的进程组仍存在` 或 `无法确认旧 dispatch … 已退出` | 核实该进程及其命令子进程已退出，不终止无关进程；终态 run 用 `cleanup-run` 的同名选项。`data.returned_unsealed` 为真时，这是一个已返回对象结果、尚未封存的 worker：未封存的结果事后不补认，确认之后只能放弃，所以不列 `resume`；为假时，确认之后 worker 的这次调用按原件判定（可重试、无效输出或未封存结果都可能） | 〔`!returned_unsealed`〕`resume RUN --confirm-exited {dispatch_id}`；`abandon RUN --confirm-exited {dispatch_id}` |
| `command-exit` | `process_unconfirmed/command_exit`（操作） | 3 | `Cannot confirm command process exited: …`。本行是恢复预检的拒绝；运行中发现时（例如 worker 返回、封存之前）同一类型作为 run 停止写入台账 | 用父 dispatch ID（`source.dispatch_id`）确认；已发布的调用没有可读的 journal 也停在这里，审计记录为 `journal_digest: null`，journal 重新可读即失效 | 〔`!returned_unsealed`〕`resume RUN --confirm-exited {dispatch_id}`；`abandon RUN --confirm-exited {dispatch_id}` |
| `provider-quota` | `provider_quota/usage_limit` | 3 | 供应商额度用尽（Claude 信封 `api_error=usage_limit_reached`，`api_error_type` 缺失、为 null，或为 `rate_limit_error` 而 HTTP 状态是 429、缺失或 null；`source.artifact` 是失败原件 `process.stdout` 与摘要），而且没有在进程内等过去（见[额度等待](#额度等待)）：`data.wait_reason` 写明为什么没等，`data.waits` 是本进程已完成的等待次数，判断走到哪一步就带到哪一步（`window` 选中的窗口、`resets_at` 它的重置时刻、`wait_seconds` 需要的秒数、`wait_limit_seconds` 配置的上限、`uncertain_windows` 对应不明的满窗口）。真实 CLI 的 run 另带额度样本：`data.quota_snapshot`（`available`、`unavailable`、`not_published`）、样本文件名 `quota_sample`、不可用原因 `quota_reason`，以及快照里已满（≥100%）的窗口与重置时刻 `full_windows`——账号观察，不是失败原因 | 等额度恢复后普通 `resume`；worker 的这次调用已当场判定，不计工作尝试，仍计入 `max_agent_dispatches`；额度未恢复时会再失败一次（那次失败照常先判断能否等待）。`exceeds_limit`：可调高 `quota_wait_max_seconds` 后普通 `resume`，不会“补等”这一次；`dispatch_budget`：先提高 `max_agent_dispatches`；`window_uncertain`、`reset_unknown`、`no_blocking_window`：快照证明不了该等到何时，自行判断时刻后 `resume`；`record_invalid`：快照里的时刻超出等待记录的范围；`not_running`：进入执行循环之前的失败不等（首版规划，以及恢复时重放已封存而未交接的 worker 结果所做的验证与任务审阅） | `resume RUN` |
| `provider-rate-limit` | `provider_quota/rate_limit` | 3 | 供应商限速（`api_error` 与 `api_error_type` 中一个是 `rate_limit_error`、另一个缺失、为 null 或也是它，或两个都缺失或为 null 而 `api_error_status=429`；`api_error=usage_limit_reached` 与 `api_error_type=rate_limit_error` 并存时不在这一行：HTTP 状态是 429、缺失或 null 时是 `provider-quota`，否则是 `provider-failed`）；额度样本字段同上 | 稍后普通 `resume`；worker 不计工作尝试 | `resume RUN` |
| `provider-overloaded` | `provider_failure/overloaded` | 3 | 供应商过载（`api_error` 或 `api_error_type` 为 `overloaded_error`，另一个缺失、为 null 或也是它） | 稍后普通 `resume`；worker 不计工作尝试 | `resume RUN` |
| `provider-authentication` | `provider_failure/authentication` | 3 | 账号认证或权限失败（`api_error` 或 `api_error_type` 为 `authentication_error` 或 `permission_error`，另一个缺失、为 null 或也是这两者之一） | 用 `doctor` 核对登录，修复后普通 `resume`；worker 不计工作尝试 | `doctor`；`resume RUN` |
| `provider-transport` | `provider_failure/transport` | 3 | 与供应商的连接失败：Claude 信封 `api_error=connection_failed`（按 CLI 的内部说明，连不上 API 主机或连接中途断开），没有响应体类型，HTTP 状态缺失或为 null，`terminal_reason=api_error` | 网络或代理恢复后普通 `resume`；worker 的这次调用已当场判定，不计工作尝试，仍计入 `max_agent_dispatches`，中途留下的改动经 `worker_recovery` 交给下一次 worker；外层操作者可以不问所有者直接恢复，连续至多 3 次（计数边界见 harness-operator 技能） | `resume RUN` |
| `provider-failed` | `provider_failure/invocation_failed` | 3 | 模型调用失败，CLI 信封报告了其他错误，包括两个标签字段指向不同类别、不认识的标签值、`stream_idle_timeout` 等未收入的种类，以及不满足 `provider-transport` 条件的 `connection_failed`（worker 计一次工作尝试） | 修复原因；worker 的这次调用已当场判定为可重试 | `resume RUN` |
| `provider-unknown` | `provider_failure/unknown` | 3 | 模型调用失败，原因未识别：没有进程记录或记录不完整、没有错误信封，或 Codex 角色的调用失败（Codex 不读信封；超时与启动失败仍按进程事实分别是 `agent-timeout`、`provider-start`）；worker 计一次工作尝试 | 修复原因 | `resume RUN` |
| `provider-start` | `provider_failure/local_start` | 3 | 模型 CLI 未能启动 | 恢复 CLI 后普通 `resume`（新的计费尝试） | `resume RUN` |
| `unsealed-return` | `evidence/unsealed_return` | 1 | `worker return interrupted before immutable seal; …; automatic retry forbidden`：输出能解码成对象结果，但没有封存——封存之前中断、CLI 非零退出、或封存前的本地检查失败（例如 worker 写了受保护的 `.harness`、改了工作树的 Git 绑定、或移动了 HEAD；原因在派发条目的 `error`，恢复预检另行报告绑定或 HEAD 的变化）；当场判定与恢复时都停在这里 | `--confirm-exited` 解不开；保留证据后放弃 | `abandon RUN` |
| `unsealed-unknown` | `evidence/unsealed_unknown` | 1 | 同上：派生的 `provider-result.json` 摘要与原件不符，或原件（`process.stdout`、`process.outcome.json`）超限或字节无法严格解码（判为 unknown）；解不出对象结果的输出不会停在这里，读文件时的系统错误也不会（见 `runtime-io`） | 同上 | `abandon RUN` |
| `invalid-worker-output` | 非停止 | — | worker 输出无效（结构、语义、界限、交接目标非法，或解不出对象结果） | 不停止：计一次工作尝试、回执结局 `result_rejected`，下一次尝试经指挥选择；同一任务用尽当前有效的工作尝试上限时，以 `task-attempts` 停止；该上限以创建时的 `max_attempts` 为起始值，可用 `--limit task_attempts.TASK=VALUE` 为该任务提高 | — |
| `invalid-blocker-environment` | `environment/worker_blocked`（`invalid_output=true`） | 3 | worker 的 environment 阻断只有界限检查失败（条目 `invalid_blocked`，反馈带 `output_error`） | 原结果进入反馈的 `worker`，按 `environment-blocked` 处理；不给尝试豁免 | `resume RUN`；`resume RUN --environment-update FILE`；`constrain RUN FILE` |
| `invalid-blocker-operator` | `operator_decision/answer_required` | 3 | worker 的 operator 阻断只有界限检查失败 | 按 `operator-answer` 答复；不给尝试豁免 | `resume RUN --operator-decision FILE`；〔`reverify_available`〕`resume RUN --operator-decision FILE --reverify`；〔`findings_open`〕`waive RUN FILE` |
| `invalid-blocker-task` | 非停止 | — | worker 的 blocked 输出结构或语义不合法（例如 `blocker_kind=operator` 而 `blockers` 为空），或 task 阻断只有界限失败 | 不停止：按 task 阻断交给指挥决定，反馈带 `output_error`，结构或语义不合法时不带原结果、不登记决定请求；不给尝试豁免 | — |
| `scope-violation` | `scope_violation/candidate_outside_scope` | 1 | `… 请先核对并清理越界修改，再 resume`（`data.path`、`source.task_id`） | 核对并清理范围外改动，不自动删除 | `resume RUN` |
| `protected-path` | `scope_violation/protected_path` | 1 | `任务修改了受保护路径：…`（`.git`、`.harness`、`.codex`、`.claude` 下，按折叠后的名称判定，`.CLAUDE` 这类别名写法同样算；`data.path` 是原始拼写） | 同上 | `resume RUN` |
| `special-file` | `scope_violation/special_file` | 1 | `候选含 Git 不能记录的特殊文件：…`（管道、套接字或设备；`data.path`、`source.task_id`） | 删除它或换回普通文件，不自动删除 | `resume RUN` |
| `redo-exhausted` | `invalid_output/redo_exhausted` | 3 | `<role> 输出连续两次无效：…；原件 PATH；普通 resume 重新请求，或 abandon` | 读原件与错误（派发条目的 `error`、`invalid_output`）。没有通过完整契约的审阅（例如 blocking finding 缺证据、出处或引文对不上）是无效输出，它可辨认的否决仍留在所审的候选上（见[审阅冲突](#审阅冲突)）；首次判定时首版计划超出整体审阅的必要上下文，或修订超出而已登记的计划装得下，同样是无效输出。普通 `resume` 是新请求，最多再两次调用 | `resume RUN`；`abandon RUN` |
| `review-conflict` | `review_conflict/unresolved_veto` | 3 | `候选上有 N 份未解除的否决（读得出但不合格的审阅），合格批准不能直接提交任务 T／完成 run；报告：PATH。所有者核对后接受…或附理由退回…；或 abandon`（`data.scope` 为 `task` 或 `final`，`data.outcome` 为 `commit_task` 或 `complete_run`，`data.vetoes` 列出否决的派发；`source.dispatch_id` 是批准） | 同一候选上没有通过完整契约的审阅留下的否决，没有被之后的合格拒绝解除，而合格批准晚于最后一份未解除的否决（先后怎样决定见[审阅冲突](#审阅冲突)）：任务的 `pending_acceptance` 保留，普通 `resume`（带 `--no-dispatch` 也一样）只重报同一停止（同一 `request_id`，不调用模型）。和所有者一起读 `source.artifact` 的报告后，接受这份批准，或附理由退回（文件 `{request_id, reason}`，`request_id` 取 `source.request_id`），或放弃；选择何时有效、之后会发生什么见[审阅冲突](#审阅冲突)。这里不能登记任务约束 | `status RUN`；`resume RUN --accept-review {request_id}`；`resume RUN --reject-request FILE`；`abandon RUN` |
| `invalid-original-changed` | `evidence/runtime_integrity` | 1 | `无效输出原始结果缺失或无法读取`、`无效输出原始结果已改变` | 上一次无效输出的原件被删改，在本地准备门禁的摘要核对处停止，不留派发条目；恢复原字节后普通 `resume`，或放弃 | `resume RUN`；`abandon RUN` |
| `head-changed` | `workspace_mismatch/head_changed`（操作） | 1 | `worktree HEAD 与检查点不同` 或 `接受分支与意图不符` | 核对检查点和 `pending_acceptance.intent`（如有），有 `data.accept_commit` 时可按[接受过程中断](#接受过程中断)恢复分支到父提交或意图提交后 `resume`，也可放弃 | `resume RUN`；`abandon RUN`；〔`question_registered`〕`resume RUN --operator-decision FILE` |
| `load-integrity` | `evidence/load_integrity`（操作） | 1 | 加载时核验的证据被删改（`worker packet artifact changed`、`worker schema artifact changed`、`evidence artifact disagrees with ledger` 等，见[证据损坏](#证据损坏)），或台账里保存的命令形状不合格（`运行台账 tasks[i] 的命令无效` 等）；运行中定稿得出时写入台账，`data.superseded` 记原停止 | 恢复原字节；不改台账摘要。`abandon` 同样被拒绝；无法恢复时保留 run 目录原样，另开新 run | 无命令出口 |
| `index-damaged` | `evidence/runtime_integrity` | 1 | 路径索引、输入索引或环境更新产物损坏（`path-indexes/`、`input-indexes/`、`environment/`） | 恢复原字节后普通 `resume`；无法恢复时可放弃 | `resume RUN`；`abandon RUN` |
| `candidate-changed` | `workspace_mismatch/candidate_changed` | 1 | `待派发指令的代码快照已变化`、`修订保留候选的代码或暂存区已变化`、`真实暂存区与接受意图不符`，或指挥决定回执绑定的候选与当前工作树不同 | 恢复原快照；若是真实暂存区遇到第三种状态，按[接受过程中断](#接受过程中断)核对并恢复暂存区。随后普通 `resume`，也可保留证据后放弃 | `resume RUN`；`abandon RUN` |
| `directive-mismatch` | `workspace_mismatch/directive_mismatch` | 1 | `待派发指令与已发布计划或候选不符` | 恢复台账与计划文件的原值后普通 `resume`，或放弃 | `resume RUN`；`abandon RUN` |
| `continuation-candidate` | `workspace_mismatch/candidate_changed` | 1 | `pending continuation candidate or task changed` | 恢复续作等待的候选后普通 `resume`（新 worker 继续原候选） | `resume RUN`；`abandon RUN` |
| `context-final` | `budget/context_capacity` | 3 | `计划的整体审阅必要上下文 N 字符超过预算 M`（`data.scope=final_review`，供给计划的发布门或已登记计划的预检；首次模型规划的空表预检见 `context-plan-lower-bound`） | 报告存台账。供给计划保留在 `original_tasks`，通过范围和容量门禁后进入待批准（启用 `--pause-after-plan` 时）或写入 `revision-0` 并发布 | 〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}`；`abandon RUN` |
| `proposal-capacity` | `budget/proposal_capacity` | 3 | `计划的整体审阅必要上下文 N 字符超过预算 M；…；已判定合格的提案保留` | 已判定合格的提案在重放时因运行条件（例如加入的命令授权加长了整体审阅的必要输入）超出容量，或指挥提案首次判定时基线在同一现场已超出（首版为空任务表，修订为已登记计划）（`data.baseline_chars`，例如许多仍为 open 的历史问题行；重做指挥输出消除不了）：回执保留，不记无效、不调用模型。提案同时有范围缺口时先停在范围持有（`scope-revision`、`scope-initial-plan`），扩大范围之后才报告这一行（重放同样先查范围）。普通 `resume` 直接重放这份原件（不先做已登记计划的整体审阅容量预检），容量仍不够时得到同一停止。用停止给出的 `resume RUN --limit context_chars=N` 重放同一原件，通过门禁后落地（启用 `--pause-after-plan` 的首版仍须批准）；或拒绝它 | 〔`limit_can_advance`〕`resume RUN --limit {limit_key}={limit_value}`；`resume RUN --reject-request FILE` |
| `plan-file-damaged` | `evidence/runtime_integrity`（操作） | 1 | `待应用的计划文件缺失或无法读取`、`…已改变`、`已发布的计划文件（revision-N）缺失或无法读取`、`…已改变`、`台账任务表与已发布的计划文件不符`、`已发布的计划文件（revision-N）的命令无效` | 恢复计划文件的原字节后普通 `resume`；`abandon` 不需要计划文件 | `resume RUN`；`abandon RUN` |
| `revision-head` | `workspace_mismatch/head_changed` | 1 | `应用修订前 HEAD 与已校验计划不符` | 恢复原 HEAD 后普通 `resume`（修订照常发布），或放弃 | `resume RUN`；`abandon RUN`；〔`question_registered`〕`resume RUN --operator-decision FILE` |
| `shared-assets` | `config_mismatch/shared_assets`（操作） | 2 | `共享规则、skills 或 MCP 已改变` | 恢复原版本的共享资产 | `resume RUN` |
| `wake-shared-assets` | `config_mismatch/shared_assets` | 2 | 同上，额度等待醒来后的前提核对发现的（等待期间改了共享资产）；之后没有调用任何模型 | 恢复原版本的共享资产后普通 `resume`；醒来后的核对与手工 `resume` 是同一组函数，HEAD、Git 绑定、计划文件、索引、加载核验的不符也按各自的行处理 | `resume RUN` |
| `config-changed` | `config_mismatch/immutable_config`（操作） | 2 | `配置已改变：…` | 按[通用规则](#通用规则)校正两份配置。固定值按创建时的 `config_snapshot` 恢复。worker 命令授权保留当前 `adopted_config` 中的全部条目及各自的重复次数；额度等待上限可调高、调低或设 0 | `resume RUN` |
| `binding-missing` | `workspace_mismatch/binding_missing`（操作） | 1 | `缺少已保存的 worktree Git 绑定` | 启动在绑定保存前被强杀或失败；放弃后重新 `run`，核对后手工 `git worktree remove` 并删除 `harness/<run>` 分支 | `abandon RUN` |
| `unsupported` | `unsupported_ledger/ledger_version`（操作） | 2 | `台账版本 N 不支持（当前版本 22）` | 当前版本不恢复、不放弃、不准备、不清理、不解释这份台账（见[终态与其他版本的台账](#终态与其他版本的台账)）；运行列表仍显示路径与版本；开始新 run，原始 JSON 用文件工具查看 | 无命令出口 |
| `busy` | `busy/run_lock`（操作） | 3 | `已有进程持有运行锁`。额度等待期间 `resume`／`abandon`／`constrain` 也会遇到：锁外读到的台账有 `quota_wait` 时，停止值带 `quota_wait_until`、`quota_wait_recorded_at` 与固定说明 `quota_wait_note`（记录不证明持锁的进程仍在等待），并列出 `status RUN` | 等另一个 `run`／`resume`／`abandon`／`constrain` 结束后重试原命令；看 `status RUN` 的 `quota_wait` 判断是否在等额度；要取消等待就中断那个进程（Ctrl-C 或 SIGTERM），再按 `interrupted` 处理。`cleanup-run` 遇到锁被占按逐资源结果返回 1 | 〔`quota_wait_recorded`〕`status RUN` |
| `setup-failed` | `verification/setup_failed` | 3 | `整体验证依赖准备失败` | 修复环境；普通 `resume` 用另一全新检出，同一尝试。准备命令的 `cwd` 不在 HEAD 中、也不由前面的准备命令创建时，每次 `resume` 都在同一 HEAD 的新检出里同样失败：`verification.*` 恢复时不能改，只能 `abandon` 后用改正的配置开新 run | `resume RUN` |
| `checks-modified` | `verification/checks_modified_files` | 3 | 验证或依赖准备修改了受检文件 | 让验证只读；验证生成的文件在 `info/exclude` 加精确模式 | `resume RUN` |
| `dirty-final` | `workspace_mismatch/dirty_final_workspace` | 1 | 工作树不是已接受提交的可提交映像：真实暂存区或按 Git 规则构建的工作树树不符，或建树失败；消息给出差异路径或 Git 错误（例如过滤器失败） | 恢复已接受提交对应的暂存区和工作树，或修好 Git 构建错误后普通 `resume`；也可放弃 | `resume RUN`；`abandon RUN` |
| `binding-changed` | `workspace_mismatch/binding_changed` | 1 | worktree 的 Git 绑定核对不通过，例如 `.git` 的指向被改、执行命令时工作树根不是绑定的目录；核对用的 Git 调用失败（例如超时）也报这一类，这时绑定未必改变 | 保留现场核对 | `abandon RUN` |
| `process-incomplete` | `evidence/process_incomplete` | 1 | 指挥、审阅或验证进程结束了，但退出观察留下清理或持久化故障 | 核实进程已退出。列出的只有放弃：确认退出修不好已记下的故障。按实际情形，`resume`（退出未确认时带 `--confirm-exited ID`）的结果不同：指挥或审阅进程正常结束、结果已返回而 outcome 未完整落盘时，`resume` 仍被拒；指挥或审阅调用没有返回结果（例如超时且清理出错）时，`resume` 丢弃无返回的意图并重新派发；验证命令进程（例如超时且清理出错）时，`resume` 重新执行验证 | 〔`!exit_unconfirmed`〕`abandon RUN`；〔`exit_unconfirmed`〕`abandon RUN --confirm-exited {dispatch_id}` |
| `runtime-io` | `runtime_failure/io` | 1 | 本地 I/O 失败（权限、句柄、设备、磁盘满）；逐级打开命令 `cwd` 遇权限拒绝时记 `start_failed`，不在此列。`status` 不能读取或枚举状态目录（例如权限、链接或 EIO）也报告此类型，`data.error_type` 给出错误类型 | 排查本地环境；证据未必损坏，不要“恢复原字节”；修好后重试原命令。worker 调用失败的判定读不出原件（持续的 `EIO`、权限）时也停在这里：系统读取错误不形成判定，回执保留，每次 `resume` 都重新判定，故障不消失就每次停在这里；故障只涉及这次尚未判定的原件、加载核验通过时，`abandon` 仍可用（它不判定），加载本身也读失败时 `resume` 与 `abandon` 都要先修复读取条件。结算未登记返回的指挥或审阅时，读取结果、终端捕获标记或补做终端取证遇本地 I/O 错误，也保留回执、停止写入或重新派发。计划准入的 Git 查询失败也停在这里。修复后普通 `resume` 重试同一份计划，模型提案保留未判定的回执 | 无命令出口 |
| `runtime-database` | `runtime_failure/database`（操作） | 1 | 记忆数据库错误 | 排查数据库；修好后重试原命令 | 无命令出口 |
| `runtime-invariant` | `runtime_failure/invariant`（操作） | 1 | 运行时一致性检查失败（例如另一写入者改了台账） | 保留现场报告 | 无命令出口 |
| `unclassified-harness-error` | `unclassified/untyped_harness_error` | 1 | 未分类的停止 | 不推测恢复动作，保留现场报告 | 无命令出口 |
| `unclassified-exception` | `unclassified/unexpected_exception` | 1 | 未预期的异常 | 同上 | 无命令出口 |
| `interrupted` | `interrupted/signal` | 130 | 执行中的 run 因 Ctrl-C、SIGTERM 或 SIGHUP 停下并保存中断。早期初始化、只读预检或放弃的操作边界也可能仅报告本次调用的 `interrupted/signal`（退出 130），此时台账保持原状或尚未创建。 | 普通 `resume` 报出未确认退出的派发；证据齐全时会直接继续。中断通常留有回执：要在下一次模型调用之前先登记任务约束时，用 `resume RUN --no-dispatch` 结算到下一次模型派发之前（见[任务约束](#任务约束)）。再次发信号只缩短收尾宽限，SIGKILL 按[强杀后恢复](#中断与重新启动)处理。终态保存后按已保存的结果退出 | `resume RUN`；`resume RUN --no-dispatch`；〔`exits_confirmed`〕`abandon RUN` |
| `input-arguments` | `invalid_input/cli_arguments`（操作） | 2 | 命令参数无效（例如 run ID 形式无效、run 不存在、目标为空、`--operation-id` 形式不合格或同名操作记录已存在）；`supervise` 拒绝子命令或子命令内的 ID 覆盖时，`data.option` 为 `arguments`，拒绝无效或已占用的监督 ID 时为 `--operation-id`，均不会启动子进程；或 `run`、`resume`、`permission-diagnostics` 找不到项目配置（`data.option` 为 `--repo`，错误给出期望的路径；拒绝在任何写入之前）；找不到操作者配置也在写入前拒绝（`data.option` 为 `--config`）；`--accept-review` 的值不是 `conflict_` 加 64 位小写十六进制（`data.option` 为 `--accept-review`，在写入台账之前；操作记录仍保留本次拒绝） | 修正参数后重试；缺项目配置时以 `examples/project.toml` 为起点在给出的路径创建它（见[两份配置](../README.md#两份配置)），再重试原命令 | 无命令出口 |
| `input-file` | `invalid_input/input_schema`（操作） | 2 | 输入文件不合格（`--operator-decision`、`--environment-update`、`--reject-request`、`constrain RUN FILE`、`prepare-run --manifest`），含文件不存在、读不出、在接受的编码下无法解析为 JSON，或结构不合格 | 修正文件后重试（例如清单解析保留 JSON 解析器支持的 UTF-16）。`--operator-decision`、`--reject-request` 与 `prepare-run --manifest` 的读取、解析与静态形状检查先于台账写入；`run`／`resume` 的操作记录仍保留本次拒绝，`prepare-run` 的静态清单拒绝先于私有状态写入；`constrain` 的文件（`data.option` 为 `constrain FILE`）在构造运行时之前读取与检查，拒绝时不写任何状态，`constrain` 也不建操作记录；`--environment-update` 的文件在退出确认之后才读取，同一条命令里先前保存的 `--confirm-exited` 确认与审计会保留，其他恢复输入都不写入（内容合法而之后的状态检查拒绝的，见各选项） | 无命令出口 |
| `options` | `invalid_input/incompatible_options`（操作） | 2 | 选项不能同用（见[恢复选项与互斥](#恢复选项与互斥)；例如对审阅冲突的选择与 `--confirm-exited` 同给） | 拆成合法的组合后重试 | 无命令出口 |
| `stale-request` | `invalid_input/stale_request`（操作） | 2 | 输入针对的请求或来源已失效（未知请求、之后已有模型调用、已被新答复取代；`--reject-request` 的 `request_id` 不是已判定合格而未落地的提案或当前续作；`--accept-review` 或 `conflict_` 的退回不满足[审阅冲突](#审阅冲突)里“选择何时有效”的条件） | 用 `status RUN` 读当前请求后重答；对审阅冲突的选择被拒时不改 run 台账，普通 `resume` 再次停在冲突上时再选择（几道检查的先后，以及什么情形报 `head-changed` 而不是这一行，见同一处） | `status RUN` |
| `run-state` | `invalid_input/run_state`（操作） | 2 | 该命令或选项不适用于 run 的当前状态（已放弃、已完成、有待处理阶段）；`constrain` 被拒时 `data.stage` 给出所处阶段（`terminal`、`plan_unpublished`、`unsettled`、`unknown_task`、`task_accepted`、`pending_acceptance`），`source.task_id` 是文件里的任务。`waive` 的阶段还包括 `review_round`（同范围有不可取消的审阅轮次）、`final_pending_completion`（整体已有批准，待完成）。`--limit` 使用 `plan_unpublished`、`unknown_task`、`task_accepted` 或 `limit_below_current`（请求值低于当前有效上限） | 用 `status RUN` 核对状态。遇到 `review_round` 时用普通 `resume` 继续已保存的审阅轮次。按所用命令查看[任务约束](#任务约束)或[问题裁定](#问题裁定) | `status RUN` |
| `finding-waiver` | `invalid_input/finding_waiver`（操作） | 2 | 身份未指向本范围仍开着的合格阻断问题，或撤回 ID 未指向登记 | 用 `status RUN` 核对本范围的问题、裁定与派发 | `status RUN` |
| `waiver-bound` | `invalid_input/waiver_bound`（操作） | 2 | 首个已绑定裁定的派发见 `source.dispatch_id` | 用 `status RUN` 核对绑定与当前状态 | `status RUN` |
| `config-file` | `invalid_input/config_file`（操作） | 2 | 配置文件不合格：不是 UTF-8、不是合法 TOML、嵌套过深、写错文件的节、未知键、取值或命令形状不合格；`run` 的 `verification.commands` 为空（`data.config_key`）。`data.file` 指出是操作者配置还是项目配置，`source.artifact` 是文件路径；合并之后的校验不指出是哪一份，两份都要核对。拒绝在任何写入之前 | 按 stderr 的诊断修正那份文件后重试原命令 | 无命令出口 |

## 恢复步骤

### 计划批准与分步

`run "目标" --pause-after-plan` 在首版通过证据、范围和容量检查后进入 `awaiting_approval`。模型首版保留指挥回执，`--plan FILE` 供给的首版保留在 `original_tasks`。用 `status RUN` 核对 `pending_plan.tasks` 与 `scope_summary`。`resume RUN --approve-plan REQUEST_ID` 采用 `stop.source.request_id` 中的身份，批准这份原件并重放门禁。首版发布时才写 `revision-0` 并消费指挥回执。普通 `resume` 重放同一份待定计划，在待批准时继续返回 0。批准已经登记但发布前中断时，普通恢复可以沿用该身份的批准。退回待批准的模型首版时，`--reject-request FILE` 的 `{request_id, reason}` 使用同一请求 ID。供给首版可批准或放弃。工作树候选在等待期间改变时，恢复原候选后再普通恢复。批准不授予命令权限。

要在第一个 worker 之前登记约束，使用 `resume RUN --approve-plan REQUEST_ID --no-dispatch`，在发布之后、首次新派发之前暂停。`--step` 最多接受一个任务后进入 `paused`，最后一个任务之后仍执行整体验收。

### 命令授权与前置命令

任务的 `required_commands` 与 `self_checks` 是前置条件，每条是一个命令 `{cwd, argv}`。派发前按（目录，argv）与 `verification.commands`、`permissions.worker_commands` 精确比较：目录与参数、空参数、字面 `*` 和换行都按原样字符串比较，不做大小写或 Unicode 折叠，不接受前缀；同一 argv 在另一个目录的授权不算；`verification.setup_commands` 不授予 worker 能力。`cwd` 为 `.`、argv 能被 `git_query` 解析的形式表内命令算作已满足（只表示能力存在，worker 要用该工具执行，不能用 Bash）；`git_query` 只在工作树根执行，同一 argv 带其他目录不算已满足，需要显式授权。缺少授权的任务不启动 worker、不扣尝试，其他就绪任务照常继续；全部就绪任务都缺命令时停止，停止数据与 `status RUN` 的 `missing_command_requirements` 列出的命令都带目录。在项目配置加入精确命令后普通 `resume` 即可重检，无需环境更新。

### 续作

worker 需要新的精确命令或更长的单次时限时，返回 `blocker_kind=continuation` 和续作请求：

```json
{"kind":"commands","commands":[{"cwd":".","argv":["python3","-m","unittest","tests.test_export","-v"]}],"minimum_timeout_seconds":0,"reason":"聚焦检查需要此精确命令"}
```

`commands` 的每条是命令 `{cwd, argv}`，目录是授权的一部分。时限请求用 `kind=budget`、`commands=[]` 和正的 `minimum_timeout_seconds`。请求不授权、不执行命令。普通 `resume` 在请求的命令已按（目录，argv）进入 `verification.commands`／`permissions.worker_commands`（或 `cwd` 为 `.` 且属于 `git_query` 形式表）、或 `agent_timeout_seconds` 已达下限时，以新派发继续原候选；条件未满足时停止并列出缺口。时限请求可用 `resume RUN --limit agent_timeout_seconds=N` 满足。续作不重置任何预算。

请求本身需要先修正时，用 `resume RUN --reject-request FILE` 拒绝它。输入是最多 64 KiB 的严格 JSON，恰好两个字段；`request_id` 取自 `status RUN` 的 `continuation.request_id`：

```json
{"request_id":"continuations_<sha256>","reason":"旧命令绑定的脚本需要先修正；修改后重新申请精确命令。"}
```

`reason` 非空、最多 4,000 字符、不含 NUL；`request_id` 是 `continuations_`、`proposal_` 或 `conflict_` 加 64 位小写十六进制（`proposal_` 拒绝指挥提案，见[指挥提问、修订与范围](#指挥提问修订与范围)；`conflict_` 退回审阅冲突里的批准，见[审阅冲突](#审阅冲突)）。任务、来源结果与候选快照取自那条续作记录。续作拒绝只用于 `blocked`、`interrupted` 或 `paused` 的当前未接受任务，要求来源结果、请求、候选、Git 绑定与 HEAD 一致，旧派发和命令都已退出，且来源之后没有模型调用。下一步直接派发同一任务的新 worker，不先调用指挥；拒绝已保存而 worker 尚未调用时，普通 `resume` 继续同一修正，相同文件可幂等重试。候选改变时停止。

### 任务约束

`harness constrain RUN FILE` 为一个未接受的任务登记、替换或撤回操作者约束。它只登记：不派发模型，不改变 run 的状态、停止与预算，不写退出确认；之后用普通 `resume` 继续（`budget/task_attempts` 停止时仍须用 `resume RUN --limit task_attempts.TASK=N` 为该任务提高上限，否则恢复仍停在同一处）。它只读操作者配置，不读项目配置，也不建操作记录。文件是最多 64 KiB 的严格 JSON（拒绝重复键与非有限数），恰好两个字段：

```json
{"task_id":"task_id_from_status","summary":"该任务完整的当前约束：怎样做、保留什么、删去什么"}
```

`task_id` 是任务 ID 形状的字符串；`summary` 是该任务完整的当前约束（非空白、最多 4,000 字符、不含 NUL），替换此前的全文；`null` 表示撤回。文件在构造运行时之前读取与检查，不合格时 `invalid_input/input_schema`（`data.option` 为 `constrain FILE`），不写任何状态。与当前值相同的提交（含没有约束时撤回）照样经过下面的阶段与指令核对，通过后不写台账、约束记录与事件（运行时初始化仍可能重建缺失的记忆库），返回 `changed: false`。每次变化先写内容寻址的不可变记录 `task-constraints/<id>.json`，再一次保存给台账 `task_constraints` 追加一行（记录本身加文件路径与摘要），之后写事件 `task_constraint_registered`；中断后用同一文件重交，复用同一记录。成功时 stdout 是 `{run_id, task_id, changed, constraint, voided_directive, status}`，退出 0：`constraint` 是该任务最后一条约束记录——值改变时是这次新写的那条（撤回时这条记录的 `summary` 为 `null`），同值重交时是原有的最后一条，该任务从没有过记录而撤回时是 `null`；`status` 是未变的 run 状态；提交之后的观察失败不改变这个结果。`status RUN` 的 `task_constraints` 给出每个未接受任务的当前值（`id`、`sequence`、`summary`）。

**可登记的阶段。** 登记取运行锁：另一个进程持锁时是 `busy/run_lock`（退出 3），运行中的 run 要先中断，中断运行中的 worker 照常计一次工作尝试。锁内先拒绝已结束的 run（`terminal`），再核对全部已发布的计划文件（见[证据损坏](#证据损坏)），然后按下表其余各行的先后拒绝；拒绝是 `invalid_input/run_state`（退出 2，`data.stage` 给出阶段，`source.task_id` 是文件里的任务），台账、约束记录与事件都不变。

| `data.stage` | 情形 | 处理 |
| --- | --- | --- |
| `terminal` | run 已完成或已放弃 | 不能登记 |
| `plan_unpublished` | 首版尚未发布 | 用 `status RUN` 查看待定首版。对草案的意见写入退回理由。待批准时可用 `resume RUN --approve-plan REQUEST_ID --no-dispatch` 发布首版、在首次 worker 派发前暂停，再登记约束 |
| `unsettled` | 留有回执（被中断的 worker、已封存的 worker 结果、已返回的审阅或指挥决定、持有的提案与容量保留）、修订已落地而未发布，或台账里还有未确认的退出 | 先 `resume RUN --no-dispatch`（需要时带 `--confirm-exited`、`--scope` 或 `--reject-request`）结算，再按 `status RUN --full` 显示的实际阶段处理：未封存的 worker 结果停在 `evidence/unsealed_return`，只能放弃；结算中被接受的任务不能再登记 |
| `unknown_task` | 任务不在当前计划里 | 用 `status RUN` 核对任务 ID |
| `task_accepted` | 任务已接受（含接受后续处理尚未完成的那个任务） | 约束只保留历史；需要改动时新开修正任务 |
| `pending_acceptance` | 该任务已有保存的批准或提交意图（停在审阅冲突时也是） | 接受不再调用模型，约束不会被审阅读到；普通 `resume` 完成接受（审阅冲突先由所有者选择），或放弃 |

其余停点都可以登记，例如：预算停止、审阅退回之后指挥决定之前、指挥已决定而 worker 尚未派发、续作或环境阻断的停止、等待操作者决定、任务处于验证或审阅阶段而没有回执（例如同一候选的两批审阅之间）、任务尚未开始。之后第一个读到约束的调用是这一步接下来的那次调用：审阅退回或指令被作废之后是指挥决定，续作停止之后是续作 worker，两批审阅之间是下一批审阅。

**与待派发指令。** 该任务有指挥写下而尚未派发的指令时，登记先核对 Git 绑定与索引，再按 worker 派发前的同一指令核对检查它（候选、计划文件或指令的来源与计划文件不符就拒绝：`workspace_mismatch/directive_mismatch`、`workspace_mismatch/candidate_changed`，计划文件缺损时 `evidence/runtime_integrity`；先恢复现场再登记）。与当前值相同的提交也经过这道核对，但不作废指令；值确实改变时，通过后在同一次保存里作废它：原指令原样记在约束记录的 `superseded_directive`，输出的 `voided_directive` 为真。指令的形状不能原样记成作废副本时以 `evidence/runtime_integrity` 停止，不写记录。此后该任务下一次 worker 派发之前必有一次新的指挥决定，唯一就绪的任务也不直接派发 worker；在那之前 run 仍可能先停在缺命令、等待答复、预算等门禁上。只作废这个任务自己的指令；续作拒绝写入的指令不作废，下一个 worker 同时收到拒绝理由与约束。

**效力。** 登记之后为该任务构造的每次指挥决定、worker 与任务审阅输入都带当前值（撤回后不带）：worker 与任务审阅是 `task_constraint {id, summary}`，指挥是按任务的 `task_constraints`；整体审阅带每个任务接受时有效的值。约束不授予命令、路径或范围，不改变目标、验收与预算，不是事实证据，不使已有批准失效。照当前约束做会违反目标、验收或仓库规则，或留下有实据的缺陷时，worker 以 operator 阻断引用约束与它冲突的对象。任务审阅把偏离约束报为 blocking（出处 `operator`，引用这次审阅收到的约束记录）；目标、验收、仓库规则或缺陷修复要求这样偏离时改为 advisory，写明冲突。整体审阅按每条约束所属的任务与正文判断：最终候选在这个范围里偏离约束（包括后来的任务把它要求删掉的内容加回同一处）是 blocking，目标、某个任务的验收、仓库规则或缺陷修复要求这样偏离时改为 advisory；约束不新增目标或验收义务，它要求删掉的内容不算缺口。模型是否遵守不由运行时保证。

**`resume --no-dispatch`。** 照常做普通 `resume` 的全部预检与结算——配置比较、退出确认、登记本次批准和上限提高、回执结算与重放、已返回的指挥决定落地、已落地修订的发布、验证命令、已保存批准的接受与提交——然后在下一次要新派发模型之前暂停：一次保存设为 `paused`，同时清除停止与遗留的额度等待记录，事件 `run_paused`，退出 0，与 `--step` 的暂停相同。它不调用模型，但会执行验证命令，也可能接受任务并提交；操作记录照常探测 `claude --version`、`codex --version`（见[自动记录的字段](operations.md#自动记录的字段)）。暂停点在派发入口的最前面：尚未写派发条目、未探测额度、未扣预算，入口里对这次 worker 的检查（选中任务的命令授权 `missing_commands/selected_task`、派发前的环境检查）也未执行，它们到下一次普通 `resume` 才报告；推导下一步时的调度门禁照常执行并可能停止，例如全部就绪任务都缺命令授权（`missing_commands/all_ready_tasks`）、当前任务的环境检查（`environment/checks_failed`）。无效输出之后的自动重做同样在这里暂停。整体阶段也暂停（整体验证照常执行），这时最后一条整体记录尚未结束，`prepare-run` 以 `invalid_input/run_state` 拒绝；结算之后已经满足完成门时（例如与 `--accept-review` 同用而放行整体批准），run 直接 `completed`，不派发模型。结算途中遇到门禁就报告那个门禁，与普通 `resume` 相同：只带它时持有的提案重报 `scope_extension/*`，停在审阅冲突时重报同一冲突，未确认的退出照常报出；计划待批准时不带 `--approve-plan` 只重报待批准（退出 0）。它可以与 `resume` 的其他选项同用（与 `--step` 先到者生效），对已完成的 run 返回保存的结果；操作记录的 `arguments` 带 `no_dispatch`。暂停之后用 `status RUN --full` 查看实际阶段，再决定登记约束或普通 `resume`。

### 问题裁定

由所有者决定哪些仍开着的合格阻断可以排除，以及每份裁定的理由。先看 `harness status RUN`。任务从 `rework.tasks.<task>.open_findings` 取身份，整体从 `rework.final.open_findings` 取。核对位置、陈述和出处，必要时读 `artifact` 指向的原件。用所选范围和身份写入一个文件，例如：

```json
{
  "scope": "core_client",
  "findings": [
    {"review_dispatch_id": "e9a932ee-5f71-47d5-8da5-0b60fc4b2cf9", "finding_index": 0}
  ],
  "reason": "该阻断描述的条件不属于这次交付的运行场景。"
}
```

```bash
harness waive RUN /absolute/path/waiver.json
harness waive RUN --withdraw WAIVER_ID
```

`scope` 是任务 ID 或保留名 `final`（整体审阅），区分大小写。输入最多 64 KiB，必须是严格 JSON，只含示例中的键，拒绝重复键和非有限数。每个文件 1–60 个互不重复的身份，派发 ID 必须是规范 UUID，序号是审阅原件 `findings` 数组中从 0 起的整数下标。`label` 由审阅者填写，可以重复。`reason` 须非空白、最多 4,000 字符、无 NUL。登记与 `--withdraw` 二选一。

登记认证该范围的审阅历史，逐项核对身份。任一项失败整份拒绝，`invalid_input/finding_waiver` 的 `data.problems` 列出各失败身份及原因：

| `problem` | 含义 |
| --- | --- |
| `unknown_review` | 该派发在本 run 中不是审阅派发 |
| `other_scope` | 派发属于别的任务或整体范围 |
| `unregistered` | 派发未列入本范围的审阅历史 |
| `unqualified` | 审阅原件在其冻结请求下不合格 |
| `not_blocking` | 下标越界，或该项不是阻断 |
| `not_open` | 该项在当前历史中的待修状态已解决 |
| `waived` | 该项已有仍有效的裁定，`waiver_id` 给出登记 ID |

文件形状错误报 `invalid_input/input_schema`，`data.option` 为 `waive FILE`。登记与撤回均须取得运行锁（忙时报 `busy/run_lock`，包括额度等待期间）。新登记的阶段拒绝为 `invalid_input/run_state`，看 `data.stage`：

| `stage` | 现场与处理 |
| --- | --- |
| `terminal` | 已完成或放弃，见下文相同登记的重试 |
| `plan_unpublished` | 首版尚未发布，包括等待批准、持有或容量保留。待发布后再按实际阶段处理 |
| `unsettled` | 留有回执、未发布的修订或未确认的退出等。先以 `resume RUN --no-dispatch` 结算，遇到其他门禁时按其出口处理，并保留 `--no-dispatch` 直到核对可登记阶段 |
| `unknown_task` | 范围不在当前计划里，用 `status RUN` 核对 |
| `task_accepted` | 任务已接受，裁定只保留作历史 |
| `pending_acceptance` | 任务已有批准或接受意图，按原接受流程处理，若有冲突则先处理冲突 |
| `review_round` | 同范围已有普通轮次在进行，或已准备的重审不能取消。普通 `resume` 继续该轮 |
| `final_pending_completion` | 整体已有批准，按原完成流程或审阅冲突出口处理 |

各阶段允许登记时，仍须满足身份条件。可登记的停点包括审阅退回、预算停止、等待操作者决定、已保存指挥指令尚未派发、以及其他范围有在途审阅轮次但无待结算回执时。等待决定时，停止的 `data.findings_open` 为真会列出登记出口，登记后仍需单独答复。下一次 `resume` 若仍停在决定门，会更新这个提示。

**登记结果与效力。** stdout 包含 `waiver.id`、回显原件的 `findings`（含 `label`、`location`、`message`、`basis`）、`changed`、`cancelled_rereview`、`rereview_expected`、`scope`、`run_id`、`status`。逐项核对回显，发现选错应尽快撤回。登记先写 `finding-waivers/<id>.json`，再追加台账行；它保持已保存的 run 状态，不调用模型，也不增加或退回预算。仍有效的裁定跨候选生效，只从本范围的待修表、审阅批和接受覆盖要求中去掉它点名的身份。原审阅及处置均保留，返工视图将该项标为 `waived`。批准仍由独立审阅推导，当前候选与当前裁定集合下所有剩余必需问题都须经可用审阅覆盖。任务与整体分别计算，验证、范围和冲突放行门照常运行。

**同候选直接重审。** `rereview_expected: true` 表示登记后按当时台账与现场推导有重审资格。读现场失败时为 `null`，另带 `rereview_error`，登记已经保存。普通 `resume RUN` 在结算既有事实、通过有关的决定门之后重新推导：

- 任务须是当前任务，没有待结算的阶段或回执，仍是最新一次合格否决的候选，否决之后尚无新的 worker 调用。重审复用同一次工作尝试以及原有的候选、worker 交付和验证证据，暂存被替代的指挥指令。已调用过重审且该轮因候选变化失效时，即使恢复原候选，同一来源与裁定集合仍须走 worker 路径。
- 整体须已接受全部任务、无待结算阶段或回执，最近记录为合格否决，且快照、HEAD、已接受任务集合与来源一致。重审另记一次整体尝试，复用来源候选的验证，连续重审核对每一跳来源后复用同一份原验证。
- 上述两种场景都要求最新否决有实际阻断，且它新提出的阻断和计入的 `open` 行全被本范围仍有效的裁定覆盖。只裁定一部分时按原路径处理，可能仍需要提高返工预算。条件成立时使用新审阅者和新派发，不先叫指挥或 worker，不重跑验证，仍计入整个 run 的派发预算。按当前裁定集合重建审阅批，之前轮次关闭的剩余问题也要覆盖。审阅再退回时按新的拒绝继续推导；未满足重审条件时回到返工及其预算门。

带 `--no-dispatch` 恢复也会保存合格的重审准备，然后在首次模型派发前暂停。整体重审沿用原验证，`--reverify` 只用于验证失败的路径。

**撤回与中断。** `WAIVER_ID` 取登记回显的 `waiver.id`，也可从 `status RUN` 的 `finding_waivers[].id` 取得。撤回在同一台账追加一条 `withdrawal`，回显它及原 `waiver`、`changed`、`cancelled_rereview`、`run_id` 和 `status`。终态、首版未发布、未结算时拒绝；不认识的登记 ID 报 `finding_waiver`，`data.problem=unknown_waiver`。任何角色第一次以 `invoked=true` 记下适用裁定后，这份裁定即已绑定；撤回报 `invalid_input/waiver_bound`，`source.dispatch_id` 给出首个绑定派发。仅组包、预写文件、准备派发或执行 `--no-dispatch` 不构成绑定。登记或撤回可与取消同范围尚未调用审阅者的重审准备同次发布；此时任务原指令若有暂存则恢复，整体撤掉未派发的重审尝试。重审审阅派发已记为调用后，即使输出无效、回执已消费或机器中断，也按已开始的轮次处理。普通同范围轮次不允许更改裁定。

中断后用同一输入重试。记录文件已写出、台账未发布时复用相同记录。若换用不相容的输入而触发 `invalid_input/conflicting_retry`，重交原输入；成功发布后，相同范围、身份集合与理由匹配仍有效的登记时，重新认证历史后回显原登记，`changed: false`，身份次序不影响匹配。撤回在阶段检查通过后重交同一已撤回的登记 ID，也回显原撤回，`changed: false`。已完成或放弃的 run 只允许复读同一仍有效的登记，其 `rereview_expected` 为 false。终态工作树经过正式清理时，须有已核验的 `removed` 回执，Git 归属相符，工作树、Git 管理目录及注册均已移除，才可用所属仓库读取原冻结请求需要的 Git 对象。回执只有清理意图或现场仅仅消失时仍按工作树绑定核对。所需的证据文件与 Git 对象仍须可读且校验通过。读失败时保留现场，见[证据损坏](#证据损坏)。

观察事件包括 `finding_waiver_registered`、`finding_waiver_withdrawn` 和 `rereview_prepared`，在相应变更保存后尽力写入。恢复沿用已保存的重审准备时不补写该事件，以台账为准。

### 环境更新

worker 因环境受阻后，用结构化更新说明已修复的环境事实：

```bash
harness resume RUN --environment-update /absolute/path/update.json --step
```

```json
{
  "schema_version": 1,
  "task_id": "task_id_from_status",
  "blocker_dispatch_id": "worker_dispatch_id_from_status",
  "summary": "依赖已在当前运行工作树中准备好；请重新检查后继续原任务。",
  "checks": [
    {"kind": "path", "path": "/absolute/path/to/dependencies", "path_type": "directory"},
    {"kind": "executable", "name": "python3"}
  ]
}
```

输入最多 64 KiB，每个 run 最多 32 条。`summary` 非空、最多 4,000 字符；`checks` 可省略，最多 16 项，只允许 `path`（绝对路径，`path_type` 为 `file`、`directory` 或 `any`）、`executable`（名称或绝对路径）和 `worker_command`（`{"kind": "worker_command", "command": {"cwd": "app", "argv": ["flutter", "test"]}}`：`command` 是一条精确命令，argv 最多 128 项、每项最多 4,096 字符；按（目录，argv）已配置，或 `cwd` 为 `.` 且属于 `git_query` 形式表即通过）。检查不执行命令、不启动子进程、不授权。只接受当前未接受任务的 worker 环境阻断，且来源之后没有模型调用（中断导致的 `interrupted` 不使来源失效）。之后同任务的每次 worker 尝试前都重检最新一条更新；失败时不启动 worker、不扣尝试或派发预算。`status` 的 `last_environment_blocker.stale=true` 表示来源已被后续调用取代。

### 操作者决定

worker 返回 `blocker_kind=operator`、指挥提问，或已接受任务为下游任务留下 `decision_requests` 时，`status RUN` 的 `pending_decisions` 列出请求。回答：

```bash
harness resume RUN --operator-decision /absolute/path/decision.json --step
```

```json
{"schema_version": 1, "request_id": "request_id_from_status", "task_id": "target_task", "decision": "continue", "summary": "操作者的明确选择及理由"}
```

输入最多 64 KiB、只含上述字段，`summary` 非空、最多 4,000 字符，`decision` 为 `continue` 或 `stop`。可重复指定多个文件：整批先校验，重复 ID 或任一非法、过期答复使整批拒绝；通过后全部答复文件先写入 `decisions/`，再一次保存。每条答复的序号按参数顺序分配并写进它的不可变文件，所以预写中途被中断后，必须用原来的文件、按原来的顺序重试：已写出的文件会被复用；换了顺序，序号与已写文件不一致，恢复以 `immutable decision artifact conflict` 停止，按原顺序重交即可继续。任一 `stop` 使本次恢复保存整批后停止，不派发模型。下游请求的答复在目标任务的下一次模型调用前可修订；worker 阻断的答复在任何后续模型调用后过期；指挥提问的回答作为 `operator_answer` 进入之后的指挥决定，直到一次指挥决定真正落地（持有、容量保留或被拒都不算落地）。决定不改变目标、范围、命令授权、验收或预算。问题文本空白、含 NUL 或过长时，请求里是有界说明与转义摘录，必须读 `source` 绑定的原文后再答。

### 指挥提问、修订与范围

指挥的 `ask` 登记一条种类 `commander` 的决定请求并停止（有当前任务时目标是它，否则是 `final`）。这条请求未答或答 stop 时不调度任何模型，与目标无关；用 `--operator-decision` 回答 continue 后，下一次指挥决定带上 `operator_answer`。回答不授予范围、不降低验收，也不增加预算。规划、任务和整体三个阶段都可能提问。

提问的识别只要求公共前提（退出已确认、原件已绑定摘要、严格解码成对象、envelope 身份相符），不要求调用期间候选代码与 HEAD 未变：变了也照常登记，派发条目记 `candidate_changed` 并写事件 `commander_candidate_changed`，停止信息提示先核对工作树；登记不认可这些改动，之后的派发、验证与接受各自核对快照与 HEAD。其他决定（implement、revise）在候选或 HEAD 变化时不判定，停止并保留回执，恢复原状后普通 `resume`。整体阶段若工作树变化使下一步推导为整体审阅，而指挥决定回执仍在，也以 `workspace_mismatch/candidate_changed` 停止。合格的提问在一次保存里登记请求并消费回执。已返回而未登记的提问（登记前中断）在普通 `resume` 的 HEAD 门禁之前完成登记，HEAD 或候选已变也一样；之后的回答登记与执行仍要先过 HEAD 门禁，HEAD 不同时须先核对并恢复。不合格的提问直接登记（条目记 `invalid_asked`）。

**范围边界。** run 的范围边界 `scope` 是操作者用 `run --scope PATTERN`、`resume RUN --scope PATTERN` 声明的条目列表（`status RUN` 的 `scope.entries`），只增不减。条目只有三种形式：具体路径（不含 `*`、`?`、`[`）、字面子树 `p1/…/pk/**`（前缀各段都是字面量）和独立的 `**`；都要先通过普通的范围校验（不得以 `.git`、`.harness`、`.codex`、`.claude` 或它们的别名写法开头，如 `.CLAUDE`）。空列表表示没有声明：首版计划不受边界约束，之后的修订只能复用已发布计划里的模式（`status RUN` 的 `scope.note` 写明这一点）；运行时不会把首版的模式写回边界。

模型提出的每个新模式——首版落地那一刻边界非空时首版的全部模式、修订新增任务的模式与 `add_allowed_paths`——都要由三条规则证明在“修订前已发布计划的全部模式 ∪ 边界”之内：与其中一条相同；是具体路径且被其中一条匹配；按路径段位于某条字面子树的前缀之下（`app2/x.py` 不在 `app/**` 里）。待判定的提案自己的模式不进入这个集合，同一份提案里的模式不能互相证明。判断可靠、不完备：`app/[ab]/**` 对 `app/a/**`、`app/b/**` 这类情形证明不了，停止信息写“当前规则无法证明包含”，不写“存在越界文件”。边界只约束计划准入：接受时的范围检查仍只用任务自己的 `allowed_paths`，受保护根照旧禁止，越界的候选在任何指挥调用之前就停止，扩大边界不追认它；边界不授予命令，也不改变验收与审阅。

**判定与持有。** 已返回的指挥原件先核对证据与原件契约。首次判定时，未跟踪且被绑定工作树的 Git 规则忽略的证据路径，与可通过缩小提案修复的容量超限一起报为无效输出。判断超限能否修复时，在同一现场重算基线，首版用空任务表，修订用已登记计划。基线也超限时（`data.baseline_chars`），合格提案在范围通过之后以 `budget/proposal_capacity` 停止。已判定合格的提案重放时先查范围，再查容量，仍超限则继续保留。派发条目记 `completed` 且回执仍在，表示原件已判定合格而未落地；之后重放失败只记 `error`，不降级。持有、容量保留与等待首版批准都不消费回执、不记无效、不写计划文件，普通 `resume` 先重放同一原件（容量保留时不先做已登记计划的容量预检），得到同一停止（同一 `request_id`），不调用模型。持有期间环境更新、操作者决定与任务约束的登记被拒绝（回执仍在）；首版持有时 `--approve-plan` 被拒。

**扩大。** 停止信息与 `status RUN` 给出两组字段：`gaps` 是提案里证明不了的原模式（按任务），`suggested_scope` 是由它们推导的合法条目——缺口本身是具体路径或字面子树时原样，否则取第一个通配段之前的字面前缀加 `/**`（`tests/*.py` → `tests/**`，`**/*.py` → `**`），`widened` 标出比缺口宽的条目。核对后执行停止给出的命令（`resume RUN --scope=…`，每条都写成 `--scope=VALUE`，以 `-` 开头或含空格的值也不会被误读）；建议可能比缺口宽，也可以改写成更窄的具体路径。边界是持续、跨任务的授权：扩大后当前与之后的提案都可复用这些条目，旧终端里的同一条命令也会放行之后尚未读过的提案。只覆盖一部分缺口时继续持有，停止里只剩其余缺口。停止值里的列表有上限，截断时 `data.*_omitted` 记被截去的条数；完整缺口在 `status RUN` 的 `scope.held`，每次读取时按当前台账与原件即时重算，不写任何文件。`--scope` 与答复、本次采用的配置（例如为新任务加入 `permissions.worker_commands`）和上限提高在一次保存里生效，然后重放同一原件：全部在边界内且容量通过时照常落地（首版：先按当前边界复核，计划文件先写，`original_tasks`、`tasks`、`plan_history` 与回执消费同次；修订：计划文件先写，`pending_revision` 与回执消费同次，发布前按当前边界复核）。新增的命令授权可能加长整体审阅的必要输入，此时重放停在 `budget/proposal_capacity`，原件仍保留：用停止给出的 `resume RUN --limit context_chars=N` 落地同一原件，或拒绝它。

**拒绝。** `resume RUN --reject-request FILE` 拒绝一份已判定合格而未落地的提案（包括持有、容量保留、模型首版待批准，或边界已扩大而尚未重放的提案）：文件是 `{"request_id": "proposal_<sha256>", "reason": "…"}`，`request_id` 取停止的 `source.request_id` 或 `status RUN` 的 `scope.held.request_id` 或 `pending_plan.request_id`，`reason` 非空、最多 4,000 字符。从未判定过的原件（返回后在判定之前中断）不能拒绝，先普通 `resume`；请求 ID 不符是 `stale_request`；提案绑定的候选或 HEAD 已变时拒绝被挡住（`candidate_changed`）。拒绝先写内容寻址的 `proposal-rejections/<sha256>.json`，再把这份提案在中断前预写过、尚未登记的计划文件（只有与由原件和当前基线重算出的字节完全相同的文件才算）改名归档到 `plans/rejected/`，最后一次保存消费回执并在来源派发条目记 `proposal_rejection`。被拒原件此后不会在任何恢复里落地；之后的指挥决定带 `rejected_proposals`，按先后顺序列出自上一次决定真正落地以来的所有退回（请求 ID、原件引用与操作者理由）。拒绝模型首版的同一次保存清除旧停止，普通恢复将重拟首版。加 `--no-dispatch` 可在重拟派发前暂停。供给首版可批准或放弃。把供给首版的 `plan_…` ID 传给 `--reject-request` 会报 `invalid_input/input_schema`。保存之前中断时可以重交（换了理由也可以）。

**追加字段。** 修订的每个 update 都带 `id`、`add_depends_on`、`add_allowed_paths`、`add_required_commands`，三个 `add_` 字段只追加（去重、保持顺序），不用时是空数组；只能指向未接受的既有任务，对已接受任务的追加是无效输出。`add_required_commands` 的条目是命令 `{cwd, argv}`，去重按（目录，argv）整条比较。新增的命令只是前置条件：派发前缺授权照常以 `missing_commands/*` 停止，持有的停止信息提前列出提案里未接受任务的缺失命令（`data.missing_commands`），可以与 `--scope` 在同一次 `resume` 里一并加入授权。

修订只能保留既有任务 ID、追加前置任务、给未接受任务追加依赖、范围与前置命令；每个任务的标题、说明、验收、技能、自查命令与证据要求由创建它的已发布计划固定，修订不能改写；已接受任务不变。新任务的 ID 与任何既有任务（含已接受任务）折叠后（不区分大小写等）相同时，与 ID 完全重复一样是无效输出，计划不变。修订先写成不可变的 `plans/revision-N.json`，与回执消费同次登记引用；发布前按摘要复核文件、读回原件按当前边界重放修订、核对 HEAD。只给当前任务追加范围或前置命令（其他任务不变、没有新任务）且仍选它时保留候选，交给同一任务的新 worker；其他修订先把未接受修改归档到 `recovery/revision-N`，再恢复工作树到已接受提交，然后计划版本、`tasks`、`current_task` 与下一条指令同次发布。归档与重置之间任一点被中断，普通 `resume` 都从计划文件重来，无需操作者介入。

### 验收不可达

当前范围或已答决定排除了满足某条验收所需的工作时，worker 应返回 `blocked/task` 指明验收项和边界，指挥可修订，无可行修订时提问。`continue` 不豁免验收，增加预算也不是解决不可达条件的证据。操作者可回答 stop，核对已接受提交后从 run 分支手动集成需要的部分，再 `abandon RUN`；未接受的候选不算已交付，run 不会标为 completed。

### 无效输出与自动重做

没有通过契约的模型输出不是结果。运行时只从原件读否决：退出已确认、原件字节已绑定摘要、严格解码成对象（拒绝重复键与非有限数，含溢出的数值字面量）、envelope 身份相符之后，指挥的 `ask`（`action` 为 ask 即可）与 worker 的 `blocked` 都保持约束力；审阅里陈述非空的 blocking finding 与冻结批次的键上的 `open` 是否决，没有通过完整审阅契约时它们怎样约束见下文与[审阅冲突](#审阅冲突)。审阅输出不带结论字段：没有 blocking finding、且每个必需问题的处置都是 `resolved` 时，运行时推导为批准，否则是拒绝。

**审阅输出的校验。** 每次判定都按这次审阅派发的冻结请求（`dispatches/<id>/request.json`，派发条目的 `review_request` 记它的路径与摘要）和其中的基线提交进行，与盘上此刻的规则、技能与任务表无关，所以首次判定、回执重放、失效与离开记录的重判和历史遍历得出同一结论；任务审阅的基线是任务开始时的检查点，整体审阅的基线是 run 的起点提交。校验的先后是：结构（不合格即形不成合格的审阅；与派发身份相符的可辨认否决仍计入放行门，见[审阅冲突](#审阅冲突)）→ 格式与界限 → 只读输出本身的语义检查（每条 blocking finding 有证据；`resolved` 与 `open` 的处置有证据；`not_checked` 只与至少一条 blocking finding 或一个 `open` 处置同时出现）→ 出处核对。结构错误只报第一处。结构合格后，所有格式与界限错误按约束路径和原因归并，再与输出本身的全部语义错误一起报出；格式与界限全部通过之后，语义错误与各条 blocking finding 的出处错误一起报出。出处核对可能读 Git：每条 blocking finding 的 `basis {kind, ref, quote}` 取 `goal`、`task`、`repository`、`baseline`、`protocol`、`operator`、`candidate` 之一；`baseline` 只核对 `ref` 在基线提交里存在，`candidate` 只核对 `ref` 是冻结请求 `changed_files` 里的路径（任务审阅也可以是 `commit_message`），这两种的 `quote` 可以为空；其余五种的引文必须是来源里的连续原文（NFC 与连续空白折叠之后比较，长度要求见设计的[不变量 11](design.md#不变量)）；`repository` 与 `baseline` 的路径必须是规范的仓库相对路径，在基线提交里按树条目逐级、按字节查找（与 `core.precomposeunicode` 无关），`repository` 另要求它是 UTF-8 的普通文件、不超过 4 MiB。基线提交对象缺失或读它的 Git 调用失败不是对审阅的判定：以 `evidence/runtime_integrity` 停止，回执保留、不记无效；把该提交对象恢复进仓库后普通 `resume` 重放同一原件，恢复不了就放弃。

- **指挥与审阅**：指挥读不出否决的无效输出，以及没有通过完整审阅契约的审阅原件（结构、格式与界限、语义或出处任一不合格，含不可解码的供应商输出），在同一次保存里记为 `status=invalid`、错误与原件摘要（`invalid_output`），回执消费，然后自动重做一次。重做是新派发，计入 `max_agent_dispatches`，条目记 `retry_of`，包里带 `previous_invalid`（上一次无效输出的引用与前 2,000 字符的错误；带上它会超出上下文预算时不带，条目记 `previous_invalid_omitted`）。重做仍无效即停止；之后的普通 `resume` 发起新请求，同样有一次重做。是否重做只看整个 run 的最后一次模型调用（审阅另要求那次调用审阅的候选快照与本次相同，否则既不是重做也不带 `previous_invalid`），所以重做调用之前的中断、或重做在本地准备时（额度、上下文、原件核对）停止，恢复后的那次调用仍是重做；重做已经调用、结果绑定之前被中断时，它按无返回处理，恢复后的调用是不带 `previous_invalid` 的新请求，这个新请求仍有自己的一次重做，与不中断相比最多多两次调用。
- **带否决的无效输出**：没有通过完整契约的审阅不让 worker 返工：它在同一候选、同一批上按上一条重做，不进入待修表（候选未变时也不进入审阅历史），不交给 worker，不扣工作尝试，不改反馈。它若有陈述非空的 blocking finding，或在冻结批次的键上答了 `open`，这份否决留在它所审的候选上，直到之后同一候选上一份合格的拒绝解除它；在那之前，同一候选上的合格批准不能直接提交任务或完成 run，由放行门处理（什么时候交给所有者见[审阅冲突](#审阅冲突)）。任务审阅期间候选变了时，已返回的原件照样记为 `invalidated`：原件合格时，它的 blocking finding 与 `open` 计入历史（必需问题怎样从历史推导见设计的不变量 12），它的 `resolved` 不关闭问题；原件不合格时它的内容不进入问题的推导，只作查证与放行门的否决来源。指挥的 ask 照样登记提问并停止（`invalid_asked`，条目记错误）；worker 的 blocked 见上表。整体审阅的拒绝写入整体记录后同一快照不再审阅；进入整体审阅步骤时，若 `final_history` 末尾 `running` 的尝试属于另一个快照，它已返回而未登记的审阅在使用当前快照的历史之前，按这次审阅派发的冻结请求判定后存为它的结论：原件通过完整契约且推导为拒绝时记 `left_rejected`（同样是对那个快照的拒绝，回到它时是指挥决定，不重抽整体审阅），其余（批准、原件不合格、读不出）记 `invalidated`（这份审阅不关闭任何问题，回到那个快照时照常进入整体审阅；原件不合格而带否决时，它仍是那个快照上的否决）；回执绑定的候选不是这次尝试的时以 `evidence/runtime_integrity` 停止并保留回执；回执是终端捕获时不离开这次尝试，停止并保留回执（设计的不变量 15）；按停止的出口处理，例如 `workspace_mismatch/candidate_changed` 时恢复原快照后普通 `resume` 消费它。没有通过完整契约的整体审阅不写结论，同一快照照常重做。
- **worker**：无效输出（含解不出对象的完整输出）计一次工作尝试，回执消费，调度继续，受该任务在台账中的有效工作尝试上限约束。worker 调用失败而输出解不出对象时（例如 CLI 非零退出、输出截断）同样当场判为无效输出并继续，与退出码无关。
- **可选产物**：worker 的 `checkpoints`、`proposed_memories` 与审阅的 `approved_memory_keys` 不合格只丢弃自身，记 `checkpoints_discarded`、`memory_proposals_discarded`，结果照常处理；之后的上下文只带它们经过校验的投影（登记后的检查点、整批合法时的提案 key，不带记忆批准），原件保留原值。worker 的 `decision_requests` 不合格则整份结果无效。
- **只缺范围的合格提案不是无效输出**：持有（回执保留，见上节）；已判定合格的原件在重放时容量不够，或提案首次判定时基线已超出容量，也不是无效输出（`budget/proposal_capacity`，原件保留）；另有契约缺陷时首次判定照常记无效并重做。

正常完成的指挥或审阅调用若尚未登记返回，普通 `resume` 先核对独立进程记录，再用实际适配器从 Claude 的 `process.stdout` 或 Codex 的 `response.json` 结算。解出对象时写回派生的 `returned-result.json` 并判定；能确认返回了无效输出时走有界重做。确实未返回时才丢弃意图并允许后续新派发。已绑定摘要的返回不能被替换；终端捕获、缺失且应存在的原件、证据冲突或本地读取故障按各自门禁处理。

### 审阅冲突

没有通过完整契约的审阅原件若在自己的派发身份下（envelope 相符）有陈述非空的 blocking finding，或在冻结批次的键上答了 `open`，就是它所审候选上的一份否决；别的字段不合格不妨碍这一点。否决不另存，每次从派发条目、审阅历史、原件与冻结请求推导。之后同一候选上一份通过完整契约、推导为拒绝并登记在历史里的审阅，解除它之前的全部否决；解不出对象的重做、`redo_exhausted` 之后的新请求都不解除。

放行门在提交任务（任务接受门，接受意图的恢复也经过它）与完成 run（整体完成门，含复用历史批准）时，查同一候选上未解除的否决；批准与否决的早晚按审阅派发的顺序比较。没有否决即放行。合格批准早于最后一份否决时不放行，也不交给所有者：整体完成门不返回结果，整体审阅照规则续用或新开尝试（任务接受门上不会出现这种情形：批准待接受期间不派发审阅，出现即 `runtime_failure/invariant`）。合格批准晚于全部否决时，run 停在 `review_conflict/unresolved_veto`（退出 3），任务的 `pending_acceptance` 保留；普通 `resume`（带 `--no-dispatch` 也一样）只重报同一停止，同一 `request_id`，不调用模型。

- **身份与报告。** `source.request_id` 是冲突身份 `conflict_<sha256>`，由 run、阶段（任务或整体）、任务、候选快照、批准（派发与原件摘要）和全部否决（各自的派发与原件摘要）决定：出现新的否决或换了批准，身份就变。`source.dispatch_id` 是批准的派发，`source.artifact`／`artifact_digest` 是停止之前写好的报告 `review-conflicts/<sha256>.json`；`data.scope` 为 `task` 或 `final`，`data.outcome` 为 `commit_task` 或 `complete_run`，`data.vetoes` 只列否决的派发（可能截短，完整内容在报告里）。报告只由原件与冻结请求决定：要决定的对象（run、阶段、任务、候选、批准与结果）；每份否决的原件入口、重判得到的错误文字（例如哪段引文不在哪个来源里）、原样的 blocking finding、`open` 行连同它重开的原 finding，每项附这份批准对同一问题的处置（批准没有逐项回应时为 `null`）；批准的原件入口、`summary` 与它的处置。和所有者一起读报告，由所有者选择。
- **接受。** `resume RUN --accept-review CONFLICT_ID`（取 `source.request_id`）只登记选择：先写内容寻址的 `review-conflicts/choices/<sha256>.json`（`{run_id, conflict_id, choice, reason, report}`），再一次保存在批准的派发条目上记 `review_conflict`（选择文件的路径与摘要，读时按摘要核对）。其余接受门照常检查；放行门见到对同一冲突的接受选择才放行，任务随后提交，或 run 随后完成。
- **退回。** `resume RUN --reject-request FILE`，文件是 `{"request_id": "conflict_<sha256>", "reason": "…"}`，格式与校验同[续作](#续作)的拒绝。选择文件写好之后，一次保存在派发条目上记 `review_conflict` 并使这份批准失效。任务级：去掉 `pending_acceptance`，这条审阅记录的 `status` 变为 `invalidated` 并带 `review_conflict {conflict_id, reason, artifact, artifact_digest}`（`artifact` 是冲突报告），`feedback` 为 `{task_id, review_conflict}`；下一步是指挥决定，之后的 `implement` 必须带非空 `reason`。整体级：这条 `approved` 记录改为 `rejected`，带同形的 `review_conflict`（`final.json` 不重写），`feedback` 为 `{final_review}`，同一快照不再抽整体审阅。理由随反馈进入指挥的下一次决定与随后的 worker，并记在返工记录里，返工记录把它显示为所有者退回；各自的字段路径见[决定请求与审阅问题](operations.md#决定请求与审阅问题)。之后送给 worker 与审阅的 `latest_prior_review` 投影去掉这条记录的 `review_conflict`。
- **选择何时有效。** 带选择的 `resume` 先过与其他恢复相同的选项互斥、输入文件、配置比较、共享资产与计划文件的核对（选择与 `--confirm-exited` 同给在这里就是 `invalid_input/incompatible_options`，见[恢复选项与互斥](#恢复选项与互斥)），然后按下面的先后经过三道检查：
  1. 提前的门禁，在保存退出确认与核对 HEAD 之前：台账里有待结算的回执、未确认的退出、未发布的修订，或有仍然生效的指挥提问（未答，或答了 stop）时，是 `invalid_input/stale_request`（退出 2）。这些事项先由普通 `resume` 结算（有效的指挥提问让 run 停在提问上），run 再次停在冲突上时再选择。
  2. 恢复的公共预检：确认旧进程退出，核对 Git 绑定、索引、HEAD 与输入；不符时按预检自己的类型拒绝（例如移动了 HEAD 是 `workspace_mismatch/head_changed`，退出 1），不是 `stale_request`。所以“HEAD 变了先报 `head_changed`”只对通过了第一道门禁的现场成立：HEAD 变了、同时还有未确认的退出或未答的指挥提问时，报的是 `stale_request`。
  3. 现场核对：台账此刻停在这次冲突上（保存的停止是 `review_conflict/unresolved_veto`、同一 `request_id`），并且按现场的候选与实际阶段重新推导得到同一冲突。唯一的例外是这份批准上已经保存了接受、进程在调度的第一次保存之后与放行门重放之前死掉：这时台账可以没有保存的停止，只要 run 为 `running`、没有额度等待记录，重交同一个接受照样被采用。其余情形都是 `invalid_input/stale_request`（退出 2），例如 run 之后在别处停过（含中断）或已暂停、候选（包括 HEAD 不变而文件变了）或阶段已变、否决或批准已变、接受意图已经写下（此时普通 `resume` 完成提交）。通过这些核对、而这份批准已经保存了另一个选择时，是 `invalid_input/conflicting_retry`。发布时再按同样的条件核对一次：先复核，再写冲突报告与选择文件，最后一次保存台账；重交仍有效且已保存的同一选择时不再写文件，只保存本次配置采纳和上限提高。

  被拒的选择不改 run 台账，不写选择文件与事件，也不采纳这次命令带来的配置变化或上限提高；CLI 仍为这次 `resume` 建立操作记录，打开或创建私有状态锁文件、重建缺失的记忆库这类运行时初始化也照常发生。这条不写入的保证属于审阅冲突的选择，因为它不能与 `--confirm-exited` 同给；拒绝提案或续作的 `--reject-request` 过期时，同一条命令里已经保存的 `--confirm-exited` 确认与审计仍然保留（见[通用规则](#通用规则)）。被拒之后用 `status RUN` 核对，普通 `resume` 再次停在冲突上时再选择。
- **中断。** 选择文件写好而台账未保存时中断：普通 `resume` 重报同一冲突，重交同一选择复用同一文件。接受已保存、放行之前中断：普通 `resume` 在放行门重放它；台账仍是 `running`、没有停止也没有额度等待记录时（进程在调度的第一次保存之后、放行之前死掉），重给同一 `--accept-review` 也被采用，不写第二份文件。退回已保存之后中断：普通 `resume` 使用已登记的上限与退回结果，下一步按调度门禁推导。重交原退回文件会因冲突已失效被拒绝。
- 放弃照常可用。任务约束不是这里的出口：待接受的任务拒绝登记（`pending_acceptance`），整体阶段没有未接受的任务。问题裁定只处理合格审阅里的开放阻断，处理该冲突仍用上面的接受、退回或放弃。

### 整体验证与重验

全部任务接受后，整体验证失败时：全部失败项都是超时则停在当前尝试，修复环境后普通 `resume`，或用 `resume RUN --limit verify_timeout_seconds=N` 在同一快照重验；普通非零退出交给指挥决定，同一快照重验须显式 `--reverify`；若指挥已就此提问，修复环境后用 `resume RUN --operator-decision FILE --reverify` 一次完成答复与同一快照重验（答复先整批登记，再进入整体验收；停止信息里 `reverify_available=true` 时投影给出这条组合命令）。`--reverify` 只在本次恢复首次进入整体验收时生效，开始新的整体尝试，保留原失败记录；读写前先以只读结算核对待处理的指挥决定：已返回（含无效输出）、可能需要补做终端取证或退出未确认时拒绝重验（本次显式确认的派发仍须通过结算核对），读取故障按其类型停止。已返回的决定先用普通 `resume` 处理。只有能判定尚未返回的意图才会在退出核验后丢弃，已扣的预算不退回。整体拒绝或非超时验证失败之后，整体阶段的下一步按当前快照上最近的整体记录推导（设计的不变量 15）：它仍是这次拒绝时，无论是否带 `--reverify`、是否同时答复，都是派生的指挥决定；仍是这次非超时验证失败时，没有 `--reverify` 就是指挥决定；这两种情况（例如已接受的修正任务没有改变快照）都不重抽整体审阅、不重跑相同代码。只改已跟踪普通文件的读写执行权限位（HEAD 与 Git 清洁状态都不变）也得到另一个快照；没有记录的快照进入整体审阅。

开启 `verification.fresh_checkout` 时，整体验证在系统临时目录的全新 detached worktree 中执行；准备失败或中断后，普通 `resume` 在另一个新检出重试当前最终尝试。准备命令与验证命令的 `cwd` 相对新检出的根；新检出只含 HEAD 的已提交内容，所以目录必须在 HEAD 中存在，或由排在前面、已经成功的准备命令创建。准备命令的目录不存在时依赖准备失败（`verification/setup_failed`，见出口表的 `setup-failed`）；验证命令因目录原因无法进入或因 argv[0] 本身无法执行而未启动时，记失败检查（`termination_reason` 为 `start_failed`），按普通非零退出处理。创建进程失败等本地故障按本地错误停止，见[不变量 23](design.md#不变量)。验证通过、结论已保存且有创建登记的检出，由运行时在整体审阅派发之前尝试回收（首次进入与恢复同一处）；删除失败只记事件 `verification_checkout_reclaim_failed`，不改变结论、不重跑验证或审阅，检出留给 `cleanup-run`。准备失败、验证失败或中断的检出保留供诊断；清理依据见[放弃与清理](#放弃与清理)。验证中产生未忽略的新文件时，核对后可在 `git rev-parse --git-common-dir` 指向的公共目录的 `info/exclude` 中加入精确模式，再恢复；不要用宽泛模式掩盖待交付代码。

### 额度等待

Claude 担任的角色（worker、`--commander fable` 的指挥、配置成 Claude 的审阅者）在执行循环里遇到已判定的 `provider_quota/usage_limit` 时，默认先在同一进程里等到快照给出的重置时刻再继续，不停止、不退出。条件、选窗口的规则与不等时的原因见设计的不变量 22；配置键 `runtime.quota_wait_max_seconds`（默认 21,600 秒，0 关闭），单次最多这么久，余量 60 秒；没有命令行参数。Codex 的失败、进入执行循环之前的失败（首版规划，以及恢复时重放已封存而未交接的 worker 结果所做的验证与任务审阅）、限速与其他失败从不等待。

- **等待期间**：状态保持 `running`，台账另有只供观察的 `quota_wait`（来源调用、窗口、重置时刻、等到何时、记录时刻、上限、失败样本），`status RUN` 的 `quota_wait` 与观察网页详情首屏的额度等待记录显示它（不在“需要处理”区），`watch` 的快照带 `quota_wait`，退出条件不变。进程持有 `run.lock`：另一个 `resume`／`abandon` 得到 `busy/run_lock`（提示里有等待记录的时刻，记录不证明持锁的进程仍在等待）。事件 `quota_wait_started`、`quota_wait_finished`；失败时与醒来时各取一份额度样本（触发 `quota_failure`、`wake`）。
- **醒来之后**：先删除 `quota_wait`（单独一次保存），再重跑 `resume` 预检里只读的前提核对，与手工 `resume` 调用同一组函数：盘上台账仍是本进程刚提交的那份、加载核验、共享资产摘要、环境产物、计划文件、Git 绑定、路径与输入索引、HEAD、依赖副本、回执链接。任何一项不符就停止，类型与 `resume` 遇到同样情况时相同（例如 `head-changed` 的 `workspace_mismatch/head_changed`、`wake-shared-assets`、`load-integrity`），之后不调用任何模型。不重跑带写入的预检步骤（退出确认、登记已返回的提问、补终端摘要、恢复输入），也不重读任何一份配置文件：等待期间改了操作者配置或项目配置，本进程照旧用启动时加载的有效配置，改动由下一次 `resume` 按通用规则处理。醒来也不重放 `--limit`，有效上限仍取本进程已保存的台账。核对通过后回到调度循环开头，重跑全部调度门禁，下一步照常推导：worker 失败之后是一次新的指挥决定，指挥或审阅失败之后是同一种调用的新请求（新进程、新 dispatch，不带 `retry_of`），不是重试同一个调用。
- **取消**：中断这个进程（Ctrl-C、SIGTERM 或 SIGHUP），台账记 `interrupted/signal`（退出码 130），`quota_wait` 与中断同次删除；之后普通 `resume` 或 `abandon`。等待中改小或关闭上限只能这样：中断后带新配置 `resume`，新值只影响之后的额度失败。
- **主进程被强杀**：台账留着 `running` 与 `quota_wait`，读法与被强杀的 `running` 相同——记录不证明进程存活，不会自动继续。普通 `resume` 进入执行时删除它、照常推导下一步，不续等；`abandon` 同样删除它。
- **有界**：每次等待之前都有一次计入派发预算的失败调用，并且要求 `agent_dispatches` 仍小于台账的有效派发上限；所以等待次数受派发预算约束，但累计等待时长不受单次上限约束（默认 200 次 × 6 小时）。

保证与不保证见设计的不变量 22 与[额度探测、统计与等待](design.md#额度探测统计与等待)。

### 进程退出确认

`--confirm-exited DISPATCH_ID` 用于 `resume`、`abandon`、`cleanup-run`，可重复。运行时在运行锁内校验全部 ID，先写审计事件（含当时的进程组探测与组长身份），再只更新指定记录；命令子进程用父 dispatch ID 确认。单项确认绑定子命令 ID 与 `process.json` 摘要；`process.json` 缺失或因文件类型、读取期间被替换等原因被拒时，显式保存 `journal_digest: null`，它只匹配同一子命令当前仍无摘要的记录。本地 I/O 错误直接停止。子命令仍无退出证据而确认缺失或摘要发生变化时，须重新核实。确认不终止进程、不放宽 HEAD、快照、Git 绑定或清理门禁，也不证明调用成功或没有结果。

### 放弃与清理

- `abandon RUN` 把未完成的 run 标为 `abandoned`，保留分支、工作树和证据，之后不能 resume。它先经过 `load_run`：台账恢复链接损坏或加载时核验的证据被删改时拒绝放弃，保留现场供核对；路径索引与输入索引不在加载时核验，它们损坏时仍可放弃。退出门禁通过后，`abandon` 尽力只读核对已经写出但尚未入账的整体审阅离开记录；符合条件时与 `abandoned` 同次保存并消费回执。无法核对时仍可放弃，原尝试与回执保留，`run_abandoned.written_leave_error` 给出诊断（见[不变量 15](design.md#不变量)）。移除工作树用 `cleanup-run RUN --remove`。
- `cleanup-run RUN` 是唯一的显式清理入口（验证通过的检出另由运行时在整体审阅前尝试回收，见[整体验证与重验](#整体验证与重验)），默认只读预览，加 `--remove` 才逐项删除。它不加载配置、不调用模型，只支持当前台账版本，不改 run 状态，不删除分支、台账或运行证据。
  - 共同门禁：在运行锁内核对台账版本与归属（run ID、仓库、工作树路径、分支名、Git 公共目录与管理目录绑定）、命令目录、路径索引与输入索引、worker 回执链接，以及全部派发与命令子进程的退出证据。任一项不通过时整条命令报错，不处理任何资源。
  - 全新验证检出：run 处于任何状态都可清理。删除以台账 `verification_checkouts` 中对应尝试和轮次的创建登记为准，核对路径、三处目录身份、Git 绑定及已有清理记录，已发布的验证还核对派发记录里的检出路径。`checkout.json` 供报告和诊断；只有该文件而没有创建登记时报告 `blocked`，被引用的路径不动。已跟踪修改、未被忽略的未跟踪文件、`assume-unchanged`／`skip-worktree` 标记阻止清理，错误列出前 10 个阻塞路径；被 Git 忽略的文件（含被忽略目录里的嵌套仓库）随检出删除，不需要选项——需要保留诊断产物时先另存。检出目录缺失而 Git 注册仍在时，仅在原管理目录身份、反向链接、公共目录摘要和 detached HEAD 都匹配时注销该路径；验证根缺失也使用同一门禁。删除或注销都要求路径在 Git 列表中归属唯一（按不分大小写比对），否则报 `blocked`。Git 已注销但目录仍有残余时回执保持 `pending`，核对并手工处理残余后可重跑命令补记完成。记录写在检出证据旁的 `cleanup.json`，`by` 是这份记录的写入者（`runtime` 或 `cleanup-run`）。
  - 分支工作树：只在 `completed` 或 `abandoned` 时清理，其他状态下按规则保留（`retained`）。要求原分支仍指向检查点，HEAD 与 Git 绑定未变，没有未被忽略的未跟踪文件、`.harness` 目录或隐藏索引标记，已跟踪文件的字节与 HEAD 一致。记录写在 `worktree-cleanup.json`。`--remove --remove-input-copies` 另删除登记且未修改的依赖副本；登记的副本仍在时，`--remove` 报 `blocked`，`--remove-ignored` 不能代替 `--remove-input-copies`。
  - 工作树里的忽略文件：不带 `--remove-ignored` 时，有任何被 Git 忽略的条目即 `blocked`，`error` 列出目录折叠后的前 10 条并提示选项。`cleanup-run RUN --remove-ignored` 预览：工作树条目带 `ignored_paths`（`{coverage, entries, entry_count, omitted_count}`，目录折叠、不计空目录，最多 100 条与 8 KiB，其余只计数；被忽略目录里的内容包括嵌套仓库不显示）。`--remove --remove-ignored` 在写意图之前重新列出清单，意图与完成记录写明 `remove_ignored` 与这份清单，然后由 `git worktree remove` 连同忽略文件删除。只有本次命令的选项能授权：意图里存的允许不延续到之后不带选项的命令（工作树还在时照样 `blocked`）；工作树已被删、只差完成记录时，补写的记录保留原意图的 `remove_ignored` 与清单。预览与删除之间清单可能变化。删除前查看 `result.ignored_files` 保存的完成时观察以及实时预览，另存要保留的文件。
  - “忽略”按 Harness 调用的 Git 判定：工作树里的 `.gitignore`、公共 Git 目录的 `info/exclude`（含运行时加入的 `/.harness/`）以及 `core.excludesFile`（未设置时为 `$XDG_CONFIG_HOME/git/ignore` 或 `~/.config/git/ignore`）。Harness 调用 Git 时仅保留三个配置选择变量 `GIT_CONFIG_GLOBAL`、`GIT_CONFIG_SYSTEM`、`GIT_CONFIG_NOSYSTEM`，以 `--remove-ignored` 预览列出的清单为准，不以自己 shell 里的 `git status` 为准。
  - 每个资源先保存删除意图，再执行 Git 删除，完成后记为 `removed`。删除后记账前中断时，重跑同一命令按已存意图续做，已经删掉的资源不再执行删除。工作树的记录绑定 run、工作树路径、分支名、检查点和 Git 绑定，不绑定整份台账，所以中断后用 `--confirm-exited` 补的退出确认不妨碍续做。
  - 工作树记为 `removed` 之后，操作者删除或移动分支、或之后的 `--confirm-exited` 改写台账，都不会改变结果：再次运行仍报告 `removed`（预览为 `absent`），只有路径、Git 注册或管理目录重新出现才报 `blocked`。分支核对只在工作树仍存在、即将删除时进行。
  - 终态 run 的同一有效裁定可以精确重交。运行时核对 `removed` 回执、Git 归属和已清理的各处路径后，从所属仓库读取冻结审阅绑定的 Git 对象并认证原件。重交只返回原登记，审阅证据缺失或对象不可读时仍按证据错误处理。
  - 输出逐项列出每个资源的 `status`：
    - `eligible`：预览时可以删除。
    - `removed`：已删除，完成记录已写入。
    - `absent`：预览时已有删除记录，或原检出目录、注册和创建时的 Git 管理目录都已消失。检出目录与注册均已消失时，身份不同的同名 Git 管理目录不算原目录。加 `--remove` 时补写完成记录，报告 `removed`。此前已删除的检出带 `removed_by`（完成记录的写入者，`runtime` 表示运行时回收）。
    - `stale_registration`：仅验证检出，目录已缺失而 Git 注册仍在；`--remove` 只注销该精确路径。
    - `input_copies_present`：仅工作树的预览，有登记的依赖副本，需 `--remove --remove-input-copies`。
    - `retained`：仅工作树，run 还没有 `completed` 或 `abandoned`，按规则保留，`reason` 写明当前状态。`reason_kind` 为 `finish_or_abandon_first`：先完成或 `abandon` 该 run 再清理。
    - `blocked`：资源本可清理，但门禁挡住了删除或预览；`error` 写明原因和阻塞路径，资源原样保留。被挡住的检出条目没有 `worktree`，改给 `recorded_worktree`：来自创建登记；无登记时取 `checkout.json` 的报告路径（读不出时为 null）。此字段只供诊断。
  - 某个资源受阻不影响其余资源。只有出现 `blocked` 时退出码为 1；只有 `retained` 的工作树时退出码为 0。
- `prepare-run RUN --manifest FILE` 只在 `paused` 或 `awaiting_approval` 且没有待处理阶段（未完成的整体验证或整体审阅也算，例如 `resume --no-dispatch` 在整体阶段的暂停）时准备依赖副本，格式见[依赖副本清单](operations.md#依赖副本清单)。

### 证据损坏

`load_run` 在 `resume`、`abandon` 和 `constrain` 写入 run 台账与事件之前核验以下证据的路径、类型与 SHA256（CLI 为 `resume` 建立的操作记录与运行时初始化在加载之前）：worker 派发的 `packet.json` 与 `schema.json`（`packet.json` 同时是该 worker 必需问题的键对照）；`attempt_exemption` 引用的原始 worker 结果或失败原件（供应商豁免引用 `process.stdout`）；worker 判定记录 `worker_return_evidence`（版本 3）绑定的五个来源（存在时记录整份 SHA256，缺失时为 null；重新推导判定与供应商分类）；`decisions/` 下的请求与答复；检查点 manifest 与批次文件；`continuations/`、`continuation-rejections/` 下的完整产物；`task-constraints/` 下的约束记录（另逐行核对序号、同任务的前一条引用、`dispatch_count` 与作废指令副本的形状）。其中任一缺失、被改或换成符号链接时，`resume`、`abandon` 与 `constrain` 都在写入台账之前拒绝。`load_run` 另按命令的形状重新校验台账里保存的命令（`config_snapshot` 的 `verification.commands`、`verification.setup_commands`、`permissions.worker_commands`，`tasks` 与 `original_tasks` 各任务的 `required_commands`、`self_checks`），不合格时同样拒绝（`evidence/load_integrity`）。出口只有两个：把原字节恢复回去后照常 `resume` 或 `abandon`；或者保留 run 目录与工作树原样，另开新 run。`status`、`watch`、`dashboard` 不经过这些核验，仍可查看。

整体尝试、验证轮次及审阅记录的形状也在加载时核对。例如缺少该尝试的 HEAD 或验证失败种类会按 `evidence/load_integrity` 拒绝；用手工编辑补字段并不会恢复原证据。

路径索引（`path-indexes/`）、输入索引（`input-indexes/`）和环境更新产物（`environment/`）在 `resume` 预检、派发或接受前核验，不在加载时核验：它们损坏会阻止继续，但不阻止 `abandon`。

审阅派发的冻结请求（`dispatches/<id>/request.json`）与已登记的冲突选择文件（`review-conflicts/choices/`）也在用到时按摘要核验，不在加载时：判定或重判一份审阅原件、经过放行门、核对对冲突的选择时，它们缺失、被改，或冻结请求里必需问题的身份与台账的对照副本不符，都以 `evidence/runtime_integrity` 停止（还有回执时回执保留；放行门上审阅回执已经消费）；恢复原字节后普通 `resume`，或放弃。冲突报告（`review-conflicts/<sha256>.json`）只由原件与冻结请求决定，可以重建：缺失时，放行门重新报告这次冲突（普通 `resume` 仍停在 `review_conflict/unresolved_veto`）或第一次登记选择时按同样的字节重写它。已保存的相同接受被重放时不需要它：放行门遇到已登记的匹配接受就放行，重交同一个接受也不重写报告，所以 run 可以在报告仍缺失的情况下完成。只有已有的报告字节与重新推导的不同才是 `evidence/runtime_integrity`。

提交消息的来源在用到时核验：构造任务审阅包前，`pending_task.worker_result` 与 worker 原件不同即停止“worker 结果台账与原件不同”，不派发审阅。首次构建或重建接受意图时，`pending_acceptance.worker_source` 必须与批准审阅绑定的来源、工作尝试和快照一致；按摘要读取原件的 `commit_message` 之前或途中发现来源错误即停止，保留 `pending_acceptance`。修复原始证据后普通 `resume`，或在加载门禁通过时 `abandon`。续做有效的已保存意图使用绑定的提交对象。

已发布的计划文件（`plans/revision-N.json`，`plan_history` 的每一行）同样不在加载时核验。对全部版本的复核（`Planner.verify_plan_authority`）在五处：`resume` 写入台账与事件之前（含 `--confirm-exited` 的审计写入，因此也先于批准计划和重放 worker 回执）；额度等待醒来之后、回到调度循环之前（醒来后的前提核对与 `resume` 调用同一个函数，见[额度等待](#额度等待)）；`constrain` 在锁内拒绝已结束的 run 之后、其余判断之前；每次推导下一步之前；标记完成之前。每一处都逐个核对全部版本存在、摘要与台账一致、修订号相符、`tasks` 是对象数组且各任务的命令形状合格，并要求最新版本的任务表等于 `tasks`、`revision-0` 的任务表等于 `original_tasks`。另外，待派发指令来自修订时，worker 派发在本地准备之后、扣预算之前由 `Planner.check_directive` 单独复核指令引用的那一个修订：文件按摘要读出，其中的指令、任务表与指令来源（指挥派发、动作与理由）要等于台账里的；文件缺失或被改时停在 `evidence/runtime_integrity`，内容不符时停在 `workspace_mismatch/directive_mismatch`，都不启动 worker、不扣预算。`constrain` 作废指令之前做同一核对（见[任务约束](#任务约束)）。台账副本（`tasks`、`original_tasks`）里的命令不合格时加载先拒绝（`evidence/load_integrity`，`abandon` 同样被拒）；只在计划文件里不合格时（例如台账没有副本的中间版本）停在 `evidence/runtime_integrity`，`abandon` 仍可用。缺失、被改或不一致即停止，不调用模型；恢复原字节后普通 `resume`，无法恢复时 `abandon`（`abandon` 与 `cleanup-run` 不需要计划文件，它们自己的 `--confirm-exited` 照常可用）。不覆盖的情形：两次复核之间被删改的计划文件要到之后的复核才发现。离线实测的例子：单任务计划在 worker 调用期间被改了 `revision-0` 的字节，这个任务照常完成验证、审阅与接受，接受之后的下一次推导下一步才停在 `evidence/runtime_integrity`；`prepare-run` 与 `status` 等只读入口不核对；run 未到终态时，之后的 `resume` 在预检里遇到文件仍然缺失或不符即拒绝。每次核对的耗时随计划历史的总大小增长：实测每版约 40 KB 时，200 版约 19 ms，1,000 版约 102 ms。

### 终态与其他版本的台账

`completed` run 的普通 `resume` 返回保存的 `result`，不派发；修改选项被拒绝。以台账为准，`handoff.json` 仅是交接副本。记录认证的是保存的提交与验证模式。分支之后移动或对象被回收时，结果的身份仍相同。CLI 入口仍做仓库发现、私有状态核对和操作审计，见[结果的显示](operations.md#页面)。

只支持台账版本 22。版本 21 的字段与行为变化见[台账 22 的不兼容变更](design.md#台账-22-的不兼容变更)。其他版本（含缺失或非整数的版本）的台账不迁移、不补默认值、不解释字段：`resume`、`abandon`、`constrain`、`waive`、`prepare-run`、`cleanup-run`、`memory add --run`、`status RUN`（含 `--full`）、`watch`、`permission-diagnostics` 与观察网页的 run 详情都拒绝，worker 的命令 broker 与只读 MCP 读到这样的台账也拒绝，错误写明该 run 的台账版本与当前版本（`台账版本 N 不支持（当前版本 22）`；不是对象或版本缺失、无效时为“台账版本缺失或无效，不支持（当前版本 22）”），CLI 的版本拒绝退出 2，`cleanup-run` 退出 1，网页详情返回 HTTP 409，台账、工作树与检出都不改动。网页列表对这些目录只显示路径、版本和“不支持”。不带 run 的 `status` 把该诊断写到 stderr，stdout 的列表省略该项。旧版 run 的台账、证据、工作树和检出保持原状，`resume` 的外层操作记录与 CLI `--version` 查询仍可能发生；不派发模型。原始 JSON 用文件工具查看。

20 与更早版本均按上述规则处理。旧版本 run 的工作树与验证检出不由当前版本清理：用对应版本的 Harness 清理，或人工核对后执行 `git worktree remove`。升级前应完成或放弃进行中的旧 run。

## 接受过程中断

接受意图保存在 `pending_acceptance.intent`。它绑定原父提交 P、候选树 T、意图提交 C 和真实暂存区同步前后的摘要。`resume`、进程内额度醒来和执行接受时共用只读判定。额度醒来只做预检，之后由正常调度决定是否执行接受。

| 只读核对看到的状态 | 普通 `resume` |
| --- | --- |
| 分支在 P，对象有效，暂存区处于登记的任一状态 | 以 P 为预期旧值比较并交换到 C，按需要同步暂存区，核对后登记接受。C 等于 P 时只处理暂存区与登记。 |
| 分支已在 C，对象有效，暂存区尚未同步或已同步 | 按需要同步暂存区，核对后登记接受。 |
| 分支仍在 P，未发布的 C 或 T 已确认缺失 | 回到首次接受，从核对原件、候选快照与批准开始重建意图。发现候选变化时旧批准失效，重新执行、验证与审阅。 |
| 分支是第三个值、暂存区是第三种状态、绑定或对象矛盾、读取故障 | 保留现场，按停止类型处理。 |

`head-changed` 带 `data.accept_commit` 时，先核对 run 分支和意图，可恢复到 `data.expected_head` 或 `data.accept_commit` 后普通 `resume`，也可放弃。`candidate-changed` 若来自已保存意图的暂存区核对，可在确认没有需保留的暂存内容后，于 run 工作树执行 `git read-tree --reset <intent.commit>` 再普通 `resume`，或放弃。同步只写暂存区。不要手工登记接受。

分支更新与暂存区同步的 Git 子进程继承运行锁，Harness 被强杀后也要等进程释放描述符才能继续。若原生 Git 异常退出留下引用或索引锁文件，Harness 会保留现场。可用 `git show --no-patch <commit>` 查阅提交与 trailer。

## 中断与重新启动

`run`、`resume`、`abandon`、`constrain`、`waive` 的中断控制器先记下 Ctrl-C、SIGTERM 或 SIGHUP，在可安全停止的检查点送达。执行中的 run 停下时保存 `interrupted/signal` 并退出 130。早期初始化、只读预检或放弃的操作边界也可只以退出 130 报告本次中断。此时 run 可能尚未创建，已有台账也不因这种调用拒绝而改写状态。额度等待会被唤醒；结算区或进行中的 Git 写入要等边界结束。后续信号只缩短收尾宽限。到终态仍未送达的信号由这次调用消化，退出按已保存的结果。

若进程被 SIGKILL 或由外部终止而来不及保存停止，先看 `status RUN` 和进程退出证据。台账可能仍是 `running`，也可能已经保存终态；它不证明进程存活。等持锁的旧进程退出，再按停止或以下窗口处理。普通 `resume` 在门禁通过时会直接继续；要先只结算、不调用模型（例如之后登记任务约束），用 `resume RUN --no-dispatch`。不能确认退出时，人工核实后按[进程退出确认](#进程退出确认)操作。遇到 Git 锁或证据冲突时先核对现场。

## 不能自动恢复的窗口

1. **worker 已有能解码成对象的原始输出、封存之前被强杀**：恢复无法把当前工作树认作当时的候选，不自动重派。派生信封与原件冲突、原件超限或无法严格解码而判为 unknown 时同样阻塞；`--confirm-exited` 只确认退出。保留证据后 `abandon`。普通中断信号不会在正常返回到封存的结算区内送达。完整但解不出对象的结果按无效输出处理。
2. **调用前台账保存失败**：可能留下已扣预算、`invoked=true` 的条目；恢复按原件判定（没有返回时可重试），可能多计一次尝试。
3. **worker 调用失败、判定保存前原件被改**：恢复只能按当时读到的原件判定。判定保存之后再改，加载核验拒绝 `resume` 与 `abandon`。
4. **派发条目写成 `starting`、尚未登记 pgid 时被强杀**：若独立进程记录已写出，退出门禁按该记录的身份与进程组判断。证据不足时核实后加 `--confirm-exited`。
5. **启动时创建工作树之后、保存 `worktree_binding` 之前被强杀**：没有可信绑定，`resume` 以 `workspace_mismatch/binding_missing` 拒绝，`cleanup-run` 整条拒绝。可 `abandon` 后开新 run，并核对后手工处理残留工作树和分支。普通中断信号在结算区结束后才送达。
6. **`delete_path` 或 `delete_lines` 生效之后**：删除立即生效，恢复不会重放调用或还原内容。已跟踪文件的已提交原文可从 Git 历史取回。候选新增文件的旧内容只能从曾记录其内容的审阅候选 `change.diff` 找回；回执的摘要和首末行摘录不足以恢复整个删除区间。
7. **`prepare-run` 只登记清单或尚未保存临时文件的身份就中断**：缺失的已绑定清单证据会挡住运行，未知文件也不能凭相同内容接管。人工核对现场，见[依赖副本清单](operations.md#依赖副本清单)。
8. **`command-staging/` 中的准备目录**：发布前失败或被强杀可留下目录；运行时不枚举或回收。
9. **额度等待中主进程被强杀**：台账可能留着 `running` 和 `quota_wait`。普通 `resume` 进入执行时删除这条记录，照常重新推导下一步。
10. **接受已移动分支、尚未登记接受时被强杀，随后放弃**：未入账提交留在该分支，`cleanup-run` 因分支与检查点不符保留工作树，需要人工核对。
11. **全新验证检出创建前后失败，或创建后、登记前被强杀**：没有可信创建登记但留有检出记录的轮次，`cleanup-run` 只报告 `blocked` 与 `recorded_worktree`。普通 `resume` 新开一轮。核对归属与需保留的产物后，用 Git 手工移除遗留检出，并清理已空的临时根。
