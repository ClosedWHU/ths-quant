"""缺口检测器。

移植自 Q:\\FullStack\\slider-captcha-re\\tests\\corpus_eval.py（numpy + pillow，
与该仓库 tests/gap-detector.js 是同一套特征定义与权重）。

三特征融合：
  edge  拼图轮廓落在背景梯度上的平均响应（Sobel + 3x3 均值模糊）
  dark  拼图外圈环带亮度 - 拼图内部亮度（缺口通常被渲染成暗化副本）
  ncc   拼图内部亮度与背景同位置的归一化互相关（暗化近似单调变换，NCC 对此不变）

权重 edge 1.0 / dark 0.35 / ncc 0.35。上游实测：合成图 114/114，
超星 CXCaptcha 真实语料 11/11 一次命中。

dark 必须降权：真实照片本身常有大片暗区（阴影、深色墙面），单独用暗度会系统性跑偏。

这一层与验证码厂商无关——只吃两张图，不碰协议、不碰加密。换厂商时不用改。
"""

from __future__ import annotations

import io
from dataclasses import dataclass

import numpy as np
from PIL import Image

EDGE_WEIGHT = 1.0
DARK_WEIGHT = 0.35
NCC_WEIGHT = 0.35

# 拼图外圈环带的取样厚度（像素），用于 dark 特征的"周围"基准
RING_PAD = 6

# margin 低于此值且没有特征共识时，视为存在竞争性假峰，调用方应当刷新重试
DEFAULT_MIN_MARGIN = 0.03

# 两个独立特征的极大值相距在此像素内即构成"共识"
CONSENSUS_PX = 4


@dataclass(frozen=True)
class Gap:
    """检测结果，坐标一律是背景图的自然像素。

    x/y 是拼图**不透明包围盒左上角**应落在背景上的位置。
    实际拖动距离要减掉拼图自身在切片里的左边距，再乘显示缩放，
    见 to_drag_distance()。
    """

    x: int
    y: int
    margin: float
    piece_x: int
    piece_y: int
    bg_width: int
    bg_height: int
    edge_x: int = -1
    ncc_x: int = -1

    @property
    def ok(self) -> bool:
        return self.x >= 0

    @property
    def consensus(self) -> bool:
        """edge 与 ncc 各自的最优位置是否吻合。**仅作诊断，不要拿它做提交门控。**

        实测教训：这个判据在杂乱背景上不成立。合成图回归里融合结果 43/43 正确
        （误差 ≤1px），但 edge 单特征 argmax 经常飞到完全无关的位置（真值 122 时
        edge_x=275、真值 222 时 edge_x=47）——随机高对比斑块和图像边框的梯度
        会稳定压过真缺口，上游 docs/13 §6.1 也记录了同一现象。ncc 单特征可靠得多，
        但也不是每次都吻合。

        所以它只能用来事后判断"这次检测的各特征是否互相印证"，写进日志供调参，
        不能用来决定要不要提交。
        """
        if self.edge_x < 0 or self.ncc_x < 0:
            return False
        return abs(self.edge_x - self.ncc_x) <= CONSENSUS_PX

    @property
    def ncc_corroborated(self) -> bool:
        """融合结果是否被 ncc 单特征印证。ncc 是三个特征里单独最可靠的一个。"""
        return self.ncc_x >= 0 and abs(self.ncc_x - self.x) <= CONSENSUS_PX

    def diagnostics(self) -> str:
        """一行诊断串，进日志和语料，供事后对真实样本调权重。"""
        return (f"x={self.x} y={self.y} margin={self.margin:.4f} "
                f"edge_x={self.edge_x} ncc_x={self.ncc_x} "
                f"consensus={self.consensus} ncc_ok={self.ncc_corroborated}")

    def to_drag_distance(self, display_width: float | None = None) -> float:
        """换算成滑块的 CSS 像素拖动距离。

        拖动距离 = 缺口位置 - 拼图当前所在位置。拼图初始就贴在切片左边界时
        piece_x 即其偏移，二者相减已经把"拼图在切片内的左边距"吸收掉了。

        display_width 传入时按 显示宽/自然宽 缩放（上游 docs/04 §1 提醒：
        量显示宽度要扣掉 canvas 边框，否则缩放系数系统性偏大）。
        """
        natural = self.x - self.piece_x
        if display_width is None:
            return float(natural)
        return natural * (float(display_width) / float(self.bg_width))


def _rgba(data: bytes | np.ndarray) -> np.ndarray:
    if isinstance(data, np.ndarray):
        arr = data
        if arr.ndim == 2:
            arr = np.stack([arr] * 3 + [np.full_like(arr, 255)], axis=-1)
        elif arr.shape[2] == 3:
            arr = np.concatenate([arr, np.full(arr.shape[:2] + (1,), 255, arr.dtype)], axis=2)
        return arr.astype(np.uint8)
    return np.asarray(Image.open(io.BytesIO(data)).convert("RGBA"), dtype=np.uint8)


def opaque_bounds(rgba: np.ndarray) -> tuple[int, int, int, int] | None:
    """alpha >= 128 的包围盒 (x, y, w, h)。"""
    mask = rgba[:, :, 3] >= 128
    if not mask.any():
        return None
    ys, xs = np.nonzero(mask)
    return int(xs.min()), int(ys.min()), int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1)


def _gray(rgba: np.ndarray) -> np.ndarray:
    return (0.299 * rgba[:, :, 0] + 0.587 * rgba[:, :, 1] + 0.114 * rgba[:, :, 2]).astype(np.float32)


def _sobel_blur(g: np.ndarray) -> np.ndarray:
    """Sobel 梯度幅值再做 3x3 均值模糊。

    模糊是必要的：缺口描边只有 1~2px，不模糊的话单像素噪声会盖过它。
    """
    gx = (g[:-2, 2:] + 2 * g[1:-1, 2:] + g[2:, 2:]
          - g[:-2, :-2] - 2 * g[1:-1, :-2] - g[2:, :-2])
    gy = (g[2:, :-2] + 2 * g[2:, 1:-1] + g[2:, 2:]
          - g[:-2, :-2] - 2 * g[:-2, 1:-1] - g[:-2, 2:])
    mag = np.zeros_like(g)
    mag[1:-1, 1:-1] = np.sqrt(gx * gx + gy * gy)
    acc = np.zeros_like(g)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            acc[1 + dy:g.shape[0] - 1 + dy, 1 + dx:g.shape[1] - 1 + dx] += mag[1:-1, 1:-1]
    out = np.zeros_like(g)
    out[1:-1, 1:-1] = acc[1:-1, 1:-1] / 9.0
    return out


def _integral(g: np.ndarray) -> np.ndarray:
    return np.pad(g.astype(np.float64).cumsum(axis=0).cumsum(axis=1), ((1, 0), (1, 0)))


def _box_mean(ii: np.ndarray, h: int, w: int, x0: int, y0: int, x1: int, y1: int) -> float:
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(w - 1, x1), min(h - 1, y1)
    if x1 < x0 or y1 < y0:
        return 0.0
    total = ii[y1 + 1, x1 + 1] - ii[y0, x1 + 1] - ii[y1 + 1, x0] + ii[y0, x0]
    return float(total / ((x1 - x0 + 1) * (y1 - y0 + 1)))


def _piece_features(rgba: np.ndarray) -> dict | None:
    """从拼图切片提取轮廓点集与内部采样点集。"""
    bounds = opaque_bounds(rgba)
    if bounds is None:
        return None
    bx, by, bw, bh = bounds
    alpha = rgba[:, :, 3] >= 128
    sub_alpha = alpha[by:by + bh, bx:bx + bw]
    sub_rgb = rgba[by:by + bh, bx:bx + bw]
    h, w = sub_alpha.shape

    def shifted(arr: np.ndarray, dx: int, dy: int) -> np.ndarray:
        out = np.zeros_like(arr)
        sx0, sx1 = max(0, dx), min(w, w + dx)
        sy0, sy1 = max(0, dy), min(h, h + dy)
        out[sy0:sy1, sx0:sx1] = arr[sy0 - dy:sy1 - dy, sx0 - dx:sx1 - dx]
        return out

    mask = sub_alpha
    near = np.zeros_like(mask)
    for d in (1, 2):
        for dx, dy in ((d, 0), (-d, 0), (0, d), (0, -d)):
            near |= shifted(mask, dx, dy)
    # ring_out：不透明区外侧 2px 的环。edge_in：不透明区自身的边界像素。
    ring_out = (~mask) & near
    edge_in = mask & ~(shifted(mask, 1, 0) & shifted(mask, -1, 0)
                       & shifted(mask, 0, 1) & shifted(mask, 0, -1))
    contour = ring_out | edge_in

    lum = _gray(sub_rgb)
    interior = mask & ~edge_in
    # 棋盘格降采样，内部点数减半，ncc 精度损失可忽略但速度快一倍
    interior &= ((np.add.outer(np.arange(h), np.arange(w))) % 2) == 0

    cy, cx = np.nonzero(contour)
    iy, ix = np.nonzero(interior)
    if len(cy) < 12 or len(iy) < 24:
        return None
    return {
        "bounds": bounds,
        "contour": np.stack([cx, cy], axis=1),
        "interior_xy": np.stack([ix, iy], axis=1),
        "interior_lum": lum[iy, ix].astype(np.float64),
    }


def detect(bg: bytes | np.ndarray,
           piece: bytes | np.ndarray,
           weights: tuple[float, float, float] = (EDGE_WEIGHT, DARK_WEIGHT, NCC_WEIGHT),
           ) -> Gap | None:
    """在背景图上定位拼图缺口。

    bg    背景图（带缺口的整图），bytes 或 RGBA ndarray
    piece 拼图切片（带 alpha），bytes 或 RGBA ndarray

    返回 Gap；无法检测时返回 None。调用方应检查 margin，
    低于 DEFAULT_MIN_MARGIN 说明有竞争峰，建议刷新验证码重试。
    """
    bg_rgba = _rgba(bg)
    piece_rgba = _rgba(piece)
    feat = _piece_features(piece_rgba)
    if feat is None:
        return None

    g = _gray(bg_rgba)
    bh, bw = g.shape
    grad = _sobel_blur(g)
    ii = _integral(g)
    _bx, by, pw, ph = feat["bounds"]

    # 拼图切片高度接近背景高度时，y 就是确定的（整条竖带），只需在 ±2 内微调；
    # 否则要在整张图上搜 y。
    if piece_rgba.shape[0] >= bh - 2:
        ys = [y for y in range(by - 2, by + 3) if 0 <= y and y + ph <= bh] or [by]
    else:
        ys = list(range(0, bh - ph + 1, 3))

    x_min, x_max = max(1, pw), bw - pw - 1
    if x_max <= x_min:
        return None
    coarse = len(ys) > 8
    xs = range(x_min, x_max + 1, 2 if coarse else 1)

    p_lum = feat["interior_lum"]
    pm = p_lum.mean()
    pvar = np.sqrt(((p_lum - pm) ** 2).mean()) or 1.0
    contour = feat["contour"]
    interior = feat["interior_xy"]

    rows = []
    for cy0 in ys:
        for cx0 in xs:
            px = cx0 + contour[:, 0]
            py = cy0 + contour[:, 1]
            if px.min() < 1 or py.min() < 1 or px.max() >= bw - 1 or py.max() >= bh - 1:
                continue
            edge = float(grad[py, px].mean())
            inside = _box_mean(ii, bh, bw, cx0, cy0, cx0 + pw - 1, cy0 + ph - 1)
            around = (
                _box_mean(ii, bh, bw, cx0 - RING_PAD, cy0 - RING_PAD, cx0 + pw - 1 + RING_PAD, cy0 - RING_PAD + 2)
                + _box_mean(ii, bh, bw, cx0 - RING_PAD, cy0 + ph + RING_PAD - 3, cx0 + pw - 1 + RING_PAD, cy0 + ph + RING_PAD - 1)
                + _box_mean(ii, bh, bw, cx0 - RING_PAD, cy0, cx0 - RING_PAD + 2, cy0 + ph - 1)
                + _box_mean(ii, bh, bw, cx0 + pw + RING_PAD - 3, cy0, cx0 + pw + RING_PAD - 1, cy0 + ph - 1)
            ) / 4.0
            dark = around - inside
            ix = cx0 + interior[:, 0]
            iy = cy0 + interior[:, 1]
            if iy.min() < 0 or iy.max() >= bh or ix.max() >= bw:
                ncc = -1.0
            else:
                b = g[iy, ix].astype(np.float64)
                bm = b.mean()
                bvar = np.sqrt(max(0.0, (b * b).mean() - bm * bm)) or 1.0
                ncc = float(((b * p_lum).mean() - bm * pm) / (bvar * pvar))
            rows.append((cx0, cy0, edge, dark, ncc))

    if not rows:
        return None

    arr = np.array(rows, dtype=np.float64)

    def norm(col: np.ndarray) -> np.ndarray:
        lo, hi = col.min(), col.max()
        return (col - lo) / ((hi - lo) or 1.0)

    we, wd, wn = weights
    # 三个特征都是"越大越好"，不要传反 invert —— 上游 docs/13 §6.3 记录过
    # 一次四特征全传反导致 6/6 全败的事故。
    score = we * norm(arr[:, 2]) + wd * norm(arr[:, 3])
    valid = arr[:, 4] > -1.0
    if valid.any():
        score[valid] += wn * norm(arr[valid, 4])

    order = np.argsort(-score)
    best = order[0]
    bx_, by_ = int(arr[best, 0]), int(arr[best, 1])
    margin = float(score[best])
    # margin = 与"足够远以致算另一个峰"的次优候选的分差
    for idx in order[1:]:
        if abs(arr[idx, 0] - bx_) >= pw * 0.6 or abs(arr[idx, 1] - by_) > 4:
            margin = float(score[best] - score[idx])
            break

    # 各单特征的独立极大值，用于共识判定
    edge_x = int(arr[np.argmax(arr[:, 2]), 0])
    ncc_col = arr[:, 4]
    ncc_x = int(arr[np.argmax(ncc_col), 0]) if (ncc_col > -1.0).any() else -1

    return Gap(x=bx_, y=by_, margin=margin, piece_x=int(_bx), piece_y=int(by),
               bg_width=int(bw), bg_height=int(bh), edge_x=edge_x, ncc_x=ncc_x)
