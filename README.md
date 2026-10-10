# ths-quant

同花顺模拟炒股 Agent 量化系统。投资学课程作业用，初始模拟资金 100 万。

> **仅供学习研究，不构成任何投资建议。** 只接模拟盘，绝不接实盘。

---

## 一、为什么是这套架构

调研了 GitHub 上同花顺 + LLM Agent 量化生态后确定分层。关键结论是
**LLM 不做交易员**：它在 A股短线择时上没有稳定 alpha，延迟大、成本高、会幻觉。
LLM 只做研究员（读公告/舆情/研报 → 候选池打分 + 可写进报告的理由）和复盘员
（归因 → 回灌 memory）。信号和仓位由代码算，LLM 的输出必须过风控闸才能变成订单。

```
akshare / efinance / Ashare ─┐
pywencai（问财自然语言选股）  ├─→ 信号层  MyTT指标 + 情绪周期状态机 + 板块轮动
公告 / 舆情 / 研报           ┘            │
                                          ↓
                          Agent 层（研究员，不是交易员）
                          输出：候选池 + 逻辑 + 置信度
                                          │
                                          ↓
                          风控 gate（硬约束，LLM 不可覆盖）
                          单票≤30% / 同板块≤50% / 个股-5%止损 / 组合-8%熔断
                                          │
                                          ↓
                          执行层  mncg.10jqka.com.cn/cgiwt  （纯 HTTP）
                                          │
                                          ↓
                          复盘层  每晚归因报告 → report/  → 回灌 memory
```

---

## 二、逆向结论（2026-10-10 实测）

这一节是整个项目最贵的资产，改代码前先读。

### 交易接口：纯 cookie，无 WAF

`mncg.10jqka.com.cn/cgiwt/delegate/*` 匿名 POST 直接返回结构化 JSON：

```json
{"errorcode":-1011,"errormsg":"资金账号不存在。   ","result":null}
```

`-1011` 是**好消息**——说明端点活着、协议未变、纯 cookie 鉴权、没有签名/token/WAF 参与。

| 端点 | 用途 |
|---|---|
| `POST /cgiwt/delegate/tradestock/` | 买入 / 卖出（`type` 区分） |
| `POST /cgiwt/delegate/cancelDelegated/` | 撤单 |
| `POST /cgiwt/delegate/updateclass` | 查资金 / 持仓 / 委托 |
| `POST /cgiwt/delegate/qrystock/` | 现价、可买量、`mkcode`、五档 |

字段是混淆名，映射见 `thsquant/trade/models.py` 的模块 docstring。

### 坑：updateclass 的错误码是嵌套的

顶层 `errorcode` 恒为 `0`，真正的 `-1011` 藏在 `result.qryzijin` 里：

```json
{"errorcode":0,"errormsg":"成功",
 "result":{"qryzijin":{"errorcode":-1011,"errormsg":"资金账号不存在。","result":null}}}
```

只看顶层的话，cookie 失效不会触发重登，而是在 `["result"]["data"]` 上炸成 KeyError，
调度器捕获不到，系统会带着死会话一直空转。`ThsClient._section()` 专门处理这一层。

### 登录：被 Chameleon（瑞数系）挡住

`upass.10jqka.com.cn` 对未带动态令牌的请求返回 **401 + 挑战页**：

```html
<script src="//s.thsi.cn/js/chameleon/chameleon.1.7.min.1791598.js"></script>
<script>window.location.href="//upass.10jqka.com.cn/login?isIframe=1&redir=...";</script>
```

要求浏览器执行 chameleon.js 算出 cookie 再自重定向。线上同时存在 `1.7` 与 `1.13`
两个版本。逆它是数周量级工程且每次版本升级作废，**不值得**。

所以：**登录交给真实浏览器，登录之后的一切走纯 HTTP。**

### 两套互不相干的凭据

| | 交易 cookie | 大赛平台 token |
|---|---|---|
| 域 | `mncg.10jqka.com.cn/cgiwt/*` | `moni.10jqka.com.cn/simulation-competition/*` |
| 形式 | `ticket`/`user`/`userid`/`v`/`PHPSESSID` | `accessToken`/`refreshToken` |
| 传递 | Cookie 头 | 请求头 `competitionAccessToken` |
| 过期信号 | 嵌套 `-1011` | body `code == 333` |
| 用途 | **下单** | 排行榜、持仓记录、收益统计 |

容易看漏的一点：`checkCookieInfo` 成功后，新 token 在**响应头**
`accesstoken`/`refreshtoken` 里，不在 body。

### 大赛平台是 Vue SPA

`moni.10jqka.com.cn/simulatedstock/mncg_school/` 的登录页只是个 iframe：

```js
ifrUrl: "//upass.10jqka.com.cn/login?isIframe=1&redir="
```

SPA 里 `cgiwt` 出现 **0 次**——它只管报名/排行/持仓查询，下单不在这里。

### ⚠️ 两套平台、多个资金账号、以及最关键的 trade.php 绑定

这是本项目**最容易踩、也最晚才搞清楚**的坑（2026-10-10 实测）：

同花顺模拟炒股有**两套并存的平台**，一个通行证账号下可以有**多个资金账号**：

| 平台 | 入口 | 说明 |
|---|---|---|
| 经典模拟炒股 | `moni.10jqka.com.cn/mncg/` | 个人练习 + **各个比赛**都挂在这里 |
| 新大赛平台 SPA | `moni.10jqka.com.cn/simulatedstock/mncg_school/` | 只管建赛/管理，实测对普通参赛者显示"暂无比赛" |

`/mncg/` 页面为每个资金账号渲染一条交易入口：

```
同花顺交易区          trade.php?usrid=120223589&token=a9ef...   ← 个人练习，20 万
珞珈山投资竞标赛26秋   trade.php?usrid=120223614&token=bb2e...   ← 比赛账号，100 万
```

**`trade.php?usrid=&token=` 是把 cgiwt 会话绑定到某个资金账号的唯一开关。**
不走过这条 URL，cgiwt 一律返回 `-1011 资金账号不存在`——哪怕 cookie 完全有效、
哪怕账号里确实有钱。我们最初就是卡在这里，误以为是 cookie 或开户问题。

所以保活流程必须包含绑定这一步（`BrowserSession.bind_trade_account()`）：
访问 `/mncg/` → 按比赛名关键字挑入口 → 走 trade.php → 收割绑定后的 cookie。
选错入口会绑到个人练习账号（20 万）而不是比赛账号（100 万），`.env` 的
`THS_COMPETITION` 关键字就是干这个的。

绑定成功后交易页还会直接给出**股东账号**，省得手动填：

```
股东代码: 沪A A546729970  深A 00171009627
```

### mkcode 映射与直觉相反

柜台的市场代码 `mkcode`：**沪=2、深=1**（实测 600519/601988/688111→2，
000001/300750/159915→1）。别按"沪 1 深 2"的直觉写死。见 `MKCODE_BY_MARKET`。

### 柜台行情 -99 是按股票的，不是账号级的

`qrystock` 对部分标的返回 `-99 暂时不提供[柜台查询证券行情(B)]功能的服务`。
实测 600519/000001 一次成功，300750/601988 重试三次仍 -99——即**按股票**开放，
不是账号没开服务，也不（只）是限流。两个后果：

1. **下单价格不能依赖柜台**，必须从行情数据源（akshare/efinance）拿，
   即 `ThsClient.price_source` 钩子。柜台行情只当加成（五档/可买量）。
2. **-99 响应里的 mkcode 不可信**（恒为 1），必须清空走市场映射兜底。

已知"柜台不报价"的股票记入 600s TTL 缓存（`_quote_disabled_until`），
避免每次下单白等退避重试。

### 滑块是同花顺自研 slicaptcha

登录风控弹的是 `captcha.10jqka.com.cn` 的 slicaptcha，不是第三方：

```
img#slicaptcha-img    背景，natural 340x195 → 显示 280x161
img#slicaptcha-block  拼图，natural 42x55，style="left:0; top:118px"
div#slider            手柄；约定 slider.left == block.left == moveX（css px，1:1）
#slicaptcha-icon      刷新按钮，失败重试时点它拿新题
```

两个实测要点：

- 图源 `//captcha.10jqka.com.cn/getImg?...` 是**协议相对**且对裸 HTTP 客户端 **403**，
  必须走浏览器上下文的请求通道（`context.request`，共享 cookie jar）。
- 缺口渲染成**提亮**（白色半透明剪影）而非暗化，所以 `dark` 特征反向；
  但 `edge`（剪影有描边）与融合结果仍然准确（实测 x=242 与肉眼一致）。
  均匀背景（如海面）上 `ncc` 会病态漂移，再次印证不能拿单特征当判据。

---

## 三、会话保活：正常情况下永远碰不到滑块

用 Playwright 的 **persistent context**（固定 `var/browser-profile`），upass 登录态
存在 profile 里能活很久。于是保活按代价从低到高分档：

```
cookie 还新鲜    → 什么都不做
cookie 变旧      → 无头访问交易页，让 chameleon.js 自己把新 v 写进 cookie，收割
                   （不碰密码、不碰滑块）        ← 日常走这一档
profile 登录态死 → 账密登录，可能触发滑块，自动解
滑块解不过       → headful 手动过一次，profile 记住，回到上一档
```

`v` 是 Chameleon 动态算的，所以续期方式是"让浏览器自己算"，比逆向它便宜得多。

---

## 四、滑块求解

移植自 `Q:\FullStack\slider-captcha-re`（该仓库实测：合成图 114/114，
超星 CXCaptcha 真实语料 11/11 一次命中，CAS/TAC DOM 测试各 20/20）。

**缺口检测**（`thsquant/session/slider.py`）三特征融合，纯 numpy + pillow，不需要 OpenCV：

| 特征 | 含义 | 权重 |
|---|---|---|
| `edge` | 拼图轮廓落在背景 Sobel 梯度上的平均响应 | 1.0 |
| `dark` | 外圈环带亮度 − 拼图内部亮度（缺口是暗化副本） | 0.35 |
| `ncc` | 拼图内部与背景同位置的归一化互相关 | 0.35 |

`dark` 必须降权：真实照片本身常有大片暗区（阴影、深色墙面），单独用暗度会系统性跑偏。
三个特征都做 min-max 归一化且方向都是"越大越好"——上游记录过一次四特征 invert 全传反
导致 6/6 全败的事故。

**轨迹合成**（`thsquant/session/track.py`）取自上游 docs/04 §7 的实测通过值：
抛物线过冲 10~30px、二次曲线时序、总时长 ≥300ms、70~110 点、抖动 x±5 / y±4、
`down → move… → up`。首点必须是真实按下点 `(0,0,dt=0)`，否则实机位移会系统性少几像素。

### 两个踩过的坑（已写进测试锁死）

**1. 不要做置信度门控。** 曾经用「edge 与 ncc 各自极大值是否吻合」当提交门控，
结果杂乱背景上 edge 裸 argmax 经常飞到完全无关的位置（真值 122 时给出 275，
真值 222 时给出 47），而**融合结果 43/43 正确、误差 ≤1px**。更要命的是门控本身是伪需求：
提交错一次浪费一次尝试，跳过它去刷新也浪费一次尝试，代价相同——门控只会导致永远不出手。
现在 `consensus` 只作诊断写日志，不做判据。

**2. 失败后不要微调。** 上游 docs/04 §2：服务端拒绝后继续拖旧图没有意义，
`+2px/-2px/+4px` 这种步进搜索会对旧图重复提交、对新图用旧坐标、触发频率风控。
正确流程是「一次拖拽 → 等结果 → 失败等新图 → 重新识别 → 最多 3 次 → 回退手动」。

---

## 五、风控

`config/risk.yaml` 是**硬约束**，Agent 的建议必须过这道闸，`llm_can_override_risk: false`。

一学期约 4 个月，目标 +20% ≈ 年化 60-80%。沪深300 长期年化 5-8%，所以这个目标
**拿不到 beta**，只能靠高换手 + 板块轮动 + 情绪周期择时。而能赚 20% 的仓位结构
同样能亏 15-20%，于是熔断线成了系统里最重要的数字：

| 档 | 回撤 | 强制仓位 | 冷静期 |
|---|---|---|---|
| L1 | −5% | 60% | 1 天 |
| L2 | −8% | 30% | 3 天，停止开新仓 + 推送告警 |
| L3 | −12% | 0% | 5 天，清仓停机，等人工介入 |

全自动系统最大的风险不是策略错，是**策略错了没人管**。

回测必须与实盘同规则：T+1、涨跌停不可成交（涨停买不进/跌停卖不出，否则打板类
策略回测收益虚高到不可信）、佣金万2.5最低5元、印花税卖出万5、过户费、滑点 10bp。

---

## 六、快速开始

```powershell
cd Q:\Python\ths-quant
pip install -r requirements.txt        # playwright 用本机 Chrome，无需下载浏览器

# 0. 接口哨兵（不需要账号，随时可跑）
python scripts/probe_api.py

# 1. 填 .env
copy .env.example .env                 # 填 THS_USERNAME / THS_PASSWORD

# 2. 首次登录。headful，滑块解不过你可以手工拖一下，profile 会记住
python scripts/login.py

# 3. 日常保活（开盘前跑，或交给调度器）
python scripts/refresh_session.py
python scripts/refresh_session.py --check

# 4. 带账号拉真实快照
python scripts/probe_api.py --auth

# 测试
python -m pytest tests/ -q
```

`.env` 与 `var/` 已在 `.gitignore` 里。**cookie 等于账号凭据，泄露 = 别人能操作你的模拟盘。**

---

## 七、目录

```
thsquant/
  session/
    slider.py         缺口检测器（厂商无关，只吃两张图）
    track.py          拖动轨迹合成
    browser.py        Playwright 持久化会话：登录 / 解滑块 / 收割 cookie
    cookies.py        凭据落盘（0600，原子写）
    refresh.py        分档保活 + 大赛平台 token 续期
  trade/
    client.py         mncg cgiwt 交易客户端（限流、dry_run、会话自检）
    models.py         混淆字段映射、SessionExpired / ProtocolError
  config.py           .env + risk.yaml
  data/  strategy/  risk/  agent/  backtest/  store/     ← 待建
config/risk.yaml      风控硬约束
scripts/              login / refresh_session / probe_api
tests/                86 项，全部离线
```

`SessionExpired` 与 `ProtocolError` 必须分开：会话失效的正确反应是重新登录，
接口形状变了（字段改名）的正确反应是**停下来报警**——重登一百次也不会让字段名变回来。

---

## 八、待建（按优先级）

| | 模块 | 说明 |
|---|---|---|
| ~~W2~~ | `backtest/engine.py` | ✅ 已建。日频、T+1、涨跌停、费用、熔断反馈；测试覆盖 |
| ~~W2~~ | `strategy/rotation.py` | ✅ 已建。动量轮动 + 均线风控 + 熔断 |
| ~~W2~~ | `data/market.py` | ✅ 已建。efinance 主源 + 腾讯/新浪兜底 + parquet 缓存 |
| ~~W3~~ | `risk/gate.py` | ✅ 已建。止损/熔断/集中度/T+1/整手 硬闸 |
| ~~W3~~ | `strategy/universe.py` | ✅ 已建。五类资产含港股 ETF，港股通个股带开关 |
| ~~W3~~ | `scripts/run.py` | ✅ 已建。低频调度（开盘+尾盘），默认 dry-run |
| W3 | `strategy/regime.py` | 情绪周期状态机。等拿到可靠历史宽度源再做，否则不可回测 |
| W3 | `agent/researcher.py` | LLM 候选池打分（只做研究，不做交易员） |
| W3 | `agent/reviewer.py` | 每晚归因报告 |

---

## 九、回测结论（诚实版，2026-10-10）

策略：**ETF/指数动量轮动 + 锚定指数均线风控 + 组合熔断**。月频调仓、20 日动量、
MA20 风控、持有动量前 3、熔断三档（-5%→60% / -8%→30% / -12%→0%）。

选 ETF 轮动而不是选股型情绪周期，是因为**情绪宽度（涨停家数）没有可靠历史源**
（乐咕只给当天），无法回测的策略不该上实盘。

### 近期窗口 2024-01 → 2026-10（668 交易日）

| | 总收益 | 年化 | maxDD | Sharpe | 学期(84d)中位 | 学期≥20% |
|---|---|---|---|---|---|---|
| **轮动+熔断** | **+49.98%** | **+15.96%** | -34.8% | 0.72 | +7.83% | **20.7%** |
| 轮动无熔断 | +21.65% | +7.42% | -45.8% | 0.40 | +7.84% | 19.7% |
| 买入持有 510300 | +26.99% | +9.12% | -16.3% | — | +2.68% | 3.9% |

### 全区间 2021-01 → 2026-10（1395 交易日，含结构性熊市）

| | 总收益 | 年化 | maxDD | Sharpe | 学期≥20% |
|---|---|---|---|---|---|
| **轮动+熔断（默认配置）** | **+65.61%** | **+9.23%** | **-15.96%** | **0.66** | 1.8% |
| 买入持有 510300 | -17.79% | -3.37% | -45.10% | — | 1.8% |

全区间跑赢基准 83 个百分点，且回撤只有基准的三分之一——这是熔断+防御资产轮动的功劳。
但注意全区间学期≥20% 只有 1.8%：2021-2024 大部分学期是熊市，任何 long-only 策略
那些学期都拿不到 20%。**这个指标衡量的是"赶上好学期的能力"，不是策略好坏。**

### 三个必须说清楚的结论

1. **熔断不是"少亏"，是收益来源。** 近期窗口里熔断把总收益从 +21.7% 抬到 +50.0%、
   回撤从 -45.8% 降到 -34.8%——跌时保住本金，反弹时才有子弹。
   这也是为什么 `risk.yaml` 的熔断线是全系统最重要的数字。
2. **"期末 20%" 历史上是约 1/5 概率事件**（近期窗口学期≥20% 占比 20.7%）。
   它不是期望值，是分布的右尾。能不能拿到取决于未来一学期的 regime；
   系统能做的是在牛市窗口满仓抓住它、在熊市窗口被熔断按在 -8~-12% 而不是 -40%。
3. **参数跨窗口不稳定，所以默认配置按"稳健"选。** 扫描里任一窗口的最优配置
   在另一窗口都明显变差（过拟合）。默认配置（月频/20日动量/MA20/k=3）是两个窗口
   都为正、全区间风险调整最优（Sharpe 0.66、DD -16%）的那组，
   而不是任一窗口收益最高的那组。

费用实测：月频 101 笔 / 3.3 万元（ETF 滑点按 3bp、股票 10bp、佣金万2.5最低5元）。
周频会把费用翻倍到 7 万+ 且动量衰减更快，**不要为了"更灵敏"改回周频**。

复现：

```powershell
python scripts/backtest_rotation.py                          # 推荐配置
python scripts/backtest_rotation.py --start 20210101         # 含熊市的全区间
python scripts/backtest_rotation.py --no-breaker            # 熔断对照
python scripts/sweep_rotation.py                             # 参数扫描
```

---

## 十、低频交易、港股与多 ETF（W3 已落地部分）

### 低频调度

`scripts/run.py` 一天只醒两次（默认 `09:35` 开盘分析+交易、`14:50` 尾盘检查），
其余时间睡觉。信号用**昨日及之前的收盘 bar** 计算、当日执行——既无未来函数，
也天然符合低频定位（不追日内噪音）。

```powershell
python scripts/run.py --once              # 跑一个周期，dry-run 不真下单
python scripts/run.py --once --live       # 真下单（模拟盘）
python scripts/run.py --loop              # 常驻，按时刻表醒
python scripts/run.py --loop --times 09:35,14:50
```

每次醒来：保活 → 快照 → 行情 → 信号 → **风控闸** → 执行 → 写 `report/*.md`。
权益高点记在 `var/state.json` 供熔断算回撤。报告就是课程报告的素材。

### 风控闸（risk/gate.py）

策略/Agent 的建议必须过这道**代码**闸（`llm_can_override_risk: false`），顺序：
止损 → 熔断 → 单票上限 → 类别上限 → 总仓上限 → T+1 → 整手。卖单排在买单前面
（先腾现金）。一个刻意的设计：**防御资产（货币/国债/黄金）豁免单票与类别上限**——
集中度帽子是为了限制个股特质风险，risk-off 满仓防御没有这种风险；
套 30% 帽子会把"100% 防御"砍成"30% 防御 + 70% 闲现金"。

### 港股与多 ETF

universe（`strategy/universe.py`）分五类，T+0/T+1 已标注：

| 类别 | 例子 | T+ |
|---|---|---|
| 宽基 ETF | 510300/510500/512100/159915/588000 | 1 |
| 行业 ETF | 512880 证券/512660 军工/512480 半导体… | 1 |
| 跨境·港股 ETF | 513130 恒生科技/513050 中概/510900 H股/159920 恒生/513100 纳指 | **0** |
| 防御 | 518880 黄金/511010 国债/511880 货币 | **0** |
| 港股通个股 | 00700 腾讯/00981 中芯/03690 美团/09988 阿里/01810 小米 | **0** |

港股数据源：实时走腾讯 `qt.gtimg.cn/q=hk00700`（字段布局与 A股相同，
但成交量单位是股、成交额是元）；历史走 `ak.stock_hk_daily`（新浪）——
**不要用 `ak.stock_hk_hist`，那是东财源，会被拒**。

### ⚠️ gddm 配对：下单最容易踩的坑

柜台要的不是股东代码串，而是**交易页 `select[name=gddm]` 下拉框的 (value, 股东代码串) 配对**：

```
value '1' ↔ 深A 00171009627      value '8' ↔ 沪HKA546729970
value '2' ↔ 沪A A546729970       value '9' ↔ 深HK00171009627
value ':' ↔ 北京Ａ股00171009627
```

交易页 JS 原样：`mkcode = select.val()`，`gdzh = option:selected.text().split(" ")[1]`，
且输入代码后用 qrystock 返回的 mkcode 去 set 这个 select。
**单发股东代码串会报 `-99 此股东帐户不存在|A546729970|...`**——我们最初就是这样失败的。

下拉框的 options 是 ajax 填充、时机极不稳（实测时有时无），所以 `bind_trade_account()`
用页面文本解析出的 gdzh_map 按固定 value↔标签 关系**构造** gddm_map，select 抓取只作校验。

已用"不可能成交的低价限价单→撤单"实测验证五种组合全部被柜台接受
（`scripts/validate_orders.py`）：

```
600519 沪A股票    mkcode=2 gdzh=A546729970   ✅
000001 深A股票    mkcode=1 gdzh=00171009627  ✅
513130 港股ETF    mkcode=2 gdzh=A546729970   ✅
159915 创业板ETF  mkcode=1 gdzh=00171009627  ✅
00700  港股通个股  mkcode=9 gdzh=00171009627  ✅  （港股通走深HK）
```

### live 开关

`.env` 里 `THS_LIVE=1` 开启真交易（模拟盘）；删掉或改 0 回 dry-run。
`--dry` 可临时强制 dry-run 覆盖开关。"是否真交易"是一个显式、可见、可随时关掉的开关。

---

## 十一、Agent workflow（调研→计划→审核→复盘）

回答"要不要让 agent 参与交易"：**要，但只作为"研究+否决"层，不做交易员。**
纯条件/动量交易天然追涨（买强势=买高处，回测 -35% 回撤就是代价）；让 LLM 直接下单更糟
（无稳定 alpha、幻觉、延迟成本高）。正确姿势是 harness 式的四段 workflow，且安全链**单调**：

```
规则信号(候选集) ⊇ 计划(plan) ⊇ 审核(review) ⊇ 风控闸(gate) ⊇ 执行(纯代码)
```

- **调研**（`workflow.research`）：对候选读行情证据（动量/距20日高/板块/当日宽度），
  产出 thesis + `chase`(追涨) 标记 + 事件风险 + 置信度。
- **计划**（`workflow.plan`）：只能在规则候选集内**再分配/放弃**，不能新增标的；
  集中度上限不在这里管（那是 gate 的职责，gate 才知道防御资产要豁免）。
- **审核**（`workflow.review`）：对抗式复核，代码强制 `approved ≤ planned`——
  **审核只能砍、不能加**。LLM 幻觉的最坏后果是少赚，不是多亏。
- **复盘**（`retro.py`）：归因 + 检验 thesis 是否成立，教训写进 `memory/lessons.md`，
  下一轮调研/计划会读回去。复盘不改交易，只改下一次的判断。

追涨防护有两道，**第一道不依赖 LLM**：规则级 chase 检测（20日涨超10%且贴新高、
或单日涨超7%）→ 审核 fallback 直接砍半；第二道才是审核 LLM。市场宽度同日否决
（`strategy/breadth.py`：上涨占比<35% 或 跌停≥涨停 → 禁新开仓）也是规则级的。

LLM 任何一环失败/超时/输出不合 schema → 该环回退规则实现。**agent 是增强项，
安全默认永远是纯规则。** 配置 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` 即启用，
不配则整套降级为规则。

### ⚠️ 权益口径：必须用总资产 zzc

柜台资金查询同时返回 `kyje`(可用)/`djje`(冻结)/`zjye`(资金余额)/`zzc`(总资产)。
算回撤、熔断、仓位**必须用 `zzc` 总资产**——挂单未成交时资金被冻结进 `djje`，
若只用 `kyje` 会把"可用资金骤降"误判成回撤腰斩（实测一笔 94.8 万挂单曾把回撤
误算成 -94.89% 触发清仓）。`snapshot()["equity"]` 已用 `zzc`。

---

## 十二、缝合成熟代码的取舍（2026-10 评估）

评估了一圈，结论是**只缝 MyTT，其余借用思想不搬代码**。理由：

| 项目 | 决定 | 理由 |
|---|---|---|
| **MyTT**（指标库） | ✅ 已缝合 | numpy+pandas 单文件、MIT、通达信/同花顺公式兼容。加了 RSI 超买过滤，A/B 回测是唯一在熊/牛两个窗口都改善 Sharpe+回撤的过滤，且正是"防追涨" |
| **TradingAgents**（多智能体） | 🧠 借思想 | 它的牛市/熊市研究员+辩论+风控分析师角色，已用单次调用实现成 workflow 的 bull/bear 字段+对抗式 review。整库是美股导向、重、需要一堆 API key，搬过来会丢掉我们验证过的同花顺执行层 |
| **vectorbt** | ⏭️ 跳过 | pandas+numba 矩阵化回测很强，但 license 有非商用限制、重；我们日频 ETF 轮动用自写引擎（T+1/涨跌停/费用/熔断，134 测试）足够且可审计 |
| **qlib** | ⏭️ 跳过 | pyqlib 因子挖掘+ML 模型，适合股票级因子研究，对 ETF 轮动是杀鸡用牛刀；且需要整套数据管线 |
| **backtrader** | ⏭️ 跳过 | 事件驱动回测+实盘，GPL 系 license、比我们向量化引擎慢；功能重叠 |
| **easytrader / THSTrader** | ⏭️ 跳过 | 我们已逆向出 cgiwt 纯 HTTP 接口（含 gddm 配对），比它们更干净；它们要么 pywinauto 脆弱、要么已停更 |

### 执行层反而比开源强

我们最该骄傲的是**执行层不是"简陋"，是硬货**：解决了 Chameleon WAF（登录必须真浏览器）、
slicaptcha 滑块求解、trade.php 资金账号绑定、gddm 下拉框配对——这些 easytrader/THSTrader
都没解决或已失效。真正简陋的是信号层和 agent 编排，而这轮用 MyTT + bull/bear 补上了。

### RSI 过滤的 A/B 结论

```
全区间(2021-26)   基线 +32.7%/Sharpe0.44   RSI过滤 +43.6%/Sharpe0.56   MACD趋势 -12.9%(熊市惨败)
近期(2024-26)     基线 +29.5%/DD-37.5%     RSI过滤 +28.3%/DD-15.7%     MACD趋势 +66.6%/Sharpe1.04
```

RSI 超买过滤默认开启（`use_rsi=True, rsi_max=70`）；MACD 趋势是 regime 赌博，默认关，
想激进可 `--use-macd` 开启。复现：`python scripts/compare_filters.py`。

---

## 十三、报告（日报/周报/PDF）与纸面荐股

老师要每周报告，所以把整套流程沉淀成可交付产物：

```powershell
python scripts/run.py --once --dry      # 每周期自动写 日报 report/daily-*.html + 台账
python scripts/report.py --week         # 周报 HTML（含纸面荐股刷新 + 上周表现）
python scripts/report.py --week --pdf   # 顺带出 A4 PDF
python scripts/report.py --pdf report/daily-xxx.html   # 任意 HTML 转 PDF
```

- **日报** = 调研/计划/审核/复盘 的"总结版"：KPI 卡片（总资产/回撤/熔断乘子/持仓数）、
  市场宽度、信号→审核后权重、审核意见、指令表、持仓表、近期教训 + 权益图。
- **周报** = 聚合本周权益曲线（含 510300 基准）、成交与费用时序、持仓快照、教训、
  纸面荐股、复盘结论 + 数据报表（周收益/累计/年化/最大回撤/Sharpe/费用）。
- **图表** matplotlib 内嵌 base64，**PDF** 用 Playwright（复用登录的 Chrome，无 weasyprint/GTK）。
- **数据源** 全部来自 `var/equity.jsonl` + `var/trades.jsonl`（追加写、可回溯）+ `memory/`，
  报告生成离线可重放、可随时补出。

**纸面荐股**（`agent/paper_picks.py`，`scripts/report.py --paper`）：agent 每周从
A股蓝筹+港股通候选池按「动量 + RSI 不超买 + 板块强度」评分出 3-4 只，写 `memory/paper_picks.md`，
LLM 配置时附 bull/bear 理由。**只做研究、不进实盘回路**——这是"加入炒股"的正确姿势：
个股 alpha 不可回测，但 agent 的信息优势在个股上才存在，于是只出纸面组合、周报跟踪盈亏，
不拿模拟盘真金白银赌个股暴雷。

### ⚠️ 会话绑定是短时效的

`trade.php` 的资金账号绑定会**独立于 cookie 过期**（表现仍是 -1011）。`ensure()` 现在
即便 cookie 新鲜也会实际探一次资金查询，绑定死了就强制重新绑定——不要只按 cookie 新鲜度
判断会话可用。

---

## 十四、Docker 部署（服务器 7×24）

```bash
docker compose up -d          # 构建并后台运行（挂载 var/ memory/ report/ .env）
docker compose logs -f app    # 看日志
```

要点：

- **浏览器**：容器里用 Playwright 自带 Chromium（`THS_BROWSER_CHANNEL=""`），root 跑加
  `THS_BROWSER_NO_SANDBOX=1`。`Dockerfile` 里 `playwright install --with-deps chromium`
  会自动装好浏览器与系统依赖。
- **状态持久化**：`var/`（cookie+浏览器 profile+台账）必须挂卷，否则每次重启都要重新登录。
- **.env** 挂进容器，`THS_LIVE` 决定是否真交易——服务器上建议先 `THS_LIVE=0` 跑 dry-run
  确认无误再改 1。
- **首次登录**：镜像默认 headless，滑块已能自动解。若遇到解不过的验证码，
  在本地跑 `python scripts/login.py`（headful）登录一次，把 `var/` 整个同步到服务器即可——
  persistent profile 的登录态是跨机器可迁移的。
- **周报**：调度器周五 15:30 自动跑 `generate_weekly(pdf=True)`（`run.py --weekly-time` 可调）。

headless 已实测全链路可用（绑定资金账号、收割 cookie、生成 PDF 全部无头通过，
`scripts/verify_headless.py`）。

---

## 十五、参考项目

**执行层**
[`Cfu4536/ths_simulated_API`](https://github.com/Cfu4536/ths_simulated_API)（cgiwt 接口逆向，本项目的协议基础）·
[`shidenggui/easytrader`](https://github.com/shidenggui/easytrader) 10.2k ·
[`nladuo/THSTrader`](https://github.com/nladuo/THSTrader) 811（App + uiautomator2，已停更）·
[`Guling-Pro/guling-trader`](https://github.com/Guling-Pro/guling-trader)（xiadan.exe → MCP）

**数据层**
[`akfamily/akshare`](https://github.com/akfamily/akshare) 22.9k ·
[`Micro-sheep/efinance`](https://github.com/Micro-sheep/efinance) 4.1k ·
[`mpquant/Ashare`](https://github.com/mpquant/Ashare) 3.9k ·
[`zsrl/pywencai`](https://github.com/zsrl/pywencai) 898（问财，现需 cookie）·
[`mpquant/MyTT`](https://github.com/mpquant/MyTT) 2.9k（同花顺/通达信公式移植）

**Agent 层**
[`TauricResearch/TradingAgents`](https://github.com/TauricResearch/TradingAgents) 110k ·
[`hsliuping/TradingAgents-CN`](https://github.com/hsliuping/TradingAgents-CN) 32k（A股数据源 + 国产 LLM）·
[`simonlin1212/TradingAgents-astock`](https://github.com/simonlin1212/TradingAgents-astock) 3.7k ·
[`oficcejo/aiagents-stock`](https://github.com/oficcejo/aiagents-stock) 2.0k ·
[`AoleiC/ai-mock-trade`](https://github.com/AoleiC/ai-mock-trade)（情绪周期状态机 + Claude Code/OpenCode Skill）·
[`AI4Finance-Foundation/FinRL`](https://github.com/AI4Finance-Foundation/FinRL) 16.6k

**回测**
[`akfamily/akquant`](https://github.com/akfamily/akquant) 2.4k ·
[`ling-0729/KHunter`](https://github.com/ling-0729/KHunter) 620 ·
[`qusong0627/QuantMind`](https://github.com/qusong0627/QuantMind) 1.7k（集成微软 Qlib）

**本地**
`Q:\FullStack\slider-captcha-re`（滑块求解研究仓库，检测器与轨迹参数的来源）·
`Q:\FullStack\chaoxing-re`（`docs/13-web-captcha-cxcaptcha.md` 四特征融合的原始推导）·
`Q:\FullStack\luotopia`（CAS / 天爱 TAC 无头求解的 Dart 实现）
