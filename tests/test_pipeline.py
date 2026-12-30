from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from finance_assistant.bot_commands import handle_bot_command  # noqa: E402
from finance_assistant.categorizer import Categorizer  # noqa: E402
from finance_assistant.cli import import_path  # noqa: E402
from finance_assistant.config import (  # noqa: E402
    AccountsConfig,
    AppConfig,
    FxConfig,
    ImapConfig,
    NotifyConfig,
    QQOneBotConfig,
    ScheduleConfig,
    ServerConfig,
    WeComConfig,
)
from finance_assistant.daemon import check_and_run_scheduled_tasks  # noqa: E402
from finance_assistant.db import FinanceDB  # noqa: E402
from finance_assistant.fx import FxConverter  # noqa: E402
from finance_assistant.models import AccountType, DedupStatus  # noqa: E402
from finance_assistant.notifier import send_notification  # noqa: E402
from finance_assistant.reporter import (  # noqa: E402
    build_dashboard_url,
    build_summary,
    render_brief_notification,
    render_markdown_report,
)
from finance_assistant.server import create_server, process_notification_payload  # noqa: E402


class TestFinancePipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test_finance.db"
        self.cfg = AppConfig(
            base_dir=PROJECT_ROOT,
            db_path=self.db_path,
            categories_path=PROJECT_ROOT / "rules" / "categories.yaml",
            accounts=AccountsConfig(
                cmb_debit_last4="1234",
                cmb_unionpay_last4="6688",
                cmb_visa_last4="8899",
            ),
            fx=FxConfig(
                enable_online_lookup=False,
                fallback_rates_to_cny={"CNY": 1.0, "USD": 7.25, "JPY": 0.048},
            ),
            wecom=WeComConfig(webhook_url=""),
            notify=NotifyConfig(
                channel="qq_onebot",
                brief_push=True,
                qq_onebot=QQOneBotConfig(access_token="onebot-tok", target_id="1000000001"),
                wecom=WeComConfig(webhook_url=""),
            ),
            server=ServerConfig(
                host="127.0.0.1",
                port=0,
                ingest_token="secret-token",
                public_url="http://203.0.113.1:8765",
                dashboard_token="dash-secret-999",
                share_bind_host="127.0.0.1",
                share_port=0,
                share_public_url="http://127.0.0.1:0",
            ),
            imap=ImapConfig(enabled=False),
            schedule=ScheduleConfig(),
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_five_channel_import_dedup_fx_and_reports(self) -> None:
        # 1. 导入 5 渠道示例账单（微信、支付宝、招行储蓄卡、招行银联、招行 Visa）
        res = import_path(self.cfg, PROJECT_ROOT / "sample_data")
        self.assertEqual(res["files"], 4)
        self.assertEqual(res["inserted"], 18)
        # 4 笔跨渠道重复扣款全部合并：
        # 微信+招行银联(6688) 48.50、微信+招行储蓄卡(1234) 126.80
        # 支付宝+招行银联(6688) 38.50、支付宝+招行储蓄卡(1234) 299.00
        self.assertEqual(res["merged_cross_channel"], 4)

        # 2. 幂等验证：重复导入不新增记录
        res2 = import_path(self.cfg, PROJECT_ROOT / "sample_data")
        self.assertEqual(res2["inserted"], 0)

        db = FinanceDB(self.db_path)
        try:
            monthly = build_summary(db, "monthly", date(2026, 12, 29))
            self.assertAlmostEqual(monthly.total_expense, 1426.80, places=2)
            self.assertAlmostEqual(monthly.total_income, 18588.00, places=2)
            self.assertEqual(len(monthly.fx_transactions), 2)
            self.assertEqual(len(monthly.internal_transfers), 2)
            self.assertEqual(monthly.dedup_merged_count, 4)

            daily = build_summary(db, "daily", date(2026, 12, 29))
            self.assertAlmostEqual(daily.total_expense, 708.00, places=2)

            weekly = build_summary(db, "weekly", date(2026, 12, 29))
            self.assertAlmostEqual(weekly.total_expense, 827.00, places=2)

            md = render_markdown_report(monthly)
            self.assertIn("支付宝", md)
            self.assertIn("微信支付", md)
            self.assertIn("USD 20.00", md)
            self.assertIn("JPY 3,200.00", md)

            ok, msg = send_notification(self.cfg.notify, monthly.title, md, dry_run=True)
            self.assertTrue(ok)
            self.assertIn("DRY-RUN", msg)
        finally:
            db.close()

    def test_macrodroid_alipay_realtime_dedup_and_visa_reconciliation(self) -> None:
        db = FinanceDB(self.db_path)
        fx = FxConverter(self.cfg.fx)
        cat = Categorizer(self.cfg.categories_path)
        try:
            # 场景 A: MacroDroid 实时先后收到支付宝通知（无银行卡号）+ 招行信用卡扣款短信
            code1, r1 = process_notification_payload(
                {
                    "app": "com.eg.android.AlipayGphone",
                    "title": "支付宝通知",
                    "text": "你已成功付款38.50元，收款方：美团外卖",
                    "timestamp": "2026-12-28 12:30:22",
                },
                self.cfg,
                db,
                fx,
                cat,
            )
            self.assertEqual(code1, 200)
            self.assertEqual(r1["account"], "alipay")
            self.assertEqual(r1["category"], "餐饮美食")

            code2, r2 = process_notification_payload(
                {
                    "app": "com.android.mms",
                    "title": "招商银行",
                    "text": "您尾号6688的招行信用卡于12月28日消费人民币38.50元，商户支付宝-美团外卖",
                    "timestamp": "2026-12-28 12:30:26",
                },
                self.cfg,
                db,
                fx,
                cat,
            )
            self.assertEqual(code2, 200)
            self.assertEqual(r2["dedup_merged"], 1)

            # 场景 B: MacroDroid 收到招行 Visa 外币消费实时通知（估算汇率 7.25 -> 145.00 CNY）
            code3, r3 = process_notification_payload(
                {
                    "app": "cmb.pb",
                    "title": "掌上生活",
                    "text": "您尾号8899的招行信用卡消费USD 20.00，商户OPENAI *CHATGPT",
                    "timestamp": "2026-12-18 10:00:00",
                },
                self.cfg,
                db,
                fx,
                cat,
            )
            self.assertEqual(code3, 200)
            self.assertEqual(r3["account"], "cmb_visa")
            self.assertTrue(r3["fx_is_estimated"])
            self.assertAlmostEqual(r3["amount_cny"], 145.00, places=2)
        finally:
            db.close()

        # 月末导入招行官方信用卡账单（实际入账 145.60 CNY），自动校准之前的估算通知
        imp = import_path(self.cfg, PROJECT_ROOT / "sample_data" / "cmb_credit_202612.csv")
        self.assertGreaterEqual(imp["reconciled_notifications"], 1)

        db = FinanceDB(self.db_path)
        try:
            active_visa = [
                t
                for t in db.list_transactions(only_active=True)
                if t.account == AccountType.CMB_VISA and t.original_currency == "USD"
            ]
            self.assertEqual(len(active_visa), 1)
            self.assertAlmostEqual(active_visa[0].amount_cny, 145.60, places=2)
            self.assertFalse(active_visa[0].fx_is_estimated)
        finally:
            db.close()

    def test_full_refunds_hidden_from_bill_and_partial_refund_preserved(self) -> None:
        db = FinanceDB(self.db_path)
        fx = FxConverter(self.cfg.fx)
        cat = Categorizer(self.cfg.categories_path)
        try:
            # 1. 微信转账全额退款：向李四转账 200 元，次日对方退还 200 元 -> 两笔均不体现在账单中
            process_notification_payload(
                {
                    "app": "com.tencent.mm",
                    "title": "微信支付",
                    "text": "向李四付款200.00元（转账）",
                    "timestamp": "2026-12-28 10:00:00",
                },
                self.cfg,
                db,
                fx,
                cat,
            )
            _, ref_wx = process_notification_payload(
                {
                    "app": "com.tencent.mm",
                    "title": "微信支付",
                    "text": "微信转账退款到账200.00元，李四已退还",
                    "timestamp": "2026-12-29 10:05:00",
                },
                self.cfg,
                db,
                fx,
                cat,
            )
            self.assertEqual(ref_wx["refund_offset"], 2)

            # 2. 其他应用（支付宝-淘宝）全额退款：付款 159.00 元，随后全额退款 159.00 元 -> 两笔均不体现在账单中
            process_notification_payload(
                {
                    "app": "com.eg.android.AlipayGphone",
                    "title": "支付宝",
                    "text": "你已成功付款159.00元，收款方：淘宝旗舰店",
                    "timestamp": "2026-12-29 11:00:00",
                },
                self.cfg,
                db,
                fx,
                cat,
            )
            _, ref_zfb = process_notification_payload(
                {
                    "app": "com.eg.android.AlipayGphone",
                    "title": "支付宝",
                    "text": "淘宝旗舰店退款到账159.00元",
                    "timestamp": "2026-12-29 14:00:00",
                },
                self.cfg,
                db,
                fx,
                cat,
            )
            self.assertEqual(ref_zfb["refund_offset"], 2)

            # 3. 正常消费 50.00 元 + 部分退款 20.00 元 -> 金额不等，保留在账单中（不被误抵消）
            process_notification_payload(
                {
                    "app": "com.eg.android.AlipayGphone",
                    "title": "支付宝",
                    "text": "你已成功付款50.00元，收款方：盒马鲜生",
                    "timestamp": "2026-12-29 15:00:00",
                },
                self.cfg,
                db,
                fx,
                cat,
            )
            process_notification_payload(
                {
                    "app": "com.eg.android.AlipayGphone",
                    "title": "支付宝",
                    "text": "盒马鲜生部分退款到账20.00元",
                    "timestamp": "2026-12-29 16:00:00",
                },
                self.cfg,
                db,
                fx,
                cat,
            )

            summary = build_summary(db, "monthly", date(2026, 12, 29))
            # 全额退款的 200 和 159 完全不计入支出也不计入收入
            self.assertAlmostEqual(summary.total_expense, 50.00, places=2)
            self.assertAlmostEqual(summary.total_income, 20.00, places=2)
            self.assertEqual(summary.expense_count, 1)
            self.assertEqual(summary.income_count, 1)

            md = render_markdown_report(summary)
            self.assertNotIn("李四", md)
            self.assertNotIn("淘宝旗舰店", md)
            self.assertIn("盒马鲜生", md)
        finally:
            db.close()

    def test_http_webhook_server_auth_and_ingest(self) -> None:
        srv = create_server(self.cfg, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            url = f"http://127.0.0.1:{port}/api/ingest/notification"
            body = json.dumps(
                {
                    "app": "com.eg.android.AlipayGphone",
                    "title": "支付宝",
                    "text": "向瑞幸咖啡付款19.90元",
                    "timestamp": "2026-12-30 09:30:00",
                }
            ).encode("utf-8")

            req = Request(
                url,
                data=body,
                headers={"Content-Type": "application/json", "X-Ingest-Token": "secret-token"},
                method="POST",
            )
            with urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertEqual(data["status"], "inserted")
                self.assertEqual(data["account"], "alipay")
                self.assertEqual(data["category"], "餐饮美食")

            # 验证无 token 访问被 401 拦截
            with self.assertRaises(HTTPError) as ctx:
                urlopen(f"http://127.0.0.1:{port}/api/dashboard", timeout=5)
            self.assertEqual(ctx.exception.code, 401)

            # 验证携带正确 dashboard_token 时网页看板 HTML 正常返回并写入 Cookie
            with urlopen(f"http://127.0.0.1:{port}/?token=dash-secret-999", timeout=5) as html_resp:
                html = html_resp.read().decode("utf-8")
                self.assertEqual(html_resp.status, 200)
                self.assertIn("个人财务多维看板", html)
                self.assertIn("fa_dash_token=", html_resp.headers.get("Set-Cookie", ""))

            # 验证多维看板 JSON API 与筛选参数（带 token）
            with urlopen(
                f"http://127.0.0.1:{port}/api/dashboard?period=monthly&date=2026-12-30&account=alipay&token=dash-secret-999",
                timeout=5,
            ) as api_resp:
                dash = json.loads(api_resp.read().decode("utf-8"))
                self.assertEqual(api_resp.status, 200)
                self.assertAlmostEqual(dash["kpis"]["total_expense"], 19.90, places=2)
                self.assertEqual(len(dash["transactions"]), 1)
                self.assertEqual(dash["expense_by_category"][0]["name"], "餐饮美食")

            # 验证连续 5 次错误密钥触发 429 防爆破锁定
            for _ in range(5):
                with self.assertRaises(HTTPError) as err_ctx:
                    urlopen(f"http://127.0.0.1:{port}/api/dashboard?token=wrong", timeout=5)
                self.assertEqual(err_ctx.exception.code, 401)
            with self.assertRaises(HTTPError) as lock_ctx:
                urlopen(f"http://127.0.0.1:{port}/api/dashboard?token=dash-secret-999", timeout=5)
            self.assertEqual(lock_ctx.exception.code, 429)

            # 验证精简推送消息附带直达链接（含 token）
            summary = build_summary(srv.finance_db, "daily", date(2026, 12, 30))
            url = build_dashboard_url("http://192.168.1.10:8765", "daily", date(2026, 12, 30), "dash-secret-999")
            brief = render_brief_notification(summary, url)
            self.assertIn("http://192.168.1.10:8765/?period=daily&date=2026-12-30&token=dash-secret-999", brief)
            self.assertIn("总支出", brief)
        finally:
            srv.shutdown()
            srv.server_close()
            srv.finance_db.close()  # type: ignore[attr-defined]

    def test_qq_bot_commands_workbench_and_daily_expense_only_schedule(self) -> None:
        # 1. 验证定时推送策略：无消费日跳过日报，有消费日正常推日报，周报/月报照常推
        last_runs = {}
        trig_no_exp = check_and_run_scheduled_tasks(
            self.cfg, datetime(2026, 12, 26, 21, 30, 0), last_runs, dry_run=True
        )
        self.assertEqual(trig_no_exp.get("daily"), "今日无消费，跳过日报推送")

        srv = create_server(self.cfg, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # 2. 网页工作台：手动补记一笔外币 Visa 支出（USD 10.00 -> 72.50 CNY）
            req_manual = Request(
                f"http://127.0.0.1:{port}/api/actions/manual-tx",
                data=json.dumps(
                    {
                        "direction": "expense",
                        "account": "cmb_visa",
                        "original_amount": 10.0,
                        "original_currency": "USD",
                        "tx_time": "2026-12-30 10:15",
                        "merchant": "STARBUCKS TOKYO",
                        "description": "网页补记测试",
                    }
                ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-Dashboard-Token": "dash-secret-999",
                },
                method="POST",
            )
            with urlopen(req_manual, timeout=5) as resp:
                m_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(m_res["status"], "ok")
                self.assertAlmostEqual(m_res["amount_cny"], 72.50, places=2)
                self.assertEqual(m_res["category"], "餐饮美食")

            # 3. 网页工作台：上传支付宝 CSV 文件自动导入
            csv_bytes = (PROJECT_ROOT / "sample_data" / "alipay_bill_202612.csv").read_bytes()
            req_imp = Request(
                f"http://127.0.0.1:{port}/api/actions/import-file",
                data=json.dumps(
                    {
                        "filename": "alipay_bill_202612.csv",
                        "source_hint": "auto",
                        "content_base64": base64.b64encode(csv_bytes).decode("ascii"),
                    }
                ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-Dashboard-Token": "dash-secret-999",
                },
                method="POST",
            )
            with urlopen(req_imp, timeout=5) as resp:
                imp_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(imp_res["status"], "ok")
                self.assertEqual(imp_res["parser_type"], "alipay")
                self.assertEqual(imp_res["inserted"], 3)

            # 4. 有消费日（2026-12-30 有 72.50 支出）正常触发日报推送
            trig_has_exp = check_and_run_scheduled_tasks(
                self.cfg, datetime(2026, 12, 30, 21, 30, 0), {}, dry_run=True
            )
            self.assertIn("DRY-RUN:qq_onebot", trig_has_exp.get("daily", ""))

            # 5. QQ OneBot 回调：陌生人 QQ 被静默忽略
            req_stranger = Request(
                f"http://127.0.0.1:{port}/api/onebot/event?token=onebot-tok&sync=1",
                data=json.dumps(
                    {
                        "post_type": "message",
                        "message_type": "private",
                        "self_id": 999999,
                        "user_id": 111111,
                        "raw_message": "本月",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req_stranger, timeout=5) as resp:
                st_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(st_res["status"], "ignored_sender")

            # 6. QQ OneBot 回调：主 QQ 1000000001 实时查账（本月 / 查 餐饮 / 明细）
            req_owner = Request(
                f"http://127.0.0.1:{port}/api/onebot/event?token=onebot-tok&sync=1",
                data=json.dumps(
                    {
                        "post_type": "message",
                        "message_type": "private",
                        "self_id": 999999,
                        "user_id": 1000000001,
                        "raw_message": "查 餐饮",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req_owner, timeout=5) as resp:
                ow_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(ow_res["status"], "ok")
                self.assertIn("STARBUCKS TOKYO", ow_res["reply"])
                self.assertIn("http://203.0.113.1:8765/", ow_res["reply"])

            # 7. 直接测试更多指令（12月 / 明细 / 帮助）
            r_mon = handle_bot_command(self.cfg, "12月", now=datetime(2026, 12, 30, 14, 0, 0))
            self.assertIn("月度财务账单（2026年12月）", r_mon)
            r_rec = handle_bot_command(self.cfg, "明细 5", now=datetime(2026, 12, 30, 14, 0, 0))
            self.assertIn("最近 4 笔有效流水", r_rec)

            # 8. 测试限时只读分享生命周期：创建 -> 匿名被 401 -> 带 share 可只读访问 -> POST 被 403 -> 撤销后端口自动关闭
            req_sh = Request(
                f"http://127.0.0.1:{port}/api/actions/share-create",
                data=json.dumps({"ttl_minutes": 30, "period": "monthly", "date": "2026-12-30", "lock_period": True}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Dashboard-Token": "dash-secret-999"},
                method="POST",
            )
            with urlopen(req_sh, timeout=5) as resp:
                sh_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(sh_res["status"], "ok")
                sh_port = sh_res["port"]
                sh_url = sh_res["share_url"]
                sh_token = sh_url.split("share=")[1]

            # 8a. 未带 share token 访问分享端口 -> 401
            with self.assertRaises(HTTPError) as e_unauth:
                urlopen(f"http://127.0.0.1:{sh_port}/api/dashboard", timeout=5)
            self.assertEqual(e_unauth.exception.code, 401)

            # 8b. 带正确 share token 访问只读 API -> 200 且 read_only=True、excluded_records 为空
            with urlopen(f"http://127.0.0.1:{sh_port}/api/dashboard?share={sh_token}", timeout=5) as resp:
                ro = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ro["read_only"])
                self.assertEqual(ro["excluded_records"], [])
                self.assertAlmostEqual(ro["kpis"]["total_expense"], 474.20, places=2)

            # 8c. 分享端口禁止任何 POST 写操作 -> 403
            with self.assertRaises(HTTPError) as e_post:
                urlopen(
                    Request(
                        f"http://127.0.0.1:{sh_port}/api/actions/manual-tx?share={sh_token}",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    ),
                    timeout=5,
                )
            self.assertEqual(e_post.exception.code, 403)

            # 8d. 撤销所有分享 -> 分享服务立刻关闭
            req_rev = Request(
                f"http://127.0.0.1:{port}/api/actions/share-revoke",
                data=b"{}",
                headers={"X-Dashboard-Token": "dash-secret-999"},
                method="POST",
            )
            with urlopen(req_rev, timeout=5) as resp:
                rev = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(rev["revoked_count"], 1)
                self.assertFalse(rev["running"])
        finally:
            if hasattr(srv, "share_mgr"):
                srv.share_mgr.shutdown()
            srv.shutdown()
            srv.server_close()
            srv.finance_db.close()  # type: ignore[attr-defined]


if __name__ == "__main__":
    unittest.main()
