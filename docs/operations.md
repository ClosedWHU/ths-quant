# 操作手册

## 本地开发

```powershell
cd Q:\Python\ths-quant
pip install -r requirements.txt        # playwright 用本机 Chrome，无需下载浏览器

# 0. 接口哨兵（不需要账号，随时可跑）
python scripts/probe_api.py

# 1. 填 .env
copy .env.example .env                 # 填 THS_USERNAME / THS_PASSWORD

# 2. 首次登录。headful，滑块解不过可手工拖一下，profile 会记住
python scripts/login.py

# 3. 日常保活（开盘前跑，或交给调度器）
python scripts/refresh_session.py
python scripts/refresh_session.py --check

# 4. 带账号拉真实快照
python scripts/probe_api.py --auth

# 5. 跑一个周期（dry-run 不真下单）
python scripts/run.py --once --dry

# 测试
python -m pytest tests/ -q
```

`.env` 与 `var/` 已在 `.gitignore` 里。**cookie 等于账号凭据，泄露 = 别人能操作你的模拟盘。**

## 环境变量（.env）

| 键 | 说明 |
|---|---|
| `THS_USERNAME` / `THS_PASSWORD` | 同花顺通行证账号密码 |
| `THS_COMPETITION` | 比赛名关键字，用于选资金账号（如 `珞珈山`） |
| `THS_ZJZH` | 直接指定资金账号 usrid（二选一） |
| `THS_GDZH_SH` / `THS_GDZH_SZ` | 股东账号（空仓时无法自动发现才需要） |
| `THS_LIVE` | `1` 真交易（模拟盘），`0` dry-run |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | 启用 agent 研判（不配则纯规则） |
| `LLM_MODEL_RESEARCH` / `_PLAN` / `_REVIEW` / `_RETRO` / `_PAPER` | 分角色模型覆盖，不填回落 `LLM_MODEL` |
| `THS_BROWSER_CHANNEL` | `chrome` 本地系统 Chrome；空 = Playwright 自带 Chromium |
| `THS_BROWSER_HEADLESS` / `THS_BROWSER_NO_SANDBOX` | 浏览器 headless / 无沙箱开关 |

## 低频调度

`scripts/run.py` 平时在睡，只在这些时刻醒：

| 时刻 | 条件 | 动作 |
|---|---|---|
| 09:35 / 14:50 | 每个交易日 | 完整周期：保活 → 快照 → 信号 → 审核 → 风控 → 执行 |
| 盘中每 `watch_interval_sec`（默认 300s） | 交易日 9:30-15:00 | **兜底轮询**：只做止损/熔断降仓/废单清理，不追信号、不开新仓 |
| 15:30 | 周五 | 生成周报 + PDF |

完整周期做"调仓"（换 ETF、追动量信号）；兜底轮询只做"处置"（危险来了才动）。这样既能在极端行情下更快反应，又不会因为频繁轮询追涨杀跌、增加换手。信号仍用**昨日及之前的收盘 bar** 计算，无未来函数。

```powershell
python scripts/run.py --once              # 跑一个周期，dry-run 不真下单
python scripts/run.py --once --live       # 真下单（模拟盘）
python scripts/run.py --loop              # 常驻，按时刻表醒
python scripts/run.py --loop --times 09:35,14:50
python scripts/run.py --weekly-time 15:30 # 周五收盘后生成周报的时刻
```

兜底轮询的四类处置（见 `thsquant/risk/emergency.py`）：

- **个股止损**：实时价相对成本价浮亏 ≤ `stock_stop_loss`（默认 -5%）→ 卖出可用股。
- **熔断降仓**：组合回撤越过 `circuit_breaker` 档位 → 等比减到 `forced_total_pct`。
- **卖单重报**：卖单挂超 10 分钟未成交 → 撤销后按对手价（买一减两 tick）重报，每天每标的最多 2 次。卖出一律挂可成交限价——2026-10-13 的教训：按最新价挂的调仓卖单在弱市 35 分钟没成交，被当废单撤掉，结果只成交了买单腿。
- **废单清理**：其余挂单超过 `STALE_ORDER_SECONDS`（默认 30 分钟）未成交 → 撤销释放冻结资金。部成的卖单不自动重报（柜台查不到已成数量，重报全量会超卖），只走这里撤剩余。

全部**只卖不买**。权益高点与当日重报次数记在 `var/state.json`。

## Docker 部署（服务器 7×24）

```bash
docker compose up -d          # 构建并后台运行（挂载 var/ memory/ report/ .env）
docker compose logs -f app    # 看日志
```

要点：

- **浏览器**：容器里用 Playwright 自带 Chromium（`THS_BROWSER_CHANNEL=""`），root 跑加 `THS_BROWSER_NO_SANDBOX=1`。`Dockerfile` 里 `playwright install --with-deps chromium` 自动装好浏览器与系统依赖。
- **状态持久化**：`var/`（cookie+浏览器 profile+台账）必须挂卷，否则每次重启都要重新登录。
- **首次登录**：镜像默认 headless，滑块已能自动解。若遇到解不过的验证码，在本地跑 `python scripts/login.py`（headful）登录一次，把 `var/` 整个同步到服务器即可——persistent profile 的登录态是跨机器可迁移的。
- **周报**：调度器周五 15:30 自动跑 `generate_weekly(pdf=True)`。
- headless 已实测全链路可用（`scripts/verify_headless.py`）。

### 镜像配置

国内服务器实测可用的镜像源（清华对数据中心 IP 403）：

| 用途 | 镜像 | 配置位置 |
|---|---|---|
| apt | `mirrors.aliyun.com` | Dockerfile `APT_MIRROR` |
| pip | `mirrors.aliyun.com/pypi/simple` | Dockerfile `PIP_INDEX_URL` |
| Playwright 浏览器 | `cdn.npmmirror.com/binaries/playwright` | Dockerfile `PLAYWRIGHT_DOWNLOAD_HOST` |
| Docker registry | `docker.m.daocloud.io` | 服务器 `/etc/docker/daemon.json` |

构建时可用 `--build-arg` 覆盖任一镜像。pip 层加了 `--mount=type=cache`，改 requirements 后重建不会整包重下。

## 下单链路验证

`scripts/validate_orders.py` 用"不可能成交的低价限价单 → 撤单"验证 mkcode/gdzh 配对，覆盖沪/深股票、沪/深 ETF、港股通五种组合，零成交风险。

## 对账与成交确认（自动）

- 每周期开始自动对账：台账当日 live/live-watch 提交 vs 柜台当日委托，差异写进日志与报告"对账提示"节。只提示不自动处置——手工单是合法的，先审计后动手。
- 提交后轮询成交确认（90s 到终态）；柜台查不到合同号的标 ❓待核（unknown），绝不默认成功或失败——"以为失败实际成功"会导致重复下单。
- 下单时会话失效自动重绑重试一次，重试前查最近 3 分钟同向活跃委托防双发。
- 盘中兜底对挂超 10 分钟的卖单撤了按对手价重报（每天每标的限 2 次），卖单一律挂"买一价减两 tick"的可成交限价。

## 评估与审计工具

```powershell
python scripts/backtest_stats.py            # bootstrap显著性/蒙特卡洛回撤/walk-forward/tearsheet
python scripts/replay_llm.py --max-dates 4  # LLM 否决层反事实回放（纯规则 vs 规则+LLM）
```

- `backtest_stats.py` 产出 `var/backtest_stats.json`（周报自动引用）与 `report/tearsheet-*.html`；装了 quantstats 额外出扩展版。
- `replay_llm.py` 在历史调仓日网格上重放两条决策臂（point-in-time：证据只用当日之前的 bar，教训按日期截断），prompt/response 全量快照到 `var/replay/snapshots/`，断点续跑，汇总在 `var/replay/summary.md`（含被砍标的按置信度分桶的 alpha 校准）。
- 决策台账 `memory/decisions.jsonl`：每周期自动记录 信号→计划→审核 的权重收缩链与理由，T+5 交易日自动结算相对基准的 alpha；否决质量统计（砍对率、edge 区分度）在 `memory/decision_stats.md`，周报引用。
