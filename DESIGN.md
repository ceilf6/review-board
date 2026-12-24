# review-board 架构与安全规范

> 本文档陈述 `review-board` 的现行架构、运行不变量与安全边界，不含任何真实出口 IP、主机地址或个人信息（文档自身也会进入跨厂商评审上下文）。

## 0. 要解决的问题

在多厂商模型交叉评审工作流中，若依赖人工将方案或代码变更复制到不同 CLI 会话、再将意见粘回作者会话逐条答复，会产生三项结构性成本：

1. **意见缺乏稳定编号**：跨轮次重提或被驳回的条目没有全局唯一标识，难以核对第 N 轮某条意见是否与前序轮次属于同一问题。
2. **缺乏结构化裁决账本**：「采纳哪些、驳回哪些及依据、哪些低风险边界冻结不改」散落在对话历史中，后续轮次评审器无法感知，导致反复纠缠同一细节。
3. **缺乏确定性收敛条件**：没有严重度闸门、配额上限与法定票数判据时，评审循环容易无限发散。

`review-board` 通过只读快照工作树、稳定意见 ID、留痕裁决账本、本地回环评审看板与后台栅栏唤醒，将跨 CLI 多轮会审收敛为可审计的确定性状态机。

## 1. 使用姿势

**作者侧**（Agent A）：

```bash
review-board open docs/plans/input-validation.md
review-board dispatch input-validation
```

A 创建讨论区 → 生成只读快照 → 后台并行派发异构模型 CLI（如 `codex`、`agy`）→ 席位全部进入终态或到达整轮截止时间后回调唤醒 A → A 汇总意见、逐条裁决并修订方案。

**评审侧**（Agent B，另一交互式会话，可为 `claude` / `codex` / `agy` 等）：

```bash
review-board join input-validation --as b --model claude-opus-5-5   # 返回提交凭据
# … 独立冷读评审 …
review-board submit --ticket <凭据> --file <tmp>
```

**代码侧**（独立代码审查）：

```bash
review-board open --code --base origin/main --head HEAD --author-cli agy --author-model gemini-4-carbon-high
```

收敛结算时在讨论区根目录产出可直接附入 PR / MR 的 `cr-summary.md` 独立评审摘要。

## 2. 标的与快照

| 维度 | `plan` | `code` |
| --- | --- | --- |
| 标的 | 一个或多个 Markdown 方案文档 | Git diff |
| 评审器读源码 | **按需抽样核对源码** | 必须 |
| 意见落点 | 方案章节（如 `§x.y`） | `文件:行` 或测试名 |
| 跨厂商规则 | 同源告警 | **硬性跨厂商独立票**，见 §8.3 |
| 终局产物 | 定稿方案与历轮账本 | `cr-summary.md` |

**`plan` 模式同样需要源码只读视图。** 方案文档经常对现有接口签名、调用链或配置行为做出前提断言；若不核对源码现状，极易放过建立在错误代码假设上的方案设计。因此 `plan` 模式的 `request.md` 明确要求「凡是对源码现状的断言请抽样核对」，并向评审器挂载仓外 `HEAD` 只读 worktree（见 §2.1 与 §8.1），而非直接暴露主工作树根目录。

### 2.1 三种快照，显式声明背书范围

| 类型 | 构造方式 | 背书范围 |
| --- | --- | --- |
| `commits` | `git worktree add --detach <wt> <head_sha>` | 该提交（可用于 PR / MR 背书） |
| `worktree` | `git worktree add --detach <wt> HEAD` → 应用 **`git diff --binary HEAD`**（`git apply --binary`）→ **仅拷入 `git ls-files --others --exclude-standard` 列出的未跟踪文件** | **仅对当次本地工作区内容背书，不为任何 PR 提交背书** |
| `docs` | 文档全文 + `sha256` 存档副本，**外加 `HEAD` 只读 worktree 供核对源码** | 该文档快照版本 |

- **`worktree` 快照严禁对主工作树执行 `copytree`。** 直接递归复制会把被忽略的 `node_modules/`、`.venv/`、`dist/` 以及包含真实密钥的 `.env` 一并带入快照目录并暴露给外部评审器。使用 `git ls-files --others --exclude-standard` 天然排除全部被 Git 忽略的路径。
- **补丁必须启用 `--binary`，且 `git apply` 非零退出即中止 `open`。** 对含 NUL 字节的二进制文件，普通 `git diff HEAD` 仅输出摘要行而无法被 `git apply` 还原；`git diff --binary HEAD` 配合 `git apply --binary` 保证字节级一致，应用失败立即报错中止，防止评审器读到残缺快照。
- **快照构造完成后递归去除写权限（`chmod -R a-w`）**，并对支持工具白名单的评审器施加只读权限约束。
- **清理顺序固定为 `chmod -R u+w` → `git worktree remove --force` → `git worktree prune`。** 未恢复所有者写权限直接执行 `remove --force` 会因 `Permission denied`（`rc=255`）导致 Git 注册被摘除而物理目录残留；反之若工作树被用户显式 `git worktree lock`（`rc=128`），注册与目录均在，绝不能无条件 `rm -rf` 破坏受保护锁：

| 失败类型 | `rc` | Git 注册 | 物理目录 | 处置策略 |
| --- | --- | --- | --- | --- |
| 权限残留 | 255 | 已摘除 | 残留 | 仅当注册已不在 **且** 路径严格等于本轮记录的受信任快照目录时执行 `rm -rf` + `prune` |
| 显式锁定 | 128 | **仍在** | 仍在 | **保留现场**，在 `round.json` 记录失败原因并告警，不覆盖锁、不删文件 |

- `open --code` 选择 `commits` 快照但检测到工作区存在未提交变更时，必须阻断告警并要求显式 `--allow-dirty` 或改用 `--snapshot worktree`，防止漏评尚未提交的代码。

### 2.2 评审结果的版本绑定、跨轮全量基准锁定与截断护栏

- `round.json` 记录 `snapshot_id`、`base_sha`、`effective_base_sha` 与 `reviewed_head_sha`；评审器必须在报告首部原样回填 `snapshot_id`，不匹配即判 `incomplete`。
- **`cr-summary.md` 必须记录 `base_sha`（取有效基准 `effective_base_sha`）与 `reviewed_head_sha` 并在生成时核对当前仓库 `HEAD`。** 若评审通过提交 A 后本地又产生了新提交 B，旧报告不能为 B 背书：当前 `HEAD != reviewed_head_sha` 时保留原始意见与结论，同时显式标注「新提交尚待复审」，且不输出「独立 CR 通过」。
- **跨轮全量 diff 基准锁定（`--allow-base-change`）**：为保证每一轮代码复审始终审视分支相对基准的最新完整全量变更（而非仅上一轮局部增量 commit），`code` 讨论区在首轮落盘时锁定有效基准（`commits` 三点比较锁定 `merge_base(base_sha, head_sha)`，`worktree` 两点比较锁定 `base_sha` 与分叉共同祖先 `head_anc_sha`，且同一讨论区禁止跨轮混用 `commits` 与 `worktree`）。未传 `--id` 时默认别名采用与 `--base` 解耦的 `<branch>-<snapshot_type>-<head>`（写入 `default_alias_key`，兼容精确回溯升级前的旧版 `<branch>-<base>-<head>` 讨论区）。第 2 轮及以后省略 `--base` 自动继承锁定基准；若显式 `--base` 导致有效基准改变（如误传上一轮 `HEAD`/`HEAD~1`）或检测到分支已 `rebase`，默认 fail-closed 报错阻断（`rc=2`）；仅显式携带 `--allow-base-change` 时允许更新基准并将 `clean_streak` 重置为 `0`（若该轮被隐私门禁拦截 `aborted:privacy`，`board.json` 中已锁定的基准、`clean_streak` 与 `pinned_seats` 保持冻结不变）。
- **第 2 轮及以后的全量复审提示词锚定**：`round >= 2` 时，`request.md` 在 `plan` 与 `code` 模式下自动注入「全量复审铁律」，明确要求评审席位通盘审查下方完整快照（检查修复引入的新回归与跨模块连锁影响），并将历轮裁决摘要限定为核对已采纳项与避免无新证据重复已驳回观点。
- **内联上限 `400,000` 字节与 `code` 截断 fail-closed（`--allow-truncated`）**：默认 `--max-inline-bytes` 为 `400000`（须为正整数）。逐席位记录 `delivered` 投递范围（`full` / `truncated:<N>`）。由于仅收到截断补丁的席位在 `code` 模式下不能充当法定独立通过票，当 `code` 全量 diff 超出 `max_inline_bytes` 且未显式传 `--allow-truncated` 时，`open` 在落盘 `round.json`/`board.json` 前立即清理临时快照工作树并报错阻断（`rc=2`，提示推荐的 `--max-inline-bytes` 值）；显式传 `--allow-truncated`（或 `plan` 模式超大文档）才降级为 `truncated:<N>` 并同步在 `stderr` 与 JSON 输出 `truncation_warning`。

## 3. 讨论区布局、双层 ID 与并发锁序

```text
<主工作树>/sessions/reviews/input-validation/
├─ board.json            # board_id、别名、标的、作者 CLI/模型/会话、轮次、声明边界
├─ deferred.md           # 冻结的「不触达」条目，编号 D1、D2…，带进后续每一轮
├─ backlog.md            # 默认归档的 minor/nit 沉淀池，不阻塞收敛
├─ history.md            # 历轮裁决流水，每段带 board_id + round 幂等标识
├─ round-02/
│  ├─ round.json         # 席位名册、状态、退出码、delivered、出口校验证据、decision_mode 与放行记录
│  ├─ input/             # 暴露给评审器的唯一讨论区子目录：仅含 request.md（及文档快照副本）
│  │  └─ request.md
│  ├─ reviews/seat-01.md  seat-02.md …          # 文件名由脚本分配，封轮前暂存于仓外
│  ├─ logs/seat-01.stderr.log  seat-02.raw.json …   # 评审器不可见
│  ├─ inbox.md / inbox.json
│  ├─ analysis.json      # 人工把关模式下作者提交的核实依据、同根因分组与快照片段存档
│  ├─ draft.json         # 网页与 CLI 共用的乐观并发把关选择草稿（含版本与作用域绑定）
│  ├─ verdict.md         # 唯一结算裁决来源（含阻塞项及显式采纳/驳回的选填项）
│  ├─ late/
│  └─ .closed            # 结算完成标记
└─ round-01/ …
```

- **评审器视野隔离（仅暴露 `input/` + 仓外只读快照 + 封轮前仓外暂存）**：
  - 无头席位仅挂载 `<round_dir>/input` 与仓外只读 `<snapshot_wt>`，绝不把主工作树根 `<repo_root>` 或整个 `<round_dir>` 传给 `--add-dir` / `-C`。
  - 在途无头与交互式评审产物在首次封轮发布前均暂存于仓外随机目录 `~/.review-board/inflight/<board_id>/round-NN/<seat>-<nonce>/`，到达全员终态或窗口截止时先原子发布至 `<board>/round-NN/reviews/` 与 `logs/` 再持久化 `sealed=True`（若单席位失败触发自动重试会将旧失败尝试产物提前脱敏归档至 `logs/`，若在发布后写 `sealed=True` 前发生崩溃恢复或执行 `--retry-failed` 同轮仅重跑失败席位，已发布的既有席位报告仍保留在 `reviews/` 中）；完整出口校验日志（可能含真实出口 IP）始终存放在仓外 `~/.review-board/egress/<board_id>/round-NN/`，讨论区仅记录布尔校验状态与失败阶段。
  - **同 UID 权限边界说明**：上述机制实现的是「默认不递交主工作树 + 封轮前不落讨论区」，而非操作系统级跨 UID 内核强隔离。所有席位与调度器以同一 OS UID 运行时，无读沙箱约束的 CLI 子进程在操作系统权限层面仍可按已知绝对路径直读同 UID 文件；读隔离强度取决于对应 CLI 自身的沙箱能力（如 `agy` 权限白名单、`mcode` Seatbelt 写沙箱）。
- **讨论区固定落在主工作树**：通过 `dirname(git rev-parse --git-common-dir)`（及 `core.worktree`）定位主工作树根。即使在临时 linked worktree 中开发并销毁分支 worktree，讨论区账本也不会随之丢失。若 `plan` 路径位于 `<prefix>/sessions/plans/...` 下，讨论区对应落在 `<主工作树>/<prefix>/sessions/reviews/<alias>/`；其余路径统一落在 `<主工作树>/sessions/reviews/<alias>/`。
- **忽略状态检查统一调用 `git check-ignore -q <path>`**：同时覆盖 `.gitignore`、`.git/info/exclude` 与全局忽略配置；未被忽略时仅在 `stderr` 输出提示，不自动改写仓库跟踪文件或 Git 配置。
- **双层 ID**：内部 `board_id` 为全局唯一的 8 位十六进制随机串；人类可读别名（如 `input-validation`、`pr-65`）作为检索键允许跨仓同名，全局注册表 `~/.review-board/boards.json` 维护映射，同名跨仓歧义时列出候选仓库路径与创建时间供显式选择。`--as` 仅作显示名，落盘文件名固定为 `seat-NN.md`，防止碰撞账本文件名或路径穿越。

### 3.1 提交凭据（`ticket`）

`join` 返回绑定 `board_id + round + seat + 随机串` 的唯一凭据，`submit --ticket <凭据>` 按凭据定位落点：

- 交互席位在第 N 轮报名、超时封轮后第 N+1 轮已开启时，凭原凭据交稿仍准确归入第 N 轮 `late/`（并在后续轮次开启时自动带入参考），绝不会误写入第 N+1 轮名册。
- 多个外部会话使用相同 `--as` 显示名不会互相覆盖。
- 席位状态已为 `done` 时拒绝重复覆盖交稿；仅未封轮的已完成交稿或尚未被后续轮次吸纳消费的 `late/` 迟到稿允许显式传 `--replace` 替换（已封轮的当轮正式交稿及已消费的迟到稿禁止替换）。

### 3.2 三把锁与固定锁序

| 锁文件 | 保护对象 |
| --- | --- |
| `<board>/round-NN/.seal.lock` | **封轮判定与 `join` 报名互斥** |
| `<board>/.lock` | `board.json` / `round.json` 读改写互斥 |
| `~/.review-board/.registry.lock` | 全局注册表 `boards.json` 并发注册互斥 |

- **嵌套持锁时严格遵循 `.seal.lock` → `<board>/.lock` 顺序**，消除死锁。
- **消除封轮竞态**：「判定全终态并封轮」与「外部 `join` 报名」竞争同一把 `.seal.lock`。`join` 先拿锁则排入本轮等待名册；封轮先拿锁则 `join` 当场获知已封轮并转为 `late` 模式。
- **`--join-grace` 默认为 `0`**：未传 `--expect` 时无头席位全部结束即封轮唤醒；显式传入 `--expect <n>` 时按报名席位数等待至整轮截止时间。
- **原子落盘**：所有 JSON 与 Markdown 状态文件统一采用 `写入同目录临时 .part → fsync → os.replace` 原子替换。

## 4. 生命周期与调度

| 子命令 | 职责 | 幂等与并发语义 |
| --- | --- | --- |
| `open` | 创建或续开讨论区 + 分配轮次号 + 构造只读快照 + 隐私扫描 + 生成 `request.md` + 启动或复用本地回环看板服务 | 轮次号仅在此分配；同时只允许一个未关闭轮次（隐私拦截轮除外） |
| `dispatch` | 保活看板服务 → 逐席位启动与出口校验（§9）→ 监管时限、自动重试与替补补位（§4.1）→ 全终态或到达整轮截止时间封轮 → 按模式触发唤醒 | 中断重跑沿用持久化窗口与席位起点，仅补未完成工作 |
| `join` | 交互席位报名占席，返回 `ticket`、只读快照路径、输出契约与截止时间 | 已封轮或过截止时间自动分流至 `late` 模式 |
| `submit` | 校验报告头与 `snapshot_id` → 暂存或原子发布 → 持锁更新席位状态为 `done` | 未封轮已 `done` 席位或未消费 `late` 稿需 `--replace` 方可覆盖（已封轮正式稿禁止覆盖） |
| `collect` | 解析各席位报告 → 生成排序截断后的 `inbox.md` + 按稳定意见 ID 增量补齐 `verdict.md` 待裁决槽位 + 计算 `awaiting_release` | 不覆盖已填裁决；支持 `--if-generation` 条件消费去重 |
| `analyze` | 人工把关模式下校验并存档作者核实分析、同根因分组及快照源码片段（`analysis.json`） | 每次提交递增 `analysis_version` 并使旧放行失效 |
| `draft` | 读取或持锁原子更新本轮共享把关草稿（`draft.json`），校验作用域与乐观并发版本号 | 只读查询零副作用；写入递增 `version` |
| `release` | 核对草稿与分析版本、冻结把关选择并物化写入 `verdict.md`，登记本轮人工放行 | 存在 `待讨论` 或缺理由类别的 `不触达` 时拒绝放行 |
| `mode` | 在人工把关（`attended`）与无人值守（`auto`）间切换；切 `auto` 时锁定保留用户已做出的明确选择 | 同模式重复调用幂等 |
| `check` | 只读校验人工放行状态、必填与选填裁决完整性、冻结决定一致性、法定票数与收敛状态 | 纯只读 |
| `close` | 按 `board_id + round` 幂等写入 `deferred.md`、`backlog.md`、`history.md`（代码模式更新 `cr-summary.md`），标记 `.closed` 并安全清理快照 worktree | 账本段落带唯一标识，中断重跑不重复追加 |
| `serve` | 启动、查询复用或停止当前状态目录的 `127.0.0.1` 本地回环看板服务 | 代码指纹一致时直接复用，变化时自动热重启 |

### 4.1 选席、席位时限、自动重试与整轮预算（`scheduling_version: 2`）

- **动态异构选席与跨轮必选席位锁定（`pinned_seats` / `--allow-seat-drop`）**：未传 `--seats` 且讨论区未锁定 `pinned_seats` 时，从 `candidate_seats` 过滤掉与作者同 CLI（匹配席位键、`kind`、`cli` 或 `command` 席位 `argv[0]` 可执行文件名）或同模型厂商的席位，并跳过当前平台不支持的沙箱席位（如非 macOS 下的 `mcode`），取前 `default_seat_count` 个作为主席位；覆盖配置仅声明 `default_seats` 且未声明 `candidate_seats` 时使用静态名册。替补席位从 `fallback_seats` 过滤同源与已入选项，被滤空时从 `candidate_seats` 剩余异构项递补。显式 `--seats` 包含同 CLI 席位时强制标记 `independence: peer`（随 `launch.json` 冻结）。当 `open` 显式传入 `--seats` 时，去重保序列表作为必选席位持久化写入 `board.json["pinned_seats"]`：后续轮次省略 `--seats` 自动继承 `pinned_seats`；显式传入包含全部 `pinned_seats` 超集的 `--seats` 时允许当轮临时扩容（不覆盖原 `pinned_seats`）；若缺失任一已锁定席位（例如误因前序轮次限流试图踢出用户点名席位），在创建轮次目录前直接 fail-closed 报错阻断（`rc=2`），除非显式传入 `--allow-seat-drop` 更新锁定列表。
- **席位独立时限**：每次尝试启动前成对采样墙钟与单调钟，先将 `started_epoch`、`seat_deadline_epoch`、`attempt_round_deadline_epoch` 持久化再调用 `Popen`。在线监管按单调钟判定超时（`seat_timeout`），崩溃恢复按持久化墙钟与 `.exit.rc` 的 `mtime` 还原真实完成时点；不设无输出空闲超时（适配结束前零输出的 JSON 批处理 CLI）。
- **自动重试与单次补位**：主席位发生 `seat_timeout`、非零退出或瞬时出口传输错误（未命中确定性策略拒绝标记且含 `curl` 传输错误码或 TLS 超时）时，先进入 `retrying` 状态，退避 `retry_backoff_sec`（默认 15s）后自动重拉同一席位（默认 `default_max_retries=1`，替补不重试）。重拉前在锁内复核整轮剩余时间不少于该席位时限，预算不足或席位配置缺失时经 `release_retry_plan` 回滚并记录 `retry_skipped`，随即进入替补判定。启动前确定性异常（缺可执行文件、非法配置、缺出口脚本等）标记 `non_retryable=True` 直接转判补位；整轮截止超时（`deadline_timeout`）不重试。每轮最多触发一次替补补位，且仅在剩余窗口不少于替补席位时限时启动，否则记 `fallback_skipped`。`--retry-failed` 开启新一代次窗口并重置重试计数。
- **模型不支持识别**：非零退出且错误输出命中模型不支持特征时，记录 `model_unsupported=True`，跳过同席位无意义重试并转判补位，同时在 `dispatch` JSON 摘要的 `cli_upgrade_hints` 与 `stderr` 输出升级提示（不自动修改或升级用户全局 CLI 二进制）。
- **整轮预算与缩窗冲刷**：未传 `--timeout` 时整轮预算自动推导为 `max(主席位时限 × (1 + 重试次数) + 退避 × 重试次数) + 首个替补时限 + 60s`（且不低于 `join_grace`）；显式 `--timeout` 作为硬上限，同窗口重入收紧 `--timeout` 时通过持久化 `completed_epoch` 与 `pending_cap_archive` 两步状态机幂等冲刷超限产物（无头超限归档为 `logs/*.timed_out.md`，迟到交互稿转入 `late/`）。
- **配置快照冻结与双键脱敏**：`open` 将本轮生效的 reviewers 配置以 `0600` 冻结至 `<state_root>/configs/<board_id>/round-NN.dispatch-config.json`（`close` 时清理）。每次尝试启动前以 `0600` 写入含 `literals` 与 `secret_literals` 双键的 `<seat_id>.redact.json`；收割、预览、封轮发布、归档全路径强制校验该双键清单，缺失或损坏时 fail-closed 标记 `<seat_id>.quarantined` 并保留暂存原件不予发布。正式评审正文仅遮蔽 `secret_literals` 以免破坏合法技术发现，诊断日志与超时归档遮蔽完整 `literals`、通用密钥模式与公网 IP。`status <board>` 在内存中深拷贝计算窗口与在途席位进度，零磁盘写入。

### 4.2 本地回环看板与人工把关闸门（`decision_mode: auto | attended`）

- **同一看板、两种模式与双层视图**：默认 `auto`（无人值守），用户要求逐轮介入时通过 `open --attended`（或 `mode --attended`）启用人工把关，跨轮继承且独立于 `--wakeup wait|queue`。两种模式均由 `open` 启动或复用 `127.0.0.1` 本地 HTTP 服务并返回 `board_url`（`auto` 只读不弹窗，`attended` 自动打开讨论区页面；服务不可用时自动降级，不阻断 CLI）。根总览页 `/board`（`/` 自动跳转 `/board`）按主仓库 `repo_root` 聚合展示全机讨论区的三档运行态（待把关、进行中、已归档）及同会话脱敏串联；单讨论区页 `/board/<board_id>` 提供返回总览链接、同仓讨论区横向切换条与轮次切换按钮，历史轮次与 `auto` 模式均为只读。
- **单次放行闸门与共享草稿**：`attended` 模式下，只要本轮存在任何阻塞、需人工判断、非阻塞或超额意见（`awaiting_release: true`），在完成有效 `release` 前 `check` 与 `close` 均拒绝结算。网页与 CLI 共用 `round-NN/draft.json`（绑定 `board_id + round + seal_generation + report_digest + analysis_version` 与递增 `version`）；网页点选或刷新仅保存草稿、不提供网页端直接放行接口。仅当用户在原会话确认后，作者读取最新草稿版本执行 `release` 冻结决定并写入唯一结算源 `verdict.md`（无原生会话宿主凭每轮 `author_gate_token` 防串轮）。重试换代、报告摘要变化或重交 `analyze` 会令旧放行自动失效。
- **快照片段固化与选填项记账**：`analyze` 提取源码片段时仅允许读取本轮 `round-NN/input/` 与只读 `snapshot_worktree` 内的常规文件（拒绝路径越界与软链）并存入 `analysis.json`，确保 `close` 清理工作树后历史轮仍可完整回看。被显式指定为 `采纳` 或 `驳回` 的 `minor`/`nit`/超额项在 `verdict.md` 选填区跨 `collect`/`close` 保留，幂等记入 `history.md` 并从 `backlog.md` 排除；中途 `mode --decision-mode auto` 会锁定保留草稿中用户已明确做出的非 `待讨论` 选择。
- **本地服务安全边界**：仅使用 Python 标准库监听 `127.0.0.1`（默认状态目录 `~/.review-board` 首选端口 `18420`，支持 `REVIEW_BOARD_WEB_PORT` 覆盖，冲突时回退空闲端口；自定义 `REVIEW_BOARD_HOME` 默认随机空闲端口并在重开时优先复用 `preferred_port`），所有请求强制校验 `Host`（请求若携带 `Sec-Fetch-Site` 则要求为 `same-origin` 或 `none`），草稿写入 `POST` 强制校验匹配的同源 `Origin` 与 `X-Review-Board: 1` 请求头，仅开放同源 JSON 草稿写入接口，按白名单投影字段且前端纯文本转义外部内容，无任意文件读取或命令执行接口。

## 5. 输出契约与解析

```markdown
## 结论: 通过 | 请求修改 | 需人工判断
## 快照: <snapshot_id>

### [R1] 一句话标题
- 严重度: blocker | major | minor | nit | out-of-scope
- 依据: 文件:行 / 可复现命令 / 方案原文引用
- 影响: 不改会发生什么
- 建议: 怎么改
```

`## 快照` 在 `plan` 与 `code` 两种模式下均必填且须严格匹配当轮 `snapshot_id`，防止旧轮报告跨轮混用。

**「报告有效」与「结论通过」严格分离**：

| 席位解析态 | 判定条件 | 参与收敛计数 | 允许结算 |
| --- | --- | --- | --- |
| `valid-pass` | 合法结论行「通过」且不含 `blocker`/`major` 阻塞意见（允许零条意见或仅附非阻塞建议） | 是 | 是 |
| `valid-issues` | 合法结论行「请求修改」且含 ≥1 条意见（或结论行「通过」但含 `blocker`/`major` 意见，或非结构化正文保底入账） | 是 | 阻塞项裁决后 |
| `valid-judgment` | 合法结论行「需人工判断」 | 是 | **否，须在 `verdict.md` 填写 `已裁决`/`采纳`/`驳回` 及说明（标记 `升级站主` 表示等待拍板，未改填终局裁决前仍阻塞结算）** |
| `incomplete` | 超时 / 非零退出 / 空输出 / 缺结论行 / 快照不匹配 / `blocked:egress` / 脱敏隔离 `quarantined` | **否** | 否 |

- **结构化 JSON 转译**：默认 `codex`、`claude` 与 `agy` 席位共用 `assets/agy-review.schema.json` 结构化输出，由收割逻辑统一校验收割端必填字段（顶层 `verdict`、`snapshot`、`findings` 及条目必填字段；生成端 Schema 包含 `summary`，收割解析兼容省略 `summary`）并渲染为标准 Markdown 落盘（其中 `agy` 原始响应经脱敏后留存 `raw.json`，`codex` 与 `claude` 仅落盘转译后的 Markdown、不保留含宿主会话元数据的 `raw.json`）；`mcode`、`dsh` 或显式配置 `"format": "markdown"` 的席位直接解析 Markdown，有正文但未匹配条目头时归入 `valid-issues` 单条保底待裁决项，宁可显式暴露也不静默丢弃。
- **先按严重度排序再配额截断**：先按 `blocker > major > minor > nit > out-of-scope` 排序，**`blocker` 与 `major` 永不截断**，仅对超出单席位配额的 `minor`/`nit` 截断移入 `inbox.md` 末尾「超额未计入」区，避免前置小建议挤掉靠后的阻塞缺陷。
- **显式编号判重**：`request.md` 附带历轮已冻结的 `deferred.md` 条目（`D1, D2...`），规定无新证据禁止重提、有新证据须标注 `[reopen:D1]`；违规换说法重提时，作者在 `verdict.md` 填写 `裁决: 重复 D1` 即可免改放行。

## 6. 五道防纠缠护栏

1. **事前边界声明**：`--out-of-scope "…"` 显式排除本轮不做事项，标为 `out-of-scope` 的意见不进入裁决阻塞清单。
2. **严重度闸门**：仅 `blocker` 与 `major` 阻塞收敛；`nit` 限定为命名、措辞、风格等非功能细节且提示词默认抑制。
3. **单席位配额**：单席位计入上限 ≤8 条，其中 `minor + nit` ≤3 条，溢出部分按 §5 排序后归入超额参考区。
4. **`不触达` 冻结账本**：针对极端低概率边界或过度设计，允许裁决为 `不触达`，但必须从三类法定理由中三选一（`无可达代码路径` / `无设备环境可复现` / `修复成本高于风险且风险已记录`）并给出依据。结算后自动写入 `deferred.md` 带入后续轮次；`code` 模式强制同步列入 `cr-summary.md` 的「已知未处理」章节。
5. **法定票数与轮次上限**：
   - 本轮 `clean` 条件 = **无新增 `blocker`/`major`** + **满足法定票数** + **无未裁决的 `valid-judgment`**。
   - 法定票数：`plan` 模式需 ≥1 个有效报告（`parse_state` 为 `valid-*`，不限内联是否截断）；`code` 模式需 ≥1 个非交互式（排除自报模型的 `interactive_join`）、满足 `model_verified` 条件（`dsh` 经配置探针核验，其余席位按非空配置模型声明，见 §8.3）、跨厂商 **`independent`**、完整内联投递（`delivered == "full"`）且结论为「通过」（`valid-pass`）的席位。
   - **全员 `incomplete` 绝不判 `clean`**，固定返回 `incomplete`（退出码 `2`）。
   - 单席位因限流或网络异常失败时，其余有效席位满足法定票数即可正常推进；席位间存在分歧时摘要如实保留各方原始结论。
   - 连续 `--require-clean`（默认 `1`）轮 `clean` 判定 `converged`；达到 `--max-rounds`（默认 `4`）上限仍未收敛时停止自动派发，转交人工决断。

## 7. 唤醒与消费回执

每轮 `wakeup_mode`（`wait` 或 `queue`）与每代封轮的 `wakeup` 发送回执独立持久化：`wait` 模式由作者在前台或轮询等待，封轮不入队；`queue` 模式在封轮时向已登记会话投递唤醒通知。重试换代会递增 `seal_generation` 并重置唤醒回执。

支持后台串行接力：`dispatch <board> --round <N> --wakeup queue` 先等待原派发锁释放，再按固定锁序复核轮次与关闭状态，为在途轮恢复监管或为已封轮补发通知。队列唤醒通知携带 `[review-board:wakeup:<id>:rNN:gG]` 标记，作者通过 `collect <id> --round N --if-generation G` 条件消费：遇到过期代次、未封轮、已关闭、隐私中止或当前会话已消费时幂等返回 `skipped: true`，零文件副作用。

| 角色 | 唤醒与同步机制 |
| --- | --- |
| 无头评审席位 | 一次性子进程，由 `dispatch` 直接监管退出码与输出句柄 |
| 作者 A（Claude Code / Antigravity） | 宿主后台任务退出通知，或 `--wakeup wait` 同步等待 |
| 作者 A（Codex） | `--wakeup wait` 主动等待，或 `--wakeup queue` 调用 `codex queue --thread <THREAD> --message <TEXT> --resume` 唤醒空闲会话 |
| 交互式评审席位 B | 用户在 B 会话执行 `join` / `submit`，由 `.seal.lock` 与 `--expect` / `--join-grace` 协调归属 |

带原生会话标识的作者首次消费活跃轮时在 `round.json` 记录 `consumed_by`；同一讨论区同一时刻仅允许一个未关闭轮次，防止多会话串轮竞争。

## 8. 跨 CLI 调用与独立性推导

### 8.1 无头调用契约

**快照与提示词正文绝不放入命令行 `argv`**（避免触碰系统参数长度上限及通过进程列表泄露评审内容）：`codex`、`claude`、`mcode`、`dsh` 均经 `stdin` 喂入提示词，`agy` 仅在 `-p=` 传入简短只读指引并从已授权的 `round-NN/input/request.md` 读取正文。

| 席位类型 | 调用特征与只读隔离手段 |
| --- | --- |
| `codex` | `codex exec -s read-only -m <model> -C <snapshot_wt> --skip-git-repo-check [--output-schema <schema>] -o <part> -` |
| `claude` | `claude -p --model <model> --permission-mode plan --permission-prompts none --tools Read,Grep,Glob --allowedTools Read,Grep,Glob --add-dir <input_dir> --add-dir <snapshot_wt> --output-format json --json-schema <schema>` |
| `agy` | `agy --model <model> --effort <effort> --mode plan --output-format json --json-schema <schema> --add-dir <input_dir> --add-dir <snapshot_wt> --settings <只读目录白名单> -p=<短指令>`（输出写入 `raw.json.part`，校验转译后落盘 Markdown） |
| `mcode` | macOS 下经 `/usr/bin/sandbox-exec` 动态生成 Seatbelt 写沙箱（默认拒绝全部文件写入，仅放行每席位独立 `TMPDIR` 与运行态目录，显式封锁快照、讨论区、状态目录与 CLI 安装目录），内层执行 `mcode exec --input - --cwd <snapshot_wt> --model <model> --permission off`，并设置 `GIT_OPTIONAL_LOCKS=0`；默认配置下非 macOS 平台 fail-closed 跳过或拒绝（仅在席位配置显式开启测试开关 `allow_unsandboxed=true` 时允许无 Seatbelt 沙箱直跑，此时无 OS 写隔离保护） |
| `dsh` | 子进程环境注入 `DSH_PERMISSION_MODE=read-only`（配合 `--profile headless --approval-policy never -` 防止无头交互挂起，并通过临时 `--patch` 固定模型及 `--dump-config` 探针核验生效模型；未显式导出 `DEEPSEEK_API_KEY` 时支持从本机密钥文件注入并纳入严格脱敏清单） |

#### 原会话续评（可选）

每轮显式使用 `open --with-context`，同一讨论区固定模式。仅从状态根的 `contexts.json` 按主工作树绝对路径读取本轮席位 UUID。用户负责确认会话归属。启动前检查本机原生存储中的存在性。会话 ID 只进入本机配置、私有冻结配置、临时脱敏清单及对应 CLI 参数，公开轮次元数据使用摘要核对。沿用选席和出口校验。禁用替补、自动重试及派发时覆盖配置。每个 UUID 的独占锁由监管进程持有，范围限于共用状态根的 review-board 派发，外部终端需用户保持空闲。

沿用 §8.1 的输入与只读限制，模型直接给出 §5 Markdown 正文，保留可见回复。Codex 追加 `resume --json <UUID> -`，核验唯一的 `thread.started.thread_id` 并读取 `-o` 文件。Claude 使用 `--resume <UUID>`，agy 使用 `--conversation <UUID>`。两者均保留 JSON 外层回执，分别校验成功状态和 `session_id`、`conversation_id` 并提取 `result`、`response`。缺失或不一致判失败。校验发生于调用后，不能撤销 CLI 已写入的交互。工具不会复制历史或写会话数据库。

### 8.2 模型、厂商与出口校验三者解耦

| 维度 | 用途 | 确定方式 |
| --- | --- | --- |
| **评审模型（`model`）** | 审计留痕与复现 | 配置显式固定模型名 |
| **模型厂商（`vendor`）** | `code` 模式跨厂商 `independent` 票数判定（§8.3） | 严格由生效模型名前缀推导 |
| **出口策略（`egress`）** | 是否经外部住宅出口前置校验包装器启动 | 按席位或全局配置决定（§9），后端族由包装器自行识别 |

### 8.3 厂商独立性按生效模型推导，不按 CLI 名称推导

同一 CLI 可通过自定义网关或 `--model` 参数路由至不同厂商模型（例如通过代理网关在某一 CLI 上调用另一厂商模型）。若仅按 CLI 可执行文件名判定，会把「同一底层模型在不同宿主 CLI 下的自审」误判为跨厂商独立评审。

因此 `vendor` 严格按生效模型字符串前缀推导：
- `claude-*` → `anthropic`
- `gpt-*` / `o<digit>*` / `codex*` → `openai`
- `gemini-*` → `google`
- `deepseek-*` → `deepseek`
- `minimax/*` / `minimax-*` / `abab*` → `minimax`

CLI 名称仅作为同通道互斥依据（与作者相同 CLI 一律降级为 `peer`）；未显式固定模型或无法识别厂商前缀（`unknown`）的席位，以及 `dsh` 未通过 `--dump-config` 配置探针核验生效模型的席位（其余无探针席位包括自定义 `command` 席位的 `model_verified` 仅依据配置显式声明非空模型字符串，实际调用模型一致性由配置方负责），一律记为 `peer`，不能充当 `code` 模式的 `independent` 法定票。

## 9. 住宅出口前置校验协议（`egress: "run_with_proxy"`）

### 9.1 包装器职责

当席位启用 `egress: "run_with_proxy"` 时，启动前必须通过外部住宅出口前置校验脚本（`run-with-proxy.sh`）：切换到目标代理环境、核验当前出口国家/住宅属性/纯净度风控指标，核验不通过直接非零退出阻断（真 CLI 进程从未启动），核验通过才 `exec` 真实评审命令。

### 9.2 透传启动与四路文件描述符分流

调度器不预先导出环境再二次起进程，也不向子进程传递 `RUN_WITH_PROXY_BACKEND`（避免短路包装器自身对官方端点与自定义网关的后端自动识别），而是使用包装器受支持的透传体直接托管真 CLI：

```bash
/bin/bash --noprofile --norc -c '
  source <run-with-proxy.sh>
  run_with_proxy /bin/bash -c "exec \"\$@\" >&3 2>&4 3>&- 4>&-" _ <真 CLI> <参数…>
' 3><staged_stdout.part> 4><staged_stderr.log> \
  >~/.review-board/egress/<board_id>/round-NN/seat-NN.log 2>&1
```

关键运行约束：
- **四路分离**：`fd 3` 承载评审器纯净正文，`fd 4` 承载评审器错误流，`fd 1` 与 `fd 2`（含外层 `2>&1`）将出口通过横幅与失败原因一并写入仓外私密出口日志，互不污染。
- **固定使用 `/bin/bash --noprofile --norc`**：不使用 `zsh -c`（Zsh 会无条件加载 `~/.zshenv` 覆盖环境），并在启动前从子进程环境剥离 `BASH_ENV`、`ENV`、`BASH_FUNC_*`、作者会话变量以及继承的 `RUN_WITH_PROXY_BACKEND`。
- **双重通过核验**：即使包装器子进程退出码为 `0`，收割逻辑仍会校验仓外出口日志是否包含合法的住宅校验通过横幅；缺失横幅同样 fail-closed 判定为 `blocked:egress`。

### 9.3 出口策略枚举与预设边界

公共默认配置 `assets/reviewers.default.json` 顶层声明 `"default_egress": "none"`（`codex`、`claude`、`agy`、`dsh` 省略席位级 `egress` 继承顶层策略，`mcode` 显式声明 `"egress": "none"`）；可选预设 `presets/residential-egress.json` 通过 `python3 scripts/apply_preset.py residential-egress` 将用户状态目录 `reviewers.json` 的顶层 `default_egress` 设为 `"run_with_proxy"`（详见 [presets/README.md](presets/README.md)）。

`default_egress` 与席位 `egress` 仅接受两个合法字符串值（拒绝 `null`、空串与其他类型）：
- `"none"`：不经过住宅出口包装器，直接启动对应 CLI（其中 `mcode` 与 `dsh` 在 `"none"` 下自动剥离继承的 `http_proxy` / `https_proxy` / `all_proxy` 环境变量，其余 CLI 保持宿主原有网络环境）。
- `"run_with_proxy"`：强制经 `run-with-proxy.sh` 前置校验；脚本缺失（触发 `EgressScriptMissingError`）或出口不达标时席位记为 `blocked:egress`，绝不自动回退直连。若已配置 `REVIEW_BOARD_RWP_SCRIPT` 或作用域内 `rwp_script` 但本轮入选席位未显式声明策略，在 `open`（及显式覆盖配置的 `dispatch`）阶段立即报错阻断；若未配置上述字段与 `default_egress`、仅在默认路径 `~/.local/share/run-with-proxy/run-with-proxy.sh` 存在脚本文件，本轮保持公共默认 `"none"` 直连并向 `stderr` 输出提示（指导需校验出口的环境执行 `apply_preset.py residential-egress` 或显式声明 `"default_egress": "none"`）。

## 10. 隐私扫描门禁

`open` 在构造快照与 `request.md` 时同步执行本地正则隐私扫描，扫描结果持久化写入 `round.json`，`dispatch` 与 `join` 共享同一门禁判定（未通过且未显式豁免时均拒绝放行）：

1. **敏感键值赋值检测**：扫描键名命中 `(api[_-]?key|secret|token|password|passwd|auth[_-]?token|credential)`（支持前后缀组合，不匹配独立的裸 `key` 或 `auth`）且右侧字面量长度 ≥12 的赋值语句，避免裸扫十六进制串误杀 Git commit SHA 与文档 `sha256`。
2. **元数据与补丁头整行豁免**：按行豁免脚本自身生成的元数据键值行（`snapshot_sha256`、`effective_base_sha`、`base_sha`、`head_sha`、`reviewed_head_sha`、`snapshot_id`、`board_id`，兼容键值两侧可选 Markdown 反引号）、`## 快照:` 契约头、diff `index a..b` 头，以及以 `commit <40-hex>` 或 `From <40-hex>` 开头的 Git 提交标识行（此类整行豁免会跳过该行剩余字符），其余文档与补丁正文逐行扫描。
3. **网络地址与邮箱检测**：拦截非保留公网 IP 与真实邮箱；豁免回环、RFC 1918 私网、链路本地、RFC 5737 文档示例网段及 `*.example.com`、`*.test`、`*.invalid`、`*.localhost`、`*.local`、`*.example`。
4. **强特征凭据拦截**：拦截 PEM 私钥块（`-----BEGIN * KEY-----`）、AWS `AKIA...`、GitHub `ghp_`/`gho_`/`ghs_`、Slack `xox[baprs]-`、`sk-...`、`DEPLOY_HOST` 及 `.pem` 密钥路径。
5. **单次命中摘录遮蔽**：告警与 `round.json` 中的单条命中摘录对当前匹配项（及键值赋值的整个右侧）做遮蔽，并保留匹配位置前后最多 16 个字符的上下文窗口（仅遮蔽当前命中跨度；若同一行紧邻位置存在另一处独立敏感值，其相邻字符仍可能落入 16 字符上下文窗口）。

## 11. 核心验收不变量

以下不变量均可通过本地替身脚本与临时 Git 仓库离线复现验证：

1. **全员失败绝不假绿**：全部席位超时或异常退出时，`check` 必须返回 `incomplete`（退出码 `2`）。
2. **封轮与 `join` 原子互斥**：外部席位在封轮临界点 `join` 时，要么进入当轮名册被等待，要么明确归入 `late/`，无静默丢稿窗口。
3. **跨仓同名讨论区隔离**：两个不同仓库各自开启同名别名（如 `pr-65`），从第三方目录 `join` 裸别名必须阻断并列出候选，凭 `board_id` 或 `<repo>:pr-65` 可精确命中。
4. **过期提交不背书新 `HEAD`**：评审通过提交 A 后本地新增提交 B，`cr-summary.md` 必须记录 `reviewed_head_sha=A`、标注「新提交尚待复审」且不输出「独立 CR 通过」。
5. **跨轮凭据不串轮**：第 N 轮签发的 `join` 凭据在第 N+1 轮开启后提交，必须落入第 N 轮 `late/`。
6. **空闲 Codex 会话唤醒与回执**：`--wakeup queue` 在封轮后投递 `codex queue --thread … --resume`，作者条件消费后准确记录 `consumed_by`。
7. **账本结算中断幂等**：连续重复执行 `collect` + `close`，或在写完部分账本后中断重跑，`history.md`、`deferred.md`、`backlog.md` 不重复追加且 `.closed` 正常收敛。
8. **隐私门禁双通道生效**：正常 Git SHA 不误报；包含敏感主机或密钥时 `dispatch` 与 `join` 均被拦截。
9. **出口拦截与横幅核验 fail-closed**：找不到校验脚本或包装器前置校验非零退出时，真实 CLI 从未启动且席位记 `blocked:egress`；包装器以退出码 `0` 返回但出口日志缺失住宅通过横幅时，收割阶段同样拒收输出并记 `blocked:egress`（不计入有效席位与法定票数），仓外出口日志完整保留 stderr 诊断信息。
10. **异常退出与无意见可区分**：进程崩溃或被信号终止时，`round.json` 明确记录失败状态、退出码与脱敏 `stderr` 尾部，不混同于零意见通过。
11. **结构化输出严格校验**：JSON Schema 席位响应正确转译为契约 Markdown（`agy` 保留脱敏 `raw.json`，`codex` 与 `claude` 不落盘 `raw.json`）；非法 JSON、越界字段或缺失收割端必填字段（`verdict`、`snapshot`、`findings` 等）判 `incomplete`。
12. **`worktree` 快照零忽略文件泄漏**：未提交工作树快照不包含 `node_modules/`、`.env` 等任何被 Git 忽略的文件。
13. **二进制补丁字节一致与安全清理**：已跟踪二进制文件修改后快照字节完全一致，`close` 后只读 worktree 干净移除；被 `git worktree lock` 锁定的工作树保留现场不强删。
14. **继承环境净化**：父进程携带 `RUN_WITH_PROXY_BACKEND` 或 `BASH_ENV` 时，子席位启动前均已剥离。
15. **快照与首次封轮前在途报告目录隔离**：在途席位可读取 `<snapshot_wt>` 内源码，`<snapshot_wt>` 不包含 `.env` 等被 Git 忽略的文件，席位默认挂载目录不包含主工作树 `<repo_root>`，且首次封轮发布前无失败重试归档时无法从 `<board>/round-NN/reviews/` 读到同轮其他席位的正式报告（单席位失败触发自动重试提前脱敏归档至 `logs/` 的失败尝试产物、发布至写 `sealed=True` 间的崩溃恢复窗口、同轮 `--retry-failed` 重跑失败席位时已发布报告保留可见，且无操作系统级读沙箱的同 UID 子进程仍保有 §3 所述的已知绝对路径直读主工作树 `.env` 与仓外目录的实测边界）。
16. **同厂商不计独立票**：`code` 模式仅存在与作者同厂商或同 CLI 席位时，`check` 与 `cr-summary.md` 拒绝判定独立 CR 通过。
17. **冻结项防重提**：已记入 `deferred.md` 的条目在后续轮次被无新证据重提时，填写 `重复 D1` 可合法放行收敛。
18. **`auto` 与 `attended` 模式对称性**：相同评审报告下，有意见轮在 `attended` 模式强制等待一次人工 `release` 后方可结算，无意见有效轮直接校验票数收口；过期草稿写入返回 `409`，无原生会话凭 `author_gate_token` 防串轮，中途切 `auto` 保留用户明确决定，历史轮回看在清理 worktree 后仍可读取存档代码片段。
19. **跨轮全量基准锁定、点名席位防踢出与代码截断阻断**：`code` 模式跨轮省略 `--base` 自动继承首轮锁定基准输出完整全量 diff，无 `--allow-base-change` 时拒绝将 `--base` 漂移为上一轮 `HEAD` 或未确认的变基新基准（确认换基后自动清零 `clean_streak`）；无 `--allow-seat-drop` 时拒绝跨轮移除 `pinned_seats` 中已锁定的必选席位（同时支持临时扩容与省略自动继承）；`code` 全量 diff 超出 `--max-inline-bytes`（默认 `400000`）且未传 `--allow-truncated` 时在落盘前清理临时工作树并报错阻断。

## 12. 安装与状态目录边界

- **技能挂载与命令入口**：仓库根 `install.sh` 支持将技能目录软链至 `~/.claude/skills/`、`~/.codex/skills/`、`~/.agents/skills/` 并将入口脚本软链至 `~/.local/bin/review-board`；仅挂载技能目录而未安装全局命令的环境可直接经技能目录调用 `scripts/board.py`。
- **运行时状态目录**：全局注册表、在途暂存、出口日志、派发配置快照、只读快照工作树及用户可选的 `reviewers.json` 统一存放在工作树外的中立目录 `~/.review-board/`（可通过 `REVIEW_BOARD_HOME` 覆盖，若位于受 Git 跟踪的工作树内且未被完整忽略则拒绝运行）。

## 13. 明确不做的事项

- **不做评审席位间多轮自由互辩**：每轮均针对同一不可变快照并行评审，默认冷读，显式续评可参考原会话背景，由作者集中核实裁决。
- **不做跨机器分布式调度或常驻守护进程**：本地回环看板服务仅随讨论区按需拉起，全部活跃轮次结算空闲后自动退出。
- **不自动合并 PR / MR，也不自动修改业务仓库 `.gitignore`、全局 CLI 二进制或宿主配置文件**。

## 14. 与通用多 Agent 消息通道的边界

社区常见的多 Agent 通信工具（如基于 SQLite 消息队列或事件总线的通道层）解决的是进程间消息投递，不包含评审协议层能力。`review-board` 专注于协议与状态机层：不可变快照绑定、异构席位栅栏、结构化严重度排序配额、逐条留痕裁决账本、人工把关草稿闸门与确定性收敛判定。
