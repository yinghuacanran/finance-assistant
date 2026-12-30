from __future__ import annotations

import argparse
from datetime import date, datetime
from pathlib import Path
from typing import List

from .categorizer import Categorizer
from .config import AppConfig, load_config
from .db import FinanceDB
from .dedup import run_dedup_and_reconcile
from .fx import FxConverter
from .notifier import send_notification
from .parsers import parse_bill_file
from .reporter import (
    build_dashboard_url,
    build_summary,
    render_brief_notification,
    render_markdown_report,
)
from .server import create_server


def import_path(cfg: AppConfig, target: Path, source_hint: str = "auto") -> dict:
    db = FinanceDB(cfg.db_path)
    fx = FxConverter(cfg.fx)
    categorizer = Categorizer(cfg.categories_path)

    files: List[Path] = []
    if target.is_dir():
        for ext in ("*.csv", "*.xlsx", "*.xlsm", "*.pdf"):
            files.extend(sorted(target.glob(ext)))
    elif target.is_file():
        files = [target]
    else:
        db.close()
        raise FileNotFoundError(f"导入路径不存在: {target}")

    total_parsed = 0
    total_inserted = 0
    total_skipped = 0

    for f in files:
        parser_type, txs = parse_bill_file(f, cfg.accounts, source_hint=source_hint)
        ins = 0
        skp = 0
        for tx in txs:
            fx.enrich(tx)
            categorizer.classify(tx)
            _, ok = db.insert_transaction(tx)
            if ok:
                ins += 1
            else:
                skp += 1
        db.log_import(f.name, parser_type, len(txs), ins, skp)
        total_parsed += len(txs)
        total_inserted += ins
        total_skipped += skp
        print(f"[导入] {f.name} ({parser_type}): 解析 {len(txs)} 笔，新增 {ins} 笔，跳过重复 {skp} 笔")

    dedup_res = run_dedup_and_reconcile(db, cfg.accounts)
    db.close()
    print(
        f"[去重校准] 跨渠道合并 {dedup_res.merged_cross_channel} 笔，"
        f"官方账单校准实时通知 {dedup_res.reconciled_notifications} 笔，"
        f"全额退款抵消 {dedup_res.refund_offset_records} 条"
    )
    return {
        "files": len(files),
        "parsed": total_parsed,
        "inserted": total_inserted,
        "skipped": total_skipped,
        "merged_cross_channel": dedup_res.merged_cross_channel,
        "reconciled_notifications": dedup_res.reconciled_notifications,
        "refund_offset_pairs": dedup_res.refund_offset_pairs,
        "refund_offset_records": dedup_res.refund_offset_records,
    }


def _parse_date(date_str: str | None) -> date:
    if not date_str:
        return date.today()
    return datetime.strptime(date_str, "%Y-%m-%d").date()


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="finance-assistant", description="个人财务管理助手 CLI")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径（默认 config.yaml）")

    sub = parser.add_subparsers(dest="command", required=True)

    p_imp = sub.add_parser("import", help="导入账单文件或目录（支持微信/支付宝/招行储蓄卡/招行信用卡）")
    p_imp.add_argument("path", help="账单文件或目录路径")
    p_imp.add_argument(
        "--source",
        default="auto",
        choices=["auto", "wechat", "alipay", "cmb_debit", "cmb_credit"],
        help="手动指定账单来源（默认 auto 自动识别）",
    )

    p_rep = sub.add_parser("report", help="生成日/周/月账单报告")
    p_rep.add_argument("--period", required=True, choices=["daily", "weekly", "monthly"])
    p_rep.add_argument("--date", default=None, help="基准日期 YYYY-MM-DD（默认今天）")
    p_rep.add_argument("--save", default=None, help="可选：将 Markdown 报告保存到指定文件")

    p_not = sub.add_parser("notify", help="生成并推送日/周/月账单报告")
    p_not.add_argument("--period", required=True, choices=["daily", "weekly", "monthly"])
    p_not.add_argument("--date", default=None, help="基准日期 YYYY-MM-DD（默认今天）")
    p_not.add_argument("--dry-run", action="store_true", help="仅本地预览推送内容，不发网络请求")

    p_srv = sub.add_parser("serve", help="启动 Android MacroDroid 实时通知接收 Webhook 服务")
    p_srv.add_argument("--host", default=None, help="监听地址（覆盖 config.yaml）")
    p_srv.add_argument("--port", type=int, default=None, help="监听端口（覆盖 config.yaml）")

    p_sync = sub.add_parser("sync-mail", help="从 IMAP 邮箱同步招行电子账单")
    p_sync.add_argument("--days", type=int, default=45, help="回溯扫描天数（默认 45）")

    p_daemon = sub.add_parser("daemon", help="启动全自动常驻服务（Webhook + 定时推送 + 邮箱轮询）")
    p_daemon.add_argument("--dry-run", action="store_true", help="定时推送仅预览不实际发送")

    p_demo = sub.add_parser("init-demo", help="导入 sample_data/ 示例账单并预览月度报告")
    p_demo.add_argument("--date", default="2026-12-29", help="示例报告日期（默认 2026-12-29）")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    if args.command == "import":
        import_path(cfg, Path(args.path), source_hint=args.source)
        return 0

    if args.command == "report":
        db = FinanceDB(cfg.db_path)
        summary = build_summary(db, args.period, _parse_date(args.date))
        db.close()
        md = render_markdown_report(summary)
        print(md)
        if args.save:
            out = Path(args.save)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(md, encoding="utf-8")
            print(f"\n[已保存报告] {out.resolve()}")
        return 0

    if args.command == "notify":
        ref_date = _parse_date(args.date)
        db = FinanceDB(cfg.db_path)
        summary = build_summary(db, args.period, ref_date)
        db.close()
        dash_url = build_dashboard_url(cfg.server.public_url, args.period, ref_date, cfg.server.dashboard_token)
        md = (
            render_brief_notification(summary, dash_url)
            if cfg.notify.brief_push
            else render_markdown_report(summary, dash_url)
        )
        _, msg = send_notification(cfg.notify, summary.title, md, dry_run=args.dry_run)
        print(msg)
        if args.dry_run:
            print("\n" + md)
        return 0

    if args.command == "serve":
        srv = create_server(cfg, host=args.host, port=args.port)
        host, port = srv.server_address
        print(f"[财务看板网站] http://{host}:{port}/")
        print(f"[Android Webhook] http://{host}:{port}/api/ingest/notification")
        print("按 Ctrl+C 停止服务。")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
            srv.finance_db.close()  # type: ignore[attr-defined]
        return 0

    if args.command == "sync-mail":
        from .imap_sync import sync_cmb_emails_detailed

        res = sync_cmb_emails_detailed(cfg, days=args.days, only_unseen_keys=False)
        print(res.message)
        return 0

    if args.command == "daemon":
        from .daemon import run_daemon

        run_daemon(cfg, dry_run=args.dry_run)
        return 0

    if args.command == "init-demo":
        sample_dir = cfg.base_dir / "sample_data"
        import_path(cfg, sample_dir)
        db = FinanceDB(cfg.db_path)
        summary = build_summary(db, "monthly", _parse_date(args.date))
        db.close()
        print("\n" + render_markdown_report(summary))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
