# Agent workflow 与纸面荐股

回答"要不要让 agent 参与交易"：**要，但只作为"研究+否决"层，不做交易员。** 纯条件/动量交易天然追涨（买强势=买高处，回测 -35% 回撤就是代价）；让 LLM 直接下单更糟（无稳定 alpha、幻觉、延迟成本高）。正确的做法是 harness 式的四段 workflow，且安全链**单调**：

```
规则信号(候选集) ⊇ 计划(plan) ⊇ 审核(review) ⊇ 风控闸(gate) ⊇ 执行(纯代码)
```

## 四段式

- **调研**（`workflow.research`）：对候选读行情证据（动量/距 20 日高/板块/当日宽度），产出 thesis + `chase`(追涨) 标记 + 事件风险 + 置信度，以及多头 `bull_case` / 空头 `bear_case`（借鉴 TradingAgents 的牛熊辩论，用单次调用实现）。
- **计划**（`workflow.plan`）：只能在规则候选集内**再分配/放弃**，不能新增标的；集中度上限不在这里管（那是 gate 的职责）。
- **审核**（`workflow.review`）：对抗式复核，代码强制 `approved ≤ planned`——**审核只能砍、不能加**。
- **复盘**（`retro.py`）：归因 + 检验 thesis 是否成立，教训写进 `memory/lessons.md`，下一轮调研/计划会读回去。复盘不改交易，只改下一次的判断。

## 追涨防护两道

第一道不依赖 LLM：规则级 chase 检测（20 日涨超 10% 且贴新高、或单日涨超 7%）→ 审核 fallback 直接砍半；第二道才是审核 LLM。市场宽度同日否决（`strategy/breadth.py`）也是规则级的。

## 回退

LLM 任何一环失败/超时/输出不合 schema → 该环回退规则实现。**agent 是增强项，安全默认永远是纯规则。** 配置 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` 即启用，不配则整套降级为规则。

五个调用点可以分角色配模型（`LLM_MODEL_RESEARCH` / `_PLAN` / `_REVIEW` / `_RETRO` / `_PAPER`，不填回落 `LLM_MODEL`）。按推理强度分配：调研（多空对抗，最重）用最强模型；计划/审核（数值约束 + 对抗复核，输出被代码强制单调收缩，容错好）用快而稳的；复盘重文笔、周报文案纯装饰，用便宜的。原则是**只有调研值得为智力付费**，其余环节的幻觉后果都被代码封顶。

## 纸面荐股

`agent/paper_picks.py`（`scripts/report.py --paper`）：agent 每周从 A 股蓝筹 + 港股通候选池按「动量 + RSI 不超买 + 板块强度」评分出 3-4 只，写 `memory/paper_picks.md`，LLM 配置时附 bull/bear 理由。

**只做研究、不实际下单**——这是"加入炒股"的正确方式：个股 alpha 不可回测，但 agent 的信息优势在个股上才存在，于是只出纸面组合、周报跟踪盈亏，不用模拟盘资金去赌个股的暴雷风险。
