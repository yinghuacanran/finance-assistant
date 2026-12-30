from __future__ import annotations

import email
import imaplib
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.header import decode_header
from email.message import Message
from typing import List, Set, Tuple

from bs4 import BeautifulSoup

from .categorizer import Categorizer
from .config import AccountsConfig, AppConfig, ImapConfig
from .db import FinanceDB
from .dedup import DedupResult, run_dedup_and_reconcile
from .fx import FxConverter
from .models import AccountType, Direction, SourceType, Transaction

COUNTRY_TO_CURRENCY = {
    "CN": "CNY",
    "RMB": "CNY",
    "CNY": "CNY",
    "US": "USD",
    "USA": "USD",
    "USD": "USD",
    "JP": "JPY",
    "JPN": "JPY",
    "JPY": "JPY",
    "HK": "HKD",
    "HKD": "HKD",
    "EU": "EUR",
    "EUR": "EUR",
    "GB": "GBP",
    "UK": "GBP",
    "GBP": "GBP",
    "SG": "SGD",
    "SGD": "SGD",
}


@dataclass
class SyncMailResult:
    scanned_mails: int = 0
    new_bill_mails: int = 0
    total_inserted: int = 0
    dedup_res: DedupResult = field(default_factory=DedupResult)
    affected_months: List[Tuple[int, int]] = field(default_factory=list)
    message: str = ""


def _decode_mime_header(raw: str) -> str:
    if not raw:
        return ""
    parts = decode_header(raw)
    out = []
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(str(chunk))
    return "".join(out).strip()


def _parse_mmdd(mmdd: str, statement_year: int, statement_month: int) -> datetime:
    """兼容招行电子账单的 4 位 MMDD（如 1213）、MM/DD（如 12/28）及 YYYY/MM/DD。"""
    cleaned = mmdd.strip().replace("-", "/")
    m = re.match(r"^(\d{4})/(\d{1,2})/(\d{1,2})$", cleaned)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(int(m.group(3))))
    m2 = re.match(r"^(\d{1,2})/(\d{1,2})$", cleaned)
    if m2:
        mon, day = int(m2.group(1)), int(m2.group(2))
    elif re.match(r"^\d{4}$", cleaned):
        mon, day = int(cleaned[:2]), int(cleaned[2:4])
    else:
        raise ValueError(f"无法解析招行邮件日期: {mmdd}")
    if not (1 <= mon <= 12 and 1 <= day <= 31):
        raise ValueError(f"无效的招行邮件日期: {mmdd}")
    year = statement_year - 1 if (statement_month == 1 and mon == 12) else statement_year
    return datetime(year, mon, day)


def _is_date_token(val: str) -> bool:
    s = (val or "").strip()
    if re.match(r"^(?:20\d{2}[-/])?\d{1,2}[-/]\d{1,2}$", s):
        return True
    if re.match(r"^\d{4}$", s):
        mon, day = int(s[:2]), int(s[2:4])
        return 1 <= mon <= 12 and 1 <= day <= 31
    return False


def _parse_amount_str(raw: str) -> float:
    cleaned = (raw or "").replace(",", "").replace("¥", "").replace("￥", "").replace("\xa0", "").strip()
    m = re.search(r"[+-]?\d+(?:\.\d+)?", cleaned)
    return float(m.group(0)) if m else 0.0


def _parse_orig_amount(raw: str, fallback_cny: float) -> Tuple[str, float]:
    text = (raw or "").replace("\xa0", " ").strip()
    if not text:
        return "CNY", abs(fallback_cny)
    m = re.search(r"([A-Z]{2,3})\s*([+-]?\d[\d,]*(?:\.\d+)?)", text.upper())
    if m and m.group(1) in COUNTRY_TO_CURRENCY:
        return COUNTRY_TO_CURRENCY[m.group(1)], abs(float(m.group(2).replace(",", "")))
    m2 = re.search(r"([+-]?\d[\d,]*(?:\.\d+)?)\s*\(?([A-Z]{2,3})\)?", text.upper())
    if m2 and m2.group(2) in COUNTRY_TO_CURRENCY:
        return COUNTRY_TO_CURRENCY[m2.group(2)], abs(float(m2.group(1).replace(",", "")))
    return "CNY", abs(_parse_amount_str(text)) or abs(fallback_cny)


def _resolve_card_account(last4: str, currency: str, accounts: AccountsConfig) -> AccountType:
    if accounts.cmb_visa_last4 and last4 == accounts.cmb_visa_last4:
        return AccountType.CMB_VISA
    if accounts.cmb_unionpay_last4 and last4 == accounts.cmb_unionpay_last4:
        return AccountType.CMB_UNIONPAY
    return AccountType.CMB_VISA if currency != "CNY" else AccountType.CMB_UNIONPAY


def parse_cmb_email_html(
    html: str,
    accounts: AccountsConfig,
    statement_date: date | None = None,
    source_name: str = "cmb_email",
) -> List[Transaction]:
    """解析招商银行信用卡电子账单 HTML 邮件正文。"""
    ref_date = statement_date or date.today()
    m_ym = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", html)
    stmt_year = int(m_ym.group(1)) if m_ym else ref_date.year
    stmt_month = int(m_ym.group(2)) if m_ym else ref_date.month

    soup = BeautifulSoup(html, "html.parser")
    txs: List[Transaction] = []

    for tr in soup.find_all("tr"):
        raw_cells = [
            td.get_text(" ", strip=True).replace("\xa0", " ").strip()
            for td in tr.find_all(["td", "th"], recursive=False)
        ]
        cells = list(raw_cells)
        while cells and cells[0] == "":
            cells.pop(0)
        if len(cells) < 4 or not _is_date_token(cells[0]):
            continue

        try:
            tx_time = _parse_mmdd(cells[0], stmt_year, stmt_month)
        except ValueError:
            continue

        has_post_date = len(cells) > 1 and _is_date_token(cells[1])
        idx_desc = 2 if has_post_date else 1
        if len(cells) <= idx_desc + 2:
            continue

        desc = cells[idx_desc]
        cny_signed = _parse_amount_str(cells[idx_desc + 1])
        card_cell = cells[idx_desc + 2]
        m_last4 = re.search(r"(\d{4})", card_cell)
        last4 = m_last4.group(1) if m_last4 else ""

        location = cells[idx_desc + 3] if len(cells) > idx_desc + 3 else ""
        orig_raw = cells[idx_desc + 4] if len(cells) > idx_desc + 4 else ""
        if not orig_raw and re.search(r"[A-Z]{2,3}\s*\d|\d\s*\([A-Z]{2,3}\)", location.upper()):
            orig_raw = location
            location = ""

        orig_currency, orig_amt = _parse_orig_amount(orig_raw, cny_signed)
        if orig_currency == "CNY" and location.upper() in COUNTRY_TO_CURRENCY:
            mapped = COUNTRY_TO_CURRENCY[location.upper()]
            if mapped != "CNY" and abs(orig_amt - abs(cny_signed)) > 0.05 and orig_amt > 0:
                orig_currency = mapped

        if cny_signed == 0 and orig_amt == 0:
            continue

        direction = Direction.EXPENSE if cny_signed > 0 else Direction.INCOME
        cny_abs = abs(cny_signed)
        account = _resolve_card_account(last4, orig_currency, accounts)

        if cny_abs > 0 and orig_amt > 0 and orig_currency != "CNY":
            fx_rate = round(cny_abs / orig_amt, 6)
            fx_is_estimated = False
        elif orig_currency == "CNY":
            fx_rate = 1.0
            fx_is_estimated = False
            if cny_abs == 0:
                cny_abs = orig_amt
        else:
            fx_rate = 0.0
            fx_is_estimated = True

        full_desc = f"{desc} | {location}" if location else desc
        txs.append(
            Transaction(
                tx_time=tx_time,
                account=account,
                direction=direction,
                amount_cny=cny_abs,
                original_amount=orig_amt,
                original_currency=orig_currency,
                fx_rate=fx_rate,
                fx_is_estimated=fx_is_estimated,
                merchant=desc,
                description=full_desc,
                payment_method=f"{account.label}({last4})" if last4 else account.label,
                card_last4=last4,
                source_type=SourceType.FILE,
                source_file=source_name,
                raw_text=" | ".join(cells),
            )
        )
    return txs


def parse_cmb_credit_pdf_bytes(
    pdf_bytes: bytes,
    accounts: AccountsConfig,
    statement_date: date | None = None,
    source_name: str = "cmb_email_pdf",
) -> List[Transaction]:
    """
    解析招商银行补寄的信用卡 PDF 附件账单。
    支持形如：
      11/26 11/27 支付宝-郝之建 13.90 2703 13.90(CN)
      12/05 掌上生活还款 -5,480.65 2703 -5,480.65
    """
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf_bytes))
    text = "\n".join((pg.extract_text() or "") for pg in reader.pages)
    ref_date = statement_date or date.today()
    m_ym = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", text)
    stmt_year = int(m_ym.group(1)) if m_ym else ref_date.year
    stmt_month = int(m_ym.group(2)) if m_ym else ref_date.month

    line_re = re.compile(
        r"^(?P<d1>\d{2}/\d{2})(?:\s+(?P<d2>\d{2}/\d{2}))?\s+"
        r"(?P<desc>.+?)\s+(?P<cny>[+-]?\d[\d,]*\.\d{2})\s+(?P<last4>\d{4})\s+(?P<orig>\S+)$"
    )
    txs: List[Transaction] = []
    for raw_line in text.splitlines():
        cleaned = raw_line.replace("\xa0", " ").strip()
        m = line_re.match(cleaned)
        if not m:
            continue
        tx_time = _parse_mmdd(m.group("d1"), stmt_year, stmt_month)
        desc = m.group("desc").strip()
        cny_signed = _parse_amount_str(m.group("cny"))
        last4 = m.group("last4")
        orig_currency, orig_amt = _parse_orig_amount(m.group("orig"), cny_signed)
        if cny_signed == 0 and orig_amt == 0:
            continue

        direction = Direction.EXPENSE if cny_signed > 0 else Direction.INCOME
        cny_abs = abs(cny_signed)
        account = _resolve_card_account(last4, orig_currency, accounts)
        fx_rate = round(cny_abs / orig_amt, 6) if (cny_abs > 0 and orig_amt > 0 and orig_currency != "CNY") else 1.0

        loc_m = re.search(r"\(([A-Z]{2,3})\)", m.group("orig").upper())
        loc = loc_m.group(1) if loc_m else ""
        full_desc = f"{desc} | {loc}" if loc else desc

        txs.append(
            Transaction(
                tx_time=tx_time,
                account=account,
                direction=direction,
                amount_cny=cny_abs,
                original_amount=orig_amt,
                original_currency=orig_currency,
                fx_rate=fx_rate,
                fx_is_estimated=False,
                merchant=desc,
                description=full_desc,
                payment_method=f"{account.label}({last4})" if last4 else account.label,
                card_last4=last4,
                source_type=SourceType.FILE,
                source_file=source_name,
                raw_text=cleaned,
            )
        )
    return txs


def _extract_html_from_message(msg: Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace")
    else:
        if msg.get_content_type() == "text/html":
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace")
    return ""


def _extract_pdf_attachments(msg: Message) -> List[Tuple[str, bytes]]:
    pdfs: List[Tuple[str, bytes]] = []
    if not msg.is_multipart():
        return pdfs
    for part in msg.walk():
        fn = _decode_mime_header(part.get_filename() or "")
        if fn.lower().endswith(".pdf"):
            payload = part.get_payload(decode=True)
            if payload:
                pdfs.append((fn, payload))
    return pdfs


def sync_cmb_emails_detailed(
    cfg: AppConfig,
    days: int = 60,
    only_unseen_keys: bool = False,
    seed_only: bool = False,
) -> SyncMailResult:
    """
    通过 QQ 邮箱 IMAP 拉取招商银行信用卡电子账单（同时支持 HTML 正文与 PDF 附件）。
    - only_unseen_keys=True: 仅处理尚未记录在 synced_emails 表中的新邮件（适合每 3 分钟高频轮询）
    - seed_only=True: 启动时仅将邮箱内已有历史账单邮件标记为已读指纹，避免重启重复触发推送
    """
    imap_cfg: ImapConfig = cfg.imap
    if not (imap_cfg.enabled and imap_cfg.username and imap_cfg.auth_code):
        return SyncMailResult(message="未启用或未配置 QQ 邮箱授权码 (imap.auth_code)，跳过邮箱同步。")

    since_str = (date.today() - timedelta(days=days)).strftime("%d-%b-%Y")
    db = FinanceDB(cfg.db_path)
    fx = FxConverter(cfg.fx)
    categorizer = Categorizer(cfg.categories_path)

    scanned_mails = 0
    new_bill_mails = 0
    total_inserted = 0
    affected_ym: Set[Tuple[int, int]] = set()

    try:
        conn = imaplib.IMAP4_SSL(imap_cfg.host, imap_cfg.port)
        conn.login(imap_cfg.username, imap_cfg.auth_code)
        conn.select(imap_cfg.folder)

        status, data = conn.search(None, "SINCE", since_str)
        if status != "OK" or not data or not data[0]:
            conn.logout()
            return SyncMailResult(message=f"近 {days} 天未查到新邮件。")

        msg_ids = data[0].split()
        for mid in msg_ids:
            st_hdr, hdr_data = conn.fetch(
                mid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])"
            )
            if st_hdr != "OK" or not hdr_data or not isinstance(hdr_data[0], tuple):
                continue
            hdr_msg = email.message_from_bytes(hdr_data[0][1])
            subject = _decode_mime_header(hdr_msg.get("Subject", ""))
            sender = _decode_mime_header(hdr_msg.get("From", ""))
            date_hdr = (hdr_msg.get("Date", "") or "").strip()
            msg_id_hdr = (hdr_msg.get("Message-ID", "") or "").strip()
            email_key = msg_id_hdr or f"{subject}|{date_hdr}"

            is_cmb_stmt = (
                ("cmbchina.com" in sender.lower() or "招商银行" in sender)
                and "账单" in subject
            )
            if not is_cmb_stmt:
                continue

            scanned_mails += 1
            if seed_only:
                db.mark_email_synced(email_key, subject)
                continue

            if only_unseen_keys and db.is_email_synced(email_key):
                continue

            st, msg_data = conn.fetch(mid, "(RFC822)")
            if st != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = email.message_from_bytes(msg_data[0][1])

            txs: List[Transaction] = []
            html = _extract_html_from_message(msg)
            if html:
                txs.extend(
                    parse_cmb_email_html(
                        html,
                        accounts=cfg.accounts,
                        source_name=f"imap:{subject[:40]}",
                    )
                )

            # 若 HTML 正文无明细（如掌上生活补寄的 PDF 账单邮件），自动解析 PDF 附件
            if not txs:
                for pdf_name, pdf_bytes in _extract_pdf_attachments(msg):
                    txs.extend(
                        parse_cmb_credit_pdf_bytes(
                            pdf_bytes,
                            accounts=cfg.accounts,
                            source_name=f"imap_pdf:{pdf_name[:40]}",
                        )
                    )

            inserted = 0
            skipped = 0
            for tx in txs:
                fx.enrich(tx)
                categorizer.classify(tx)
                affected_ym.add((tx.tx_time.year, tx.tx_time.month))
                _, ok = db.insert_transaction(tx)
                if ok:
                    inserted += 1
                else:
                    skipped += 1

            total_inserted += inserted
            if txs:
                new_bill_mails += 1
                db.log_import(f"imap:{subject[:40]}", "cmb_email", len(txs), inserted, skipped)
            db.mark_email_synced(email_key, subject)

        conn.logout()
        dedup_res = run_dedup_and_reconcile(db, cfg.accounts) if not seed_only else DedupResult()
        msg_text = (
            f"已扫描招行账单邮件 {scanned_mails} 封（新账单邮件 {new_bill_mails} 封），新增 {total_inserted} 笔，"
            f"跨渠道去重 {dedup_res.merged_cross_channel} 笔，"
            f"校准实时通知 {dedup_res.reconciled_notifications} 笔。"
        )
        return SyncMailResult(
            scanned_mails=scanned_mails,
            new_bill_mails=new_bill_mails,
            total_inserted=total_inserted,
            dedup_res=dedup_res,
            affected_months=sorted(affected_ym),
            message=msg_text,
        )
    finally:
        db.close()


def sync_cmb_emails(
    cfg: AppConfig, days: int = 60
) -> Tuple[int, int, DedupResult, str]:
    res = sync_cmb_emails_detailed(cfg, days=days, only_unseen_keys=False, seed_only=False)
    return res.scanned_mails, res.total_inserted, res.dedup_res, res.message
