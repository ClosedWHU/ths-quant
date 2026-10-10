"""ths-quant —— 同花顺模拟炒股 Agent 量化系统。

分层：
    session   登录 / cookie 保活 / 滑块求解
    trade     mncg 交易接口
    data      行情与基本面
    strategy  信号（指标、情绪周期、板块轮动）
    risk      硬约束风控，LLM 不可覆盖
    agent     LLM 研究员与复盘员
    backtest  回测
    store     本地持仓与流水

设计原则：**信号和仓位由代码算，LLM 不直接决定买卖。**
LLM 只做研究（读公告/舆情/研报→候选池打分）和复盘（归因→回灌 memory）。
"""

__version__ = "0.1.0"
