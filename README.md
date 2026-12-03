# Personal Harness

属于自己的多模型工程编排器。优先复用已登录的 Codex CLI 与 Claude Code，Python 3.11+，运行核心没有第三方 Python 依赖。当前为可运行的本地 CLI 首版，面向 macOS / Linux。

| 角色 | 默认模型 | 生命周期 |
| --- | --- | --- |
| 指挥 | `gpt-6.2-astra`，可切换 `claude-fable-5-2` | 通过持久任务台账延续决策，每次调用重新组装上下文 |
| 执行 | `claude-opus-5-5` | 一个任务或一次返工，一个新进程 |
| 审阅 | `gpt-6.2-sol` | 一次独立审阅，一个新进程 |

模型 ID 按配置原样使用；账号、模型权限或 CLI 故障直接报错，不自动换模型。每次调用都有新的进程和 `dispatch_id`，不恢复供应商会话、不启用原生子 agent、不自动合并。

```mermaid
flowchart TD
    U[用户目标] --> C[指挥：任务 DAG、验收和范围]
    C --> W[全新执行实例：一个任务]
    W --> V[确定性验证]
    V -->|通过| R[全新审阅实例]
    V -->|失败| C
    R -->|返工| C
    R -->|本批通过，还有历史问题待核验：同一候选的下一批| R
    R -->|通过且没有待核验的历史问题，放行门通过（候选上没有未解除的否决，或所有者已接受）| A[核对快照并提交隔离分支]
    A --> M[记忆与交接检查点]
    M --> C
    A --> F[全部任务完成：重新验证并整体审阅原始目标]
    F -->|本批通过，还有历史问题待核验：同一快照的下一批（沿用本次验证）| F
    F -->|通过且没有待核验的历史问题，放行门通过（同上）| D[交付分支，由操作者集成]
    F -->|缺漏| C
```

## 先运行

在这个仓库目录中执行：

```bash
python3 -m harness doctor
python3 -m harness demo
python3 -m unittest discover -s tests -v
python3 tests/run_shards.py
```

`doctor` 只检查配置中使用的 CLI 安装和登录，不请求模型；`demo` 用模拟 agent 跑真实 Git、测试、提交、记忆和交接流程，在临时目录留下可检查的结果。它不证明真实模型调用成功。

单进程 `unittest discover` 是参考跑法。`python3 tests/run_shards.py [--shards 4] [--out DIR] [--pattern 'test*.py']` 用同样的标准 discovery 收集测试 ID，在独立的 unittest 进程中并行运行。 两个入口都会在继承了忽略 SIGINT 的处置时（例如通过非交互 shell 的 `cmd &` 启动）恢复 Python 的默认 SIGINT 处理器，使真实中断测试与前台运行时行为一致，分片运行器也能收到 SIGINT 并回收分片。多片运行时，模块里唯一有测试的类可声明 `shard_methods = True`，表示方法各自拥有夹具，且不依赖执行顺序或共享状态。discovery 发现模块或类共享夹具、`load_tests` 或定制生命周期时，保留整组。中断扫测类已启用方法级调度。`shard_seconds` 中的可选耗时估计只用于平衡负载，未填写的方法使用固定默认值。分片保留人读日志，同时用独立于测试 stderr 的 unittest 结果流按 ID 核对每个方法。类或模块夹具导致的跳过也要能归到收集的 ID。收集出现重复 ID、分片失败、导入失败、结果无法对账，或有测试缺失、重复、多出时都以非零退出。

`result.json` 的 `outcomes` 按方法计数，原生 unittest 的跳过事件数还可包含同一方法中的多个子测试。绊线报告写不完整的诊断收在 `report_incomplete`（含来源），该字段用于核对证据完整性，退出码仍按测试结果与执行对账决定。

真实模型的最小联调会消耗你现有账号的额度：

```bash
python3 -m harness smoke
python3 -m harness smoke --commander fable
```

`smoke` 在临时 Git 仓库完成一个小函数，由真实指挥生成计划，再调用执行者、任务审阅者和整体审阅者，并运行真实测试。它不改动本仓库代码。在 Claude Code 会话里运行时，会话的环境变量照常传给 CLI 子进程，建议在普通终端里运行。

发送给 Codex 和 Claude 的输出 schema 分别带上在真实调用中通过验证的界限。本地契约负责完整校验，提示也列出本地约束。测试版本、模型和逐项结果见[供应商输出契约的界限](docs/validation.md#供应商输出契约的界限2026-12-01)。

独立权限与工具检查也调用配置中的真实 Claude worker 模型、消耗账号额度并保留原始证据：

```bash
python3 -m harness.permission_smoke --repo /abs/project
python3 -m harness.tool_smoke --repo /abs/project
```

权限检查在 `.harness/permission-smoke/` 建立专用现场，关闭外部 MCP，不读项目配置、不执行项目验证命令；它不证明完整命令白名单或 OS 隔离。参数、证据要求和结果边界见[真实账号联调](docs/operations.md#真实账号联调)；离线验证、已完成的真实账号联调与仍然没有运行的项目见[验证记录](docs/validation.md)。

## 对自己的项目执行任务

### 安装入口

editable 安装之后，在任何目录都能用 `harness` 命令（`pyproject.toml` 的 `[project.scripts]`）。两种方式任选其一：

```bash
uv tool install --editable <Harness 源码目录>
pip install -e <Harness 源码目录>      # 在一个虚拟环境里
```

editable 安装不复制源码：包、默认操作者配置（源码目录的 `harness.toml`）与 `shared/` 在别的目录运行时也从源码目录解析。安装会在源码目录留下 `*.egg-info/`，它已被 Git 忽略。非 editable 安装不附带默认 `harness.toml` 与 `shared/`，执行任务时要用 `--config` 指定操作者配置。

在源码目录里 `python3 -m harness …` 与 `harness …` 等价。`--repo` 默认是当前目录，所以在目标项目里直接运行即可；从别的目录调用时写 `--repo /abs/project`。`--config`、`--repo` 是全局参数，必须写在子命令之前。

### 两份配置

| | 操作者配置 | 项目配置 |
| --- | --- | --- |
| 位置 | `--config PATH`；不传时是源码目录的 [harness.toml](harness.toml) | 固定为目标仓库 Git 根目录下的 `.harness/project.toml` |
| 允许的节 | `roles`、`runtime`、`memory`、`shared` | `verification`、`permissions`、`runtime` |
| 适用范围 | 所有项目相同 | 每个项目一份 |

- 第一次使用时先在目标仓库的 Git 根目录建 `.harness/` 目录，再把 [examples/project.toml](examples/project.toml) 复制进去修改：

  ```bash
  cd /abs/project
  mkdir -p .harness
  cp <Harness 源码目录>/examples/project.toml .harness/project.toml
  ```

  项目配置的位置固定：不向上级目录搜索，没有回退，也没有命令行参数能改它；`--repo` 指向仓库子目录时用的也是 Git 根目录下的这一份（在 `git worktree` 建的链接工作树里，Git 根目录是那个工作树自己的根）。
- `verification.commands` 是确定性验证命令，`run` 要求至少一条。每条命令是只含 `cwd` 与 `argv` 两个键的表，两键都必填，例如 `{ cwd = ".", argv = ["uv", "run", "pytest"] }` 或 `{ cwd = "web", argv = ["npm", "test", "--", "--run"] }`。`argv` 不经 shell 解释。`cwd` 是命令执行的目录，相对工作树根，`"."` 表示根；工程在子目录时（它的 `pubspec.yaml`、`package.json` 或 `pyproject.toml` 所在的目录）把那个目录写成 `cwd`，不要写 `cd` 的 shell 脚本。同一 argv 在两个目录是两条命令。`cwd` 不能是绝对路径，不能以 `/` 结尾，不能有空段、`.` 或 `..` 段，每段要含非空白字符，不含反斜杠与 NUL，不含代理码点（JSON 输入可以用单独的 `\ud800` 这类转义写出它，TOML 本身不接受这种转义），最多 4,096 个字符；首段不能是 `.git`、`.harness`、`.codex`、`.claude`，任一段不能是 `.git`（按折叠后的名称判定，`.GIT` 这类写法同样拒绝）。不合格时加载配置即报错，错误写明字段路径（例如 `permissions.worker_commands[2].cwd`）与所在文件。命令形状的错误在逐个文件解析时报出：两份配置里还有预算、`fresh_checkout` 类型、准备命令需要 `fresh_checkout` 这类合并之后才检查的错误时，先报出的是命令形状的错误。目录是否存在在加载时不检查。执行时从工作树根逐级以 no-follow 打开目录（下面的结果都以单一故障为前提，见[设计：隔离与进程](docs/design.md#隔离与进程)）：某一段不存在、不是目录、是符号链接、没有权限或名称过长，或者子进程进入目录的 `fchdir` 失败（例如没有搜索权限）时，这条命令不启动，不是缺少授权：正式验证里它记为一条失败的检查（`termination_reason` 为 `start_failed`），argv[0] 本身无法执行时也按同一检查结果处理。逐级打开时遇到其他本地 I/O 错误（例如 `EIO`）时它不是检查结果，正式验证以 `runtime_failure/io` 停止；验证自己的写入或监督器出故障时的结果见[设计：不变量](docs/design.md#不变量)第 23 条。依赖需要在 worktree 中可用；生成产物应已忽略或位于工作树外，验证期间出现未忽略的新文件也会触发快照门禁。验证命令与 `permissions.worker_commands` 就是授予 worker 的执行能力（见[worker 命令与删除](docs/operations.md#worker-命令与删除)）。
- 正式验证、全新检出的准备命令和 worker 经命令代理执行的命令都可以从环境读取 `HARNESS_RUN_BASE`，其值是创建 run 时的起点提交。固定 argv 中的 `"$HARNESS_RUN_BASE"` 会按字面传递。要检查从该提交开始的变更，可将 `{ cwd = ".", argv = ["/bin/sh", "scripts/check-whitespace.sh"] }` 加入 `verification.commands`，并将以下脚本放在仓库中。该命令也可供 worker 按命令 ID 自查。

  ```sh
  set -eu
  printf '%s\n' "${HARNESS_RUN_BASE:?}"
  exec git diff --check "$HARNESS_RUN_BASE"
  ```

  也可直接配置固定脚本 `{ cwd = ".", argv = ["/bin/sh", "-c", 'exec git diff --check "${HARNESS_RUN_BASE:?}"'] }`。

- 有效配置是“内置默认值 ← 操作者配置 ← 项目配置”，后者覆盖前者。项目配置里的 `runtime` 逐键覆盖操作者配置，每个键的值整体替换（`claude_max_turns_by_role` 这样的表和所有数组都不合并）；`verification`、`permissions` 只来自项目配置，没写的键取内置默认值。合并后的有效配置再按全部规则校验。
- 节写错了文件会被拒绝，错误指出它应写在哪份文件里（例如操作者配置里出现 `verification`）；未知节和键同样被拒绝，错误给出完整键路径和所在文件。模型 ID 原样使用；`shared` 的相对路径相对操作者配置所在的目录解析。
- `run`、`resume`、`permission-diagnostics` 读两份配置，项目配置不存在、任一配置内容不合格或 `run` 的 `verification.commands` 为空，都在任何写入之前拒绝（退出码 2）。配置文件读不出时为本地 I/O 故障（退出码 1）；其他命令读哪份配置见[统一入口](docs/operations.md#统一入口)。
- `.harness/` 的 Git 忽略保护由第一次 `run`（或 `sync`、`memory add`）安装（见[数据与排查](#数据与排查)）。在那之前项目配置只是未跟踪文件，不要 `git add` 它：`.harness` 下有被跟踪或暂存的文件时，运行时拒绝初始化私有状态。Harness 仓库自己的 `.harness/project.toml` 也是本地文件，不入库。

### 执行

目标项目必须有 Git 提交，且已跟踪文件与暂存区没有未提交修改。主检出的未跟踪文件只产生警告并保留原位；任务工作树从 HEAD 创建，不复制未跟踪或忽略文件。编排器不会替你 stash。当前不支持 submodule，索引存在 gitlink 时在创建 worktree 和派发模型前报错。

在目标项目目录里运行：

```bash
cd /abs/project
harness doctor
harness run "修复分页边界错误，并补充必要的回归测试" --scope 'src/**' --scope 'tests/**'
harness run "实现导出功能" --commander fable
```

先用 `doctor` 核对回显的 `harness.package`、`harness.revision`、`config.sha256`、`shared` 路径与 `project`（项目配置是否存在、能否与操作者配置一起加载），确认加载的是预期的包和配置，而不是同名模块或另一份安装。`run` 启动时在 stderr 回显两份配置的路径与验证命令。`--config` 只在要用另一份操作者配置时才传；`resume` 比较的是有效配置，不是文件路径（见[通用规则](docs/recovery.md#通用规则)）。每次 `run`／`resume` 自动在目标项目 `.harness/operations/` 写一份操作记录，可用 `--operation-id ID` 指定 ID，同名记录已存在时拒绝。各命令读哪份配置、`doctor` 的字段、外层 agent 的操作边界与它可加载的 skill、记录与报告模板见[操作与观察](docs/operations.md)。

运行事件和诊断写 stderr，`run`、`resume`、`demo` 的 stdout 保持单个 JSON 结果。

可用 `--plan /path/to/plan.json` 提供已有计划，格式见 [examples/plan.json](examples/plan.json)。输入在创建 run、分支和 worktree 前校验任务 ID、DAG、非空验收、范围和 skill。任务 ID 不得重复，折叠后（不区分大小写等）相同也算重复：`greet` 与 `GREET` 不能出现在同一份计划里，因为任务的验证证据目录以 ID 命名。范围从仓库根目录匹配：`src/*` 只匹配直接子项，`src/**` 匹配所有层级，`**/*.py` 也匹配根目录文件；只有独立 `**` 路径段跨越 `/`。范围应覆盖必要测试与夹具。全仓库模式允许但会警告；`.git`、`.harness`、`.codex`、`.claude` 仍受保护，按名称判定、不分大小写，`.CLAUDE` 这类别名写法同样拒绝（规则见 [docs/design.md](docs/design.md) 不变量 17）。可用 `--scope PATTERN`（可重复）在启动前声明 run 的范围边界：只接受具体路径、字面子树 `p/…/**` 或 `**`；首版计划与之后每次修订新增的模式都必须能证明在边界内，`--plan` 越界时不创建 run。不声明时首版不受约束，修订只能复用已发布计划的模式。

任务的 `required_commands` 最多声明 32 条不同的完整命令 `{"cwd": …, "argv": […]}`，表示执行前置条件，不授予权限。派发前按（目录，argv）与 `verification.commands`、`permissions.worker_commands` 精确比较，原样字符串相等才算，不做大小写或 Unicode 折叠；不接受前缀，同一 argv 在另一个目录的授权不算，`verification.setup_commands` 不授予 worker 能力。`cwd` 为 `.`、argv 能被内置 [`git_query`](docs/operations.md#git_query) 解析的只读 Git 查询（例如 `{"cwd": ".", "argv": ["git", "ls-files", "-z", "--", "src"]}`）算作已满足，无需授权；`git_query` 只在工作树根执行，同一 argv 带其他目录需要显式授权。`self_checks` 按同样规则比较。缺少授权时不启动 worker 或消耗其尝试，其他满足条件的就绪任务仍可继续；已有任务选择保持绑定。`status RUN` 显示 `missing_command_requirements`（每条命令带目录），加入精确授权后普通 `resume` 即可重检，无需环境更新。计划批准不增加权限，检查不证明命令存在、执行成功或验收通过。

首次规划派发前先检查空任务表的整体审阅必要下界，供给计划则在发布前检查任务表。超限时保存容量报告并停止（`budget/context_capacity`），可用停止列出的 `resume RUN --limit context_chars=N` 继续。空表下界还需留出计划本身的空间。模型提案首次判定超限时，以同一现场的空任务表（首版）或已登记计划（修订）为基线。基线装得下时按无效输出重做一次，再失败即以 `invalid_output/redo_exhausted` 停止。基线也超限，或已判定合格的提案重放时超限，则在范围通过后保留提案（`budget/proposal_capacity`），提高上限后用同一回执继续。违反输出契约的模型计划也按无效输出重做。指挥读不出否决的无效输出也这样重做。没有通过完整审阅契约的审阅输出（包括读得出但不合格的，例如 blocking finding 缺证据、出处或引文对不上）同样是无效输出，在同一候选上自动重做一次，不交给 worker；但它读得出的否决（陈述非空的 blocking finding，或必需问题上的 `open`）留在这个候选上，直到同一候选上之后一份合格的拒绝解除它；在那之前，这个候选上的合格批准不直接提交任务或完成 run，批准晚于最后一份未解除的否决时停在 `review_conflict/unresolved_veto`，由所有者选择（批准与否决的先后怎样决定见[审阅冲突](docs/recovery.md#审阅冲突)）。worker 的无效输出计一次工作尝试后继续。规则与边界见[无效输出与自动重做](docs/recovery.md#无效输出与自动重做)及[阻塞出口](docs/recovery.md#阻塞状态与操作者出口)。

任务可另声明 `self_checks`（最多 32 条精确命令 `{cwd, argv}`）与 `evidence_requirements`（`id`、从 0 起的 `acceptance_index`、`kind`、仓库相对 `path`）。证据类型为 `static`、`simulation`、`host_integration` 或 `device`。角色收到 `verification_plan`，区分 worker 聚焦自检、全部正式任务门禁与最终门禁；自检不授权，也不替代正式验证。worker 无需默认重复全套门禁，仅在有明确诊断理由时重复。运行时按 `evidence_requirements` 直接检查候选中的文件并记录摘要，worker 不再声明证据；内容正确性仍由独立审阅核验。返工时，修复声明和审阅处置都使用运行时按本次必需问题生成的键 `f1…fN`，模型不回填来源与问题 ID；键只在收到它的那次派发里有效，每行另带原 finding 的位置、陈述与出处（worker 另带修改建议），原样不截短。worker 收到的是仍待修的历史阻断问题（对它最近一次生效的是报告或原件合格的审阅的 open，而不是可用审阅的 resolved；not_checked 不算，不合格的审阅原件不报告也不重开问题），按来源顺序至多 60 条，审阅在同一候选上分批（每批至多 60 条）核验这个候选上还没有可用 resolved 的全部历史阻断问题，问题数量没有单独的上限（每次调用的必要上下文仍受 `context_chars` 约束；“可用”与选批规则见[设计：不变量](docs/design.md#不变量)第 12 条）；声明不证明修复，候选路径与普通 evidence 中的外部日志引用保持分开。

worker 可用结构化续作请求正常交还控制权，等待精确命令授权或单次派发超时调整；满足条件后以全新派发继续原候选，累计调用和任务预算保留。`harness constrain RUN FILE` 可在停点为未接受的任务登记、替换或撤回操作者约束，只登记不派发；约束进入该任务之后的指挥、worker 与审阅输入，不授予命令权限。在目标、验收与仓库规则之内，它高于指挥指令与审阅建议的修法，但不放松这三者；整体审阅读每个任务接受时有效的约束。留有回执（例如中断之后，或提案持有时）、修订未发布或退出未确认时登记被拒，先用 `resume RUN --no-dispatch` 结算：它照常预检与结算，下一步需要新的模型派发时才暂停为 `paused`，结算已满足完成门时直接完成；它不调用模型，但会跑验证命令，也可能接受任务并提交。格式、可登记的阶段与 `--no-dispatch` 的细节见[任务约束](docs/recovery.md#任务约束)。

续作请求中的命令或方案需要先修正时，使用 `resume RUN --reject-request FILE`（`{request_id, reason}`，`request_id` 取 `status RUN` 的 `continuation.request_id`）显式拒绝当前请求，保留候选交给同一任务的全新 worker。无需先授权旧命令或增加请求的超时；拒绝记录绑定原请求和候选，累计预算继续计算，新命令仍须独立授权。`status RUN` 提供请求绑定字段，输入格式与中断恢复规则见[续作](docs/recovery.md#续作)。

默认连续执行。需要先检查计划或分步执行时：

```bash
harness run "实现导出功能" --pause-after-plan --scope 'src/**' --scope 'tests/**'
harness status RUN
harness resume RUN --approve-plan REQUEST_ID --step
harness resume RUN --step
```

`RUN` 替换为实际 run ID。带 `--pause-after-plan` 时，首版通过范围与容量检查后等待明确批准。用 `status RUN` 查看 `pending_plan.tasks` 的完整任务表，从 `pending_plan.request_id` 取 `REQUEST_ID`。等待批准时，`scope_summary` 按任务列出模式及其是否在边界内。指挥原件无法读取、摘要不符或任务表无效时，`pending_plan` 只给出 `error`，范围摘要随之不可用，其他状态仍可查看。`status RUN --full` 输出原始台账，指挥规划原件另存。普通恢复重放同一份待定计划，批准后才发布。`--step` 最多接受一个任务后暂停，最后一个任务完成后仍执行整体验收。

指挥的修订若只给当前未接受任务追加范围或前置命令且仍选它，会核验并保留该任务的候选代码，交给同一任务的新 worker；新增任务或依赖仍先归档未接受修改。提案有模式无法证明在范围边界内时被持有（回执保留、不调用模型）：核对后执行停止信息给出的 `resume RUN --scope=…` 落地同一提案，或用 `resume RUN --reject-request FILE` 拒绝它。指挥提问后 run 停止，须通过 `resume RUN --operator-decision FILE` 明确回答；回答进入下一次指挥决定。详见[指挥提问、修订与范围](docs/recovery.md#指挥提问修订与范围)。

所有更改在 `<目标项目>/.harness/worktrees/<run_id>` 的 `harness/<run_id>` 分支完成。任务通过检查和审阅后，只有树与父提交不同才创建新的本地提交。完成时输出分支、工作树路径与获批的结果提交 `result.commit`，可据此查看 diff 或集成。`result.ignored_files` 记录完成时 Git 忽略的文件路径和大小，按大小降序显示最多 100 条，其余计数。整体审阅只收到按目录折叠的路径。分支之后移动也不会改写获批的提交；最终集成由你操作。

每个接受后的树与父提交不同的任务恰好生成一个提交。提交消息由该任务的 worker 按目标仓库的提交规范撰写（`commit_message` 的主题与正文），描述任务基线到候选的完整改动，经独立审阅审查。消息不写绝对路径；消息与交付文件都不写 Harness 的私有路径、run 或 dispatch ID 与尝试历史（尝试或轮次编号、问题键、相对更早尝试的改动）。除非仓库规范要求，消息里不加 `Co-Authored-By` 之类的署名行，多出的署名行由审阅者按阻断问题退回；运行时用 `git commit-tree` 原样写入主题与正文，并在末尾追加 `Harness-Run`、`Harness-Task` 两行 trailer。作者与提交者固定为 `Personal Harness <harness@localhost>`，不签名，不运行仓库 hooks，提交编码固定为 UTF-8；运行时不推送、不合并、不改写历史。目标或仓库规则要求更多（签名、`Signed-off-by` trailer、指定作者、压缩提交、推送）时，指挥会向操作者提问，不会写成运行时做不到的验收项。

外层脚本按 trailer 识别 Harness 提交，不要匹配主题。读取时固定 trailer 分隔符，并让 `interpret-trailers` 不把正文里的 `---` 行当作补丁分隔线：

```bash
git -c trailer.separators=: log --format='%H %(trailers:key=Harness-Task,valueonly)' harness/RUN
git cat-file commit SHA | sed '1,/^$/d' | git -c trailer.separators=: interpret-trailers --parse --no-divider
```

## 验收与隔离

任务接受必须同时满足：合法 worker 结果声明完成（含合规的 `commit_message`）、Git 绑定与 HEAD 未变、修改在允许范围内、所有验证成功、独立审阅批准、该任务历史上的每个阻断问题在待接受的快照上都有可用审阅给出的 resolved（可能分几批审阅）、这个候选上没有未解除的否决（或所有者已在审阅冲突里接受这份批准）、接受前文件快照仍一致。审阅不写结论字段：没有 blocking finding 且全部必需项 resolved 才算批准。每条 blocking finding 带出处 `basis`（目标、任务、仓库文件、基线行为、协议、操作者约束或候选自己的说法），运行时按这次审阅的冻结请求与基线提交核对出处；每种出处核对什么、哪些出处要带引文、引文怎样比较见[设计：不变量](docs/design.md#不变量)第 11 条。建议可以保留，任何阻断问题都不通过。审阅者读取实际 diff、验证日志和历轮问题的证据，不接收 worker 的私有推理；worker 自报完成不等于接受。

全部任务接受并提交后重新运行验证，由新的审阅实例对照原始目标、原始计划的任务与验收、各任务接受时有效的任务约束和整条分支 diff 验收。整体拒绝须经正常修复任务门禁，不能靠反复恢复重抽审阅结论。记忆在任务接受后写入，知识提案还须逐项获批。

指挥只有一种调用 `decide`，每次返回 `implement`（选一个就绪任务并给出指令）、`revise`（首版计划，或对当前计划的增量修订并选出下一个任务）或 `ask`（向操作者提问并停止）之一；是否需要指挥决定由台账推导。`revise` 总要带理由；任务审阅退回、或所有者在审阅冲突里退回任务的批准之后，`implement` 也必须带非空 `reason`，写明失败的出处与下一步为何保留、删除或重写相关内容，运行时把它记在所派发的 worker 条目上、显示在返工记录里。返工时指挥可直接修订，缺少前置条件时补充任务，验收在当前边界内不可达时提问，无需先重复派发 worker。修订只能给未接受任务追加依赖、范围与前置命令，或新增任务；每个任务的标题、说明、验收等定义由创建它的计划固定，不能改写。操作者接受风险不改变验收；停止后的部分交付与恢复出口见[验收不可达](docs/recovery.md#验收不可达)。

一条 run 按 DAG 串行执行，复用工作树和已接受代码。Git worktree 是任务隔离，不是操作系统安全沙箱；范围检查发生在接受前，忽略文件和外部服务副作用不在 Git 快照覆盖范围内。CLI、验证命令和 MCP 服务以当前用户权限运行。更强隔离需专用 OS 用户或容器。

需要验证交付提交不依赖 worker 留下的忽略文件时，在项目配置里写：

```toml
[verification]
commands = [{ cwd = ".", argv = ["npm", "test", "--", "--run"] }]
fresh_checkout = true
setup_commands = [{ cwd = ".", argv = ["npm", "ci"] }]
```

默认 `fresh_checkout = false`、`setup_commands = []`。开启后，仅整体验证改用目标仓库外的全新 detached worktree，顺序执行准备与验证；准备不得改变已跟踪文件或留下未忽略文件，也不授予 worker 权限。任务级验证仍在原工作树，依赖仍须可用。同一 run 不可改变这两项设置。准备与验证命令的 `cwd` 相对新检出的根，新检出只含 HEAD 的已提交内容：准备命令的目录必须在 HEAD 中存在或由前面的准备命令创建，否则依赖准备失败（`verification/setup_failed`），每次 `resume` 都在同一 HEAD 上同样失败；`verification.*` 恢复时不能改，只能 `abandon` 后用改正的配置开新 run。

验证通过的检出由运行时在整体审阅派发前尝试回收；准备失败、验证失败或中断的检出保留供检查，用 `cleanup-run` 清理（见[整体验证与重验](docs/recovery.md#整体验证与重验)）。该模式仍使用当前环境、Git 配置（含内容过滤器与换行转换）及声明的准备命令。Harness 的 Git 调用关闭已配置的 hook（并发改写配置的窗口见[隔离与进程](docs/design.md#隔离与进程)）；可复现性仍取决于这些输入。审阅包里的忽略清单只列路径（目录折叠、有界），不校验内容，不能替代全新检出。

## 状态、恢复与清理

```bash
harness status
harness status RUN
harness status RUN --full
harness watch RUN
harness dashboard --port 8765
harness resume RUN
harness resume RUN --no-dispatch
harness resume RUN --limit task_attempts.TASK=6
harness constrain RUN FILE
harness waive RUN FILE
harness waive RUN --withdraw WAIVER_ID
harness abandon RUN
harness cleanup-run RUN
harness cleanup-run RUN --remove
harness cleanup-run RUN --remove-ignored
harness cleanup-run RUN --remove --remove-ignored
```

`status RUN` 显示任务、预算、待答决定、续作、范围边界、任务约束 `task_constraints`、问题裁定 `finding_waivers`、返工记录 `rework`、停止投影 `stop`（类型、标题、出口命令与诊断摘录）和运行期间账号额度的观测变化 `quota`（字段见[通用规则](docs/recovery.md#通用规则)与[额度](docs/operations.md#额度)），`--full` 查看完整台账。CLI 报告有类型的停止时，通常先写 `harness: ` 开头的错误全文，再尽力在 stderr 写一行 `[harness-json] {"event":"stop",…}`。错误续行与原因行都以两个空格开头。通知采用与 `status RUN` 相同的投影规则，省略 `detail` 和人读原因链。外层脚本按行首前缀与 `event` 为 `stop` 找本次调用的通知。没有通知时按退出码处理（见[自动记录的字段](docs/operations.md#自动记录的字段)）。`resume` 使用保存的现场和全新 agent，不恢复供应商会话，也不清零累计预算；恢复时可采纳的 worker 命令授权与额度等待策略见[通用规则](docs/recovery.md#通用规则)，其余配置及共享资产按创建时的记录核对。两份配置仍完整校验，其中合法的上限改动只影响新 run。

**额度用尽时的进程内等待。** Claude 担任的角色（worker、`--commander fable` 的指挥、配置成 Claude 的审阅者）遇到额度用尽（`provider_quota/usage_limit`）时，默认在同一进程里等到额度快照给出的重置时刻再继续，单次最多 `runtime.quota_wait_max_seconds` 秒（默认 21,600，即 6 小时；0 关闭）。等待期间 run 仍是 `running`、持有运行锁（另一个 `resume`／`abandon` 得到 `busy/run_lock`），`status RUN` 的 `quota_wait` 显示等到何时；按 Ctrl-C 或 SIGTERM 取消（记为中断），之后普通 `resume`。没有等待时停止值的 `data.wait_reason` 写明原因。它不是恢复：进程被杀就不会自动继续。条件、醒来后的核对与取消方法见[额度等待](docs/recovery.md#额度等待)。

两份配置的 `[runtime]` 上限键设置新 run 的起始值。已启动的 run 只通过 [`resume RUN --limit KEY=VALUE`](docs/recovery.md#运行期上限) 按绝对值提高。下表是内置默认值。仓库随附的 `harness.toml` 另给 Claude worker 设置 200 轮。

| 配置键 | 起始值 | `--limit` 键与含义 |
| --- | --- | --- |
| `max_attempts` | 5 | `task_attempts.TASK`，单个任务的 worker 工作尝试 |
| `max_final_rejections` | 3 | `final_rejections`，合格整体否决达到此数时收住随后的指挥返修 |
| `max_agent_dispatches` | 200 | 同名键，整个 run 的模型调用次数，包括指挥、worker、审阅和无效输出的重做 |
| `context_chars` | 120000 | 同名键，单次派发及整体审阅预检的必要上下文容量 |
| `agent_timeout_seconds` | 3600 秒 | 同名键，单次模型调用的墙钟时限 |
| `verify_timeout_seconds` | 300 秒 | 同名键，验证命令和 worker 命令的单条时限，后者还受模型调用剩余时间约束 |
| `claude_max_turns`、`claude_max_turns_by_role` | 50 轮，内置角色覆盖为空 | `claude_max_turns`、`claude_max_turns_by_role.ROLE`，单次 Claude 调用的默认及指定角色轮数 |

修订新增的任务也从创建时的 `max_attempts` 起步。计划任务数、修订次数、整体尝试次数和审阅批数没有单独的上限。整体否决后的返修还受 `final_rejections` 约束，模型总调用由 `max_agent_dispatches` 封顶，计划大小由整体审阅的必要上下文约束。派发上限停止时，`remaining_model_calls` 给出如果之后全部一次通过至少还需多少次调用。这个下界不逐批计入后续审阅，也不含指挥决定、返工和重做。

`status RUN` 的 `budgets.tasks.TASK` 显示当前任务的已用、豁免、被中断、起始、追加、上限与剩余。已校验的环境或操作者阻断，以及额度、限速、过载、认证、传输五类供应商失败可豁免工作尝试。被中断且计入预算的尝试包含在已用数中。`budgets` 还列出整体否决、模型派发、其他上限的起始与当前值、提高批数 `raises` 和 worker 调用总数 `worker_invocations`。`budget_explanation.dimensions` 按分类计数 worker 调用失败（`worker_failure_verdicts`）和已记录的豁免（`recorded_exemptions`）。完整字段见[页面](docs/operations.md#页面)。

`watch RUN` 用 macOS kqueue 或 Linux inotify 等待文件变化，只在观察结果改变时输出简短 JSONL；等待超时不重读台账。默认到阻塞、暂停、等待批准或终态后退出，`--follow` 可继续等待后续恢复。`watch RUN --state /path/to/.harness` 可以直接观察保留下来的运行证据，不要求该目录仍是 Git 工作树。不支持原生通知的平台会明确报错。观察值来自台账，不证明模型进程仍在工作。

状态和网页提供只读的返工记录 `rework`：按问题身份列出每条问题连续几个候选被判 open、是否重开、最新证据，按工作尝试列出候选相对任务基线的规模和指挥每次的理由；它不增加预算、不启动恢复、不改变验收（规则见[页面](docs/operations.md#页面)）。每次尝试的结论区分审阅退回、记录失效、没有审阅与所有者在审阅冲突里退回（`rejected_by_operator`），所有者的选择（接受，或附理由退回）列在那次尝试上；整体审阅另有一份记录。`watch` 的快照带它的摘要。

`dashboard` 在 127.0.0.1 启动只读观察网页，stdout 只打印访问地址，Ctrl-C 停止；启动成功时在 stderr 写出它读取的检出与状态目录，页眉也显示它们，浏览器标题以检出（未知时是状态目录）路径的最后两段开头；与 `status` 一样不加载配置，不启动、恢复或修改 run，刷新不启动任何 CLI。`status` 的三种形式（带 run ID 时它的格式须有效）也把检出与状态目录写在 stderr 第一行。台账记为 running 不等于进程仍在工作。页面、“预算与额度”标签、事件订阅与文件访问边界见[观察网页用法与限制](docs/operations.md#观察网页用法与限制)。

同一快照上的已保存阶段可复用：验证中断只重跑验证，审阅调用故障只新派发 reviewer，已封存的 worker 结果不重新派发。已返回的结果不重抽，读得出的拒绝、提问和阻断不会因恢复消失；worker 调用失败时当场判定，额度、限速、过载、认证、传输失败不计工作尝试（仍计入 `max_agent_dispatches`），输出完整但解不出对象结果是一次无效交付（计一次尝试后继续）。判定与保存顺序见[设计：不变量](docs/design.md#不变量)，进程未确认退出、HEAD／Git 绑定异常或证据损坏时的出口见下表与[阻塞状态与操作者出口](docs/recovery.md#阻塞状态与操作者出口)。

| 情况 | 常用出口 |
| --- | --- |
| 等待计划批准（`plan_approval/initial_plan`、`plan_approval/supplied_plan`） | 用 `status RUN` 核对 `pending_plan` 后执行 `resume RUN --approve-plan REQUEST_ID` |
| 精确命令未授权（`missing_commands/*`） | 在项目配置加入停止数据里的精确命令（目录与 argv）后普通 `resume RUN` |
| 续作请求需要先修正（`continuation/*`） | `resume RUN --reject-request FILE`；要约束这个任务之后的做法时先 `constrain RUN FILE` |
| 已保存 worker 环境阻断（`environment/worker_blocked`） | 修复条件后 `resume RUN --environment-update FILE`；要约束之后的做法时先 `constrain RUN FILE` |
| 供应商额度用尽、限速、过载或认证失败（`provider_quota/*`、`provider_failure/overloaded`、`provider_failure/authentication`） | 额度恢复或修复登录后普通 `resume RUN`；worker 的这次调用不计工作尝试；额度用尽时先看 `data.wait_reason`（为什么没有在进程内等待） |
| 与供应商的连接失败（`provider_failure/transport`） | 网络或代理恢复后普通 `resume RUN`；worker 的这次调用不计工作尝试 |
| 等待用户决定 | 从 status 取 request ID，`resume RUN --operator-decision FILE`；可重复参数一次回答多项 |
| 指挥提问 | 从 status 取 request ID，`resume RUN --operator-decision FILE` 回答；回答进入下一次指挥决定 |
| 指挥提案越出范围边界，已持有（`scope_extension/revision`、`scope_extension/initial_plan`） | 核对 `gaps` 与建议后执行停止信息给出的 `resume RUN --scope=…`，或 `resume RUN --reject-request FILE`；都不重抽提案 |
| 已判定合格、范围检查已通过的指挥提案超出整体审阅的必要上下文，已保留（`budget/proposal_capacity`） | 用 `resume RUN --limit context_chars=VALUE` 落地同一提案，不再调用指挥；或 `resume RUN --reject-request FILE` |
| 合格批准晚于同一候选上最后一份未解除的否决（`review_conflict/unresolved_veto`；批准早于它时不停在这里，见[审阅冲突](docs/recovery.md#审阅冲突)） | 和所有者一起读 `source.artifact` 的报告，由所有者选择：接受用 `resume RUN --accept-review CONFLICT_ID`（取 `source.request_id`），退回用 `resume RUN --reject-request FILE` 附理由，或 `abandon RUN`；普通 `resume` 只重报同一停止 |
| 最终验证普通非零退出（`operator_decision/answer_required`） | 指挥提问时修复环境后 `resume RUN --operator-decision FILE --reverify` 一次答复并重验；指挥决定尚未返回（如额度或服务中断）而环境已修复时，可显式 `resume RUN --reverify`（已返回的指挥决定存在时拒绝） |
| 任务工作尝试达到上限（`budget/task_attempts`） | 先看 `status RUN` 的 `rework.tasks.<task>`；要改变做法时先 `constrain RUN FILE` 登记任务约束（只登记，不加预算）；需要返工时用 `resume RUN --limit task_attempts.TASK=VALUE` 提高该任务的上限。所有者也可从该任务的 `open_findings` 取身份并用 `waive RUN FILE` 登记裁定，满足条件后用普通 `resume RUN` 直接重审，或 `abandon RUN` |
| 合格整体否决达到上限（`budget/final_rejections`） | 看 `status RUN` 的 `rework.final`。继续返修时用停止列出的 `resume RUN --limit final_rejections=VALUE`。如有仍开着的合格阻断，所有者也可从 `rework.final.open_findings` 取身份并用 `waive RUN FILE` 登记裁定，或 `abandon RUN` |
| 模型派发上限用尽（`budget/agent_dispatches`） | 用停止列出的 `resume RUN --limit max_agent_dispatches=VALUE` 提高派发上限，或 `abandon RUN` |
| 旧 dispatch 退出记录无法确认（`process_unconfirmed/*`） | 人工核实后 `resume RUN --confirm-exited DISPATCH_ID`；停止信息只列 `abandon RUN --confirm-exited …` 时（worker 已返回结果而未封存），确认之后只能放弃 |
| 运行被中断（`interrupted/signal`，退出 130） | 普通 `resume RUN`；要在下一次模型调用之前登记任务约束时，先 `resume RUN --no-dispatch` 结算 |

所有者可按审阅派发 ID 和原件中的问题下标裁定仍开着的阻断。登记只保存裁定，后续 `resume` 才继续执行。首次有派发绑定后即不能撤回。查看输入示例、阶段限制和同候选重审条件，见[问题裁定](docs/recovery.md#问题裁定)。完成结果的 `result.finding_waivers` 列出仍有效的裁定 ID。

退出码由停止类型决定：0 完成或暂停（含计划待批准），3 有文档化的出口，2 输入不被接受，1 证据、现场或 Harness 自身的问题，130 中断（见[退出码](docs/recovery.md#退出码)）。这些入口沿用原预算、范围、权限和接受条件，不能通用地丢弃已返回结果或拒绝。选项互斥见[恢复选项与互斥](docs/recovery.md#恢复选项与互斥)，各停止信息的出口见[阻塞状态与操作者出口](docs/recovery.md#阻塞状态与操作者出口)。环境更新严格 JSON 示例见[环境更新](docs/recovery.md#环境更新)，决定输入格式见[操作者决定](docs/recovery.md#操作者决定)。检查点只说明声明的输入未变且未过期，不代替验证或审阅（协议与限制见[检查点](docs/operations.md#检查点)）；操作者答复只允许对应问题继续，不增加命令权限。

`abandon RUN` 保留分支、工作树和证据并禁止恢复；它与 `resume` 一样先核验台账和加载时证据，这些证据损坏时同样被拒绝（见[证据损坏](docs/recovery.md#证据损坏)）。放弃不删除文件，移除工作树用之后的 `cleanup-run RUN --remove`。

`cleanup-run RUN` 是唯一的显式清理入口（验证通过的检出另由运行时在整体审阅前尝试回收）：默认预览，逐项列出保留的全新验证检出和分支工作树能否清理、被什么挡住，`--remove` 才逐项删除。分支工作树只在 `completed` 或 `abandoned` 时清理，其他状态报告 `retained`；工作树里被 Git 忽略的文件只在本次命令带 `--remove-ignored` 时随工作树删除（不带时报 `blocked`，`--remove-ignored` 单独使用是预览忽略清单）；验证检出里的忽略文件随检出删除。删除分支工作树前查看 `result.ignored_files` 和实时预览，并另存要保留的文件。某项受阻不影响其余各项，只有出现 `blocked` 时退出码为 1。派发或命令子进程退出未确认时整条命令拒绝，核实后可加 `--confirm-exited DISPATCH_ID`。命令不改 run 状态，不删除分支、台账或运行证据；中断后重跑同一命令续做。各状态的含义、门禁与记录文件见[放弃与清理](docs/recovery.md#放弃与清理)。

台账版本为 22。台账只存摘要与引用，完整内容在 run 目录的不可变文件里；这些文件被删除、修改或换成符号链接时 `resume` 停止并保留现场（见[证据损坏](docs/recovery.md#证据损坏)）。已完成 run 的普通恢复返回保存结果。

只支持当前台账版本：其他版本的台账在各入口一律被拒绝（`台账版本 N 不支持（当前版本 22）`），网页列表只列出它的路径、版本和“不支持”。命令行列表把这条诊断写到 stderr，stdout 的列表省略该项。见[终态与其他版本的台账](docs/recovery.md#终态与其他版本的台账)。

## 共用 skills / MCP

共用源在 `shared/`，由运行时读取，避免为两个厂商维护两套业务规则：

| 文件 | 用途 |
| --- | --- |
| [shared/RULES.md](shared/RULES.md) | 所有角色的任务协议 |
| `shared/skills/*/SKILL.md` | 角色工作方式与可选业务技能 |
| [shared/mcp.json](shared/mcp.json) | 外部 MCP 服务的唯一配置源 |

协议说明放在 RULES 与角色 skill 里，每次派发都注入；包里只放数据、索引和现场事实，没有静态协议说明（包的构成见[设计：架构](docs/design.md#架构)）。

角色 skill 自动注入一次；计划的 `skills` 选择额外技能，不需要时用 `[]`。其他技能先加载目录，再通过 `skill_read` 按需读取。旧计划引用角色 skill 仍合法且不会重复注入；不会自动安装整个 ECC 技能目录。外层会话用的 skill 在 `operator/harness-operator/`，不属于这些角色技能（见[外层 skill](docs/operations.md#外层-skill)）。

内置只读 `harness` MCP 向三种角色提供记忆、技能、运行状态，文件工具 `file_sha256`、`json_check`、`file_diff`，以及按固定形式表执行只读 Git 查询的 `git_query`；表外 argv 不执行即报错，没有记忆写入工具。形式表、参数规则与输出字段见[角色工具参考](docs/operations.md#角色工具参考)。

worker 独有的 `harness_commands` MCP 提供 `list_commands`、`run_command({command_id})`、`delete_path({path})` 和 `delete_lines({path, start_line, end_line, sha256})`。`list_commands` 给出每条命令的 ID、目录与 argv；`run_command` 在命令的 `cwd` 里执行配置中的完整 argv，不能附加参数或改目录、env，不经 shell 插值；命令目录某一段不存在、不是目录、是符号链接、没有权限或名称过长，或者子进程进入目录的 `fchdir` 失败时，命令不启动，回执记 `termination_reason: "start_failed"`，逐级打开目录时遇到其他本地 I/O 错误（例如 `EIO`）时回执记 `termination_reason: "error"`、`evidence_complete: false`；`delete_path` 删除一个 HEAD 中已跟踪、在任务 `allowed_paths` 内的普通文件，不删目录、不移动文件，删除不能被接受门禁撤销；`delete_lines` 按一基闭区间和原字节的 SHA256 删除任务内候选文本文件的整行，保留其余字节。每次调用的 journal、receipt 和输出留在 dispatch 私有 `commands/`。规则与保证见[worker 命令与删除](docs/operations.md#worker-命令与删除)。额外的命令授权写在项目配置里：

```toml
[permissions]
worker_commands = [
  { cwd = ".", argv = ["python3", "-m", "unittest", "tests.test_export", "-v"] },
  { cwd = "app", argv = ["flutter", "test"] },
]
```

同一份授权也可以写成 `[[permissions.worker_commands]]` 表数组（每个表一行 `cwd = …`、一行 `argv = […]`），两种写法解析成同一份数据。

字面 `*` 或换行由 broker 原样传递。项目配置的命令只授权 broker。Harness 给 Claude worker 生成的 CLI 层 Bash 放行规则只有只读前缀（参数只能接在 `--` 之后）。这项只读能力独立于项目配置，在 Bash 会话当时的目录里执行，不留 broker 记录。A4 的真实权限夹具在 Claude Code 2.1.332 上观察到配置命令经 Bash 被拒，以及与只读前缀重叠的 `ls -- .` 获准，见[验证记录](docs/validation.md#真实账号上的检查提交-b41c9ee)。管道或重定向须显式授权完整 `{ cwd = …, argv = ["/bin/sh", "-c", "固定脚本"] }`，子目录写进 `cwd`，不要在脚本里 `cd`；删除范围内的已跟踪文件用 `delete_path`，删除范围内文本文件的整行用 `delete_lines`，移动文件或删除目录、未跟踪文件须配置含具体路径的精确命令（如 `rm`、`mv`）。不会自动组合命令、授权 `gh`／`ssh`／`curl` 前缀或跳过权限检查，不得用后台执行绕过 broker。必要命令被拒绝时 worker 应报告环境 blocker。当前 Codex 适配器只提供只读模式，配置 Codex worker 会提前报错。

外部 MCP 支持 stdio / HTTP 和按 `roles` 限制；指挥、审阅服务必须声明 `read_only = true`，由配置维护者核实。凭据只填写环境变量名称。示例见 [examples/mcp.json](examples/mcp.json)；OpenWiki 默认关闭，启用前需填真实路径并关闭 agent 写入能力。预检验证配置，不连接服务或证明凭据可用。

```bash
harness sync --role worker
```

`sync` 生成 `.harness/generated/worker/claude.mcp.json` 和 `codex.mcp.toml`；正式 dispatch 使用各自配置，不覆盖用户 CLI 配置。Codex 使用 `--ignore-user-config`，依赖自定义 provider/base URL 的登录需先扩展适配器。生成的调用关闭个人原生 hooks 与自动记忆、关闭项目指令自动注入，并在启动参数里关闭外层 skill（见[外层 skill](docs/operations.md#外层-skill)）；只读角色的厂商差异见[设计：不变量](docs/design.md#不变量)。候选项目指令作为待审阅证据，不能改变目标、验收或权限。

## 记忆与上下文

SQLite 存在目标项目 `.harness/memory.sqlite3`，同一项目各 run 共享库，各自保留独立分支和工作树。记忆分为任务历史、获批知识和操作者事实；L0 标题、L1 摘要、L2 详情按相关性与时间检索，原始 diff、日志和结果按引用读取。任务历史摘要来自独立 reviewer，worker 只可提出待批准知识。

```bash
harness memory add \
  --key architecture.storage --title "数据库约定" \
  --text "项目使用 PostgreSQL，迁移通过 Alembic 管理。" \
  --source "docs/architecture.md"
harness memory search "数据库迁移" --level 1
harness memory search --key architecture.storage
harness memory read mem_实际ID
harness memory history architecture.storage
harness memory export > memory-backup.json
```

`memory add` 默认保存项目事实，`--run RUN` 保存仅用于该 run 的参考说明，查询也需相同 `--run`。key 在项目内全局唯一，版本替换须作用域一致，旧版本仍可 read/export。真正的继续／停止选择应使用 `--operator-decision`。所有记忆均为 `reference_only`，不授予权限或替代操作者决定。

需绑定文件依据时，在拥有该项目 `.harness` 的主检出使用 `memory add ... --source-file docs/architecture.md`，可重复指定，规范化去重后最多十个文件。文件须在同一次 HEAD 中已提交，且工作区原始字节与 Git blob 相同；不支持符号链接，也不执行换行或 Git 过滤器转换。`--source` 仍只是说明文字。`--run` 只限定作用域；不要把 `--repo` 指向 Harness 的 run 工作树，当前不会自动路由到主库。

`search QUERY` 使用本地词法匹配，正文之外也匹配可形成完整词项的 key、`knowledge:` 去前缀名称及来源路径；任务文本也使用这些规则自动召回。运行时生成的 `task:<run_id>:<task_id>` 不按 key 名称词法命中，应通过正文（任务标题与摘要）或精确 key 查找。已知名字时用 `search --key KEY` 原样等值查询，不裁剪空格、折叠大小写或归一化 Unicode。两种查询仍过滤失活、过期和不适用记录。`history KEY` 列出所有版本、来源状态和替代关系供审计，不恢复旧版或改变默认召回。

查询返回 `source_status`：`unbound` 未绑定、`matching` 声明来源匹配、`changed` 已变化、`unavailable` 不可用、`not_checked` 未完成核验、`invalid` 来源格式无效。原 `possibly_stale` 和原因列表保留；匹配不证明内容正确或来源已合入当前分支。较早 run 工作树核对主检出后来绑定的文件时，出现 changed/unavailable 是正常结果。

自动任务历史与知识默认 TTL 为 180 天，可通过操作者配置 `[memory]` 的 `task_ttl_days`／`knowledge_ttl_days` 调整，0 表示不过期；操作者事实默认不过期。检索先排列优先参考，再排列来源变化、不可用、非法或原因未知的需复核记录，组内保留相关性、时间、类型和原有过时降权。未绑定／未核验记录不额外降组，放弃或来源无效的任务历史不自动召回；来源 run 的台账不是当前版本（`source_run_status` 为 `unsupported`）时，它的任务历史也不再召回，记录本身不删除，获批知识与操作者事实不受影响。默认六条仍不能保证某条声明必然进入上下文；必要要求应写入任务验收。没有 embedding 或自动语义冲突合并。

上下文采用结构化检查点、有界检索和原始证据引用，在任务边界写 `handoff.json`；每次指挥调用重新构建输入。worker 结果的 `summary` 最多 32,000 字符，blocker、evidence 等其余自由文本字段为 4,000；后续输入只带截取的摘录和全文的路径与 SHA256。审阅 finding 的 `location` 最多 300 字符、`message` 500、`suggestion` 600，出处 `basis` 的 `ref` 与 `quote` 各 300；必需问题行原样带这些陈述，不截短。环境阻断的停止信息只带 blocker 与 summary 合计至多 2,000 字符的摘录，并给出原 worker 结果的路径与 SHA256。默认 `context_chars = 120000` 是编排输入字符上限，不是 token 数；必要约束超限就在派发前停止（`budget/context_capacity`），可选记忆按整条移除。CLI 内部上下文不在该预算内。

实际派发的 `context-report.json` 记录角色、阶段、必要字符数及字段尺寸，容器开销包含 JSON 键、引号与分隔符。成功派发的报告保留根与顶层字段尺寸及最大的 30 个嵌套字段，并在 `field_sizes_omitted` 给出省略数；必要输入超限时也保存报告且保留全部字段明细，不启动模型或扣调用预算。较长的续作历史、重复命令、过去的审阅派发及其处置与返工记录的明细通过 `input-indexes/` 中的不可变摘要索引检索。worker 与审阅包的 `latest_prior_review` 内联最近一次相关审阅和它的候选证据。`batch_count` 给出该审阅所属系列已登记的批数。当前等待条件仍保留，索引不授予命令权限。

dispatch 私有 `context-report.json` 中的 `memory_retrieval` 记录候选、匹配、作用域、数量上限与容量筛选计数。最多四十条明细，依次优先保留返回项、数量上限排除项、作用域排除项和未匹配项，并按实际 ID 标记装入情况；计数完整，明细不保证涵盖全部排除项。报告不加入模型提示词。

大量变更路径与恢复路径使用 SHA256 绑定的完整索引，按需检索，不重复塞进模型输入。相同清单共用索引，原始范围、验收、diff 与快照仍保留；索引缺失或损坏会阻止继续，不能靠截断路径绕过门禁。

默认 `agent_timeout_seconds = 3600`、全局 `claude_max_turns = 50`。可用 `claude_max_turns_by_role` 为单次 Claude 派发设置角色覆盖；源码目录的 `harness.toml` 给 worker 200 轮，未列角色沿用全局值。它是工具使用循环的资源保护，一轮可有多个工具调用，不是任务累计工具次数，也不表示验收进度。Codex 不使用此参数；供应商的 `num_turns` 仅供观测，不能直接比较判定到限。

```toml
[runtime]
claude_max_turns = 50
claude_max_turns_by_role = { worker = 200 }
```

覆盖键只接受 `commander`、`worker`、`reviewer`，值必须为正整数；Fable 指挥使用 `commander` 的值。200 是长任务的起始配置，需结合到限率、最终验收和恢复重复工作调整，不保证任意任务都能完成。已启动的 run 可用 `resume RUN --limit claude_max_turns_by_role.worker=300` 提高该角色的上限。

超时是整次模型调用的墙钟时限，持续产出不会自动延长。每次调用实际使用的时限与轮数保存在该派发条目的 `call_limits`，日后提高只影响新调用。轮数耗尽或超时的 worker 消耗一次工作尝试，已写修改及错误证据保留供恢复核对；增加容量不会清零任务、总调用或派发预算。完整输入和 `context-report.json` 保存在 dispatch 目录。

## 数据与排查

运行数据都在目标项目的 `.harness/` 下：台账 `runs/<run_id>/state.json`、事件、派发产物、验证日志、操作记录与额度样本，代码在 `worktrees/<run_id>/`。完整布局见[文件布局](docs/operations.md#文件布局)，操作记录的字段见[操作记录与记录模板](docs/operations.md#操作记录与记录模板)。

首次私有写入前，运行时保留 Git 公共目录 `info/exclude` 原字节并补充 `/.harness/`，同时建立私有根 `.harness/.gitignore` 的 `*` 保护；不改项目已跟踪 `.gitignore`。已有冲突控制文件、符号链接或被跟踪的私有状态会拒绝，不覆盖现场。`.harness/` 属于被忽略的私有运行目录，不要提交运行现场、凭据或生成 MCP 配置；日志可能包含代码与业务内容。

`status RUN --full` 的 `provider_usage` 及 `dispatch_finished` 事件记录供应商实际返回的用量，缺失用量不当作零，不汇总（见[用量与名义费用](docs/operations.md#额度)）。长进程每 60 秒在 stderr 提示仍在运行，实际超时独立生效。Git 接受步骤中断见[接受过程中断](docs/recovery.md#接受过程中断)，信号送达与强杀后的恢复分别见[中断与重新启动](docs/recovery.md#中断与重新启动)和[不能自动恢复的窗口](docs/recovery.md#不能自动恢复的窗口)；派发事件的含义见[观察网页用法与限制](docs/operations.md#观察网页用法与限制)，调用计数以台账 `invoked` 为准。

## 参考与边界

[设计取舍与参考来源](docs/design.md)记录 Orca、ECC、OpenWiki 的借鉴及厂商接口依据；实现是独立的小型编排核心，未复制这些项目源码或运行其安装脚本。当前没有接管 Orca、安装全部 ECC 插件或部署 OpenWiki 图数据库。

[验证记录](docs/validation.md)按其中标出的源码版本记录已完成的离线验证与真实账号联调，并列出未验证的项目；[设计](docs/design.md)记录架构、不变量、状态转换与限制，[恢复与操作者出口](docs/recovery.md)列出停止后的处理。一条 run 串行执行；并行需要每任务 worktree、依赖集成与冲突处理，没有实现。

### 计划审阅、依赖准备与单次监督

复杂任务可先 `run "目标" --pause-after-plan`，用 `status RUN` 审阅待定首版，再执行 `resume RUN --approve-plan REQUEST_ID`。

```bash
harness prepare-run RUN --manifest /abs/inputs.json
harness supervise -- run "目标" --pause-after-plan
harness cleanup-run RUN --remove --remove-input-copies
```

`prepare-run` 仅在暂停/等待批准且无未消费阶段的边界准备清单指定的不可变依赖。它不导入需要修改的源代码。`cleanup-run --remove-input-copies` 仍为预览，必须同时 `--remove` 才删除登记且未修改的副本；源文件和其他忽略文件保留（加 `--remove-ignored` 时其他忽略文件随工作树删除；`--remove-ignored` 不能代替 `--remove-input-copies`）。清单与恢复规则见 [操作说明](docs/operations.md#依赖副本清单)。

`supervise` 只启动一次指定的 Harness `run`/`resume`，保留子进程 stdout，监督回执写入 `.harness/supervision/` 并输出到 stderr，退出码等于子进程退出码；不会重启或自动恢复。父进程退出仍不证明 broker 子进程退出。要在 run 停下时得到提示，用 `watch RUN`（到阻塞、暂停、等待批准或终态时退出）或 `supervise`。

Claude 调用只用 JSON 输出（`--output-format json`），终态只从派发目录的 `process.stdout` 读取；错误、缺失或损坏的终态及非零退出均不能接受。观察不到的读取范围或拒绝原因保持未知。只读 `permission-diagnostics RUN DISPATCH --command-json '{"cwd": ".", "argv": ["python3", "-m", "unittest"]}'` 对比供应商拒绝证据和当前有效配置（含项目配置）中的精确命令能力（`local_exact_command_match` 要求目录与 argv 都相同），并在 `builtin_coverage` 中单独说明该命令是否由内置 `git_query` 覆盖（`cwd` 不是 `.` 时总是不覆盖）；`--command-json` 一出现就比较，`null`、空串与数组都被拒绝；它不执行命令或扩大权限。`status` 和 dashboard 同时显示预算的已用/上限/剩余与调用、审阅候选、失败、无效输出等独立维度。
