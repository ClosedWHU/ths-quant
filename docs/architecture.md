# 架构

## 分层

调研 GitHub 上同花顺 + LLM Agent 量化生态后确定分层。关键结论是 **LLM 不做交易员**：它在 A 股短线择时上没有稳定 alpha，延迟大、成本高、会幻觉。LLM 只做研究员（读公告/舆情/研报 → 候选池打分 + 可写进报告的理由）和复盘员（归因 → 回灌 memory）。信号和仓位由代码算，LLM 的输出必须过风控闸才能变成订单。

```
akshare / efinance / Ashare ─┐
pywencai（问财自然语言选股）  ├─→ 信号层  MyTT 指标 + 情绪周期状态机 + 板块轮动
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

## 安全链

Agent 输出到下单的链条是**单调收缩**的，且每一步收缩都由代码强制，不信任 LLM：

```
规则信号(候选集) ⊇ 计划(plan) ⊇ 审核(review) ⊇ 风控闸(gate) ⊇ 执行(纯代码)
```

- 计划只能在规则候选集内再分配/放弃，不能新增标的。
- 审核只能砍、不能加（代码强制 `approved ≤ planned`）。
- 风控闸做最后的止损/熔断/集中度/T+1 硬约束。

LLM 幻觉的最坏后果是**少赚，不是多亏**。

## 目录结构

```
thsquant/
  session/
    slider.py         缺口检测器（厂商无关，只吃两张图）
    track.py          拖动轨迹合成
    browser.py        Playwright 持久化会话：登录 / 解滑块 / 收割 cookie
    cookies.py        凭据落盘（0600，原子写）
    refresh.py        分档保活 + 资金账号绑定 + 大赛平台 token 续期
  trade/
    client.py         mncg cgiwt 交易客户端（限流、dry_run、会话自检）
    models.py         混淆字段映射、SessionExpired / ProtocolError
  data/
    market.py         efinance 主源 + 腾讯/新浪兜底 + parquet 缓存
  strategy/
    rotation.py       动量轮动 + MA20 风控 + 熔断 + RSI 过滤
    breadth.py        市场宽度同日否决
    universe.py       可投资宇宙（含港股 ETF / 港股通）
  risk/
    gate.py           下单前风控闸
  agent/
    llm.py            OpenAI 兼容 LLM 客户端
    workflow.py       调研 → 计划 → 审核
    retro.py          复盘
    paper_picks.py    纸面荐股
    memory.py         教训 / 计划 / 持仓逻辑落盘
  backtest/
    engine.py         日频回测（T+1/涨跌停/费用/熔断反馈）
  report/
    charts.py         matplotlib 出图
    render.py         HTML 渲染 + PDF
    builders.py       日报/周报组装
    weekly.py         周报生成
  store/
    ledger.py         权益与成交台账（JSONL 追加）
config/
  risk.yaml           风控参数（硬约束）
scripts/
  login.py            首次登录
  refresh_session.py  保活
  run.py              低频调度
  report.py           周报生成
  backtest_rotation.py / sweep_rotation.py / compare_filters.py
  validate_orders.py  下单链路验证（安全限价单）
tests/                149 项，全部离线
```

## 异常分类

`SessionExpired` 与 `ProtocolError` 必须分开：会话失效的正确反应是重新登录；接口形状变了（字段改名）的正确反应是**停下来报警**——重登一百次也不会让字段名变回来。
