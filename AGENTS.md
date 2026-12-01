# review-board

## Harness Loop

每个开发小步交付一个可独立验证的结果。执行顺序为 Issue → 短分支开发 → PR → 独立 CR → 自动合并 → 下一步。

1. **开 Issue（复杂任务先评方案）。** 创建或复用本步的 GitHub Issue，写明要解决的问题、预期结果和验收办法。多步或复杂改动在制定方案阶段用 `review-board`（`plan` 模式，排除同 CLI / 同厂商自审）完成跨厂商方案评审。一个小步对应一个 PR。
2. **从最新主线开发。** Fetch 后从 `origin/main` 建短分支，只提交本步涉及的文件。
3. **验证后提 PR。** 运行 `python3 -m unittest discover -s tests -t . -v` 与自检扫描，提交、推送并向 `main` 提 PR，正文用 `Closes #编号` 关联 Issue。
4. **等待 `Repo Guard` 代码审查。** 本仓库已启用 `Repo Guard`，PR 阶段直接等待并依据 GitHub `CI` 与 `Repo Guard` 结论处理，**禁止再额外启动 `review-board --code` 或其他外部 CLI 重复做代码审查**；若 `Repo Guard` 因瞬时网络故障失败则执行 `gh run rerun <run_id> --failed` 重试。
5. **在原 PR 修正。** 修复成立的问题，对其他意见给出可核对依据；HEAD 变化后等待 `CI` 与 `Repo Guard` 复审。
6. **每步通过后自动合并。** 核对最新 HEAD 的 `CI` 与 `Repo Guard` 均明确通过后，执行 `gh pr merge "$pr_number" --squash --match-head-commit "$reviewed_sha"` 合入 `main`。
7. **回读后开始下一步。** 确认 PR 状态为 `MERGED`、合并提交进入 `origin/main`、关联 Issue 已关闭。

## 安全与隐私红线

- 严禁在仓库代码、测试夹具或文档中硬编码任何真实住宅出口 IP、服务器主机地址、邮箱、API Key 或本地密钥明文。
- 所有改动保持零第三方 Python 依赖（仅使用 Python 3.10+ 标准库），单文件控制在合理规模（< 1000 行）。
