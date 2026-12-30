from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

import yaml


@dataclass
class AccountsConfig:
    cmb_debit_last4: str = ""
    cmb_unionpay_last4: str = ""
    cmb_visa_last4: str = ""


@dataclass
class FxConfig:
    enable_online_lookup: bool = False
    online_api_url: str = "https://open.er-api.com/v6/latest/{currency}"
    fallback_rates_to_cny: Dict[str, float] = field(
        default_factory=lambda: {
            "CNY": 1.0,
            "USD": 7.25,
            "EUR": 7.85,
            "GBP": 9.20,
            "HKD": 0.93,
            "JPY": 0.048,
        }
    )


@dataclass
class WeComConfig:
    webhook_url: str = ""
    mentioned_list: List[str] = field(default_factory=list)


@dataclass
class QQOneBotConfig:
    api_base: str = "http://127.0.0.1:3000"
    access_token: str = ""
    target_type: str = "private"  # private / group
    target_id: str = ""


@dataclass
class QQOfficialConfig:
    app_id: str = ""
    client_secret: str = ""
    target_type: str = "c2c"  # c2c / group / channel
    target_id: str = ""
    sandbox: bool = False


@dataclass
class PushPlusConfig:
    token: str = ""


@dataclass
class ServerChanConfig:
    sendkey: str = ""


@dataclass
class NotifyConfig:
    channel: str = "qq_onebot"  # qq_onebot / qq_official / wecom / pushplus / serverchan
    brief_push: bool = True     # True: 推送精简汇总 + 网站直达链接；False: 推送完整文字账单
    wecom: WeComConfig = field(default_factory=WeComConfig)
    qq_onebot: QQOneBotConfig = field(default_factory=QQOneBotConfig)
    qq_official: QQOfficialConfig = field(default_factory=QQOfficialConfig)
    pushplus: PushPlusConfig = field(default_factory=PushPlusConfig)
    serverchan: ServerChanConfig = field(default_factory=ServerChanConfig)


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    ingest_token: str = "dev-local-token"
    public_url: str = ""        # 推送消息附带的网站链接，如 http://203.0.113.1:8765
    dashboard_token: str = ""   # 看板访问密钥（配置后公网未授权访问将被拦截，且带防爆破限流）
    share_bind_host: str = "0.0.0.0"   # 临时只读分享服务监听地址（仅在创建分享后按需启动）
    share_port: int = 8766             # 临时只读分享端口（无分享时不监听，0 暴露）
    share_public_url: str = ""         # 给别人点开的公网基础地址，如 http://your-server-ip:8766


@dataclass
class ImapConfig:
    enabled: bool = True
    host: str = "imap.qq.com"
    port: int = 993
    username: str = ""
    auth_code: str = ""
    folder: str = "INBOX"


@dataclass
class ScheduleConfig:
    daily_time: str = "21:30"
    daily_only_if_expense: bool = True  # True: 当日有真实消费才推日报，无消费不打扰
    weekly_weekday: int = 6  # 0=周一 ... 6=周日
    weekly_time: str = "21:40"
    monthly_day: int = 1
    monthly_time: str = "09:00"
    imap_sync_time: str = "08:30"
    imap_poll_seconds: int = 180  # 每 3 分钟轻量检查一次新账单邮件


@dataclass
class RecurringItem:
    name: str
    account: str = "cmb_visa"
    card_last4: str = ""
    day_of_month: int = 15
    original_currency: str = "USD"
    original_amount: float = 0.0
    category: str = "数字订阅"


@dataclass
class AppConfig:
    base_dir: Path
    db_path: Path
    categories_path: Path
    accounts: AccountsConfig
    fx: FxConfig
    wecom: WeComConfig
    notify: NotifyConfig
    server: ServerConfig
    imap: ImapConfig
    schedule: ScheduleConfig
    recurring: List[RecurringItem] = field(default_factory=list)


def load_config(config_path: str | Path = "config.yaml") -> AppConfig:
    cfg_file = Path(config_path).resolve()
    base_dir = cfg_file.parent
    if not cfg_file.exists():
        raise FileNotFoundError(f"配置文件不存在: {cfg_file}")

    with cfg_file.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    db_rel = (raw.get("database") or {}).get("path", "data/finance.db")
    db_path = (base_dir / db_rel).resolve()

    cat_rel = (raw.get("rules") or {}).get("categories_path", "rules/categories.yaml")
    categories_path = (base_dir / cat_rel).resolve()

    acc_raw = raw.get("accounts") or {}
    accounts = AccountsConfig(
        cmb_debit_last4=str(acc_raw.get("cmb_debit_last4", "") or ""),
        cmb_unionpay_last4=str(acc_raw.get("cmb_unionpay_last4", "") or ""),
        cmb_visa_last4=str(acc_raw.get("cmb_visa_last4", "") or ""),
    )

    fx_raw = raw.get("fx") or {}
    fallback = {
        k.upper(): float(v)
        for k, v in (fx_raw.get("fallback_rates_to_cny") or {"CNY": 1.0, "USD": 7.25}).items()
    }
    fx = FxConfig(
        enable_online_lookup=bool(fx_raw.get("enable_online_lookup", False)),
        online_api_url=str(fx_raw.get("online_api_url", "https://open.er-api.com/v6/latest/{currency}")),
        fallback_rates_to_cny=fallback,
    )

    notify_raw = raw.get("notify") or {}
    wecom_raw = notify_raw.get("wecom") or raw.get("wecom") or {}
    wecom = WeComConfig(
        webhook_url=str(wecom_raw.get("webhook_url", "") or ""),
        mentioned_list=list(wecom_raw.get("mentioned_list") or []),
    )

    qq_ob_raw = notify_raw.get("qq_onebot") or {}
    qq_onebot = QQOneBotConfig(
        api_base=str(qq_ob_raw.get("api_base", "http://127.0.0.1:3000") or "http://127.0.0.1:3000").rstrip("/"),
        access_token=str(qq_ob_raw.get("access_token", "") or ""),
        target_type=str(qq_ob_raw.get("target_type", "private") or "private"),
        target_id=str(qq_ob_raw.get("target_id", "") or ""),
    )

    qq_off_raw = notify_raw.get("qq_official") or {}
    qq_official = QQOfficialConfig(
        app_id=str(qq_off_raw.get("app_id", "") or ""),
        client_secret=str(qq_off_raw.get("client_secret", "") or ""),
        target_type=str(qq_off_raw.get("target_type", "c2c") or "c2c"),
        target_id=str(qq_off_raw.get("target_id", "") or ""),
        sandbox=bool(qq_off_raw.get("sandbox", False)),
    )

    pp_raw = notify_raw.get("pushplus") or {}
    pushplus = PushPlusConfig(token=str(pp_raw.get("token", "") or ""))

    sc_raw = notify_raw.get("serverchan") or {}
    serverchan = ServerChanConfig(sendkey=str(sc_raw.get("sendkey", "") or ""))

    notify = NotifyConfig(
        channel=str(notify_raw.get("channel", "qq_onebot") or "qq_onebot"),
        brief_push=bool(notify_raw.get("brief_push", True)),
        wecom=wecom,
        qq_onebot=qq_onebot,
        qq_official=qq_official,
        pushplus=pushplus,
        serverchan=serverchan,
    )

    srv_raw = raw.get("server") or {}
    srv_port = int(srv_raw.get("port", 8765))
    raw_pub = str(srv_raw.get("public_url", "") or "").rstrip("/")
    share_port = int(srv_raw.get("share_port", 8766))
    raw_share_pub = str(srv_raw.get("share_public_url", "") or "").rstrip("/")
    server = ServerConfig(
        host=str(srv_raw.get("host", "127.0.0.1")),
        port=srv_port,
        ingest_token=str(srv_raw.get("ingest_token", "dev-local-token")),
        public_url=raw_pub or f"http://127.0.0.1:{srv_port}",
        dashboard_token=str(srv_raw.get("dashboard_token", "") or ""),
        share_bind_host=str(srv_raw.get("share_bind_host", "0.0.0.0") or "0.0.0.0"),
        share_port=share_port,
        share_public_url=raw_share_pub,
    )

    imap_raw = raw.get("imap") or {}
    imap = ImapConfig(
        enabled=bool(imap_raw.get("enabled", True)),
        host=str(imap_raw.get("host", "imap.qq.com") or "imap.qq.com"),
        port=int(imap_raw.get("port", 993)),
        username=str(imap_raw.get("username", "") or ""),
        auth_code=str(imap_raw.get("auth_code", "") or ""),
        folder=str(imap_raw.get("folder", "INBOX") or "INBOX"),
    )

    sched_raw = raw.get("schedule") or {}
    schedule = ScheduleConfig(
        daily_time=str(sched_raw.get("daily_time", "21:30") or "21:30"),
        daily_only_if_expense=bool(sched_raw.get("daily_only_if_expense", True)),
        weekly_weekday=int(sched_raw.get("weekly_weekday", 6)),
        weekly_time=str(sched_raw.get("weekly_time", "21:40") or "21:40"),
        monthly_day=int(sched_raw.get("monthly_day", 1)),
        monthly_time=str(sched_raw.get("monthly_time", "09:00") or "09:00"),
        imap_sync_time=str(sched_raw.get("imap_sync_time", "08:30") or "08:30"),
        imap_poll_seconds=int(sched_raw.get("imap_poll_seconds", 180)),
    )

    recurring_items = [
        RecurringItem(
            name=str(item.get("name", "")),
            account=str(item.get("account", "cmb_visa")),
            card_last4=str(item.get("card_last4", "") or ""),
            day_of_month=int(item.get("day_of_month", 15)),
            original_currency=str(item.get("original_currency", "USD")).upper(),
            original_amount=float(item.get("original_amount", 0.0)),
            category=str(item.get("category", "数字订阅")),
        )
        for item in (raw.get("recurring") or [])
        if item.get("name")
    ]

    return AppConfig(
        base_dir=base_dir,
        db_path=db_path,
        categories_path=categories_path,
        accounts=accounts,
        fx=fx,
        wecom=wecom,
        notify=notify,
        server=server,
        imap=imap,
        schedule=schedule,
        recurring=recurring_items,
    )
