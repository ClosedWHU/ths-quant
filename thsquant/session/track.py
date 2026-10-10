"""拖动轨迹合成。

参数取自 Q:\\FullStack\\slider-captcha-re\\docs\\04-实机注意事项.md §7（天艾 TAC 实测通过值）：

    形状    抛物线过冲 10~30px
    时序    二次曲线，总时长 >= 300ms
    抖动    x ±5px，y ±4px
    序列    down → move… → up

同一条链路里，天艾必须**手工合成 trackList 数据**提交——用页内 DOM 事件驱动厂商 JS
即使缺口识别准确、拖动位置正确，服务端也 100% 拒绝。反过来超星 CXCaptcha 完全不校验
轨迹（coordinate 恒为 []）。所以这里同时给出两种产物：

  synthesize()      → 点列，喂 page.mouse.move() 走真实浏览器事件
  to_track_list()   → {x,y,type,t} 字典列，直接 POST 给要数据的厂商

docs/04 §4 的坑必须守住：**轨迹第一个点就是真实按下点，dt=0**。
如果从加速段第一个采样点开始，按下事件已经偏移了几像素，mouseup 即使到达目标坐标，
实际位移也会少几像素——mock 测试因为 ±5px 容差能过，实机会显著掉成功率。
"""

from __future__ import annotations

import random
from dataclasses import dataclass

# 上游实测通过区间，不要调出这个范围
MIN_POINTS = 70
MAX_POINTS = 110
MIN_DURATION_MS = 300

OVERSHOOT_RANGE = (10.0, 30.0)
JITTER_X = 5.0
JITTER_Y = 4.0


@dataclass(frozen=True)
class TrackPoint:
    """相对按下点的位移。dx/dy 是 CSS 像素，dt 是距按下的毫秒数。"""

    dx: float
    dy: float
    dt: int


def _ease_out_cubic(t: float) -> float:
    """加速起步、减速收尾。人手拖动的典型速度曲线。"""
    return 1.0 - (1.0 - t) ** 3


def synthesize(distance: float,
               *,
               overshoot: float | None = None,
               duration_ms: int = 0,
               jitter_x: float = JITTER_X,
               jitter_y: float = JITTER_Y,
               n_points: int = 0,
               seed: int | None = None,
               ) -> list[TrackPoint]:
    """生成一条从 0 拖到 distance 的轨迹。

    distance     目标位移（CSS px），必须 > 0
    overshoot    过冲量，None 时在 10~30px 随机。设 0 可关闭过冲（不推荐）
    duration_ms  总时长，0 表示按点数自动定（>= 300ms）
    seed         传入可复现，写测试时用
    """
    if distance <= 0:
        raise ValueError(f"distance must be positive, got {distance}")
    rng = random.Random(seed)

    if overshoot is None:
        # 短距离拖动过冲要相应变小，30px 过冲配 20px 行程会假得离谱
        cap = max(2.0, min(OVERSHOOT_RANGE[1], distance * 0.35))
        overshoot = rng.uniform(min(OVERSHOOT_RANGE[0], cap), cap)
    overshoot = max(0.0, min(overshoot, distance * 0.6))

    n = n_points or rng.randint(MIN_POINTS, MAX_POINTS)
    n = max(n, MIN_POINTS)
    total = duration_ms or max(MIN_DURATION_MS, int(n * rng.uniform(4.0, 6.5)))

    # 过冲段占 78% 的时间，回拉段占 22%——回拉是"发现拖过头了往回带"，比去程慢
    split_t = 0.78
    n_fwd = max(2, int(n * split_t))
    n_back = n - n_fwd
    peak = distance + overshoot

    pts: list[TrackPoint] = [TrackPoint(0.0, 0.0, 0)]
    y_drift = 0.0

    def next_y() -> float:
        nonlocal y_drift
        # y 做有界随机游走，收尾拉回 0，避免最后停在斜上方
        y_drift += rng.uniform(-jitter_y * 0.35, jitter_y * 0.35)
        y_drift = max(-jitter_y, min(jitter_y, y_drift))
        return y_drift

    for i in range(1, n_fwd):
        t = i / n_fwd
        x = peak * _ease_out_cubic(t)
        x += rng.uniform(-jitter_x, jitter_x) * (1.0 - t)  # 越接近目标抖动越小
        dt = int(total * split_t * t)
        pts.append(TrackPoint(min(x, peak), next_y(), dt))

    pts.append(TrackPoint(peak, next_y(), int(total * split_t)))

    for j in range(1, n_back + 1):
        t = j / n_back
        x = peak + (distance - peak) * t
        if j < n_back:
            x += rng.uniform(-jitter_x * 0.4, jitter_x * 0.4)
        dt = int(total * split_t + total * (1 - split_t) * t)
        pts.append(TrackPoint(x, next_y() * (1.0 - t), dt))

    # 最后一点必须精确落在 distance、y 归零、时间收满
    pts[-1] = TrackPoint(float(distance), 0.0, total)
    return pts


def to_track_list(points: list[TrackPoint],
                  *,
                  start_x: float = 0.0,
                  start_y: float = 0.0,
                  space_scale: float = 1.0,
                  ) -> list[dict]:
    """转成厂商上报格式 {x, y, type, t}。

    type: down / move / up（天艾 TAC 的字段名，别的厂商按需改）
    space_scale: 上报空间与识别空间的比。上游天艾是「识别在 600×360、
                 上报在 300×180」，即 0.5；不缩放时传 1.0。
    """
    out = []
    n = len(points)
    for i, p in enumerate(points):
        if i == 0:
            kind = "down"
        elif i == n - 1:
            kind = "up"
        else:
            kind = "move"
        out.append({
            "x": round((start_x + p.dx) * space_scale, 2),
            "y": round((start_y + p.dy) * space_scale, 2),
            "type": kind,
            "t": p.dt,
        })
    return out


def validate(points: list[TrackPoint], distance: float) -> list[str]:
    """自检。返回问题列表，空列表代表合格。写测试和排查实机掉成功率时用。"""
    problems: list[str] = []
    if len(points) < MIN_POINTS:
        problems.append(f"点数 {len(points)} < {MIN_POINTS}")
    if len(points) > MAX_POINTS * 1.5:
        problems.append(f"点数 {len(points)} 过多")
    if points[0].dt != 0 or points[0].dx != 0.0:
        problems.append("首点必须是真实按下点 (0,0,dt=0)")
    total_ms = points[-1].dt
    if total_ms < MIN_DURATION_MS:
        problems.append(f"总时长 {total_ms}ms < {MIN_DURATION_MS}ms")
    if abs(points[-1].dx - distance) > 0.01:
        problems.append(f"末点 dx={points[-1].dx} 未精确落在 {distance}")
    dts = [p.dt for p in points]
    if any(b < a for a, b in zip(dts, dts[1:])):
        problems.append("时间戳非单调递增")
    steps = [abs(b.dx - a.dx) for a, b in zip(points, points[1:])]
    if steps and max(steps) > distance * 0.5:
        problems.append(f"存在瞬移：单步 {max(steps):.1f}px")
    if max(abs(p.dy) for p in points) > JITTER_Y + 0.01:
        problems.append("y 抖动超出 ±4px")
    return problems
