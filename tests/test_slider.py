"""缺口检测器的合成图测试。

方法照搬 Q:\\FullStack\\slider-captcha-re 的做法（docs/13 §9）：**不依赖网络**，
用已知真值的合成图验证——把纹理图在指定偏移处剪出拼图，再对背景同一区域做暗化，
然后断言检测结果与真值相差在容差内。

这样能在不碰同花顺一次请求的前提下，确认移植过来的检测器逻辑没写错。
上游同一套算法的实测成绩：合成图 114/114，真实语料 11/11。
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.session.slider import DEFAULT_MIN_MARGIN, detect, opaque_bounds

BG_W, BG_H = 320, 160
PIECE_W, PIECE_H = 46, 46
DARKEN = 0.4  # 缺口渲染成原图的暗化副本
TOL_PX = 4


def make_texture(seed: int) -> np.ndarray:
    """造一张有真实梯度的纹理图。

    纯色或平滑渐变会让 edge/ncc 全部失效，测不出东西。这里叠加多频正弦 +
    随机斑块，模拟照片的局部纹理。
    """
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:BG_H, 0:BG_W].astype(np.float32)
    img = np.zeros((BG_H, BG_W, 3), np.float32)
    for c in range(3):
        f1, f2 = rng.uniform(0.02, 0.12), rng.uniform(0.05, 0.25)
        ph = rng.uniform(0, 6.28)
        img[:, :, c] = (
            90 + 45 * np.sin(xx * f1 + ph) + 35 * np.cos(yy * f2 + ph * 0.7)
            + rng.normal(0, 14, (BG_H, BG_W))
        )
    # 随机斑块，制造强边缘
    for _ in range(18):
        cx, cy = rng.integers(10, BG_W - 10), rng.integers(10, BG_H - 10)
        r = int(rng.integers(6, 22))
        val = rng.integers(30, 230)
        m = ((xx - cx) ** 2 + (yy - cy) ** 2) <= r * r
        img[m] = val
    return np.clip(img, 0, 255).astype(np.uint8)


def synth(seed: int, gap_x: int, gap_y: int, strip: bool = False):
    """合成一对 (背景, 拼图)，并返回**检测器语义下的真值**。

    真值不是 gap_x 本身：detect() 返回的是拼图**不透明包围盒左上角**应落在背景上
    的位置。圆形拼图在切片里左边距约 2px，所以真值是 gap_x + bounds_x。
    直接拿 gap_x 当真值会让 2px 的系统偏差被容差吃掉——那正是实机上最容易
    变成"每次都差一点"的 bug。

    strip=True 时拼图是整条竖带（56×160，同花顺/超星那种），
    False 时是独立小块（更接近天爱/CAS）。
    """
    tex = make_texture(seed).astype(np.float32)

    if strip:
        piece_full = np.zeros((BG_H, PIECE_W, 4), np.uint8)
        y0, y1 = max(0, gap_y), min(BG_H, gap_y + PIECE_H)
        piece_full[y0:y1, :, :3] = tex[y0:y1, gap_x:gap_x + PIECE_W].astype(np.uint8)
        piece_full[y0:y1, :, 3] = 255
        bg = tex.copy()
        bg[y0:y1, gap_x:gap_x + PIECE_W] *= DARKEN
        b = opaque_bounds(piece_full)
        return np.clip(bg, 0, 255).astype(np.uint8), piece_full, gap_x + b[0], y0 + b[1]

    ph = PIECE_H
    piece = np.zeros((ph, PIECE_W, 4), np.uint8)
    piece[:, :, :3] = tex[gap_y:gap_y + ph, gap_x:gap_x + PIECE_W].astype(np.uint8)
    # 圆形拼图块，四角透明
    yy, xx = np.mgrid[0:ph, 0:PIECE_W]
    m = ((xx - PIECE_W / 2) ** 2 + (yy - ph / 2) ** 2) <= (PIECE_W / 2 - 2) ** 2
    piece[:, :, 3] = (m * 255).astype(np.uint8)
    bg = tex.copy()
    bg[gap_y:gap_y + ph, gap_x:gap_x + PIECE_W][m] *= DARKEN
    b = opaque_bounds(piece)
    return np.clip(bg, 0, 255).astype(np.uint8), piece, gap_x + b[0], gap_y + b[1]


def _rgba(arr: np.ndarray) -> np.ndarray:
    if arr.shape[2] == 3:
        return np.concatenate([arr, np.full(arr.shape[:2] + (1,), 255, np.uint8)], axis=2)
    return arr


CASES = [(s, x, y) for s, x, y in [
    (1, 120, 55), (2, 200, 30), (3, 80, 90), (4, 250, 70),
    (5, 160, 100), (6, 60, 40), (7, 220, 105), (8, 140, 20),
]]


@pytest.mark.parametrize("seed,gap_x,gap_y", CASES)
@pytest.mark.parametrize("strip", [False, True], ids=["block", "strip"])
def test_detect_hits_ground_truth(seed, gap_x, gap_y, strip):
    bg, piece, truth_x, truth_y = synth(seed, gap_x, gap_y, strip=strip)
    g = detect(_rgba(bg), piece)
    assert g is not None, "检测返回 None"
    assert g.ok
    err = abs(g.x - truth_x)
    assert err <= TOL_PX, f"x 误差 {err}px 超出 {TOL_PX}px（检出 {g.x}，真值 {truth_x}）"


@pytest.mark.parametrize("seed,gap_x,gap_y", CASES)
def test_fusion_beats_raw_single_feature(seed, gap_x, gap_y):
    """回归护栏：融合结果必须比任何单特征的裸 argmax 更准。

    这条测试记录的是一个踩过的坑——曾经想用「edge 与 ncc 各自极大值是否吻合」
    当提交门控，结果在杂乱纹理上 edge 单特征 argmax 经常飞到完全无关的位置
    （真值 122 时给出 275，真值 222 时给出 47），而融合结果始终正确。
    所以门控被移除，这里锁死"融合优于单特征"这个前提，防止有人改权重时改坏。
    """
    bg, piece, truth_x, _ = synth(seed, gap_x, gap_y)
    g = detect(_rgba(bg), piece)
    assert g is not None
    assert abs(g.x - truth_x) <= TOL_PX, f"融合结果失准：{g.x} vs {truth_x}"

    fused_err = abs(g.x - truth_x)
    edge_err = abs(g.edge_x - truth_x)
    ncc_err = abs(g.ncc_x - truth_x) if g.ncc_x >= 0 else 10 ** 6
    # 不要求每次都赢，但融合绝不能同时输给两个单特征
    assert fused_err <= max(edge_err, ncc_err), (
        f"融合({fused_err}px) 同时输给 edge({edge_err}px) 和 ncc({ncc_err}px)，权重可能被改坏")


def test_single_feature_argmax_is_unreliable_on_clutter():
    """显式记录：杂乱背景上 edge 裸 argmax 不可信。

    这不是 bug，是为什么系统不用单特征做判据的证据。若某天上游检测器改成
    依赖单特征共识，这条测试会先失败，提醒重新评估。
    """
    wrong = 0
    for seed, gap_x, gap_y in CASES:
        bg, piece, truth_x, _ = synth(seed, gap_x, gap_y)
        g = detect(_rgba(bg), piece)
        assert g is not None
        if abs(g.edge_x - truth_x) > TOL_PX:
            wrong += 1
    assert wrong > 0, "edge 裸 argmax 在所有样本上都准确了？请复核合成纹理是否够杂乱"


@pytest.mark.parametrize("seed,gap_x,gap_y", CASES[:3])
def test_diagnostics_string(seed, gap_x, gap_y):
    bg, piece, _, _ = synth(seed, gap_x, gap_y)
    g = detect(_rgba(bg), piece)
    assert g is not None
    d = g.diagnostics()
    for token in ("x=", "margin=", "edge_x=", "ncc_x=", "consensus=", "ncc_ok="):
        assert token in d


def test_drag_distance_accounts_for_piece_offset():
    """拖动距离必须是 缺口位置 - 拼图当前位置，不能直接用 gap.x。"""
    bg, piece, truth_x, _ = synth(11, 150, 60)
    g = detect(_rgba(bg), piece)
    assert g is not None
    dist = g.to_drag_distance()
    b = opaque_bounds(piece)
    assert b is not None
    assert dist == pytest.approx(g.x - b[0], abs=1e-6)


def test_display_scaling():
    """显示宽度小于自然宽度时要按比例缩小拖动距离。"""
    bg, piece, truth_x, _ = synth(12, 180, 50)
    g = detect(_rgba(bg), piece)
    assert g is not None
    natural = g.to_drag_distance()
    half = g.to_drag_distance(display_width=g.bg_width / 2)
    assert half == pytest.approx(natural / 2, rel=1e-6)


def test_rejects_blank_piece():
    """全透明拼图应当返回 None，而不是瞎猜一个位置。"""
    bg = make_texture(21)
    blank = np.zeros((PIECE_H, PIECE_W, 4), np.uint8)
    assert detect(_rgba(bg), blank) is None


def test_rejects_featureless_background():
    """纯色背景没有梯度，检测器应当放弃或给出极低 margin。"""
    bg = np.full((BG_H, BG_W, 3), 128, np.uint8)
    _, piece, _, _ = synth(22, 150, 60)
    g = detect(_rgba(bg), piece)
    if g is not None:
        assert g.margin < DEFAULT_MIN_MARGIN, "纯色背景不该给出高置信度"
