# 踩坑与避坑指南

按坑的严重程度排序，每个坑一句话 + 一句解法。都是真实踩过的，多数已经固化成测试。

## 致命坑（会直接亏钱或误判）

### 1. 权益必须用总资产 zzc，不是可用资金

柜台资金查询同时返回 `kyje`(可用)/`djje`(冻结)/`zjye`(资金余额)/`zzc`(总资产)。挂单未成交时资金被冻结进 `djje`，若只用 `kyje` 会把"可用资金骤降"误判成回撤腰斩——实测一笔 94.8 万挂单曾把回撤误算成 -94.89% 触发清仓。`snapshot()["equity"]` 用 `zzc`。

### 2. gddm 配对：单发股东代码串必报 -1011

柜台要的是 `select[name=gddm]` 的 (value, 股东代码串) 配对，不是单独的股东代码串。单发 `gdzh=A546729970` 会报 `此股东帐户不存在`。见 [reverse-engineering.md](reverse-engineering.md#gddm-配对)。

### 3. 会话绑定是短时效的，且独立于 cookie

`trade.php` 的资金账号绑定会**独立于 cookie 过期**（表现仍是 -1011）。只按 cookie 新鲜度判断会话可用会漏掉。`ensure()` 现在即便 cookie 新鲜也会实际探一次资金查询，绑定死了就强制重新绑定。

### 4. updateclass 的错误码是嵌套的

顶层 `errorcode` 恒为 0，真正的 `-1011` 藏在 `result.qryzijin` 里。只看顶层会让死会话一直空转。`ThsClient._section()` 处理这一层。

### 5. 卖单挂最新价会不成交，必须做可成交限价

2026-10-13 调仓：卖 511010 3300 股按行情快照的最新价 140.839 挂出，弱市里价格下行、限价始终高于买盘，35 分钟没成交，被盘中兜底当废单撤掉；而买单腿（因资金被冻结缩到 500 股）却成交了——只买不卖，仓位卡死在九成债券。修复：市价卖单一律按**买一价减两个 tick** 挂（撮合规则下仍按买一价成交，两个 tick 只是深度保险；无盘口时按参考价下浮 0.3% 保底），卖单挂 10 分钟未成交由兜底撤单重报（每天每标的限 2 次，部成的不重报——柜台查不到已成数量，全量重报会超卖）。卖出是风控动作，**成交确定性优先于几个 bp 的价格改善**。

## 坑（会导致功能错误或脆弱）

### 6. -99 是限流，不是永久禁用

`qrystock` 的 `-99` 是突发限流（~5 连查后触发），不是按股票永久禁用。缓存 TTL 要短（60s），否则会把临时限流当永久禁用污染判断。

### 7. -99 响应里的 mkcode 不可信

`-99` 响应里 `result.data.mkcode` 恒为 1，与真实市场无关。ok=False 时清空 mkcode，走市场映射兜底。

### 8. 解完滑块要重新提交登录

slicaptcha 的 success 回调**不保证自动重发表单**。服务器实测：解完滑块不重点登录，拿不到 userid/ticket。`login()` 解完滑块后若提交按钮仍在，会重新点击。

### 9. 图源是协议相对 URL 且对裸 HTTP 403

`//captcha.10jqka.com.cn/getImg?...` 必须走浏览器上下文的 `context.request`（共享 cookie jar），不能用裸 urllib/requests 拉。

### 10. 缺口是提亮不是暗化

同花顺的滑块缺口渲染成白色半透明剪影（提亮），不是暗化副本。`dark` 特征会反向，靠 `edge` + 融合结果仍准确。换厂商时别想当然假设"缺口更暗"。

### 11. mkcode 是下拉框 value，不是"按交易所"也不是"按品种"

早期先猜"按交易所"（沪 1 深 2）又猜"按品种"（股票 1 基金 2），都不对。真值是 gddm 下拉框的 value：`1=深A 2=沪A 8=沪HK 9=深HK :=北京`。

### 12. 熔断是收益来源，别当纯保护

近期窗口里熔断把总收益从 +21.7% 抬到 +50.0%、回撤从 -45.8% 降到 -34.8%。跌时保住本金，反弹时才有子弹。`risk.yaml` 的熔断线是全系统最重要的数字。

### 13. 集中度上限不该由 workflow 预截断

单票/类别上限是 `RiskGate` 的职责（只有 gate 知道防御资产要豁免）。workflow 里用 30% 预截断会把 risk-off 的"100% 防御"也砍成 30%。workflow 的 `max_single` 默认 1.0。

### 14. 防御资产要豁免集中度上限

货币/国债/黄金 ETF 几乎没有个股特质风险，套 30% 单票帽会把"100% 防御"砍成"30% 防御 + 70% 闲现金"，白白丢掉防御仓收益。

### 15. 追涨杀跌是纯条件交易的天性

纯动量天然追涨（买强势=买高处）。两道防线：规则级 chase 检测（20 日涨超 10% 且贴新高 / 单日涨超 7%）→ 审核砍半；RSI 超买过滤（`rsi_max=70`，唯一在两个窗口都改善 Sharpe 的过滤）。

## 坑（部署/工程）

### 16. Docker 容器里浏览器要 `--no-sandbox`

root 容器里跑 Chromium 必须 `--no-sandbox` + `--disable-dev-shm-usage`（`/dev/shm` 太小会崩）。`THS_BROWSER_NO_SANDBOX=1`。

### 17. PDF 转换不能硬编码 `channel="chrome"`

容器里没有系统 Chrome。`html_to_pdf` 用环境变量 `THS_BROWSER_CHANNEL`（空 = Playwright 自带 Chromium）。

### 18. 国内镜像：清华对数据中心 IP 403

清华 apt/pip 镜像对数据中心 IP 返回 403。实测可用：apt 用阿里云 `mirrors.aliyun.com`，pip 用 `mirrors.aliyun.com/pypi`，Playwright 浏览器用 `cdn.npmmirror.com`，Docker registry 用 `docker.m.daocloud.io`。见 [operations.md](operations.md#镜像配置)。

### 19. 不要改回周频

周频费用翻倍（7 万+）且动量衰减更快。月频是费用与信号的最优平衡。见 [strategy-and-backtest.md](strategy-and-backtest.md)。

### 20. 参数跨窗口不稳定，别挑最优

扫描里任一窗口的最优配置在另一窗口都明显变差（过拟合）。默认配置选"两个窗口都为正、风险调整最优"那组，不是任一窗口收益最高的。

### 21. 港股数据源别用 stock_hk_hist

`ak.stock_hk_hist` 是东财源会被拒，用 `ak.stock_hk_daily`（新浪）。港股实时走腾讯 `qt.gtimg.cn/q=hk00700`，字段布局与 A 股相同但成交量单位是股、成交额是元。

### 22. 推理型模型会把 max_tokens 烧空，content 返回空串

seintbe 网关实测：deepseek-v4-pro / gpt-5.5 对简单 prompt 正常，对真实 plan/review prompt 必进思考模式，`finish_reason=length`、`content=""`，JSON 只存在于 `reasoning_content`。2026-10-13 dry-run 里三个角色同时静默回退规则。修复分两层：

- **预算给足**（配额近乎免费）：max_tokens 一律 3000-6000、超时 120s。实测 4000 预算下 deepseek-v4-pro 想完再答（finish=stop，思考 3855 字 + content 完整 JSON，34s）；但 gpt-5.5 烧穿 4000 仍不止（思考 7316 字，无底洞，弃用）。预算能救"适度思考型"，救不了"无限思考型"。
- **客户端兜底**：`llm.py` 的 `chat()` content 为空时拿 `reasoning_content` 抠 JSON；content 有值则推理过程直接丢弃，只取结果。

选型认准 **finish=stop 且 content 完整**（qwen3.8-max 约 17s 最稳）。小 prompt 测通≠真实 prompt 测通，必须用真实长度的 prompt + 真实预算验。
