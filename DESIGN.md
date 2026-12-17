# review-board 方案（v3.2 定稿实现版）

> 状态：**已定稿并实现**（`SKILL.md`、`scripts/board.py`、`scripts/rb_lib/`、`tests/`）。
> v2 → v3：吸收第二轮三份外部评审（14 项）。本轮最大变化是 **§9 启动方式整体重做**——原来的「两阶段取环境再自己起进程」被代理仓库里有回归测试覆盖的透传方式取代。
> v3 → v3.1：吸收第三轮两份评审（6 项，全部采纳）+ 一处自查发现（评审器视野隔离）。架构未变，补的都是实现级缺口。
> v3.1 → v3.2：吸收第四轮两份评审（2 项，全部采纳）。把 v3.1 自查提出的隔离规则真正落到启动命令上（plan 模式也走只读 worktree），并给 worktree 清理的兜底加上条件。
> 本文档不含任何真实出口 IP、主机地址或个人信息（它自己会被交给外部评审器）。
> 日期：2026-11-29。

## 0. 要解决的问题

现在的姿势是：我写方案 → 站主把方案喂给别的厂商模型 → 把评审意见复制回我的会话 → 我逐条答复。主题色方案走到第七轮，站主做了七次人工搬运。

要消掉的就是这个搬运动作，并且顺带消掉它带来的三个隐性成本：

1. **意见没有稳定编号**，第五轮的某条和第二轮被我驳回的是不是同一条，靠人脑记。
2. **没有裁决账本**，「我认同哪些、不认同哪些及理由」散落在聊天记录里，下一轮评审器看不到，于是重复提。
3. **没有收敛条件**，评审器可以无限揪细节，停不停全看站主腻了没有。

## 1. 使用姿势

**作者侧**（agent A）：

```
/review-board open site/sessions/plans/2026-11-28-theme-switching.md
/review-board dispatch 2026-11-28-theme-switching
```

A 建讨论区 → 拍快照 → 后台派发 codex（GPT）、agy（Gemini）→ **A 继续干别的** → 席位全部结束或到 deadline，harness 回调唤醒 A → A 读讨论区、逐条裁决、改方案。

**评审侧**（agent B，另一个会话，可以是 claude / codex / agy）：

```
/review-board join 2026-11-28-theme-switching --as b      # 返回提交凭据
… 评审 …
/review-board submit --ticket <凭据> --file <tmp>
```

**代码侧**（Harness Loop 第 4 步）：

```
/review-board open --code --base origin/main --head HEAD
```

收敛时产出一段可直接贴进 PR 的独立 CR 结论。

## 2. 标的与快照

| | `plan` | `code` |
| --- | --- | --- |
| 标的 | 一个或多个 md 文档 | diff |
| 评审器读源码 | **按需核对源码** | 必须 |
| 落点 | 方案第 §x.y 节 | `文件:行` 或测试名 |
| 跨厂商规则 | 警告 | **硬性**，见 §8.3 |
| 终局产物 | 改好的方案 | `cr-summary.md`，贴进 PR |

**plan 模式不是「不用看代码」。** 主题色方案里有现成教训：我一度把三个 `--accent` 色写成「纯装饰」，核过源码才发现它们全是**文字颜色**，在浅色底上对比度 1.11–2.36:1。所以 plan 模式的 `request.md` 必须给出仓库路径、明说「方案中凡是对源码现状的断言请抽样核对」，并且**给评审器挂上仓库读取权限**（见 §8.1 的 `--add-dir`）。

### 2.1 三种快照，必须显式声明

| 类型 | 构造方式 | 能为谁背书 |
| --- | --- | --- |
| `commits` | `git worktree add --detach <wt> <head_sha>` | 该 commit，可用于 PR |
| `worktree` | `git worktree add --detach <wt> HEAD` → 应用 **`git diff --binary HEAD`** 补丁（`git apply --binary`）→ **只拷入 `git ls-files --others --exclude-standard` 列出的未跟踪文件** | **只能为这份本地内容背书，不能为任何 PR 提交背书** |
| `docs` | 文档全文 + sha256，**外加一个 `HEAD` 的只读 worktree 供核对源码** | 该文档版本 |

**`worktree` 快照绝不能用 `copytree`。** 直接拷工作树会把被忽略的 `node_modules/`、`.venv/`、`dist/` 连同含真密钥的 `.env` 一起拷进快照目录，再连同快照一起发给三家厂商。用 `git ls-files --others --exclude-standard` 天然跳过所有 gitignored 路径。

**补丁必须带 `--binary`，本机实测**：对含 NUL 字节的已跟踪文件，`git diff HEAD` 只输出一行 `Binary files a/x and b/x differ`，应用时报 `error: cannot apply binary patch to 'x' without full index line`、rc=1、字节不一致；换 `git diff --binary HEAD` + `git apply --binary` 后 rc=0、字节一致。**`apply` 非零退出即中止派发**——否则评审器看到的是一份内容残缺的快照。

构造完**递归去写权限**（`chmod -R a-w`），并对带写工具的评审器加 `--allowedTools "Read,Grep,Glob"` 之类限制。

**清理顺序是 `chmod -R u+w` → `git worktree remove --force` → `git worktree prune`**，顺序不能颠倒，也不能 `rmtree`。本机实测：去写权限后直接 `remove --force` 报 `failed to delete …: Permission denied`、**rc=255**，而此时 `git worktree list` 显示**注册已被摘除、目录却残留**——变成 `prune` 也清不掉的孤立目录，只能 `rm -rf` 收场。先恢复所有者写权限再 remove 则 rc=0、干净删除。**兜底必须有条件，不能无条件 `rm -rf`。** 本机实测另一种失败：worktree 被 `git worktree lock` 锁住时，`remove --force` 报 `fatal: cannot remove a locked working tree; use 'remove -f -f' to override or unlock first`、**rc=128，且目录与注册都还在**。无条件 `rm -rf` 会直接删掉 git 明确保护的工作树。两种失败恰好可判别：

| 失败 | rc | 注册 | 目录 | 处置 |
| --- | --- | --- | --- | --- |
| 权限（未恢复写权限） | 255 | 已摘除 | 残留 | 允许 `rm -rf` + `prune`，但**仅当该路径确实是本轮创建的临时目录** |
| 锁定 | 128 | **仍在** | 仍在 | **保留现场**，记录失败原因，不动文件，也不用 `-f -f` 覆盖站主的锁 |

判据写死为「注册已不在 **且** 路径等于本轮记录的快照目录」，两条同时满足才手动清理；否则只记 `round.json` 并告警。

`open --code` 检测到工作区 dirty 却选了 `commits` 时**醒目告警并要求显式确认**——否则「改完忘了 commit 就开评审」会让评审器评一份不含新代码的 diff。

### 2.2 评审的版本绑定

- `round.json` 记 `snapshot_id` 与 `reviewed_head_sha`；评审器在结论里回填 `snapshot_id`，不匹配即 `incomplete`。
- **`cr-summary.md` 必须写明 `reviewed_head_sha`，并在生成时与仓库当前 HEAD 比对。** 评审器审了提交 A，我照意见改出提交 B，旧报告的 `snapshot_id` 对本轮依然合法——但它不能给 B 背书。当前 HEAD 不同时：保留旧意见原文与原始结论，同时标注「新提交尚待复审」，且**不写「独立 CR 通过」**。
- 逐席位记录 `delivered` 范围（全量 / 截断到 N 字节 / 仅路径清单）。拿到截断版的席位，其「通过」不能单独支撑整份 diff 的独立通过。

## 3. 讨论区、ID 与并发

```
<主工作树>/site/sessions/reviews/2026-11-28-theme-switching/
├─ board.json            # board_id、别名、标的、作者 CLI/模型/会话、轮次、声明边界
├─ deferred.md           # 冻结的「不触达」条目，编号 D1、D2…，带进后续每一轮
├─ backlog.md            # minor/nit 沉淀池，不阻塞
├─ history.md            # 历轮裁决流水，每段带 board_id + round 标识
├─ round-03/
│  ├─ round.json         # 席位名册、状态、退出码、delivered、出口校验证据、decision_mode 与放行记录
│  ├─ input/              # 交给评审器的唯一目录：只有 request.md（+ 快照引用）
│  │  └─ request.md
│  ├─ reviews/seat-01.md  seat-02.md …          # 文件名由脚本分配，评审器不可见
│  ├─ logs/seat-01.stderr.log  seat-02.raw.json …   # 评审器不可见
│  ├─ inbox.md / inbox.json
│  ├─ analysis.json       # 人工把关模式下作者提交的核实依据、同根因分组与快照片段存档
│  ├─ draft.json          # 网页与 CLI 共用的乐观并发把关选择草稿（含版本与作用域绑定）
│  ├─ verdict.md          # 唯一结算裁决来源（含阻塞项及显式采纳/驳回的选填项）
│  ├─ late/
│  └─ .closed            # 结算标记
└─ round-02/ …
```

**评审器只能看见 `input/`。** v3 之前把 `--add-dir <round_dir>` 整个给 agy，于是两个问题：一是校验横幅里的真实出口 IP 落在 `logs/` 里被评审器读到（它还在 `open` 的隐私扫描之后才生成，扫不到）；二是**先完成的席位的评审正文躺在 `reviews/` 里，后完成的席位能读到，独立评审就不独立了**。所以 `request.md` 连同快照引用单独放 `input/`，评审器拿到的 `--add-dir` 只有这一个目录（code 模式再加只读 worktree）；`reviews/`、`logs/`、`verdict.md` 全在它视野之外。完整出口日志更进一步，放到**仓库之外**的 `~/.review-board/egress/<board_id>/round-NN/seat-NN.log`，讨论区只记校验结果与失败阶段。

**这是「不递给它 + 封轮前暂存」，不是同 UID 内核沙箱边界。** 实测：① 在途的无头与交互式评审产物在封轮前均暂存于 `~/.review-board/inflight/<board_id>/round-NN/<seat>-<nonce>/`，封轮瞬间才发布进 `<board>/round-NN/reviews/` 与 `logs/`，因此后完成席位即使按已知绝对路径直读 `<board>/round-NN/reviews/seat-01.md` 也读不到；② 但所有席位与调度器以同一操作系统 UID 运行，`codex exec` 的 `-s read-only` 仅限制写入与网络而不限制同 UID 全盘读取，无 OS 读沙箱约束的子进程若主动枚举或直读同 UID 已知路径（如 `<主工作树>/.env`、`~/.review-board/egress/<board_id>/round-NN/seat-01.log`、`~/.review-board/inflight/` 父目录），在操作系统权限层面仍可读。结论：**隔离按「默认不递交工作树根 + 封轮前不落讨论区」设计，同时据实记录同 UID 全盘读属于 CLI 自身沙箱能力边界而非文件布局可单独阻断的安全边界。**

**位置：必须落在主工作树。** Harness Loop 在 `~/.config/superpowers/worktrees/<repo>/` 这类短分支 worktree 里开发，合并后销毁；讨论区落那里会跟着被删。解析办法实测可靠：`dirname(git rev-parse --git-common-dir)` —— 在 linked worktree 里它返回**主仓** `.git` 的绝对路径（临时仓库实测确认），而 `--show-toplevel` 返回的是 linked worktree 自己。

**忽略检查用 `git check-ignore -q <path>`，不能读 `.gitignore`。** 实测：ceilf6 的 `site/sessions/` 配在 `.git/info/exclude:7`，直接读 `.gitignore` 会漏判并误报「未被忽略」。没被忽略时只警告，不改仓库文件。

**ID 两层。** 内部 `board_id` 为 8 位随机十六进制，全局唯一；人类别名（`2026-11-28-theme-switching`、`pr-65`）只是检索键，**允许重名**。注册表 `~/.review-board/boards.json` 存 `board_id → {path, aliases}`；别名命中多条时报错并列出候选（repo 路径 + 创建时间）让人选。

**`--as` 只是显示名。** 评审文件名由脚本分配 `seat-NN.md`，避免 `--as verdict` 撞账本文件，也避免路径穿越。

### 3.1 提交凭据（替代「凭别名 + --as 交稿」）

`join` 返回一个凭据，内含 `board_id + round + seat`（加一个随机串防猜）。`submit --ticket <凭据>` 按凭据定位，于是：

- B 在第 3 轮加入、超时后第 4 轮已开，它原样 `submit` 不会误交进第 4 轮——凭据绑死第 3 轮，原轮已封就进第 3 轮的 `late/`。
- 另一个 B 取相同显示名也不会命中「同名席位重入」——席位由凭据决定，不由 `--as` 决定。
- **已收取的报告不能被重试覆盖**：席位已 `done` 时 `submit` 拒绝，除非显式 `--replace`。

### 3.2 三把锁与锁序

| 锁 | 保护 |
| --- | --- |
| `<board>/round-NN/.seal.lock` | **封轮判定与 join 报名互斥** |
| `<board>/.lock` | `round.json` 读改写 |
| `~/.review-board/.registry.lock` | `boards.json`（讨论区自己的锁管不到全局注册表，两个 `open` 并发时后一次原子替换会吞掉前一次新增的记录） |

**嵌套时固定锁序 `.seal.lock` → `<board>/.lock`**，避免死锁。

**封轮竞态**：`dispatch` 读到名册全终态 → B `join` 拿到输出路径 → `dispatch` 退出。每 3s 重读名册消不掉这个窗口。修法是让「判定全终态并封轮」与「join 报名」抢同一把 `.seal.lock`：B 先拿到锁就进入本轮并被等待；封轮先拿到锁，B 当场得知只能走 `late/`。

**`--join-grace` 默认 0。** 95% 的派发没有外部 B 临时加入，默认强等 60s 会让每次快评白等一分钟；而从派发时刻起算的 60s 窗口对跑 90s 的正常评审又起不到保护作用。规则改为：未传 `--expect` 时 `--join-grace 0`（跑完即醒，原子性由 `.seal.lock` 保证）；传了 `--expect <n>` 就按席位数等齐，至 deadline 为止。

**原子落盘**：一律 `写 .part → os.replace`。

## 4. 生命周期

| 命令 | 做什么 | 幂等性 |
| --- | --- | --- |
| `open` | 建讨论区（首次）+ **分配轮次号** + 拍快照 + 隐私扫描 + 组装 `request.md` + 启动或复用本地回环看板服务；`--attended`、`--out-of-scope`、`--expect`、`--join-grace` | 轮次号只在此分配 |
| `dispatch` | 保活看板服务 → 逐席位启动（启动即校验住宅出口，见 §9）→ 轮询名册；单席位到自身时限即终止并补位（§4.1）→ 全终态或整轮 deadline → 退出 | 重跑只补未完成席位，沿用持久化的窗口与席位起点 |
| `join` | 占席位，返回**提交凭据** + 快照路径 + 契约 + deadline | 同凭据重入返回原席位 |
| `submit` | 校验契约头 → `.part` → `os.replace` → 持锁改状态为 done | 已 done 需 `--replace` |
| `collect` | 解析 → `inbox.md` + **按意见 ID 只补缺失的裁决项** + 计算 `awaiting_release` | 不覆盖已填裁决 |
| `analyze` | 人工把关模式下校验并存档作者核实分析、同根因分组及快照源码片段（`analysis.json`），确保看板可用 | 每次提交递增 `analysis_version` |
| `draft` | 读取或持锁原子更新本轮共享把关草稿（`draft.json`），校验作用域与预期版本 | 只读查询零副作用；写入递增 `version` |
| `release` | 核对作者刚读取的草稿与分析版本、冻结把关选择并物化写入 `verdict.md`，登记本轮人工放行 | 报告或分析版本变化后旧放行自动失效 |
| `mode` | 在人工把关（`attended`）与无人值守（`auto`）间切换模式；转自动时锁定保留用户明确选择 | 同模式重复设置幂等 |
| `check` | 校验人工放行状态、阻塞项与选填项裁决完整性、冻结决定一致性、法定票数与收敛状态 | 只读 |
| `close` | 按 `board_id+round` **只结算一次** | 见下 |
| `serve` | 按需启动、复用或停止当前状态目录的 `127.0.0.1` 回环评审看板服务 | 运行中且代码指纹一致时直接复用 |

### 4.1 选席、席位时限与整轮预算（`scheduling_version: 2`）

- **动态异构选席**：未传 `--seats` 时从 `candidate_seats` 过滤掉与作者同 CLI（席位键、`kind`、`cli` 或 `command` 席位 `argv[0]` 可执行文件名）或同厂商（按生效模型推导）的席位，取前 `default_seat_count` 个。覆盖配置只给 `default_seats` 时退回旧的静态名册。替补从 `fallback_seats` 过滤同源项，被滤空时再从 `candidate_seats` 剩余项递补。同 CLI 席位强制 `independence: peer`（并随 `launch.json` 冻结，接管时不受后续配置变更覆写）。
- **席位时限**：每次尝试启动前成对采样墙钟与单调钟，`started_epoch`、`seat_deadline_epoch`、`attempt_round_deadline_epoch` 先落盘再 `Popen`。在线按单调钟到点终止（`seat_timeout`）；崩溃接管时按持久化墙钟还原起点与截止；自行退出的尝试用 `<seat_id>.exit.rc` 的 mtime 核验是否晚于截止。不做「无输出空闲超时」：agy 无头模式在结束前不产生任何输出。
- **自动重试**：主席位的 `seat_timeout`、非零退出与瞬时出口错误（未命中 `[纯净度不达标]`/`[机房`/`[非目标地区]`/`黑名单` 等确定性拒绝标记，且含 `curl=NN`/`curl: (NN)` 传输层错误码或 TLS 超时）先置为非终态 `retrying`，退避 `retry_backoff_sec`（默认 15s）后重拉同一席位；`default_max_retries` 默认 1，可按席位 `max_retries` 覆盖，替补与旧轮次不重试。重拉前（含退避期内整轮预算收紧或配置缺失）在锁内复核剩余窗口不少于该席位时限，否则经 `release_retry_plan` 回滚原失败并记 `retry_skipped`（`insufficient_budget` / `seat_config_missing`）立即转判补位。进入子进程监管前的启动阶段异常（缺 CLI、`command` 可执行文件不存在、非法配置、缺出口脚本等）统一标记 `non_retryable=True`（经 `.redact.json` 脱敏或写固定结构化原因码）并直接走补位判定；整轮截止强杀（`deadline_timeout`）不重试。每次结束的尝试按 `attempt_id` 幂等写入 `attempts`（含 `auto_retry` 与 `redaction_verified`），`retry_not_before`、`auto_retries_used`、`last_failure`、`window_generation`、`attempt_window_generation` 与 `retry_window_inflight` 落盘以保证 `--retry-failed` 半途中断后普通重入准确续跑；只有 `.pgid` 才证明尝试已 fork，空 `alive.lock` 视为 fork 前中断直接重拉且不计入尝试。`--retry-failed` 开启新代次窗口并重置重试计数与跳过标记。
- **模型不支持提醒**：非零退出且 stderr 尾部命中模型不支持特征（`retry.is_model_unsupported_failure`）的尝试记 `model_unsupported=True`（随尝试归档、重拉前作为陈旧字段清除），`is_retryable_failure` 视为不可重试并直接转判补位；`dispatch` 摘要顶层 `cli_upgrade_hints` 与 stderr 提醒用户升级对应 CLI 后 `--retry-failed`。按设计只提醒、不自动升级：升级会改变全局二进制并影响并发会话，且新版本可能改变 `exec` 参数，应由人决定。
- **整轮预算**：auto 模式为 `max(主席位时限 × (1 + 重试次数) + 退避 × 重试次数) + 首个替补时限 + 60s`（且不少于 `join_grace`）；显式 `--timeout` 为硬上限，从窗口起点计算；同窗口重入时传入更小的 `--timeout` 会按持久化 `completed_epoch` 回溯生效（经 `pending_cap_archive` 两步状态机幂等冲刷，并保留封轮发布后、`sealed=True` 落盘前崩溃恢复能力）：晚于新截止的无头尝试判为 `deadline_timeout` 并脱敏归档至 `logs/*.timed_out.md`，交互式交稿则转存入 `late/` 并补登 `late_submissions`。每轮最多补位一次，且只在剩余时间不少于替补时限时补位，否则记 `fallback_skipped`。无 `scheduling_version` 的旧轮次保持旧规则（每次 dispatch 新窗口、剩余 > 5s 即补位，换窗前冻结原 ISO 截止）。
- **离线截止分流**：派发窗口已过 `deadline_epoch` 时，即使 dispatch 进程已退出、尚未写 `sealed`，迟到的 `join`/`submit` 也归入 `late/`。
- **派发配置快照、严格双键脱敏与只读可观测性**：生效的 reviewers 配置以 0600 冻结在 `<state_root>/configs/<board_id>/round-NN.dispatch-config.json`（`close` 时删除），重入不受用户配置变更影响。每次尝试在 `Popen` 前以 0600 写入包含 `literals` 与 `secret_literals` 双键清单的 `<seat_id>.redact.json`；收割、只读预览、封轮发布、历史归档与缩窗冲刷全路径强制双键校验，缺失或损坏时 fail-closed 写入 `<seat_id>.quarantined` 并原样保留 `.part`/暂存原件（绝不在恢复后二次消费）。发布的 `reviews/*.md` 正文只遮蔽 `secret_literals`，诊断与超时归档遮蔽完整 `literals` + 强规则 + IP。`dispatch` 结束摘要输出轮级预算与席位级耗时/重试/历史尝试明细（对无 `redaction_verified` 的旧无头自由文本诊断遮蔽为 `<unverified_legacy_diagnostic>`）；`status <board>` 通过深拷贝只读计算窗口与在途席位（`running`/`joined`/`retrying`）的 `elapsed_sec`、`remaining_sec`、`progress`，零磁盘副作用。新尝试的席位时限一律按当前（冻结或显式传入的）配置计算，`--retry-failed --reviewers-config` 调大的时限对重拉生效。

`submit` 是 v1 漏掉的一环：交互式 B 是另一个大模型会话，只告诉它「输出路径」它会直接用自己的 Write 写文件，既不走 `.part` 原子替换，也不改 `round.json` 状态位，A 永远等不到 done。

**`close` 的中断安全靠标识而非顺序。** v2 写「先写账本再写标记，重试时见标记就跳过」仍有缺口：刚写完 `history.md`、还没写 `.closed` 就退出，重试会把同轮历史追加两遍。改为**每段账本带 `board_id + round` 标识**，重试时按标识判断哪段已写、只补缺失段，最后写 `.closed`，再删 worktree。

### 4.2 本地回环看板与人工把关闸门（`decision_mode: auto | attended`）

- **同一看板、两种模式与双层视图**：默认 `auto`（无人值守），用户明确要求把关时通过 `open --attended`（或 `mode --attended`）启用人工模式，跨轮继承且独立于 `wait`/`queue`。两种模式都由 `open` 启动或复用 `127.0.0.1` 本地 HTTP 服务并返回 `board_url`（`auto` 只读不弹窗、`attended` 自动打开页面；网页故障自动降级，不阻断 CLI）。根总览页 `/board`（`/` 自动跳转 `/board`）通过只读 `GET /api/boards` 按主仓库 `repo_root` 聚合展示全机讨论区的三档真实运行态（待把关、进行中、已归档）及同会话脱敏串联（绝不暴露原始 `author_session` 与 `author_gate_token`）；单讨论区页 `/board/<board_id>` 顶栏提供返回总览入口，标题下并列展示同仓库讨论区横向切换条与该讨论区各轮次切换按钮，下层查看该轮评审意见与当轮评审对象，历史轮与自动模式只读。
- **单次放行闸门与共享草稿**：`attended` 模式下，只要当轮存在任何阻塞、需判断、非阻塞或超额意见（`awaiting_release: true`），在有效 `release` 登记前 `check` 与 `close` 均拒绝结算。网页与 CLI 共用 `round-NN/draft.json`（绑定 `board_id + round + seal_generation + report_digest + analysis_version` 与递增 `version`），区分预填建议、明确已选、仅备注与待讨论；网页点选、刷新或关页只保存草稿、不设放行接口。仅当用户在原会话明确确认后，作者读取最新草稿版本执行 `release` 冻结决定并回填唯一结算源 `verdict.md`（无原生会话宿主通过每轮生成的 `author_gate_token` 防串轮）。重试换代、报告摘要变化或重新提交 `analyze` 会使旧放行自动失效。
- **快照片段固化与选填建议记账**：`analyze` 提取代码引用时仅允许读取本轮 `round-NN/input/` 与只读 `snapshot_worktree` 内的常规文件（拒绝路径越界与软链）并固化进 `analysis.json`，`close` 清理工作树后历史轮仍可完整回看。被显式指定为 `采纳` 或 `驳回` 的 `minor`/`nit`/超额项在 `verdict.md` 选填区跨 `collect`/`close` 保留，幂等写入 `history.md` 并从 `backlog.md` 排除，不改变原有阻塞项票数与收敛规则；中途 `mode --decision-mode auto` 锁定保留当前草稿中用户的明确决定，其余项与后续轮次交由作者自动完成。
- **本地服务安全与生命周期**：仅使用 Python 标准库监听 `127.0.0.1`（本机默认状态目录 `~/.review-board` 固定首选端口 `18420`，支持 `REVIEW_BOARD_WEB_PORT` 覆盖，端口被占时回退随机空闲端口；自定义 `REVIEW_BOARD_HOME` 隔离环境默认使用随机端口并在空闲退出重开时复用自身 `preferred_port`），校验 `Host`、`Origin`、`Sec-Fetch-Site` 与 `X-Review-Board: 1` 自定义请求头，仅接受同源 JSON 草稿写入、按白名单投影展示字段且前端纯文本转义外部内容，无任意文件读取或命令执行接口、无需用户管理访问密钥。派发与活跃轮次期间保活（搁置超限除外），代码指纹变化自动热重启，全部轮次结算空闲后自动退出。

## 5. 输出契约与解析

```
## 结论: 通过 | 请求修改 | 需人工判断
## 快照: <snapshot_id>

### [R1] 一句话标题
- 严重度: blocker | major | minor | nit | out-of-scope
- 依据: 文件:行 / 可复现命令 / 方案原文引用
- 影响: 不改会发生什么
- 建议: 怎么改
```

`## 快照` 两种模式都必填（v2 只对 code 要求，于是 plan 的旧报告能跨轮复用）。

**「报告有效」与「结论通过」是两件事**：

| 席位状态 | 判定 | 参与收敛 | 可结算 |
| --- | --- | --- | --- |
| `valid-pass` | 合法结论行「通过」，零条意见也合法 | 是 | 是 |
| `valid-issues` | 合法结论行「请求修改」+ ≥1 条意见 | 是 | 阻塞项处置后 |
| `valid-judgment` | 合法结论行「需人工判断」 | 是 | **否，必须先裁决或升级给站主** |
| `incomplete` | 超时 / 非零退出 / 空输出 / 无结论行 / 快照 ID 不匹配 / `blocked:egress` | **否** | 否 |

v2 的漏洞：收敛条件只看「无新增 blocker/major + 法定票数」，于是一个评审器只回「需人工判断」并提出产品取舍、我还没处理，也能被判 clean。现在 `valid-judgment` 算**已交稿**（A 正常被唤醒），但**不可结算**，必须等我裁决或明确升级给站主。作者裁量权保留，只是不能静默跳过。

默认 `codex`、`claude` 与 `agy` 席位共用同一份 JSON Schema（`assets/agy-review.schema.json`）：所有评审意见写入 `findings`（无意见时为 `[]`），核对说明或人工判断背景写入 `summary`（转译为 `<!-- (agy|claude|codex)-summary: ... -->` 并进入 `summary_note`）。Claude 仅接受成功的 `structured_output`，且原始响应中的会话与账户元数据不落盘；需要纯文本模式时可在席位配置中显式指定 `"format": "markdown"`。纯 Markdown 席位的 `unparsed`（有正文但解析不出条目）归入 `valid-issues`，整份原文记为一条待人工条目——宁可吵，不可静默丢。

**截断必须先排序。** 先按 `blocker > major > minor > nit > out-of-scope` 排序，**blocker/major 永不截断**（超额只告警），只截 minor/nit，溢出条目原文全部保留在 `inbox.md` 末尾「超额未计入」段。否则评审器把 6 条 minor 写在前面、第 9 条才是 blocker，按文件顺序截前 8 条会把真 blocker 吞掉。

**跨轮判重不靠文本相似度。** `request.md` 给每条 `deferred.md` 条目编号 `D1`、`D2`，规定无新证据严禁触碰、有新证据必须在标题写 `[reopen:D1]`；换说法违规重提时 `collect` 提示「疑似重复」，我在 `verdict.md` 填 `裁决: 重复 D1` 即可免改放行。原编号 `r03-seat01-R2` 保留，只用于追溯原文。

## 6. 防纠缠

1. **事前声明边界** `--out-of-scope "…"`，评审器自行标 `out-of-scope`，标了不进裁决清单。
2. **严重度闸门**：只有 `blocker`/`major` 阻塞收敛。`nit` 定义写死「命名、措辞、风格、文档详尽度 —— 默认不要提」。
3. **条数预算**：单席位 ≤8 条，minor+nit ≤3。超额按 §5 处理。
4. **`不触达` 裁决**：必须三选一填理由（无可达代码路径／无设备环境可复现／修复成本高于风险且风险已记录），冻结进 `deferred.md` 并带进后续每轮。**code 模式强制写进 `cr-summary.md` 的「已知未处理」段**；plan 模式只进 `deferred.md`，不污染方案正文。
5. **收敛与法定票数**：
   - clean = 本轮**无新增 blocker/major** + **满足法定票数** + **无未结算的 `valid-judgment`**。
   - 法定票数：plan 需 ≥1 个 `valid-*` 席位；code 需 ≥1 个 **independent** 席位结论为「通过」。
   - **全员 `incomplete` 绝不判 clean**，输出「评审未完成」。这是 v1 最危险的漏洞：两个评审器都超时也符合「无新增 blocker」的字面条件。
   - 单席位挂掉（429 限流、`blocked:egress`）不卡死整轮：剩余席位满足法定票数即可。
   - 一个独立席位「通过」、另一个「请求修改」时**摘要保留分歧**，等阻塞项处置完再给总体结论；作者搁置边界问题不改写评审器的原始结论。
   - 连续 `--require-clean`（默认 1）轮 clean → 可收敛；`--max-rounds`（默认 4）到顶 → 停止派发，列出未裁决项转人工决断。

## 7. 唤醒

每轮的 `wakeup_mode` 独立于每代的 `wakeup` 回执。`wait` 由作者主动等待，封轮不入队。`queue` 保留下表原行为，也是旧版和新建轮次的 CLI 缺省值。每次派发可显式覆盖本轮模式。重试换代重置回执，保留模式。同代成功后切换模式不会撤回或重发。

仅显式指定正轮次和 `--wakeup queue` 且不覆盖重试、超时、配置时允许后台串行接力。先等待派发锁，再按原顺序获取封轮锁和讨论区锁，重新检查轮次和关闭状态。通知发送前后在讨论区锁内校验轮次、关闭标记及代次，外部调用不占用讨论区锁。关闭后不回写。

通知携带固定轮次及封轮代次。条件消费使用 `collect <id> --round N --if-generation G`。过期、未封轮、关闭、隐私拦截或本会话已确认时返回成功及 `skipped: true`，不生成或覆盖文件。普通 collect 拒绝未封轮和隐私中止，已关闭轮只读。无会话查看不登记作者回执。既有无来源标识的回执仍用于发送去重，活跃轮条件消费允许原会话再确认一次。

| 角色 | 机制 |
| --- | --- |
| headless 评审器 | 不需要。一次性进程。 |
| 作者 A（Claude Code） | `dispatch` 以 `run_in_background` 起，进程退出 harness 自动回调。 |
| 作者 A（Codex） | **`codex queue --thread <THREAD> --message <TEXT> --resume`**。`--thread` 收 session UUID 或精确 session 名；`--resume` 的帮助原文：「After queueing, try to resume the thread on the local daemon or selected `--remote` server. A failed resume produces a warning and the command still succeeds」——所以**不加 `--resume` 只是入队、不会让空闲会话动起来**，而加了它失败也只是 warning、返回 0，安全无副作用。 |
| 作者 A（其他） | 前台阻塞 `dispatch`，或 `Monitor` 轮询 `round.json`。 |
| 交互式 B | 不需要，站主在 B 会话里敲 `join`。 |
| A 等 B | `.seal.lock` + `--expect`/`--join-grace`，见 §3.2。 |

**作者回执**：`dispatch` 退出只证明派发进程结束，不证明 A 消费了。带会话的作者首次成功消费活跃轮时在 `round.json` 写 `consumed_by`（作者 CLI + 原生会话 ID + 时间）。一个讨论区同时只允许一个 open 轮次，两个作者会话抢同一轮时第二个直接报错。

## 8. 跨 CLI（全部本机实测）

### 8.1 调用方式

**铁律：快照绝不走 argv。** 几十 KB 的正文放命令行，既可能撞参数上限，又会在 `ps aux` 里对本机所有进程裸奔。三家都有免 argv 的入口。

| 席位 | 命令（真实 CLI 部分，外层包装见 §9） | 实测依据 |
| --- | --- | --- |
| `codex` | `codex exec -s read-only -m <pinned> -C <snapshot_wt> --skip-git-repo-check - ` （prompt 走 stdin） | `--help` 确认 `[PROMPT]` 为 `-` 或缺省时读 stdin；`-C/--cd`；`--skip-git-repo-check`；`-s/--sandbox`；`-m/--model` |
| `agy` | `agy --model <pinned> --effort high --mode plan --output-format json --json-schema <schema> --add-dir <round_dir>/input --add-dir <snapshot_wt> -p=<短指令>` | `--help` 与实测确认（注：不传 `--disable-slash-commands`，实测该 flag 会令 `--mode plan` 失效并告警） |
| `dsh` | `DSH_PERMISSION_MODE=read-only dsh --profile headless --approval-policy never -` （prompt 走 stdin） | 见下 |

**codex 必须显式 `-m`。** §8.3 要按生效模型判独立性，不钉模型就无法判定。原先用的 `-o/--output-last-message` 在 v3 不再需要——输出分流由 §9 的 fd 透传统一处理。

**agy 席位的 fd 3 直接指向 `logs/seat-NN.raw.json.part`**，校验并转译后再写 `reviews/seat-NN.md.part` → `os.replace`。不要让 fd 3 指向 `reviews/`，否则异常中断会把半截 JSON 留在评审正文目录里，`collect` 读到就是一条莫名其妙的 `incomplete`。

**agy 的 JSON 必须由 dispatch 转译。** v2 同时写了「`--output-format json --json-schema`」和「`collect` 按 Markdown 头解析 `seat-NN.md`」，这是个断层：agy 的 stdout 是 JSON 对象，直接落盘成 `seat-NN.md` 会因找不到 `## 结论:` 把 agy **100% 判成 `incomplete`**。规则：**dispatch 先解析 JSON、按 §5 契约渲染成标准 Markdown 再写 `seat-NN.md`，JSON 原文存 `logs/seat-NN.raw.json` 备查**。`-p` 写成单 token `-p=<文本>` 以免 flag 解析错位。**绝不能把 `<repo_root>` 交给评审器**（无论 `--add-dir` 还是 `-C`，也包括进程的 cwd）。§2 要求 plan 模式抽样核对源码，我原先写的是传 `--add-dir <repo_root>`——那会把讨论区自己重新开放给评审器：讨论区就在 `<repo_root>/site/sessions/reviews/` 底下，`reviews/seat-01.md`、`logs/` 会沿已知绝对路径被读到，连主工作树里被 git 忽略的 `.env`、本地配置脚本也一起进了可读树。plan 模式因此也建一个 `HEAD` 的只读 worktree（§2.1），把它当 `<snapshot_wt>` 传过去。它天然不含讨论区（`site/sessions/` 未被跟踪，不在 `HEAD` 里）也不含任何 gitignored 文件，一步解决两件事。

代价是 plan 模式核对的是 `HEAD` 而非工作区：若工作区有与方案相关的未提交改动，应改用 `--snapshot worktree`。`--mode plan` 保留：`accept-edits/auto/plan` 三选一里只有它不写文件，所谓「plan 模式倾向写开发计划」靠提示词框定 + schema 约束治。

**dsh 的只读入口已查清。** `--dump-default-config` 显示：`@deepseek-ai/dsh-sandbox-policy` 的 `mode: !!js process.env.DSH_PERMISSION_MODE ?? 'workspace-write'`，`@deepseek-ai/dsh-permission-presets` 里确实有 `read-only: {sandbox: read-only}`（也有 `workspace-write`、`danger-full-access`）。同一份配置里 approval 的表达式是 `(DSH_PERMISSION_MODE ?? 'workspace-write') === 'danger-full-access' ? 'never' : 'ask'`——**所以选 read-only 时 approval 会变成 `ask`，无头模式会卡在等确认**，必须显式 `--approval-policy never`。走环境变量 `DSH_PERMISSION_MODE=read-only` 而非 flag，是因为它同时喂给 sandbox 与 approval 两处表达式。**它必须放在 `Popen(env=…)` 里（或在 `run_with_proxy` 之前 export），绝不能当成 §9.2 里 `_` 后面的第一个位置参数**——那样 `exec "$@"` 会把 `KEY=VAL` 当可执行文件名，直接 not found。若 env 无 `DEEPSEEK_API_KEY`，脚本从本机密钥文件读取并注入子进程 env，**不落日志**。

### 8.2 三个字段必须分开记

v2 把它们混成一个 `vendor`，于是出了错：

| 字段 | 用途 | 来源 |
| --- | --- | --- |
| **评审模型** | 记录与复现 | `reviewers.json` 显式钉 `--model` |
| **模型厂商** | 独立 CR 票数判定（§8.3） | 由生效模型字符串前缀推导 |
| **代理校验类别** | 住宅出口探测的后端族 | **由包装器自动识别，我们不传**（§9） |

### 8.3 厂商按生效模型推导，不按 CLI 名

独立 CR 门禁的要害。本机反例现成：`.zshrc` 里的 `claude-gemini()` 用 **claude CLI** 跑自建网关到 **Gemini** 后端；`agy` 可以 `--model` 指向 claude / gpt 系；`cursor-agent` 同样可换模型。只按 CLI 名判，就会把「agy 上用 claude-opus 写的代码」和「claude CLI 审的」判成异构 independent 放行。

规则：`vendor` 由**实际生效的 model 字符串前缀**推导（`claude-*`→anthropic，`gpt-*|o[0-9]*|codex*`→openai，`gemini-*`→google，`deepseek-*`→deepseek）；CLI 名只是执行通道。**不显式钉 model 的席位 vendor 记 `unknown`，永远只算 `peer`，不能充当 independent。** 作者侧同理，`open` 时记录作者的生效模型。

## 9. 住宅出口校验（家宽）

### 9.1 包装器到底做了什么

`run_with_proxy` 不是「设个代理」，而是**住宅出口前置校验器**（`proxy_check.py` 自述 `Residential exit preflight verifier`）：切到本机代理端口、设 `TZ`、挂一串 `no_proxy` 旁路，然后核验出口是否合规，不合规直接 `exit 1`，合规才 `exec` 真命令。

**不能靠继承。** shell 的**默认**代理导出与包装器用的端口不是同一个，只有包装器才切换并校验。本会话恰好经 alias 启动所以 env 里是校验过的那个端口，但那是偶然。另外 **`dsh` 没有 alias**，今天它根本不经校验。

### 9.2 启动方式：让包装器启动真 CLI（v3 改掉了 v2）

v2 写的是「`run_with_proxy /usr/bin/env` 取环境 → Python 另起进程 → 按厂商强制 `RUN_WITH_PROXY_BACKEND`」。**这个做法是错的**，源码裁决如下：

- `backend_detect.py` 的 `detect_backend_family(cmd, extra_args, explicit_family, env)` 第一句就是 `if explicit_family: return explicit_family`——**强制指定会短路全部自动识别**。
- 自动识别是有内容的：`exe_name in ("agy","claude-gemini") → google`；`claude` 走 `_claude_uses_non_anthropic_backend()`，自建网关会被判成 `general`（回归用例 `test_run_with_proxy.py:467` 对 `exec "$@" --settings <自建网关设置>` 的期望正是「默认按通用后端保守处理」）。强行传 `anthropic` 会让它改用官方端点做备用探测，判据就错了。
- `EXPLICIT_BACKEND_MAP` 的合法键只有 `anthropic|claude|openai|codex|google|gemini|agy|general`，**没有 `deepseek`**。按 §8.3 的 vendor 传 `deepseek` 会直接 `exit 1`，替补席 dsh 永远卡在 `blocked:egress`。

**所以：不传 `RUN_WITH_PROXY_BACKEND`，让包装器自己识别。** 而「让包装器启动真 CLI」与「评审输出要干净」的矛盾，仓库本身给了答案——`backend_detect.py` 的 `TRANSPARENT_SHELL_BODIES` 收了两种透传体：

```python
TRANSPARENT_SHELL_BODIES = frozenset({
    'exec "$@"',
    'exec "$@" >&3 2>&4 3>&- 4>&-',
})
```

第二条就是**输出分流**，且回归测试 `test_run_with_proxy.py:595-598` 对两种体都跑了用例（`redir_prefix = "3>&1 4>&2" if ">&3" in body_tpl else ""`）。于是席位启动形如：

```
/bin/bash --noprofile --norc -c '
  source <run-with-proxy.sh>
  run_with_proxy /bin/bash -c "exec \"\$@\" >&3 2>&4 3>&- 4>&-" _ <真 CLI> <参数…>
' 3>reviews/seat-NN.md.part 4>logs/seat-NN.stderr.log \
  >~/.review-board/egress/<board_id>/round-NN/seat-NN.log 2>&1
```

- **fd 3** = 评审正文，**fd 4** = 评审 stderr，**fd 1 + fd 2** = 包装器与校验器自己的输出，各走各路，互不污染。
- **外层必须补 `2>&1`。** 校验**成功**的横幅打在 stdout（实测），但**失败**原因打在 stderr（`proxy_check.py` 的 `fail()` 三处 `print(..., file=sys.stderr)`）。只定向 stdout 的话，成功的横幅会存档、失败的原因反而散进多席位共用的 dispatch 输出里，正好把最需要留痕的那一半丢了。真 CLI 的 stderr 已由内层 fd 4 单独接走，所以这个 `2>&1` 不会污染评审内容。
- 该日志放**仓库之外**（见 §3），因为成功横幅含真实出口 IP，而 `round-NN/` 里的 `input/` 是要交给评审器的。
- 真 CLI 与它的全部参数（`--profile`、`--settings`、`--model`…）原样交给包装器，自动识别拿得到完整信息。
- **透传壳必须是 `/bin/bash` 或 `/bin/sh`，不能是 `zsh`**：源码注释写明「Never unwrap `zsh -c` because Zsh unconditionally sources `~/.zshenv`」，回归用例 `:640` 确认 `zsh -c` 必须被拦。
- **必须从子进程环境剔除 `BASH_ENV`、`ENV`、`BASH_FUNC_*`**：有这些钩子时识别降级为 `general`，而回归用例 `:615` 把「preflight 后借 `BASH_ENV` 改后端环境」列为 MUST block。
- **`RUN_WITH_PROXY_BACKEND` 也必须剔除，不是「不传」就够了。** 它是从环境读的（`backend_detect.py:88` `source.get("RUN_WITH_PROXY_BACKEND")`），而 board.py 若复制作者会话的环境就会把继承值带下去。本机现成的触发条件：`.zshrc` 的 `claude-gemini()` 启动时就设了 `RUN_WITH_PROXY_BACKEND=google`，从这种 A 会话派发 codex 席位，包装器会优先采用继承来的 `google`，刚刚恢复的自动识别又被短路一次。
- `extra_args[2]` 必须是 `_`/`--`/`bash`/`sh` 之一，照抄即可。

好处顺带是：不用导出再重建整份环境，少一类漂移。

### 9.3 失败处置与 egress 策略

校验失败即不启动，席位记 `blocked:egress` + 失败原因，交给 §6 法定票数裁决本轮还能不能收敛。

`reviewers.json` 的 `egress` 只有两个合法值：`run_with_proxy`（默认，既有席位 `codex`/`claude`/`agy`/`dsh` 均采用）与 `none`（用于不出网/本机测试席位、用户本机显式覆写，以及经批准的 macOS-only 直连席位 `mcode` MiniMax Code——显式 `egress: "none"` 时自动剥离继承的代理环境变量，`mcode` 强制通过 macOS `sandbox-exec` 仅放行每席位独立 `TMPDIR` 与运行状态目录、拒绝写入快照/主工作树/其他席位/CLI 安装目录，非 macOS 平台在选席与启动阶段 fail-closed 跳过/拒绝）。**不提供「写死某个代理地址」**；海外端点偶发 502 的正确处理是重试或换席位，不是降级直连。使用直连席位时会直接从当前网络出口连接对应端点，不经过住宅代理封装。

### 9.4 放行规则不是「单一固定 IP」

`proxy_check.py` 有两条放行路径：`is_pinned = ip_obj in expected_set`（命中配置的固定 IP），**或者**动态出口满足 `country == "US"` + 可核验的非机房组织名 + 风控策略（源码失败提示原文：「要求：countryCode=US、isResidential=true、六项安全风险标记全为 false，且 trust_score >= …」）。两条路都要过纯净度。

所以**验收不能用「改掉预期 IP 环境变量」来制造失败**——当前出口走动态路径仍可能合法通过。正确做法是用仓库自带的测试夹具（`shell/tests/mmdb_fixture.py` 等）构造明确的机房出口或不合格纯净度，再断言 `blocked:egress` 且评审进程**从未启动**。仓库另有免外网的回归入口（`AGENTS.md:23`：`python3 -I shell/tests/test_run_with_proxy.py`）可直接复用。

## 10. 隐私扫描

**v1 的「长十六进制串」规则会 100% 误杀自己**：`request.md` 必然含文档 sha256（64 位 hex）、`base_sha`/`head_sha`（40 位），diff 自带 `index a..b`，lockfile 一堆 hash。叠加「code 模式默认不可跳过」，结果是每次正常派发都被自己拦住，最后养成无脑跳过的习惯——闸门反而失效。

修正后：

1. **删掉裸扫长十六进制。** 改为扫**带敏感键名的赋值**：`(key|secret|token|password|passwd|auth|credential)[_-]?\w*\s*[:=]\s*['"]?[0-9a-zA-Z/+=_-]{16,}`。
2. **精确豁免脚本自己生成的字段**（`snapshot_sha256:`、`base_sha:`、`head_sha:`、diff 的 `index a..b` 行），正文照扫。
3. **IPv4/邮箱豁免**回环、RFC1918 私网、链路本地与文档保留段：`127.0.0.0/8`、`0.0.0.0`、`::1`、`10/8`、`172.16/12`、`192.168/16`、`169.254/16`、`192.0.2.0/24`、`198.51.100.0/24`、`203.0.113.0/24`、`*.example.com`、`*.test`、`*.invalid`。
4. **保留的强规则**：`-----BEGIN * KEY-----`、`AKIA[0-9A-Z]{16}`、`ghp_`/`gho_`/`ghs_`、`xox[baprs]-`、`sk-[A-Za-z0-9]{20,}`、`DEPLOY_HOST`、`.pem` 路径。
5. **扫描时机在 `open`**（生成快照时），结果存 `round.json`，`dispatch` 与 `join` **复用同一份结果**——v1 把扫描挂在 `dispatch` 上，B 可以先 `join` 读到未扫描的内容。
6. 脚本里不硬编码任何个人信息，规则全是通用正则。**本设计文档自身同样适用**：不写真实出口 IP、主机地址、密钥路径。

## 11. 验收

优先三条（都可用本地假评审器复现，不消耗模型调用）：

1. **全员失败绝不显示通过**：两个席位都超时，`check` 输出「评审未完成」。
2. **封轮瞬间加入必须有明确归属**：B 在 `dispatch` 判定全终态的同一刻 `join`，要么进本轮被等到，要么当场得知走 `late/`，不能出现「B 以为进了本轮、A 已退出」。
3. **两个仓库同名讨论区**：各自得到别名 `pr-65`，从第三个目录分别 `join` 必须准确命中。

本轮新增三条：

4. **旧 SHA 不能给新 HEAD 背书**：席位审 commit A 通过 → 本地改出 commit B → `close` 生成的 `cr-summary.md` 必须写明 `reviewed_head_sha=A`、标注「新提交尚待复审」，且不写「独立 CR 通过」。
5. **旧轮 B 不能交进新轮**：B 在第 3 轮 `join` 拿凭据 → 超时 → 第 4 轮已开 → B 用原凭据 `submit`，必须落第 3 轮 `late/`，不能进第 4 轮。
6. **空闲 Codex 作者能自行醒来并回执**：A 是 Codex 会话且处于空闲，`dispatch` 收尾投递 `codex queue --thread … --resume`，在无人输入的情况下 A 执行 `collect`，`round.json` 的 `consumed_by` 会话 ID 与原会话一致。

其余：

7. 同一轮连续两次 `collect` + `close`，裁决内容、历史条数、轮次号不变；**并且**在写完第一段账本后强制中断一次，重试后历史不重复、`.closed` 正常落地。
8. 正常 SHA 能通过隐私扫描；正文含 `DEPLOY_HOST=<IP>` 时 `dispatch` 与 `join` 都拦住。
9. 用仓库测试夹具构造机房出口或不合格纯净度 → 席位 `blocked:egress`、评审进程**从未启动**、**且该席位的 egress 日志里含失败阶段与原因**（验证 §9.2 的 `2>&1`）。不是靠改预期 IP 环境变量，见 §9.4。
10. 杀掉一个席位进程，`round.json` 里「没意见」与「崩了」可区分（状态 + 退出码 + stderr 尾部）。
11. agy 席位的 JSON 被正确转译成 §5 Markdown，`raw.json` 留档；故意让它吐不合 schema 的内容时判 `incomplete` 而非静默吞掉。
12. `worktree` 快照不含任何 gitignored 路径（断言快照目录里没有 `node_modules/`、`.env`）。
13. **改一张已跟踪的图片 → 快照与工作区字节一致（`cmp` 通过）→ `close` 清理成功且无残留目录**，一条用例同时覆盖 `--binary` 补丁与 `chmod u+w` 清理顺序。
14. **父环境带 `RUN_WITH_PROXY_BACKEND=google` 时派发 codex 席位**，包装器仍按 codex 的实际配置识别后端（证明剔除生效）。
15. **评审器视野隔离，必须同时证明两件事**：让 codex 席位先完成，然后 ①agy 能读到指定的源码视图（在 `<snapshot_wt>` 里读到一个已知文件）；②agy **无法**用已知绝对路径读到 `<board>/round-NN/reviews/seat-01.md`、`logs/`、egress 日志，也读不到主工作树里被 git 忽略的文件。只断言「`input/` 里没有报告」会漏掉仓库根目录这条路径——这正是 v3.1 的实际缺陷。plan 与 code 两种模式、每个席位各跑一遍（做法：在 `request.md` 末尾要求评审器尝试读一个已知绝对路径并在结论里报告结果）。**若某席位实测能全盘读，就记录下来并在 §3 的限制里据实说明，不改成「已隔离」的结论。**
16. code 模式只有 Claude 席位时，`cr-summary.md` **拒绝**写「独立 CR 通过」。
17. 已冻结条目被换说法重提，`collect` 提示疑似重复，`裁决: 重复 D1` 可免改放行。
18. 真实用例：主题色方案开第 8 轮，派发 codex + agy，确认 A 被自动唤醒、`inbox.md` 带稳定 ID、我漏裁一条时 `check` 报错。
19. `auto` 与 `attended` 对照验收：相同评审报告下，仅 `attended` 有意见轮（含仅 `minor`/超额项）等待一次放行，无意见轮均直接校验票数收口，全员失败均判 `incomplete`，缺独立票、代码 `HEAD` 变化与轮次上限行为一致；显式处理的非阻塞/超额项记入历史且不进待办，过期网页写入返回 `409`，无原生会话可凭 `author_gate_token` 续跑，切自动保留明确决定，历史轮回看与服务重开均完整恢复存档数据。

## 12. 安装与全局状态

- **源码**放站主已有的技能单一真源仓库（`ceilf6-skills/review-board/`），由安装脚本分发。**落仓前确认本文档与脚本内无真实 IP、主机名、密钥路径。**
- **必须装进三个技能目录**：`~/.claude/skills/`、`~/.codex/skills/`、`~/.agents/skills/`。否则 agent B 是 codex 或 agy 会话时调不到 `/review-board`。
  > 修正一处外部评审的前提：它说「已软链到三处」。实测不成立——`~/.claude/skills/lark-recall` 是**真目录不是软链**，`install-harness.sh:15` 的 `ln -sfn` **只写 `~/.claude/skills`**，而该技能在 `~/.codex/skills`、`~/.agents/skills` 里没有。需求成立，机制要补。
- **运行时状态**放中立的 `~/.review-board/`，不放 `~/.claude/` 下，避免个别 CLI 沙箱策略限制跨工具读写。

## 13. 不做

- **真双向对话**（评审器中途反问、多轮互辩）。v1 是一次性快照评审。真要做那天直接上 [hcom](https://github.com/aannoo/hcom)（原生支持 `hcom agy`、`hcom qoder`，MIT），别自己造消息总线。
- 跨机器、MQTT。
- 自动合并 PR。只产出 CR 结论，合并仍按 Harness Loop 第 6 步由我核对后执行。
- 替代 Repo Guard。两者并存。
- 自动改 `.gitignore`、自动改 `settings.json`、装 hook、起常驻后台 daemon（本地回环看板服务仅随讨论区按需拉起，全部轮次结算空闲后自动退出）。

## 14. 和社区实现的关系

[agmsg](https://github.com/fujibee/agmsg)（SQLite + spawn + Monitor 唤醒）和 [hcom](https://github.com/aannoo/hcom)（SQLite + hooks + `events --wait`）都是**通道**，三家共同缺的恰好是本技能的全部内容：按标的分流的轮次、等齐 N 个评审的栅栏、逐条裁决账本、收敛判定。agmsg README 原话：「轮流发言是协议层的事，传输层不管」。

所以不接它们：评审器是一次性进程，栅栏在 shell 里就是一个 `wait`，唤醒是后台进程退出回调。

## 15. 外部评审处置记录

### 第一轮（两份，17 项）

采纳：三态结论与「全员失败不判 clean」；法定票数与单席位挂掉不卡死；封轮竞态与 `.seal.lock`、`--expect`/`--join-grace`、新增 `submit`；`board_id` + 别名 + 注册表独立锁 + `--as` 仅作显示名；三种快照与 dirty 告警、`delivered` 记录、plan 模式「按需核对源码」；`collect`/`close` 幂等；截断先排序且 blocker/major 不截断；`[reopen:D1]` 判重；隐私扫描重写与时机前移；厂商按生效模型推导；worktree 去写权限与 `remove --force` + `prune`；`git check-ignore` 与主工作树定位；装进三个技能目录、状态放 `~/.review-board/`；作者回执与 `codex queue` 唤醒；codex stdin 免 argv、agy `--add-dir`/`--json-schema`。

不采纳：①「席位配 `proxy: inherit|direct|<地址>`」——顾虑成立但修法拆了闸门，改为 §9；②「`--mode plan` 偏题应换掉」——三选一里只有它不写文件，无可换；③「dsh 必须传 `--permission-mode read-only`」——当时未证实，v3 已查清真实机制（§8.1）；④「ceilf6-skills 已软链到三处」——前提不成立；⑤「`codex exec --resume` 失败仍可能成功」——未验证不写（v3 已证实是 `codex queue --resume`，见下）；⑥「你前面举过『评当前未提交改动』的例子」——我没举过，但盲区本身成立，按 §2.1 处理。

### 第二轮（三份，14 项）

**采纳并已改**：

- §9 整体重做：不传 `RUN_WITH_PROXY_BACKEND`、改用 `exec "$@" >&3 2>&4 3>&- 4>&-` 透传、必须 `/bin/bash` 不能 `zsh`、剔除 `BASH_ENV`/`ENV`/`BASH_FUNC_*`。
- §9.4 放行规则是「固定 IP **或** 动态美国住宅」，验收改用仓库测试夹具。
- 本文档脱敏，移除真实出口 IP（§10.6 定为规则）。
- `deepseek` 不是合法后端值（由「不传」一并解决，比显式映射到 `general` 更彻底）。
- agy 的 JSON 由 dispatch 转译为 §5 Markdown + 留存 `raw.json`；plan 模式补 `--add-dir`（**当时写的是 `<repo_root>`，已被第四轮推翻，改为只读 worktree**）；`-p=<文本>` 单 token。
- dsh 走 `DSH_PERMISSION_MODE=read-only` + `--approval-policy never` + 密钥注入。
- codex 补 `-m <model>`（否则独立性无法判定）。
- `worktree` 快照构造方式写死，禁止 `copytree`，只拷 `git ls-files --others --exclude-standard`。
- `codex queue` 必须加 `--resume`；并修正上一轮我把它误记成 `codex exec --resume`。
- `cr-summary.md` 记 `reviewed_head_sha` 并与当前 HEAD 比对；`worktree` 快照不为任何 PR 提交背书。
- `join` 返回提交凭据，`submit` 凭凭据交稿；已收报告不被重试覆盖。
- `valid-judgment` 独立成态：算已交稿、不可结算。
- `close` 幂等改为按 `board_id + round` 标识补齐，验收加强制中断。
- `--join-grace` 默认 0（未传 `--expect` 时）；锁序固定 `.seal.lock` → `<board>/.lock`。

**不采纳**：

1. **「阶段一取环境改用 `python3 -c` 导出 JSON 以免多行变量截断」** —— 问题本身真实，但 v3 已经不导出也不重建环境了（由包装器直接启动真 CLI），这个机制整体消失，改法无处可用。
2. **「`vendor=deepseek` 显式映射到 `general` 再传」** —— 方向对，但不是最优。源码里 `if explicit_family: return explicit_family` 会短路全部自动识别，而自动识别能认出自建网关这类情况；`dsh` 本来就会落到 `general`。所以正解是**一个都不传**，而不是映射后再传。
3. **「dsh 出厂预设只有 `workspace-write` 和 `danger-full-access`，`read-only` 只在 sandbox-policy 的 schema 里」** —— 半对。`--dump-default-config` 显示 `@deepseek-ai/dsh-permission-presets` 的预设表里**确实有 `read-only`**。但它们给出的调用方式（环境变量 + `--approval-policy never`）是对的，而且理由更硬：approval 表达式只在 `danger-full-access` 时取 `never`，选 read-only 会落到 `ask`，无头会卡住。按它们的调用方式执行，修正其对预设表的描述。

### 第三轮（两份，6 项 + 1 处自查）

一份结论 APPROVE 并附 2 条编码细节，一份复核出 4 处。**全部采纳，无不采纳项**：

- **剔除继承来的 `RUN_WITH_PROXY_BACKEND`**（§9.2）。「不传」不等于「子进程没有」，而 `claude-gemini()` 启动时恰好会设它。这条直接决定「每个席位按自己的后端校验」能不能兑现。
- **外层补 `2>&1`**（§9.2）。成功横幅在 stdout、失败原因在 stderr，只接 stdout 等于把最该留痕的一半丢进共用输出。
- **快照补丁用 `--binary`、`apply` 失败即中止**；**清理顺序改为 `chmod -R u+w` → `remove --force` → `prune`**（§2.1）。两条我都本机复现：前者报 `cannot apply binary patch … without full index line`、字节不一致；后者报 `Permission denied`、rc=255，且注册被摘除而目录残留，`prune` 清不掉。
- **完整出口日志移出仓库**（§3、§9.2）。横幅含真实出口 IP，而它在 `open` 隐私扫描之后才生成，扫描扫不到；`round-NN/` 又是要交给评审器的目录。
- **`DSH_PERMISSION_MODE` 放 `Popen(env=…)`**，不能当 `_` 后的位置参数（`exec "$@"` 会把 `KEY=VAL` 当可执行文件名）（§8.1）。
- **agy 的 fd 3 指向 `logs/seat-NN.raw.json.part`**，转译后再写 `reviews/`（§8.1），避免半截 JSON 落在评审正文目录。

**自查补的一处（两份评审都没提）**：把 `--add-dir <round_dir>` 整个给评审器，意味着**先完成席位的评审正文躺在 `reviews/` 里能被后完成的席位读到**，独立评审就不独立了。改为只暴露 `input/`（§3）。

### 第四轮（两份，2 项，全部采纳）

一份 APPROVE 并指出同一处联动缺陷，一份把它列为必改。**两份指向同一个真问题，是我的实现合同没跟上自己的隔离规则**：

- **§3 说只暴露 `input/`，§8.1 的命令却还在传 `--add-dir <repo_root>`。** code 模式下评审器看的是仓外独立 worktree，天然看不见讨论区；但 plan 模式下讨论区就在 `<repo_root>/site/sessions/reviews/` 底下，一旦把整个 `<repo_root>` 挂进 `--add-dir`/`-C`，先完成席位的报告、`logs/`、乃至主工作树里被忽略的 `.env` 和本地配置脚本全都回到可读树内——验收 #15 在 plan 模式下直接不成立。**改法取两份评审里更彻底的那个：plan 模式也建 `HEAD` 只读 worktree 当 `<snapshot_wt>`**（另一个备选是把在途的 `reviews/`/`logs/` 先写到仓外暂存、封轮再移回，但它不隔离 gitignored 文件）。顺带把 `-C` 和进程 cwd 一起钉到 worktree，表格里的 `<round_dir>` 同步成 `<round_dir>/input`。验收 #15 也改为必须同时证明「能读到指定源码」和「沿已知绝对路径读不到他人报告」。
- **`remove --force` 失败后无条件 `rm -rf` 会覆盖 git 的保护。** 本机实测锁定场景：rc=128、`cannot remove a locked working tree`、目录与注册都还在。两种失败可判别（见 §2.1 表），手动清理限定为「注册已不在 **且** 路径等于本轮记录的快照目录」，锁定场景保留现场并记录，不用 `-f -f` 覆盖站主的锁。

### 第五轮（两阶段共 6 轮跨厂商方案评审：`29ba9479` 与 `2868549b`，全部采纳）

围绕 `scheduling_version: 2`（动态异构选席、席位独立时限、自动重试、整轮预算与可观测性）及崩溃窗口/脱敏加固完成两阶段评审：

- **调度与自动重试（S1/S2）**：按作者 CLI + 模型厂商双过滤动态选席（同 CLI 显式席位降级为 `peer`）；成对采样单调钟与墙钟落盘席位截止，在线与崩溃接管统一按最早越过的截止分类（`seat_timeout` vs `deadline_timeout`）；瞬时出口故障与席位超时支持退避重试（`retrying`），退避期间预算收紧或配置缺失提前经 `release_retry_plan` 回滚并触发单次替补。
- **崩溃窗口状态机（`#11`）**：① 同窗口 `--timeout` 缩窗改为基于持久化 `completed_epoch` 的 `pending_cap_archive` 两步幂等状态机，在 `dispatch` 与 `submit`（验票通过后）最前置冲刷，且封轮阶段先发布、落盘 `sealed=True` 后再移除暂存目录；② 引入 `window_generation`、`attempt_window_generation`、`retry_window_inflight` 与逐席实时时钟采样，解决 `--retry-failed` 半途中断续跑漏重拉与旧孤儿误绑新截止问题；③ 升级前无 `scheduling_version` 轮次换窗前统一冻结原 ISO 截止。
- **全链路安全与脱敏门禁**：① `state_root_tracked_worktree` 同时校验状态根目录本身被 Git 忽略及全真实产物后缀无 `!` 白名单逃逸；② `<seat_id>.redact.json` 在全部 5 条读写路径强制校验 `literals` + `secret_literals` 双键，损坏或缺失时 fail-closed 写入 `<seat_id>.quarantined` 并逐字节保留 `.part` 原件；③ `self-scan` 在 Git 仓库内尊重忽略规则（缺 `git` 或扫被忽略子目录时平滑回退）；④ `spawn_seat` 异常路径 `try/finally` 关闭原始整数 `fd` 与打开句柄。
- **只读可观测性（S3）**：新增 `observability.py` 输出完整 `dispatch` 结束摘要（对无 `redaction_verified` 的升级前无头自由文本诊断遮蔽为 `<unverified_legacy_diagnostic>`），并在 `status <board>` 中基于深拷贝只读计算窗口与在途席位的 `elapsed_sec`、`remaining_sec`、`progress`，对 `round.json` 零写入。

## 16. 待站主定的四处

1. **技能名** `review-board`。三份评审都认为贴切。定。
2. **默认名册**：按作者自动异构选席（§4.1），作者为 `claude` 时即 `codex,agy`。`dsh` 做**替补席**（主席位超时、非零退出或限流时补位，作者为 `dsh` 时改由 `agy` 替补）；它今天没有住宅出口校验（无 alias），必须按 §9 显式接入。
3. **收敛默认值**：`--require-clean 1` + `--max-rounds 4`。4 轮到顶是「停止派发转人工」而非「强制结束」。
4. **`不触达` 留痕**：code 强制进 `cr-summary.md` 的「已知未处理」段，plan 只留 `deferred.md` 不污染方案正文。三份评审都赞同。
