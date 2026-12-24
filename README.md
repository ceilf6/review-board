# review-board

跨 CLI 多厂商方案（`plan`）与代码（`code`）协作评审讨论区技能，零第三方依赖（仅 Python 3.10+ 标准库）。

## 解决的核心痛点

1. **消除人工剪贴板搬运**：作者会话一键快照并后台并行拉起异构模型 CLI（`codex`、`agy`、`mcode`、`dsh`、`claude`），同时支持任意交互式会话凭 `board_id` 动态 `join` 参会，全员终态后自动回调唤醒作者。
2. **稳定意见 ID 与留痕账本**：自动合并生成稳定编号（如 `r02-seat01-R1`），维护跨轮 `deferred.md`（冻结项 `D1, D2...`）、`backlog.md` 与 `history.md`。
3. **五道防纠缠护栏**：事前 `--out-of-scope` 边界声明、写死严重度定义、单席位排序后配额截断（≤8 条且 `minor+nit` ≤3）、留痕的 `不触达` 裁决冻结、法定票数与轮次上限自动收敛。
4. **工程级隔离与安全门禁**：
   - `plan` 与 `code` 全程基于仓外只读 Git Worktree 快照（支持 `--binary` 补丁与有条件安全清理），不默认递交主工作树 `.env`，且同轮在途报告于封轮前暂存于仓外随机目录（同 UID 下不作 OS 级强制读隔离）；
   - `code` 模式严格按生效模型前缀推导厂商独立性，并在产出 `cr-summary.md` 时二次核对 `reviewed_head_sha == HEAD`；
   - 原生透传集成住宅出口前置校验（`fd 3` 正文 / `fd 4` 错误流 / 仓外出口日志分离）与 `open` 阶段通用正则隐私闸门。

## 安装与前置配置

```bash
./install.sh
```

脚本会将仓库软链接至 `~/.claude/skills/review-board`、`~/.codex/skills/review-board`、`~/.agents/skills/review-board`，并将可执行入口链接至 `~/.local/bin/review-board`（无参数运行不会修改 `~/.review-board/reviewers.json`；仅挂载技能目录而未安装全局命令的环境亦可直接调用 `python3 <skill_dir>/scripts/board.py`）。

### 双 CLI 常用配置与可选住宅出口预设（`presets/`）

- **公共默认直连（`default_egress: "none"`）**：开箱无需私人出口包装脚本即可运行（`mcode` 仅支持 macOS `/usr/bin/sandbox-exec` 只读沙箱，在 `"none"` 下与 `dsh` 自动剥离继承代理变量）。若本机仅安装了 `claude` 与 `codex`，可将以下字段合入 `~/.review-board/reviewers.json`（默认整轮预算 `1875` 秒；单次调用也可用 `--seats <另一席> --no-fallback`）：
  ```json
  {
    "candidate_seats": ["codex", "claude"],
    "fallback_seats": []
  }
  ```
- **启用住宅出口前置校验预设**：如需让外部厂商席位强制经 `run-with-proxy.sh` 校验出口，执行 `python3 scripts/apply_preset.py residential-egress`（或 `./install.sh --preset residential-egress`）写入 `"default_egress": "run_with_proxy"`。包装器透传协议、脚本查找顺序、防静默直连约束与回退步骤见 [presets/README.md](presets/README.md)。

## Codex 通知

当前回合会主动等结果时，每轮 `open` 和每次 `dispatch`（包括 `--retry-failed`）都加 `--wakeup wait`，等封轮后手动 collect。只有需要离开会话等待唤醒时才用 `--wakeup queue`。为兼容旧版本，open 默认 queue，dispatch 默认沿用本轮设置。已登记作者会话的 wait 轮可在后台运行 open 输出的 `resume_command` 接管。详见 [操作说明](SKILL.md)。

## 快速使用

```bash
# 1. 作者侧开启方案评审讨论区并后台派发
review-board open docs/plans/input-validation.md --author-cli claude --author-model claude-opus-5-5
review-board dispatch input-validation

# 2. 另一终端的交互式 Agent 临时加入评审
review-board join input-validation --as claude-b --model claude-opus-5-5
review-board submit --ticket "<ticket>" --file /tmp/review.md

# 3. 作者被唤醒后汇总、填写 verdict.md 裁决并结算收敛
review-board collect input-validation
review-board check input-validation
review-board close input-validation
```

不传 `--seats` 时会自动避开与作者同 CLI、同厂商的席位；每个席位有独立时限（agy 默认 1800s，其他 900s），超时只终止该席位，先自动重试一次、再在预算允许时补位替补；不传 `--timeout` 时整轮预算自动推导，`open` 输出的 `round_budget_sec` 可作为宿主后台任务的超时参考（若家目录本身受 Git 管理，请将 `.review-board/` 加入忽略规则或设置环境变量 `REVIEW_BOARD_HOME` 指向工作树外路径）。

代码独立 CR 模式（对齐 Harness Loop）：

```bash
review-board open --code --base origin/main --head HEAD --id pr-42 --author-cli agy --author-model gemini-4-carbon-high
review-board dispatch pr-42
review-board collect pr-42
review-board check pr-42
review-board close pr-42   # 产出可直接贴入 PR 的 cr-summary.md（含 base_sha 与 reviewed_head_sha）

# 修复意见产生新提交后开启第 2 轮：省略 --base 与 --seats 即可自动沿用首轮锁定基准与必选席位，对最新完整全量 diff 复审
review-board open --code --id pr-42 --author-cli agy --author-model gemini-4-carbon-high
```

- **跨轮全量 diff 锁定与点名席位防踢出**：`code` 模式跨轮复审默认锁定首轮有效基准提交（防止 `--base` 误漂移为上一轮 `HEAD` 退化为局部增量评审；`git rebase` 换基后须显式传 `--base <新基准> --allow-base-change` 并重算连续干净轮）。显式 `--seats` 指定的评审席位会跨轮持久化锁定（`pinned_seats`），严禁因单轮配额受限在后续轮次踢出（仅支持保留原席位追加或用户更换阵容时显式传 `--allow-seat-drop`）。`--max-inline-bytes` 默认 `400000` 字节，`code` 模式超出上限默认报错阻断（可按提示调大 `--max-inline-bytes` 或显式传 `--allow-truncated`）。

## 让评审保留项目上下文

`open --with-context` 可让 Codex、Claude Code、agy 续写各自的指定会话。默认仍启动新会话。详见 [原会话续评配置与操作](SKILL.md#可选的原会话续评)。使用前请让目标会话空闲，确认评审内容可以写入该会话和已绑定的同步服务。

## 本地评审看板与人工把关模式（`--attended`）

默认无人值守（`auto`）与人工把关（`--attended`）共用同一个 `127.0.0.1` 本地回环评审看板（默认首选端口 `18420`，支持 `REVIEW_BOARD_WEB_PORT` 覆盖；根页面 `http://127.0.0.1:18420/board` 按主仓库聚合本机全部讨论区进度，单讨论区页 `/board/<id>` 内嵌返回总览链接与同仓方案/代码讨论区横向切换条；所有轮次结算空闲后自动退出，可通过 `review-board serve` 或 `review-board serve --board <id>` 按需恢复）：

- **无人值守（默认）**：`open` 返回只读 `board_url` 且不弹浏览器，作者无需额外提交分析或同步网页，随时打开链接即可按轮次查看评审进度、原始意见与最终裁决。
- **人工把关（`--attended`）**：用户明确要求介入每轮意见时启用。当轮只要存在意见（含仅 `minor`/`nit` 或超额建议），作者通过 `analyze` 提交核实依据、预填建议与快照片段存档后结束当前对话回合；用户在看板或聊天中调整确认并在原会话回复「继续」后，作者通过 `draft` 读取最新草稿、调用 `release` 冻结放行并落盘至唯一结算源 `verdict.md`，随后执行修改与 `check`/`close`（中途可通过 `review-board mode <id> --decision-mode auto` 保留已选决定并切换为无人值守）。

```bash
# 开启人工把关模式（自动打开本机看板页面）
review-board open docs/plans/input-validation.md --attended --author-cli claude --author-model claude-opus-5-5 --wakeup wait
review-board dispatch input-validation --wakeup wait
review-board collect input-validation

# 作者提交核实分析与预填建议后结束回合等待用户确认
review-board analyze input-validation --round 1 --file /tmp/analysis.json

# 用户在原会话回复「继续」后：读取最新草稿 -> 登记放行 -> 补齐 verdict.md 说明 -> 结算
review-board draft input-validation --round 1
review-board release input-validation --round 1 --draft-version 1 --analysis-version 1
review-board check input-validation
review-board close input-validation
```

## 测试与隐私自检

```bash
python3 -m unittest discover -s tests -t . -v
python3 scripts/board.py self-scan .
```

详细架构设计与 19 项验收标准见 [DESIGN.md](DESIGN.md)，Agent 调用规程见 [SKILL.md](SKILL.md)。
