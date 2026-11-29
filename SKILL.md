---
name: review-board
description: "跨 CLI 多厂商方案（plan）与代码（code）协作评审讨论区技能。当用户要求『开讨论区评审方案/代码』『多模型异构评审』『执行独立 CR』『用 review-board 派发或加入评审』『加入讨论区 <ID>』，或希望消除人工搬运多模型评审意见、自动汇聚唤醒并防死抠边界循环时使用。"
---

# review-board：跨 CLI 方案与代码协作评审讨论区

通过本地只读快照工作树、稳定意见编号、留痕裁决账本与后台进程栅栏回调，让不同厂商模型 CLI（`codex`、`agy`、`dsh`、`claude` 等）围绕同一份方案（`plan`）或代码变更（`code`）自动完成独立评审、唤醒回执与收敛判定，消除人工复制粘贴搬运。

完整架构与安全规范见同目录 [DESIGN.md](DESIGN.md)。

## CLI 入口定位

优先调用已安装到 `PATH` 的 `review-board`；若不在 `PATH` 中，直接调用本技能目录下的 `python3 <skill_dir>/scripts/board.py`（两者等价）：

```bash
RB_BIN="$(command -v review-board 2>/dev/null || echo "python3 $HOME/.agents/skills/review-board/scripts/board.py")"
```

> **出口校验前置说明**：默认席位要求存在住宅出口校验脚本（按 `REVIEW_BOARD_RWP_SCRIPT` → `~/.review-board/reviewers.json` 的 `rwp_script` → `~/.local/share/run-with-proxy/run-with-proxy.sh` 查找）；未配置时席位会安全阻断为 `blocked:egress`。

---

## 一、作者侧工作流（Agent A：手里有方案或代码）

### 1. 开启讨论区与快照（`open`）

**必须显式传入你当前会话的模型名 `--author-model <model>`**（用于推导作者厂商，确保 `code` 模式下准确判定跨厂商 `independent` 席位）：

- **评审方案文档（`plan` 模式）**：
  ```bash
  "$RB_BIN" open site/sessions/plans/2026-11-28-theme-switching.md \
    --author-cli claude \
    --author-model claude-opus-4-6 \
    --out-of-scope "IE/旧版 Safari;离线态"
  ```
  - 若工作区有尚未 commit 但方案依赖核对的源码改动，追加 `--snapshot worktree`。
  - 若你还打算去另一个交互窗口拉外部 Agent B 参会，追加 `--expect 1`。

- **评审代码变更（`code` 模式，对齐 Harness Loop 第 4 步）**：
  ```bash
  # 评审已提交的分支变更（默认 --snapshot commits，生成可用于 PR 的 cr-summary.md）
  "$RB_BIN" open --code --base origin/main --head HEAD \
    --id pr-88 \
    --author-cli agy \
    --author-model gemini-4-carbon-high

  # 评审尚未 commit 的本地改动（仅对本地工作区背书，不为 PR 提交背书）
  "$RB_BIN" open --code --snapshot worktree --base HEAD \
    --author-cli claude \
    --author-model claude-opus-4-6
  ```

`open` 会自动执行隐私扫描并输出 `board_id`、`request_md` 与 `snapshot_worktree`。若首次使用或需核对上下文，可先阅读 `request_md` 确认派发内容。

### 2. 后台派发并等待唤醒（`dispatch`）

将 `dispatch` **放入后台任务运行**（Claude Code 使用 `run_in_background: true`；Antigravity 设置 `WaitMsBeforeAsync` 后台化；Codex 会话传入 `--author-session <CODEX_THREAD_ID>` 由 `codex queue --resume` 自动唤醒）：

```bash
"$RB_BIN" dispatch <board_id_or_alias>
```

- 派发期间你可继续做其他不冲突的工作，或结束当前回合静待后台进程退出自动回调唤醒（等待期间 **0 Token 消耗**）。
- 默认并行拉起 `codex`（OpenAI）与 `agy`（Google Gemini）；若任一主席位触发限流或异常退出，自动补位拉起替补席 `dsh`（DeepSeek）。

### 3. 唤醒后汇总与逐条裁决（`collect` → 编辑 `verdict.md`）

被唤醒后执行：

```bash
"$RB_BIN" collect <board_id_or_alias>
```

1. 阅读输出的 `inbox.md`（已按 `blocker > major > minor > nit` 排序截断，并附稳定编号如 `r01-seat01-R1` 及疑似重复提示）。
2. 打开 `verdict.md`，对**每一条阻塞项或人工判断项**填写裁决并同步修改方案/代码：
   - `采纳`：已据此修改方案或代码，在 `说明` 中写明落点（章节或 `文件:行`）。
   - `驳回`：评审员误读了源码或前提不成立，在 `说明` 中给出可核对的 `文件:行` 证据。
   - `不触达`：**防死抠边界护栏**——针对低概率极端边界或过度设计，无需强改方案迎合，但 `理由类别` **必须三选一**：
     1. `无可达代码路径`
     2. `无设备环境可复现`
     3. `修复成本高于风险且风险已记录`
     并在 `说明` 写清依据。结算后自动冻结进 `deferred.md`（编号 `D1, D2...`），后续轮次禁止无新证据重提。
   - `重复 D<n>`：评审员换说法违规重提已冻结项且无新证据，填 `重复 D1` 即可免改放行。
   - 对 `需人工判断` 项：属于工程内可证伪问题填 `已裁决`/`采纳`/`驳回`；涉及真实产品取舍填 `升级站主` 并停下请用户拍板。

### 4. 校验与封轮结算（`check` → `close`）

```bash
"$RB_BIN" check <board_id_or_alias>
"$RB_BIN" close <board_id_or_alias>
```

- `check` 返回 `status = "converged"`（退出码 `0`）时，说明已满足法定票数且连续 `--require-clean` 轮无新增阻塞项，`close` 后本讨论区定稿完成（`code` 模式在讨论区根目录生成可直接贴入 PR 的 `cr-summary.md`）。
- 若本轮采纳修复了 `blocker`/`major`（或 `code` 模式产生了新 commit 改变了 `HEAD`），`close` 本轮后再次执行 `open` → `dispatch` 开启下一轮增量复审（默认最多 4 轮，到顶自动停止派发转人工决断）。

---

## 二、交互式评审侧工作流（Agent B：凭 ID 临时参会）

当用户在另一个 CLI 会话让你加入某个讨论区评审时：

### 1. 报名占席并领取凭据（`join`）

```bash
"$RB_BIN" join <board_id_or_alias> --as <你的标识> --model <你的当前模型>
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
   "$RB_BIN" submit --ticket "<ticket>" --file /tmp/rb-review.md
   ```

---

## 三、查看全局状态（`status`）

```bash
"$RB_BIN" status                  # 列出本机全部讨论区及收敛状态
"$RB_BIN" status <board_id>       # 查看单个讨论区与当前轮次席位详情
```
