# 报告（日报 / 周报 / PDF）

老师要每周报告，所以把整套流程沉淀成可交付产物。

```powershell
python scripts/run.py --once --dry      # 每周期自动写 日报 report/daily-*.html + 台账
python scripts/report.py --week         # 周报 HTML（含纸面荐股刷新 + 上周表现）
python scripts/report.py --week --pdf   # 顺带出 A4 PDF
python scripts/report.py --pdf report/daily-xxx.html   # 任意 HTML 转 PDF
```

## 日报

调研/计划/审核/复盘 的"总结版"：

- KPI 卡片（总资产 / 回撤 / 熔断乘子 / 持仓数）
- 市场宽度、信号→审核后权重、审核意见、指令表、持仓表、近期教训
- 权益曲线图（有数据时）

## 周报

聚合本周：

- 数据报表：周收益 / 累计 / 年化 / 最大回撤 / Sharpe / 费用
- 权益曲线（含 510300 基准）、成交与费用时序图、持仓快照
- 教训、纸面荐股、复盘结论

## 技术

- **图表** matplotlib 内嵌 base64。
- **PDF** 用 Playwright（复用登录的浏览器，无 weasyprint/GTK）。
- **数据源** 全部来自 `var/equity.jsonl` + `var/trades.jsonl`（追加写、可回溯）+ `memory/`，报告生成离线可重放、可随时补出。
