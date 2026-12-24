---
name: review-board
description: "跨 CLI 多厂商方案（plan）与代码（code）协作评审讨论区技能。当用户要求『开讨论区评审方案/代码』『多模型/跨 CLI 异构会审』『人工把关/亲自把关每轮评审意见』『打开本地评审看板』『用 review-board 派发或加入评审』『加入讨论区 <ID>』，或希望消除人工搬运多模型评审意见、自动汇聚唤醒并防死抠边界循环时使用。单宿主单轮常规代码 CR、测试有效性撤销实测或 bugfix 内置 CR 节点请改用单轮审查技能（如 independent-review），避免将普通单轮 CR 默认路由到多轮会审。"
---

# review-board：跨 CLI 方案与代码协作评审讨论区

通过本地只读快照工作树、稳定意见编号、留痕裁决账本、本地回环评审看板与后台进程栅栏回调，让不同厂商模型 CLI（`codex`、`agy`、`mcode`、`dsh`、`claude` 等）围绕同一份方案（`plan`）或代码变更（`code`）自动完成独立评审、唤醒回执、人工把关与收敛判定，消除人工复制粘贴搬运。

完整架构与安全规范见同目录 [DESIGN.md](DESIGN.md)。

## CLI 入口定位与首次配置

优先通过**当前加载的本技能目录**定位 `scripts/board.py`（支持仅挂载技能目录、未安装全局命令的环境；若已安装同源全局 `review-board` 亦可等价使用）：

```bash
# 将 RB_SKILL_DIR 设为当前加载的 SKILL.md 所在目录
RB_SKILL_DIR="<本 SKILL.md 所在目录>"
rb() {
  if [ -f "$RB_SKILL_DIR/scripts/board.py" ]; then
    python3 "$RB_SKILL_DIR/scripts/board.py" "$@"
  elif command -v review-board >/dev/null 2>&1; then
    review-board "$@"
  elif [ -f "$HOME/.claude/skills/review-board/scripts/board.py" ]; then
    python3 "$HOME/.claude/skills/review-board/scripts/board.py" "$@"
  elif [ -f "$HOME/.codex/skills/review-board/scripts/board.py" ]; then
    python3 "$HOME/.codex/skills/review-board/scripts/board.py" "$@"
  else
    python3 "$HOME/.agents/skills/review-board/scripts/board.py" "$@"
  fi
}
```

- **仅安装 Claude 与 Codex 双 CLI 时的首次配置**：将以下字段合入 `${REVIEW_BOARD_HOME:-$HOME/.review-board}/reviewers.json`（保留你已有的其他字段；未使用出口包装器无需填写网络字段），两种作者会各自只选对方且无替补，默认时限下整轮预算为 `1875` 秒（若不写 `"fallback_seats": []`，仍会继承 `dsh` 替补，预算为 `2775` 秒）；单次调用也可直接用 `--seats <另一席> --no-fallback`：
  ```json
  {
    "candidate_seats": ["codex", "claude"],
    "fallback_seats": []
  }
  ```
- **可选住宅出口前置校验（`presets/`）**：公共默认 `default_egress: "none"`（不经过外部出口包装器；`mcode` 仅支持 macOS `/usr/bin/sandbox-exec` 只读沙箱，在 `"none"` 下与 `dsh` 自动剥离继承代理变量）。如需强制经住宅出口校验脚本启动席位（或从早期依赖默认路径脚本的环境升级），请先执行 `python3 "$RB_SKILL_DIR/scripts/apply_preset.py" residential-egress` 激活预设，详见 [presets/README.md](presets/README.md)。

---

## 一、作者侧工作流（Agent A：手里有方案或代码）

### 1. 开启讨论区、选择决策模式与快照（`open`）

**必须显式传入你当前会话的模型名 `--author-model <model>`**（用于推导作者厂商，确保 `code` 模式下准确判定跨厂商 `independent` 席位）。

- **两种决策模式（同一讨论区跨轮沿用，独立于 `--wakeup wait|queue`）**：
  - **无人值守（`--decision-mode auto`，默认）**：作者收齐意见后自行核实、裁决、修改、验证并推进复审；仅在 `cli_upgrade_hints` 非空或真实产品取舍标记 `升级站主` 时停下请用户介入。
  - **人工把关（`--attended` 或 `--decision-mode attended`）**：**仅在用户明确要求亲自介入、把关或确认每轮意见时启用**。每轮只要存在任何意见或需判断项（包括仅 1 条 `minor`/`nit` 或超额项），作者核实并预填建议后必须结束当前对话回合，等待用户在原会话明确确认后再放行推进。
  - **本地回环看板（`board_url`）**：两种模式均在 `open` 时自动启动或复用 `127.0.0.1` 本地看板服务（本机默认状态目录 `~/.review-board` 首选端口 `18420`，支持 `REVIEW_BOARD_WEB_PORT` 覆盖，冲突时回退空闲端口）并在 JSON 中返回 `board_url`（服务不可用时自动降级，不影响 CLI 推进）。访问根地址 `http://127.0.0.1:18420/board`（或 `/`）可按主仓库查看全机所有讨论区的三档运行态与同会话串联；具体讨论区 `/board/<board_id>` 内嵌返回总览链接与同仓讨论区横向切换条。`auto` 模式仅返回只读链接、不弹浏览器且无需作者额外写分析；`attended` 模式自动在系统浏览器打开对应页面（加 `--no-browser` 可抑制弹窗）。若服务空闲退出后需手动恢复或查询链接，执行 `rb serve`（返回 `/board` 总览链接）或 `rb serve --board <board>`（停止服务执行 `rb serve --stop`）。
  - **无原生会话宿主标识（`author_gate_token`）**：当宿主环境不存在原生会话变量（如无 `CODEX_THREAD_ID` / `CLAUDE_CODE_SESSION_ID` / `CLAUDE_SESSION_ID` / `ANTIGRAVITY_CONVERSATION_ID`）且进入 `attended` 模式时，`open`（或 `mode --attended`）会在 JSON 中返回 `author_gate_token`。作者须在同一讨论区的 `analyze`、`draft`、`release`、`mode` 及跨轮 `open` 命令原样带回 `--gate-token "<author_gate_token>"` 防止串轮；该标识仅供作者 CLI 自持核验，**切勿要求用户保管或输入**。

- **评审方案文档（`plan` 模式）**：
  ```bash
  rb open docs/plans/input-validation.md \
    --author-cli claude \
    --author-model claude-opus-5-5 \
    --out-of-scope "批量导入接口;旧版兼容层"
  # 用户明确要求把关时追加 --attended
  ```
  - 若工作区有尚未 commit 但方案依赖核对的源码改动，追加 `--snapshot worktree`。
  - 若你还打算去另一个交互窗口拉外部 Agent B 参会，追加 `--expect 1`。

- **评审代码变更（`code` 模式，对齐 Harness Loop 第 4 步）**：
  ```bash
  # 首轮评审已提交的分支变更（默认 --snapshot commits、--base origin/main，生成带 base_sha 的 cr-summary.md）
  rb open --code --base origin/main --head HEAD \
    --id pr-88 \
    --author-cli agy \
    --author-model gemini-4-carbon-high

  # 第 2 轮及以后复审：省略 --base 即可自动沿用首轮锁定的有效基准，始终评审最新完整全量 diff！
  rb open --code --id pr-88 --author-cli agy --author-model gemini-4-carbon-high

  # 评审尚未 commit 的本地改动（仅对本地工作区背书，不为 PR 提交背书）
  rb open --code --snapshot worktree --base HEAD \
    --author-cli claude \
    --author-model claude-opus-5-5
  ```
  - **跨轮全量 diff 基准锁定（禁止退化为局部增量 diff）**：`code` 模式每轮必须评审从分支基准到当前目标状态的**最新完整全量 diff**（便于发现修复引入的新回归与跨文件交互问题）。讨论区首轮落盘后即锁定有效基准（`commits` 三点比较锁定 `merge-base`，`worktree` 两点比较锁定 `base_sha` 与分叉祖先）；后续轮次省略 `--base` 会自动继承该锁定基准（即使不传 `--id`，默认别名 `<branch>-<snapshot_type>-<head>` 也会跨轮稳定命中同一讨论区）。**严禁**在后续轮次把 `--base` 改成上一轮 `HEAD` 或 `HEAD~1` 试图只评局部增量——任何导致有效基准漂移或分支 `rebase` 换基的调用都会直接报错阻断（退出码 `2`）；仅在确实执行了 `git rebase` 需切换新基准时，显式传入 `--base <新基准> --allow-base-change`（将更新锁定基准并将 `clean_streak` 清零重算）。
  - **内联体积上限与 `code` 截断护栏（默认 `400000` 字节）**：`--max-inline-bytes` 默认 `400000`（约 400KB，兼顾 `128k` 替补与 `200k~1M` 主力模型上下文）。由于 `code` 模式下收到截断补丁（`truncated:<N>`）的席位不计入跨厂商独立法定票，当全量 diff 超出上限时 `open --code` 默认在落盘前**直接报错阻断**并给出推荐的 `--max-inline-bytes <N>` 参数；仅在超大重构确需截断内联（由评审席位自行去只读 `snapshot_worktree` 与 `input/target.diff` 查阅完整补丁）时才显式传 `--allow-truncated`（或调大 `--max-inline-bytes`）。

`open` 会自动执行隐私扫描并输出 `board_id`、`board_url`、`decision_mode`、`request_md` 与 `snapshot_worktree`（无原生会话的人工轮还会输出 `author_gate_token`）。若首次使用或需核对上下文，可先阅读 `request_md` 确认派发内容。

### 可选的原会话续评

用户要求“用原会话评审”“有上下文评审”时，在每轮 `open` 加 `--with-context`，并给讨论区一个独立的 `--id`。计划与代码评审都支持。默认仍开新会话，同一讨论区不可中途切换。会话绑定只在本机配置，使用 `git` 主工作树的真实绝对路径作键，关联工作树共用。将下例合入 `${REVIEW_BOARD_HOME:-$HOME/.review-board}/contexts.json`（权限 0600），用真实 UUID 替换占位符并核对项目归属。不要把 ID 放进仓库或评审材料。

```json
{
  "/absolute/project": {
    "codex": "<Codex thread UUID>",
    "agy": "<agy conversation UUID>",
    "claude": "<Claude session UUID>"
  }
}
```

```bash
rb open docs/plans/input-validation.md --id validation-context --with-context \
  --author-cli codex --author-model gpt-6.3-astra --wakeup wait
rb dispatch validation-context --wakeup wait
```

- 默认按既有跨厂商规则选席，续评仅限绑定好的原生 `codex`、`agy`、`claude`。可用 `--seats` 指定子集。跨厂商票仍按原规则计算，带有项目历史的评审不能称为冷读。
- 先让评审会话空闲，在收齐前不要同时从其他终端操作它。原会话将持久保留评审请求和可见回复，外部同步服务也可能收录，注意受众及敏感信息。历史对话不在快照隐私扫描范围内。已开终端未必自动刷新，必要时在原目录重新恢复同一会话。
- Codex 续评可能将最近的工作目录与沙箱记为只读快照，快照会在 close 后清理。回到项目目录用 `codex resume -C "$PWD" <原会话 UUID>`，继续开发前核对权限，按项目需要选择沙箱。Claude 可在项目目录执行 `claude --resume <原会话 UUID>`，agy 用 `agy --conversation <原会话 UUID>`。若本地同一 ID 有多份日志，先确认归属。不要直接修改 CLI 数据库。
- 每轮按本机绑定重新选取对应 UUID 并冻结，派发不可覆盖配置。无替补、无自动重试。先核对退出原因和原会话记录，再决定是否 `dispatch --retry-failed`，显式重试可能多写一轮。会话占用、CLI 不支持恢复或回执不匹配时排查原席位，禁止改成新会话代审。正常沿用 collect、裁决、check、close 流程。

### 2. 选择主动等待或后台唤醒（`dispatch`）

**Codex 默认按主动等待操作。** 只要本回合会等待进程并主动汇总，每次 `open` 和每次 `dispatch` 都显式加 `--wakeup wait`，包括复审、恢复和 `--retry-failed`。即使工具返回后台进程 ID，只要本回合会继续等它，也用 wait。保留作者会话 ID。

```bash
rb open "$plan" --author-cli codex --author-model "$model" --wakeup wait
rb dispatch "$board" --wakeup wait
# 仅需重试时执行以下命令
# rb dispatch "$board" --retry-failed --wakeup wait
```

**仅当要结束回合并由通知唤醒时**，Codex 在 open 时选择 `--wakeup queue`，登记 `--author-session "$CODEX_THREAD_ID"`（可从环境自动获取），把 `rb dispatch "$board"` 交给能持续运行的宿主后台任务。不要同时主动 collect。Claude Code 与 Antigravity 继续使用宿主后台退出通知。为兼容旧调用，CLI 的 open 缺省值仍为 queue，每次 dispatch 未指定时沿用本轮上次保存的模式。

**等待中断**时，可继续使用 wait 主动恢复，或在该轮关闭前把 open 输出的 `resume_command` 交给独立的宿主后台任务。命令为 `rb dispatch "$board" --round "$n" --wakeup queue`，需有已登记的 Codex 作者会话，勿附加重试、时限或配置覆盖。它会等待原派发释放锁，再恢复监管或为已封轮补送通知。不要在前台阻塞等待接力。后台进程须能存活到整轮结束及通知发送完成。切换到 wait 不能撤回已排队消息。

- 未传 `--seats` 且讨论区尚未锁定必选席位时，按 `candidate_seats`（默认 `codex, claude, agy, mcode, dsh`；非 macOS 自动跳过 `mcode`）自动选出 2 个与作者**不同 CLI、不同厂商**的主席位：作者 `claude` → `codex + agy`；作者 `agy` → `codex + claude`；作者 `codex` → `claude + agy`；作者 `mcode` → `codex + claude`；作者 `dsh` → `codex + claude`。替补默认 `dsh`（作者为 `dsh` 时在 macOS 改为 `agy`、`mcode`，非 macOS 为 `agy`）。显式 `--seats` 保留同 CLI 席位时一律记为 `peer`，不计入 `code` 模式的跨厂商独立票。
- **点名评审席位跨轮必拉起与防踢出护栏（`pinned_seats` / `--allow-seat-drop`）**：一旦在 `open` 时显式传入 `--seats`（例如用户要求用 `claude,codex` 评审），讨论区会将这批席位持久化锁定为 `pinned_seats`：
  - 后续轮次省略 `--seats` 时**自动沿用** `pinned_seats`；
  - **严禁因中途某轮配额耗尽（429 / usage limit）或超时在下一轮把已指定席位从 `--seats` 中踢出**（额度随时会刷新！若当轮仍限流，保留 `fallback_seats` 自动补位，或在保留全部必选席位的基础上临时追加席位如 `--seats claude,codex,agy-opus`；临时追加不会把额外席位永久焊死进 `pinned_seats`）；
  - 任何试图移除 `pinned_seats` 中席位的跨轮 `open` 都会直接报错阻断（退出码 `2`）；仅当用户本人明确要求更换评审阵容时，才可显式追加 `--allow-seat-drop` 更新锁定席位。
- **每个席位有自己的时限**（`seats.<key>.timeout_sec`，缺省 `default_seat_timeout_sec`=900s；`agy` 默认 1800s）。席位超时只终止该席位并记 `failure_reason: seat_timeout`。主席位超时、异常退出或出口探测瞬时网络错误（`curl=28/35` 等）后，先退避 `retry_backoff_sec`（默认 15s）**自动重试**同一席位（`default_max_retries`=1，可按席位配 `max_retries`，替补不重试）；重试用尽、启动即失败（缺 CLI/可执行文件/配置）或出口被策略拒绝时，只要整轮剩余时间够替补跑完就补位一次，否则记 `retry_skipped`/`fallback_skipped`。每次尝试都记入席位的 `attempts`。
- 不传 `--timeout` 时整轮预算按「最慢主席位 × (1 + 重试次数) + 退避 + 首个替补时限 + 60s」自动推导（默认作者 `claude` 最坏约 76 分钟；常态全部交稿即封轮）。显式 `--timeout` 是整轮硬上限，小于席位时限时会输出 `timeout_warnings`。
- 宿主后台任务若有自身超时，请设得不低于整轮预算（`open` 输出的 `round_budget_sec`）。dispatch 中途退出后直接重跑 `dispatch` 会沿用原截止时间与各席位起点继续（含退避与重试计数）；`--retry-failed` 开启新窗口并重置各席位的自动重试次数。
- `dispatch` 结束输出的 JSON 摘要包含轮级 `timeout_mode`、`round_budget_sec`、`fallback_skipped`、`cli_upgrade_hints`，以及每席位的 `duration_sec`、`timeout_sec`、`auto_retries_used`、`failure_reason`、`retry_skipped`、`model_unsupported`、`attempts`（历史尝试轨迹）。
- **CLI 版本过旧提醒**：席位非零退出且输出命中「模型不支持」特征（如 `The 'X' model is not supported`、`Unknown model`、`model_not_found`）时，记 `model_unsupported: true`、不做同席位自动重试（同一个旧二进制必然再失败），直接走补位判定；摘要顶层 `cli_upgrade_hints` 逐条给出提醒，stderr 同步打印 `⚠ 需要升级 CLI: ...`。**review-board 不会自动升级任何 CLI**：作者 agent 看到非空 `cli_upgrade_hints` 时，须把提醒原样转告用户并停下等待，由用户升级后再执行 `dispatch <board> --retry-failed --wakeup wait`。

### 3. 唤醒后汇总与裁决分支（`collect` → 无人值守 `auto` 或人工把关 `attended`）

**收到队列通知**时，无论新旧正文怎样写，以 `[review-board:wakeup:<id>:rNN:gG]` 为准，取出讨论区 ID、正整数轮次 NN 和代次 G。只先单独执行 `rb collect <id> --round NN --if-generation G`，禁止照旧通知执行裸 collect 或并行预读文件。若 `skipped: true`，立即静默结束，不读取、不裁决、不汇报。若退出码非零，处理错误，禁止退回普通 collect。只有成功且未跳过时才读取本次返回的 `inbox_md`。

**主动等待**时，确认已封轮后执行 `rb collect "$board" --round "$n"`。未封轮用 `rb status "$board"`。更换会话后优先恢复原会话。只需手工查看时可在无会话终端执行下列命令，不冒用作者身份、不登记消费回执。已关闭轮次只读历史文件。

```bash
env -u REVIEW_BOARD_AUTHOR_SESSION -u CODEX_THREAD_ID -u CLAUDE_CODE_SESSION_ID -u CLAUDE_SESSION_ID -u ANTIGRAVITY_CONVERSATION_ID review-board collect "$board" --round "$n"
```

`collect` 输出包含 `decision_mode`、`awaiting_release`、`blocking_count`、`non_blocking_count`、`overflow_count`、`inbox_md` 与 `verdict_md`。阅读 `inbox.md`（按 `blocker > major > minor > nit` 排序截断，附稳定编号如 `r01-seat01-R1` 及疑似重复提示）后按模式分流：

#### 3A. 无人值守模式（`decision_mode: "auto"`）

直接打开 `verdict.md`，对**每一条阻塞项或人工判断项**填写裁决并同步修改方案/代码：
- `采纳`：已据此修改方案或代码，在 `说明` 中写明落点（章节或 `文件:行`）。
- `驳回`：评审员误读了源码或前提不成立，在 `说明` 中给出可核对的 `文件:行` 证据。
- `不触达`：**防死抠边界护栏**——针对低概率极端边界或过度设计，无需强改方案迎合，但 `理由类别` **必须三选一**：
  1. `无可达代码路径`
  2. `无设备环境可复现`
  3. `修复成本高于风险且风险已记录`
  并在 `说明` 写清依据。结算后自动冻结进 `deferred.md`（编号 `D1, D2...`），后续轮次禁止无新证据重提。
- `重复 D<n>`：评审员换说法违规重提已冻结项且无新证据，填 `重复 D1` 即可免改放行。
- 对 `需人工判断` 项：属于工程内可证伪问题填 `已裁决`/`采纳`/`驳回`；涉及真实产品取舍填 `升级站主` 并停下请用户拍板。

#### 3B. 人工把关模式（`decision_mode: "attended"`）

1. **先看 `awaiting_release` 判断是否需要停下等待用户**：
   - **本轮完全无意见（`awaiting_release: false`）**：若全员失败/超时，`check` 返回 `incomplete`（退出码 `2`），绝不算通过；若有有效席位通过且无任何阻塞、判断、非阻塞或超额意见，无需人工放行，直接跳至第 4 步执行 `rb check` → `rb close`。
   - **本轮有任何意见或需判断项（`awaiting_release: true`）**：**哪怕全部席位结论为 `通过`、仅附带 1 条 `minor`/`nit` 或超额建议**，`check` 与 `close` 在登记放行前都会拒绝结算。作者**严禁**在收到用户明确放行前修改受评方案/代码、手填最终 `verdict.md` 或调用 `release`/`close`。
2. **核实意见并提交预填分析（`analyze`），然后立即结束当前对话回合**：
   - 核实源码或方案后，通过 stdin 或 `--file` 提交本轮分析 JSON（同根因的普通问题可合并到同一 `groups` 元素展示，但不可把 `需人工判断` 项与普通意见混组；仅在确有工程/产品取舍时才填 `options`；引用源码时传入本轮快照相对路径与行号，脚本会拒绝越界与软链并将代码片段固化存档，供 `close` 清理工作树后历史回看；未显式列入 `groups` 的非阻塞/超额项由脚本自动预填 `归档`）：
     ```bash
     rb analyze "$board" --round "$n" [--gate-token "$token"] <<'JSON'
     {
       "groups": [
         {
           "item_ids": ["r01-seat01-R1"],
           "title": "问题简述",
           "verification": "已核对 src/app.py 第 1-10 行，现状为……",
           "recommended_decision": "采纳",
           "recommended_reason_category": "",
           "recommendation_note": "建议补充边界校验",
           "options": [],
           "snippets": [{"path": "src/app.py", "start_line": 1, "end_line": 10, "label": "现状实现"}]
         }
       ]
     }
     JSON
     ```
   - 向用户简明汇报本轮意见摘要、你的预填建议及 `analyze` 返回的 `board_url`（提醒用户可在看板逐项点选/批量采用/留备注，或在会话按编号追问，确认后回复「继续」），**随后立即结束当前对话回合，等待用户发消息**。
3. **收到用户回复后读取最新共享草稿（`draft`）并登记放行（`release`）**：
   - 看板点选、刷新、关页或超时仅保存在本机 `round-NN/draft.json`，**不会自动放行**。
   - 若用户在对话中直接口述了调整（如「第 1 条改驳回，其余按你建议继续」），先用 `rb draft` 同步进草稿；否则直接只读拉取最新草稿核对用户在看板上的选择：
     ```bash
     # 只读读取看板已保存的最新草稿版本、作用域与各项状态
     rb draft "$board" --round "$n"
     # 或将用户在聊天中口述的选择写入同一份草稿（支持 --set / --reason-category / --note / --bulk-accept）
     # rb draft "$board" --round "$n" --set r01-seat01-R1=驳回 --note "r01-seat01-R1=上游已校验" [--gate-token "$token"]
     ```
   - 核对返回的 `items` 与 `pending_discussion_ids`：
     - 用户明确选择（`state: "selected"`）优先于作者预填建议；仅填备注（`state: "note_only"`）沿用预填建议并吸收备注要求；未操作项（`state: "recommended"`）采用预填建议。
     - 若存在 `pending_discussion_ids`（`待讨论`）、指令前后冲突或 `不触达` 缺少三选一理由类别，**先集中向用户问清并结束回合**，不得强行放行。
   - 全部明确后，凭刚读取的 `draft.version` 与 `scope.analysis_version` 登记本轮放行（冻结草稿并由脚本将确认决定写入 `verdict.md`，包括被用户显式指定为 `采纳` 或 `驳回` 的选填 `minor`/`nit`/超额项）：
     ```bash
     rb release "$board" --round "$n" \
       --draft-version "$draft_ver" \
       --analysis-version "$analysis_ver" \
       [--gate-token "$token"]
     ```
   - 放行后在同一回合按已冻结决定修改方案或代码，打开 `verdict.md` 为所有必填项及显式 `采纳`/`驳回` 的选填项补齐真实落点或证据 `说明`（**不得篡改已冻结的 `裁决` 与 `理由类别`**，`check`/`close` 会校验一致性），运行验证后直接进入第 4 步结算。

#### 3C. 中途在人工把关与无人值守之间切换（`mode`）

- **用户说「切换无人值守 / 后面你自动推进」**：
  ```bash
  rb mode "$board" --decision-mode auto [--gate-token "$token"]
  ```
  脚本会将当前未关闭轮次草稿中用户已明确做出的非 `待讨论` 选择（如看板上已点的 `驳回`/`采纳`）锁定写入 `verdict.md`（输出 `preserved_explicit_ids`），将看板转为只读，并把讨论区跨轮模式切为 `auto`。作者保留用户已选决定（补齐对应 `说明`），自行裁决其余未选项并自动完成本轮与后续复审轮次（遇到真实产品取舍仍按 `升级站主` 停下）。
- **用户说「切回人工把关」**：
  ```bash
  rb mode "$board" --attended
  ```
  从当前未放行轮次（或下一轮 `open`）起生效，已放行或已结算轮次不重复执行；无原生会话宿主请保存输出中的 `author_gate_token`。

### 4. 校验、封轮结算与复审规则（`check` → `close`）

```bash
rb check <board_id_or_alias>
rb close <board_id_or_alias>
```

- `check` 返回 `status = "converged"`（退出码 `0`）时，说明已满足法定票数且连续 `--require-clean`（默认 `1`）轮无新增阻塞项，`close` 后本讨论区定稿完成（`code` 模式在讨论区根目录生成可直接贴入 PR 的 `cr-summary.md`）。显式指定为 `采纳`/`驳回` 的非阻塞与超额项由 `close` 幂等记入 `history.md` 并从 `backlog.md` 排除；其余默认 `归档` 的非阻塞建议进入 `backlog.md`。
- **两种模式共用同一套收敛与复审规则**：
  - 若本轮存在阻塞项（`blocker`/`major`），或 `code` 模式产生了新 commit 改变了 `HEAD`（`cr-summary.md` 标注 `新提交尚待复审`），`close` 本轮后**无需再次询问用户是否复审**，直接复用首次 `open` 返回的同一个 `--id "<alias>"`（或省略 `--id` 沿用同一默认别名；**切勿把 8 位十六进制 `board_id` 传给 `--id`**，否则会新建另一个讨论区）执行 `open` → `dispatch` 开启下一轮**最新完整全量快照/全量 diff 复审**（跨轮自动继承首轮锁定基准、`pinned_seats` 必选席位与当前 `decision_mode`，并在第 2 轮及以后的 `request.md` 自动注入「全量复审铁律」要求席位通盘审查整份快照而非只看上轮改动行；无原生会话的人工讨论区跨轮 `open` 须携带上一轮 `--gate-token`；默认最多 `--max-rounds 4` 轮，到顶自动停止派发转人工决断）。
  - 若本轮仅有 `minor`/`nit`/超额建议，人工模式下只在本轮修改前等用户放行这一次；放行后若未产生新 `HEAD` 提交（例如 `plan` 文档微调或驳回小建议）且已满足原有票数与连续干净轮条件，`check`/`close` 直接判定 `converged: true` 收口，**小建议的采纳本身不强制额外增加一轮复审**。

---

## 二、交互式评审侧工作流（Agent B：凭 ID 临时参会）

当用户在另一个 CLI 会话让你加入某个讨论区评审时：

### 1. 报名占席并领取凭据（`join`）

```bash
rb join <board_id_or_alias> --as <你的标识> --model <你的当前模型>
```

- 若同名别名跨仓库命中多条，命令会列出候选 `board_id` 与仓库路径，改传唯一 `board_id` 重新执行即可。
- 记下返回的 JSON 中的：
  - `ticket`（绑定 `board_id + round + seat` 的唯一提交凭据）
  - `mode`（`active_round` 表示已排入本轮等待名册；`late` 表示本轮刚封轮，交稿将自动归入本轮 `late/` 并在下一轮带入）
  - `request_md`（完整评审请求、边界声明、`deferred.md` 冻结项与输出契约）
  - `snapshot_worktree`（只读源码快照目录）
  - `snapshot_id`（必须在报告头原样回填）

### 2. 独立冷读评审并通过 `submit --ticket` 交稿

1. **只读隔离纪律**：仅阅读 `request_md` 与 `snapshot_worktree` 中的源码，**严禁**去主工作树搜寻其他席位的评审文件，也不要直接往讨论区目录手写文件。
2. 按契约将报告写到临时文件（如 `/tmp/rb-review.md`），头部两行必须严格匹配：
   ```markdown
   ## 结论: 通过 | 请求修改 | 需人工判断
   ## 快照: <snapshot_id>

   ### [R1] 一句话标题
   - 严重度: blocker | major | minor | nit | out-of-scope
   - 依据: 文件:行 / 可复现命令 / 方案原文引用
   - 影响: 不改会发生什么
   - 建议: 怎么改
   ```
3. 调用 `submit` 校验契约并原子交稿：
   ```bash
   rb submit --ticket "<ticket>" --file /tmp/rb-review.md
   ```

---

## 三、查看全局状态与看板服务（`status` / `serve`）

```bash
rb status                  # 列出本机全部讨论区及收敛状态
rb status <board_id>       # 查看单个讨论区与当前轮次席位详情（只读，不改写 round.json）
rb serve                   # 启动或复用本地回环看板服务并返回 /board 全机总览链接（默认首选端口 18420）
rb serve --board <board>   # 启动或复用本地回环看板服务并返回指定讨论区最新 board_url
rb serve --stop            # 停止当前状态目录下的本地看板服务
```

- 当轮次尚未封轮（`sealed == false`）时，`rb status <board_id>` 会在内存中只读注入窗口级 `elapsed_sec`、`remaining_sec`，并为在途的 `running`、`joined`、`retrying` 席位实时计算 `elapsed_sec`、`remaining_sec` 与 `progress` 进度描述（如受整轮截止截断的剩余时间、交互席等待派发提示、退避倒计时），对磁盘零写入。
