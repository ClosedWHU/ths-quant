# ths-quant

同花顺模拟炒股 Agent 量化系统。针对课程投资模拟盘（初始资金 100 万）的全自动低频交易系统，覆盖登录、信号、风控、下单、报告全流程。

> **仅供学习研究，不构成任何投资建议。只接模拟盘，绝不接实盘。**

## 它是什么

一套跑在同花顺**网页版模拟炒股**上的迷你量化系统，几个关键设计：

- **执行层自研**：绕过同花顺的 Chameleon WAF、滑块验证码（slicaptcha）、`trade.php` 资金账号绑定、`gddm` 配对，全程纯 HTTP 下单。
- **LLM 不做交易员**：信号由可回测的规则层计算，Agent 只做「调研 → 计划 → 审核 → 复盘」，且审核只能减仓、不能加仓。
- **风控由代码执行**：止损、熔断、集中度、T+1 限制都是硬性规则，LLM 不可覆盖。
- **输出老师要的报告**：日报、周报、PDF、纸面荐股，自动生成。

## 特性

- 同花顺账密登录 + 滑块自动求解（headless）
- ETF / 港股 / 港股通多资产轮动
- 组合熔断 + 市场宽度同日否决
- Agent 四段式 workflow（调研/计划/审核/复盘）
- 日报 / 周报 / PDF 报告
- Docker 一键部署

## 快速开始

### 本地

```bash
pip install -r requirements.txt
cp .env.example .env        # 填 THS_USERNAME / THS_PASSWORD
python scripts/login.py     # 首次登录（headful，可手工过滑块）
python scripts/run.py --once --dry   # 跑一个周期（dry-run）
python -m pytest tests -q            # 149 项测试
```

### Docker（服务器）

```bash
docker compose up -d
docker compose logs -f app
```

`.env` 里 `THS_LIVE=1` 开启真交易（模拟盘），默认 `0` 为 dry-run。

## 文档

| 文档 | 内容 |
|---|---|
| [architecture](docs/architecture.md) | 架构分层、安全链、目录结构 |
| [reverse-engineering](docs/reverse-engineering.md) | 同花顺登录/交易接口逆向全过程 |
| [pitfalls](docs/pitfalls.md) | 踩坑与避坑指南 |
| [strategy-and-backtest](docs/strategy-and-backtest.md) | 策略、回测结论、第三方库取舍 |
| [agent-workflow](docs/agent-workflow.md) | Agent 四段式 workflow 与纸面荐股 |
| [reporting](docs/reporting.md) | 日报 / 周报 / PDF 报告 |
| [operations](docs/operations.md) | 详细操作手册与 Docker 部署 |

## 目录

```
thsquant/
  session/    登录、滑块求解、cookie 保活、资金账号绑定
  trade/      mncg cgiwt 交易客户端
  data/       行情（efinance 主源 + 腾讯/新浪兜底）
  strategy/   动量轮动 + 风控过滤 + 可投资宇宙
  risk/       下单前风控闸
  agent/      LLM 调研/计划/审核/复盘 + 纸面荐股
  backtest/   回测引擎
  report/     日报/周报渲染
  store/      权益与成交台账
scripts/       入口脚本（login / run / report / backtest …）
config/risk.yaml  风控参数
```

## 许可证

MIT（依赖库按各自许可证）。仓库私有，未公开发布。

## 参考

见 [docs/reverse-engineering.md](docs/reverse-engineering.md#参考项目)。
