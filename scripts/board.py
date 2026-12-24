#!/usr/bin/env python3
"""review-board CLI entrypoint (v3.2 spec, Python 3.10+ stdlib only)."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from rb_lib.cmd_attended import cmd_analyze, cmd_draft, cmd_mode, cmd_release  # noqa: E402
from rb_lib.cmd_round import cmd_dispatch, cmd_join, cmd_open, cmd_submit  # noqa: E402
from rb_lib.cmd_settle import cmd_check, cmd_close, cmd_collect, cmd_self_scan, cmd_status  # noqa: E402
from rb_lib.snapshots import DEFAULT_MAX_INLINE_BYTES  # noqa: E402
from rb_lib.web_server import cmd_serve  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="review-board", description="Cross-CLI multi-agent plan & code review board")
    sub = p.add_subparsers(dest="subcommand", required=True)

    p_open = sub.add_parser("open", help="创建或开启新一轮讨论区与只读快照")
    p_open.add_argument("targets", nargs="*", help="plan 模式的方案 md 文档路径")
    p_open.add_argument("--code", action="store_true", help="开启 code (diff) 评审模式")
    p_open.add_argument("--base", default=None, help="code 模式的基准分支/提交 (首轮默认 origin/main；跨轮省略则自动沿用首轮锁定基准)")
    p_open.add_argument("--head", default="HEAD", help="code 模式的目标提交 (默认 HEAD)")
    p_open.add_argument("--allow-base-change", action="store_true",
                        help="code 模式跨轮复审时显式确认更新锁定基准 (如 rebase 后切换新 base，生效后重置连续 clean 计数)")
    p_open.add_argument("--allow-truncated", action="store_true",
                        help="code 模式允许内联 diff 超出 --max-inline-bytes 时以截断模式开启 (截断席位不计入 code 模式独立法定票)")
    p_open.add_argument("--allow-seat-drop", action="store_true",
                        help="跨轮复审时显式确认允许移除已锁定的必选评审席位 (仅当用户主动更换评审阵容时使用；严禁因单轮配额受限踢出席位)")
    p_open.add_argument("--snapshot", choices=["docs", "commits", "worktree"], help="显式指定快照类型")
    p_open.add_argument("--allow-dirty", action="store_true", help="工作区 dirty 时仍确认使用 commits 快照")
    p_open.add_argument("--id", help="显式指定人类可读讨论区别名")
    p_open.add_argument("--out-of-scope", action="append", help="事前声明越界范围（分号分隔或多次传入）")
    p_open.add_argument("--seats", help="逗号分隔的自动派发席位（默认从 candidate_seats 自动选出与作者异构的席位）")
    p_open.add_argument("--with-context", action="store_true", help="按本机 contexts.json 续写指定原会话（每轮显式开启，不替补、不自动重试）")
    p_open.add_argument("--no-fallback", action="store_true", help="禁用限流/失败时的自动替补席位")
    p_open.add_argument("--reviewers-config", help="自定义 reviewers.json 配置文件路径")
    p_open.add_argument("--expect", type=int, default=0, help="预留外部交互式 join 席位数量")
    p_open.add_argument("--join-grace", type=float, default=None, help="派发后至少等待秒数才允许封轮（默认 0）")
    p_open.add_argument("--timeout", type=int, default=None, help="整轮硬上限秒数（默认按最慢主席位时限 + 首个替补时限 + 60s 自动推导）")
    p_open.add_argument("--require-clean", type=int, default=None, help="收敛所需连续 clean 轮数（默认 1）")
    p_open.add_argument("--max-rounds", type=int, default=None, help="最大自动轮次上限（默认 4）")
    p_open.add_argument("--force-extra-round", action="store_true", help="达轮次上限后经人工确认继续开启新一轮")
    p_open.add_argument("--author-cli", help="作者会话 CLI 标识 (claude|codex|agy)")
    p_open.add_argument("--author-model", help="作者会话生效模型（用于推导厂商独立性）")
    p_open.add_argument("--decision-mode", choices=("auto", "attended", "human"),
                        help="决策模式：无人值守自动推进 (auto) 或人工把关 (attended，兼容别名 human；复审跨轮沿用)")
    p_open.add_argument("--attended", action="store_true", help="启用人工把关模式（等价于 --decision-mode attended）")
    p_open.add_argument("--no-browser", action="store_true", help="人工把关模式下不自动调用系统浏览器打开看板")
    p_open.add_argument("--gate-token", help="无原生会话宿主下跨轮切换回自动模式时携带的上一轮作者标识")
    p_open.add_argument("--wakeup", choices=("queue", "wait"), default="queue",
                        help="Codex 封轮通知：主动等待用 wait，后台唤醒用 queue（默认）")
    p_open.add_argument("--author-session", help="作者原生会话 ID（用于 codex queue 唤醒与消费回执）")
    p_open.add_argument("--skip-scan", action="store_true", help="跳过隐私扫描拦截（记入 round.json）")
    p_open.add_argument("--i-know", action="store_true", help="code 模式配合 --skip-scan 的二次确认")
    p_open.add_argument("--max-inline-bytes", type=int, default=DEFAULT_MAX_INLINE_BYTES,
                        help=f"内联进 request.md 的最大字节数 (默认 {DEFAULT_MAX_INLINE_BYTES})")
    p_open.add_argument("--probe-instruction", help="附加到 request.md 末尾的验证指令")
    p_open.add_argument("--cwd", help="指定仓库工作目录")
    p_open.set_defaults(func=cmd_open)

    p_disp = sub.add_parser("dispatch", help="并行启动无头评审席位并阻塞轮询至封轮或超时")
    p_disp.add_argument("board", help="board_id 或别名")
    p_disp.add_argument("--round", type=int, help="指定轮次（默认当前轮）")
    p_disp.add_argument("--timeout", type=int, help="覆盖本轮整轮硬上限秒数（从首次派发起算）")
    p_disp.add_argument("--poll-interval", type=float, default=1.0, help="名册轮询间隔秒数（默认 1.0）")
    p_disp.add_argument("--retry-failed", action="store_true", help="重试之前失败或超时的无头席位")
    p_disp.add_argument("--reviewers-config", help="覆盖 reviewers.json 路径")
    p_disp.add_argument("--wakeup", choices=("queue", "wait"),
                        help="覆盖本轮通知方式。指定 --round 和 --wakeup queue 可在后台等待接管派发")
    p_disp.set_defaults(func=cmd_dispatch)

    p_join = sub.add_parser("join", help="交互式评审 Agent 报名占席并获取提交凭据")
    p_join.add_argument("board", nargs="?", default="", help="board_id 或别名（凭 --ticket 重入时可省略）")
    p_join.add_argument("--as", dest="as_name", default="reviewer", help="席位显示名称（不作文件名）")
    p_join.add_argument("--model", help="当前评审会话生效模型（用于跨厂商独立性判定）")
    p_join.add_argument("--round", type=int, help="指定轮次")
    p_join.add_argument("--repo", help="同名别名消歧时的目标仓库路径")
    p_join.add_argument("--ticket", help="已有提交凭据重入查询")
    p_join.set_defaults(func=cmd_join)

    p_sub = sub.add_parser("submit", help="交互式评审 Agent 凭 ticket 校验契约并原子提交报告")
    p_sub.add_argument("--ticket", required=True, help="join 返回的提交凭据")
    p_sub.add_argument("--file", help="评审 Markdown 文件路径（省略则从 stdin 读取）")
    p_sub.add_argument("--replace", action="store_true", help="显式覆盖该席位已提交的报告")
    p_sub.set_defaults(func=cmd_submit)

    p_col = sub.add_parser("collect", help="汇总解析本轮评审，生成稳定 ID 的 inbox.md 与幂等 verdict.md")
    p_col.add_argument("board", help="board_id 或别名")
    p_col.add_argument("--round", type=int, help="指定轮次")
    p_col.add_argument("--author-cli", help="当前消费作者 CLI")
    p_col.add_argument("--author-session", help="当前消费作者原生会话 ID")
    p_col.add_argument("--if-generation", type=int, help="与 --round 一起使用，仅消费本轮指定封轮代次的有效通知")
    p_col.set_defaults(func=cmd_collect)

    p_an = sub.add_parser("analyze", help="提交作者对本轮意见的核实分析、同根因分组及快照代码引用")
    p_an.add_argument("board", help="board_id 或别名")
    p_an.add_argument("--round", type=int, help="指定轮次（默认当前轮）")
    p_an.add_argument("--file", help="分析 JSON 文件路径（省略则从 stdin 读取）")
    p_an.add_argument("--author-cli", help="当前作者 CLI")
    p_an.add_argument("--author-session", help="当前作者原生会话 ID")
    p_an.add_argument("--gate-token", help="无原生会话宿主下的本轮作者标识")
    p_an.set_defaults(func=cmd_analyze)

    p_dr = sub.add_parser("draft", help="读取或更新本轮人工把关共享决策草稿")
    p_dr.add_argument("board", help="board_id 或别名")
    p_dr.add_argument("--round", type=int, help="指定轮次（默认当前轮）")
    p_dr.add_argument("--set", dest="set_choices", action="append", help="按 <item_id>=<决定> 设置选择（可多次传入）")
    p_dr.add_argument("--reason-category", dest="reason_categories", action="append",
                      help="按 <item_id>=<理由类别> 设置不触达分类（可多次传入）")
    p_dr.add_argument("--note", dest="notes", action="append", help="按 <item_id>=<备注> 设置用户备注（可多次传入）")
    p_dr.add_argument("--bulk-accept", action="store_true", help="将其余未显式选择的项目批量采用预填建议")
    p_dr.add_argument("--expected-version", type=int, help="乐观并发校验的预期草稿版本号")
    p_dr.add_argument("--author-cli", help="当前作者 CLI")
    p_dr.add_argument("--author-session", help="当前作者原生会话 ID")
    p_dr.add_argument("--gate-token", help="无原生会话宿主下的本轮作者标识")
    p_dr.set_defaults(func=cmd_draft)

    p_rel = sub.add_parser("release", help="校验用户已确认的草稿版本、冻结选择并登记本轮人工放行")
    p_rel.add_argument("board", help="board_id 或别名")
    p_rel.add_argument("--round", type=int, required=True, help="显式指定放行轮次")
    p_rel.add_argument("--draft-version", type=int, required=True, help="作者刚读取的草稿版本号")
    p_rel.add_argument("--analysis-version", type=int, help="作者刚读取的分析版本号")
    p_rel.add_argument("--report-digest", help="作者刚读取的本轮报告摘要（可选二次校验）")
    p_rel.add_argument("--author-cli", help="当前作者 CLI")
    p_rel.add_argument("--author-session", help="当前作者原生会话 ID")
    p_rel.add_argument("--gate-token", help="无原生会话宿主下的本轮作者标识")
    p_rel.set_defaults(func=cmd_release)

    p_mode = sub.add_parser("mode", help="在人工把关 (attended) 与无人值守 (auto) 之间切换讨论区模式")
    p_mode.add_argument("board", help="board_id 或别名")
    mode_grp = p_mode.add_mutually_exclusive_group(required=True)
    mode_grp.add_argument("--decision-mode", choices=("auto", "attended", "human"), help="目标决策模式")
    mode_grp.add_argument("--attended", action="store_true", help="切换为人工把关模式")
    p_mode.add_argument("--author-cli", help="当前作者 CLI")
    p_mode.add_argument("--author-session", help="当前作者原生会话 ID")
    p_mode.add_argument("--gate-token", help="无原生会话宿主下的本轮作者标识")
    p_mode.set_defaults(func=cmd_mode)

    p_chk = sub.add_parser("check", help="校验阻塞项裁决完整性、法定票数与收敛状态")
    p_chk.add_argument("board", help="board_id 或别名")
    p_chk.add_argument("--round", type=int, help="指定轮次")
    p_chk.set_defaults(func=cmd_check)

    p_cls = sub.add_parser("close", help="幂等结算本轮账本、清理快照 worktree 并产出 cr-summary.md")
    p_cls.add_argument("board", help="board_id 或别名")
    p_cls.add_argument("--round", type=int, help="指定轮次")
    p_cls.set_defaults(func=cmd_close)

    p_st = sub.add_parser("status", help="查看单个或全部讨论区进度")
    p_st.add_argument("board", nargs="?", help="board_id 或别名（省略则列出全部注册讨论区）")
    p_st.add_argument("--round", type=int, help="指定轮次")
    p_st.set_defaults(func=cmd_status)

    p_srv = sub.add_parser("serve", help="启动、复用或停止本机回环评审看板服务")
    p_srv.add_argument("--board", help="按 board_id 或别名返回对应讨论区看板链接")
    p_srv.add_argument("--stop", action="store_true", help="停止当前状态目录下的本地看板服务")
    p_srv.add_argument("--daemon-run", action="store_true", help=argparse.SUPPRESS)
    p_srv.add_argument("--preferred-port", type=int, default=0, help=argparse.SUPPRESS)
    p_srv.add_argument("--idle-timeout", type=float, default=None, help=argparse.SUPPRESS)
    p_srv.add_argument("--ready-file", help=argparse.SUPPRESS)
    p_srv.set_defaults(func=cmd_serve)

    p_scan = sub.add_parser("self-scan", help="对仓库自身文件运行隐私扫描（CI 门禁）")
    p_scan.add_argument("path", nargs="?", default=".", help="扫描目录路径")
    p_scan.set_defaults(func=cmd_self_scan)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
