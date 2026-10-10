"""轨迹合成的测试。

守的是上游 docs/04 §4 和 §7 里那几条实测结论：
  * 首点必须是真实按下点 (0,0,dt=0)，否则实机位移会系统性少几像素
  * 总时长 >= 300ms，点数 70~110，不能瞬移
  * 末点必须精确落在目标距离
  * y 抖动不超过 ±4px
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.session.track import (JITTER_Y, MAX_POINTS, MIN_DURATION_MS,
                                    MIN_POINTS, synthesize, to_track_list,
                                    validate)


@pytest.mark.parametrize("distance", [20.0, 55.5, 120.0, 274.0])
def test_passes_self_validation(distance):
    pts = synthesize(distance, seed=7)
    assert validate(pts, distance) == []


def test_first_point_is_true_origin():
    """docs/04 §4：从加速段第一个采样点开始会让实机位移少几像素。"""
    pts = synthesize(150.0, seed=1)
    assert pts[0].dx == 0.0
    assert pts[0].dy == 0.0
    assert pts[0].dt == 0


def test_last_point_exact():
    pts = synthesize(183.7, seed=2)
    assert pts[-1].dx == pytest.approx(183.7)
    assert pts[-1].dy == 0.0


def test_point_count_and_duration():
    pts = synthesize(100.0, seed=3)
    assert MIN_POINTS <= len(pts) <= MAX_POINTS
    assert pts[-1].dt >= MIN_DURATION_MS


def test_monotonic_time():
    pts = synthesize(90.0, seed=4)
    dts = [p.dt for p in pts]
    assert dts == sorted(dts)


def test_no_teleport():
    pts = synthesize(200.0, seed=5)
    steps = [abs(b.dx - a.dx) for a, b in zip(pts, pts[1:])]
    assert max(steps) < 200.0 * 0.5


def test_overshoot_happens():
    """默认要过冲，然后回拉。没有过冲的轨迹在风控眼里像机器。"""
    pts = synthesize(150.0, seed=6)
    peak = max(p.dx for p in pts)
    assert peak > 150.0, f"未过冲，峰值 {peak}"
    assert peak < 150.0 * 1.6, f"过冲过头 {peak}"


def test_y_jitter_bounded():
    pts = synthesize(120.0, seed=8)
    assert max(abs(p.dy) for p in pts) <= JITTER_Y + 1e-9


def test_deterministic_with_seed():
    a = synthesize(100.0, seed=42)
    b = synthesize(100.0, seed=42)
    assert [(p.dx, p.dy, p.dt) for p in a] == [(p.dx, p.dy, p.dt) for p in b]


def test_rejects_nonpositive_distance():
    with pytest.raises(ValueError):
        synthesize(0.0)
    with pytest.raises(ValueError):
        synthesize(-10.0)


def test_short_distance_overshoot_is_scaled_down():
    """20px 的行程配 30px 过冲会假得离谱，过冲要按行程收敛。"""
    pts = synthesize(20.0, seed=9)
    peak = max(p.dx for p in pts)
    assert peak < 20.0 + 20.0 * 0.6 + 1e-6


def test_to_track_list_endpoints():
    pts = synthesize(80.0, seed=10)
    tl = to_track_list(pts, start_x=100.0, start_y=200.0)
    assert len(tl) == len(pts)
    assert tl[0]["type"] == "down"
    assert tl[-1]["type"] == "up"
    assert all(p["type"] == "move" for p in tl[1:-1])
    assert tl[0]["x"] == pytest.approx(100.0)
    assert tl[0]["y"] == pytest.approx(200.0)
    assert tl[-1]["x"] == pytest.approx(180.0)


def test_space_scale():
    """天爱那种「识别在 600×360、上报在 300×180」的场景要能缩放。"""
    pts = synthesize(100.0, seed=11)
    tl = to_track_list(pts, space_scale=0.5)
    assert tl[-1]["x"] == pytest.approx(50.0)


def test_validate_catches_bad_track():
    from thsquant.session.track import TrackPoint
    bad = [TrackPoint(5.0, 0.0, 10), TrackPoint(50.0, 0.0, 20)]
    problems = validate(bad, 50.0)
    assert any("点数" in p for p in problems)
    assert any("首点" in p for p in problems)
    assert any("时长" in p for p in problems)
