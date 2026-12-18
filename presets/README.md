# 可选配置预设（`presets/`）

`review-board` 公共默认配置（[`../assets/reviewers.default.json`](../assets/reviewers.default.json)）将顶层 `default_egress` 设为 `"none"`，无需外部出口校验脚本即可直接调用本机已登录的异构评审 CLI。

本目录存放可审计、不含任何私有路径或凭据的可选策略预设。真实代理包装脚本、节点信息、令牌与私有席位定义始终保存在仓外状态目录（默认 `~/.review-board/`，可通过 `REVIEW_BOARD_HOME` 指定）。

---

## `residential-egress`：住宅出口前置校验预设

启用 [`residential-egress.json`](residential-egress.json) 后，顶层 `default_egress` 设为 `"run_with_proxy"`：
- 未显式指定席位级 `egress` 的席位（如内置 `codex`、`claude`、`agy`、`dsh` 及自定义扩展席位）在派发前均强制经过住宅出口校验包装器；
- 显式声明 `"egress": "none"` 的席位（如内置 macOS Seatbelt 直连席位 `mcode`，或用户在 `reviewers.json` 中单独设为 `"none"` 的席位）保持直连并按规则处理环境变量。

### 1. 激活方式

仅写入/合并状态目录下的 `reviewers.json`（不改动任何技能软链接）：

```bash
python3 scripts/apply_preset.py residential-egress
```

或在执行上游仓库安装脚本时一并启用：

```bash
./install.sh --preset residential-egress
```

激活工具的行为约束：
- 仅向 `${REVIEW_BOARD_HOME:-$HOME/.review-board}/reviewers.json` 补齐缺失的顶层 `"default_egress": "run_with_proxy"`，完整保留用户原有的 `rwp_script`、候选名册与单席位覆写（例如 `seats.dsh.egress = "none"`）。
- 若原文件已显式声明相反的 `"default_egress": "none"`，工具会报告冲突并以非零状态退出，不会覆盖用户配置。
- 首次修改已有 `reviewers.json` 前会在同一私有状态目录下生成权限为 `0600` 的备份文件 `reviewers.json.pre-preset.bak`（重复运行幂等，不重复覆盖备份）。

### 2. 包装脚本查找顺序与歧义防护

当席位生效策略为 `"run_with_proxy"` 时，派发阶段按以下优先级查找校验脚本：

1. 环境变量 `REVIEW_BOARD_RWP_SCRIPT`
2. `~/.review-board/reviewers.json` 中该席位的 `seats.<key>.rwp_script`
3. `~/.review-board/reviewers.json` 顶层的 `rwp_script`
4. 默认约定路径 `~/.local/share/run-with-proxy/run-with-proxy.sh`

**防静默直连约束**：
- 若环境变量 `REVIEW_BOARD_RWP_SCRIPT` 非空，或配置文件提供了顶层 / 入选席位级 `rwp_script`，但本轮入选席位既未声明席位 `egress` 也未声明顶层 `default_egress`，`open`（及显式覆盖配置的 `dispatch`）会直接报错阻断，提示显式指定 `"default_egress": "run_with_proxy"` 或 `"none"`。若未配置上述字段且未声明 `default_egress`、仅在默认约定路径 `~/.local/share/run-with-proxy/run-with-proxy.sh` 存在脚本文件，本轮仍按公共默认 `"none"` 直连，并在 `open`（及显式覆盖配置的 `dispatch`）阶段向 `stderr` 输出提示，引导需校验出口的环境执行 `apply_preset.py residential-egress`（或显式写入 `"default_egress": "none"` 确认直连）。
- 要求 `"run_with_proxy"` 的席位在找不到脚本或包装器前置校验以非零退出码拒绝启动时，真实评审 CLI 进程不会启动，席位直接记为 `blocked:egress`；若包装器执行完毕并以退出码 `0` 返回，但仓外出口日志缺失住宅校验通过横幅（`✓ 住宅代理出口校验通过`），收割阶段同样 fail-closed 拒收输出并记为 `blocked:egress`（不计入有效票数），绝不回退为直连。

### 3. 包装器透传协议契约

`review-board` 使用 `/bin/bash --noprofile --norc` 加载校验脚本并通过四路文件描述符分流启动评审 CLI：

```bash
/bin/bash --noprofile --norc -c '
  source <run-with-proxy.sh>
  run_with_proxy /bin/bash -c "exec \"\$@\" >&3 2>&4 3>&- 4>&-" _ <真 CLI> <参数…>
' 3><staged_stdout.part> 4><staged_stderr.log> \
  >~/.review-board/egress/<board_id>/round-NN/seat-NN.log 2>&1
```

- `fd 3`：评审 CLI 的标准输出（结构化 JSON 或契约 Markdown）；
- `fd 4`：评审 CLI 的标准错误流；
- `fd 1` + `fd 2`：包装器自身输出与校验横幅/失败诊断，独立写入仓外 `~/.review-board/egress/`，不进入讨论区目录；
- 启动前自动从子进程环境剥离 `BASH_ENV`、`ENV`、`BASH_FUNC_*`、作者会话变量与继承的 `RUN_WITH_PROXY_BACKEND`，由包装器根据真实 CLI 命令自主识别目标后端。

### 4. 手动配置与回退

手动在 `~/.review-board/reviewers.json` 中配置示例（文件权限建议设为 `0600`）：

```json
{
  "default_egress": "run_with_proxy",
  "rwp_script": "/path/to/run-with-proxy.sh",
  "seats": {
    "dsh": {
      "egress": "none"
    }
  }
}
```

如需回退至直连默认模式：
1. 若存在备份 `~/.review-board/reviewers.json.pre-preset.bak`，核对无后续手改冲突后恢复备份或将顶层 `"default_egress"` 改为 `"none"`（若不再使用包装脚本，同步移除 `rwp_script` 与环境变量 `REVIEW_BOARD_RWP_SCRIPT`）；
2. 已开启的在途轮次会继续沿用 `open` 时冻结的轮次配置快照，新策略从下一轮 `open`（或显式传入 `--reviewers-config`）起生效。
