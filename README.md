# 个人财务管理助手（Finance Assistant）

覆盖 **微信支付、支付宝、招商银行储蓄卡、招行银联信用卡、招行 Visa 信用卡** 的全自动个人财务助手，支持混合采集（手机实时推送 + 邮箱自动同步 + 文件导入）、智能去重与全额退款隐藏、多维度交互式 Web 看板、QQ 实时自助查账与限时只读分享。

## 核心特性

- **5 大渠道统一账本**：支持微信（CSV/XLSX/通知）、支付宝（CSV/XLSX/通知）、招行储蓄卡（CSV/XLSX/PDF/通知）、招行信用卡（银联 + Visa 按尾号自动拆分，支持 CSV/XLSX/PDF/QQ 邮箱电子账单/通知）。
- **三重智能清洗引擎**：
  1. **官方账单校准实时通知**：月末官方账单到达后自动校准实时通知与 Visa 外币估算汇率；
  2. **跨渠道自动去重**：微信/支付宝绑招行卡消费，自动合并招行侧重复扣款并保留真实扣款卡来源；
  3. **全额退款自动隐藏**：微信转账退还及其他应用全额退款自动双边抵消，不体现在账单中（部分退款正常保留）；信用卡还款与卡间互转自动识别为内部流转不计入消费。
- **多维度交互式 Web 看板（零外部 CDN、Gzip 压缩、自适应手机/电脑）**：
  - 日/周/月/全部切换、每日收支趋势图、支出分类环形图（点击联动筛选）、支付渠道与收入来源分布、Visa 外币折算明细、完整流水与审计标签；
  - 内置自助工作台：**手动补记一笔**、**上传账单文件导入**、**一键同步邮箱**；
  - 安全保护：28 位随机 `dashboard_token` + 30 天 `HttpOnly Cookie` + IP 防爆破限流（错 5 次锁定 15 分钟）。
- **按需启停的限时只读分享**：平时分享端口完全关闭（0 暴露）；点击“限时分享”或 QQ 发 `分享` 后才临时启动只读端口并生成限时链接，禁止任何写操作并隐藏隐私审计记录，到期或撤销后立刻关闭监听。
- **QQ 机器人实时自助查账 + 精简推送**：
  - 兼容 OneBot v11（NapCatQQ / LLOneBot）、QQ 官方机器人、PushPlus、Server酱、企业微信；
  - 支持 QQ 私聊白名单指令：`今天` / `昨天` / `本周` / `本月` / `11月` / `查 餐饮` / `查 支付宝` / `明细` / `同步` / `分享` / `停止分享` / `帮助`；
  - 定时推送支持「周报 + 月报 + **仅当日有消费才推日报**」。

---

## 快速开始

### 1. 准备配置
```bash
cp config.example.yaml config.yaml
# 编辑 config.yaml，填入你的卡尾号、通知渠道、IMAP 授权码与访问密钥
```

### 2. 本地运行与测试
```bash
pip install -r requirements.txt

# 运行单元测试
python -m unittest discover -s tests -v

# 导入示例账单体验
python run.py init-demo

# 启动常驻守护进程（Web 看板 + Webhook + 邮箱同步 + 定时推送）
python run.py daemon
```

### 3. Docker 部署
```bash
docker build -t finance-assistant:latest .
docker run -d --name finance-assistant --network host --restart always \
  -v /opt/finance-assistant/config.yaml:/app/config.yaml:ro \
  -v /opt/finance-assistant/data:/app/data \
  finance-assistant:latest
```

### 4. Android MacroDroid 实时记账接入
- 触发器：收到通知（微信、支付宝、招商银行、掌上生活、短信）
- 动作：HTTP POST 到 `http://<你的服务地址>:8765/api/ingest/notification`
- Header：`Content-Type: application/json`、`X-Ingest-Token: <ingest_token>`
- Body：
  ```json
  {
    "app": "{not_app_package}",
    "title": "{not_title}",
    "text": "{not_text}"
  }
  ```

## 隐私与安全提示
- `config.yaml` 与 `data/`（含 `finance.db`）已加入 `.gitignore`，请勿提交真实凭证或个人账本到公开仓库。
- 推荐将主服务监听地址绑定在私有 WireGuard 隧道内，仅通过限时只读分享端口按需对外分享。
