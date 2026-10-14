# 逆向过程（2026-10-10 实测）

同花顺模拟炒股的登录与交易链路逆向。这一节记录了项目最关键的逆向结论，改代码前先读。

## 交易接口：纯 cookie，无 WAF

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

### 嵌套错误码

顶层 `errorcode` 恒为 `0`，真正的 `-1011` 藏在 `result.qryzijin` 里：

```json
{"errorcode":0,"errormsg":"成功",
 "result":{"qryzijin":{"errorcode":-1011,"errormsg":"资金账号不存在。","result":null}}}
```

只看顶层的话，cookie 失效不会触发重登，而是在 `["result"]["data"]` 上炸成 KeyError。`ThsClient._section()` 专门处理这一层。

## 登录：被 Chameleon（瑞数系）挡住

`upass.10jqka.com.cn` 对未带动态令牌的请求返回 **401 + 挑战页**：

```html
<script src="//s.thsi.cn/js/chameleon/chameleon.1.7.min.1791598.js"></script>
<script>window.location.href="//upass.10jqka.com.cn/login?isIframe=1&redir=...";</script>
```

要求浏览器执行 chameleon.js 算出 cookie 再自重定向。线上同时存在 `1.7` 与 `1.13` 两个版本。逆向它需要数周量级的工程投入，而且每次版本升级就会失效，**不值得**。

所以：**登录交给真实浏览器，登录之后的一切走纯 HTTP。**

## 两套互不相干的凭据

| | 交易 cookie | 大赛平台 token |
|---|---|---|
| 域 | `mncg.10jqka.com.cn/cgiwt/*` | `moni.10jqka.com.cn/simulation-competition/*` |
| 形式 | `ticket`/`user`/`userid`/`v`/`PHPSESSID` | `accessToken`/`refreshToken` |
| 传递 | Cookie 头 | 请求头 `competitionAccessToken` |
| 过期信号 | 嵌套 `-1011` | body `code == 333` |
| 用途 | **下单** | 排行榜、持仓记录、收益统计 |

容易看漏的一点：`checkCookieInfo` 成功后，新 token 在**响应头** `accesstoken`/`refreshtoken` 里，不在 body。

## 两套平台、多个资金账号、trade.php 绑定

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

**`trade.php?usrid=&token=` 是把 cgiwt 会话绑定到某个资金账号的唯一开关。** 不走过这条 URL，cgiwt 一律返回 `-1011 资金账号不存在`——哪怕 cookie 完全有效、哪怕账号里确实有钱。最初就是卡在这里，误以为是 cookie 或开户问题。

保活流程必须包含绑定这一步（`BrowserSession.bind_trade_account()`）：访问 `/mncg/` → 按比赛名关键字挑入口 → 走 trade.php → 收割绑定后的 cookie。选错入口会绑到个人练习账号而不是比赛账号，`.env` 的 `THS_COMPETITION` 关键字就是干这个的。

绑定成功后交易页会直接给出股东账号：

```
股东代码: 沪A A546729970  深A 00171009627
```

## gddm 配对

柜台要的不是股东代码串，而是**交易页 `select[name=gddm]` 下拉框的 (value, 股东代码串) 配对**：

```
value '1' ↔ 深A 00171009627      value '8' ↔ 沪HKA546729970
value '2' ↔ 沪A A546729970       value '9' ↔ 深HK00171009627
value ':' ↔ 北京Ａ股00171009627
```

交易页 JS 原样：`mkcode = select.val()`，`gdzh = option:selected.text().split(" ")[1]`，且输入代码后用 qrystock 返回的 mkcode 去 set 这个 select。**单发股东代码串会报 `-99 此股东帐户不存在|A546729970|...`**。

下拉框的 options 是 ajax 填充、时机极不稳（实测时有时无），所以 `bind_trade_account()` 用页面文本解析出的 gdzh_map 按固定 value↔标签 关系**构造** gddm_map，select 抓取只作校验。

已用"不可能成交的低价限价单→撤单"实测验证五种组合全部被柜台接受（`scripts/validate_orders.py`）：

```
600519 沪A股票    mkcode=2 gdzh=A546729970   ✅
000001 深A股票    mkcode=1 gdzh=00171009627  ✅
513130 港股ETF    mkcode=2 gdzh=A546729970   ✅
159915 创业板ETF  mkcode=1 gdzh=00171009627  ✅
00700  港股通个股  mkcode=9 gdzh=00171009627  ✅  （港股通走深HK）
```

## mkcode 映射与直觉相反

柜台的市场代码 `mkcode`：**沪=2、深=1**（实测 600519/601988/688111→2，000001/300750/159915→1）。不要凭"沪 1 深 2"的直觉硬编码。见 `MKCODE_BY_MARKET`（现实现见 `_fallback_mkcode`）。

## 柜台行情 -99

`qrystock` 对部分标的返回 `-99 暂时不提供[柜台查询证券行情(B)]功能的服务`。实测是**限流 + 按股票**混合，两个后果：

1. **下单价格不能依赖柜台**，必须从行情数据源（akshare/efinance）拿，即 `ThsClient.price_source` 钩子。柜台行情只当加成（五档/可买量）。
2. **-99 响应里的 mkcode 不可信**（恒为 1），必须清空走市场映射兜底。

已知"柜台不报价"的标的记入 60s TTL 缓存（`_quote_disabled_until`），避免每次下单都空转退避重试。

## 滑块是同花顺自研 slicaptcha

登录风控弹的是 `captcha.10jqka.com.cn` 的 slicaptcha，不是第三方：

```
img#slicaptcha-img    背景，natural 340x195 → 显示 280x161
img#slicaptcha-block  拼图，natural 42x55，style="left:0; top:118px"
div#slider            手柄；约定 slider.left == block.left == moveX（css px，1:1）
#slicaptcha-icon      刷新按钮，失败重试时点它拿新题
```

两个实测要点：

- 图源 `//captcha.10jqka.com.cn/getImg?...` 是**协议相对**且对裸 HTTP 客户端 **403**，必须走浏览器上下文的请求通道（`context.request`，共享 cookie jar）。
- 缺口渲染成**提亮**（白色半透明剪影）而非暗化，所以 `dark` 特征反向；但 `edge`（剪影有描边）与融合结果仍然准确。均匀背景（如海面）上 `ncc` 会病态漂移，再次印证不能拿单特征当判据。

滑块求解移植自 `Q:\FullStack\slider-captcha-re`（合成图 114/114，超星真实语料 11/11，CAS/TAC 各 20/20）。缺口检测三特征融合（`edge` 1.0 / `dark` 0.35 / `ncc` 0.35），纯 numpy + pillow。轨迹合成：抛物线过冲 10~30px、≥300ms、70~110 点、抖动 x±5 / y±4。

## 会话保活

用 Playwright 的 **persistent context**（固定 `var/browser-profile`），upass 登录态存在 profile 里能活很久，按代价从低到高分档：

```
cookie 还新鲜    → 什么都不做
cookie 变旧      → 无头访问交易页，让 chameleon.js 自己把新 v 写进 cookie，收割
                   （不碰密码、不碰滑块）        ← 日常走这一档
profile 登录态死 → 账密登录，可能触发滑块，自动解
滑块解不过       → headful 手动过一次，profile 记住，回到上一档
```

`v` 是 Chameleon 动态算的，所以续期方式是"让浏览器自己算"，比逆向它便宜得多。

## 查询分段的盘中语义

2026-10-14 实测（对账功能开发时踩出来的）：

- `qryChedan`（委托查询，`cmd_qu_chedan`）**只含活动委托**——已成/已撤的单盘中就从列表消失，不是"当日全量委托"。拿它做"提交过什么"的对账会全是误报。
- `qryChengjiao`（成交查询，`cmd_qu_chengjiao`）存在且 errorcode=0，成交单在这里；**收盘清算后清空**（当晚查今早的成交为 0 行）。字段沿用 d_21xx 约定（d_2102 代码 / d_2109 方向），完整字段表待盘中带数据核实。
- 推论：盘中对账 = 活动委托 + 当日成交 两个来源合并；盘外两个列表都不可信，对账要么跳过要么抑制单向提示（`reconcile_day(suppress_ledger_only=...)`）。

## 参考项目

**执行层**：[`Cfu4536/ths_simulated_API`](https://github.com/Cfu4536/ths_simulated_API)（cgiwt 接口逆向，本项目的协议基础）· [`shidenggui/easytrader`](https://github.com/shidenggui/easytrader) 10.2k · [`nladuo/THSTrader`](https://github.com/nladuo/THSTrader) 811（App + uiautomator2，已停更）· [`Guling-Pro/guling-trader`](https://github.com/Guling-Pro/guling-trader)（xiadan.exe → MCP）

**数据层**：[`akfamily/akshare`](https://github.com/akfamily/akshare) 22.9k · [`Micro-sheep/efinance`](https://github.com/Micro-sheep/efinance) 4.1k · [`mpquant/Ashare`](https://github.com/mpquant/Ashare) 3.9k · [`zsrl/pywencai`](https://github.com/zsrl/pywencai) 898（问财，现需 cookie）· [`mpquant/MyTT`](https://github.com/mpquant/MyTT) 2.9k（同花顺/通达信公式移植）

**Agent 层**：[`TauricResearch/TradingAgents`](https://github.com/TauricResearch/TradingAgents) 110k · [`hsliuping/TradingAgents-CN`](https://github.com/hsliuping/TradingAgents-CN) 32k · [`simonlin1212/TradingAgents-astock`](https://github.com/simonlin1212/TradingAgents-astock) 3.7k · [`oficcejo/aiagents-stock`](https://github.com/oficcejo/aiagents-stock) 2.0k · [`AoleiC/ai-mock-trade`](https://github.com/AoleiC/ai-mock-trade) · [`AI4Finance-Foundation/FinRL`](https://github.com/AI4Finance-Foundation/FinRL) 16.6k

**回测**：[`akfamily/akquant`](https://github.com/akfamily/akquant) 2.4k · [`ling-0729/KHunter`](https://github.com/ling-0729/KHunter) 620 · [`qusong0627/QuantMind`](https://github.com/qusong0627/QuantMind) 1.7k（集成微软 Qlib）
