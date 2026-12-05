"""品牌色彩与色差。

关键点：**色差必须在 CIELAB 空间算 ΔE，RGB 差值不符合人眼感知**。
阈值经验值：ΔE > 5 判不合格（需要重采样或人工介入）。
"""

from __future__ import annotations

import math

# sRGB -> XYZ (D65)
_M = (
    (0.4124564, 0.3575761, 0.1804375),
    (0.2126729, 0.7151522, 0.0721750),
    (0.0193339, 0.1191920, 0.9503041),
)
_XN, _YN, _ZN = 0.95047, 1.0, 1.08883


def hex_to_rgb(value: str) -> tuple[int, int, int]:
    v = value.strip().lstrip("#")
    if len(v) == 3:
        v = "".join(ch * 2 for ch in v)
    if len(v) != 6:
        raise ValueError(f"bad hex color: {value!r}")
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def _srgb_to_linear(c: float) -> float:
    c = c / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _f(t: float) -> float:
    return t ** (1.0 / 3.0) if t > 0.008856 else (7.787 * t + 16.0 / 116.0)


def rgb_to_lab(rgb: tuple[int, int, int]) -> tuple[float, float, float]:
    r, g, b = (_srgb_to_linear(x) for x in rgb)
    x = _M[0][0] * r + _M[0][1] * g + _M[0][2] * b
    y = _M[1][0] * r + _M[1][1] * g + _M[1][2] * b
    z = _M[2][0] * r + _M[2][1] * g + _M[2][2] * b
    fx, fy, fz = _f(x / _XN), _f(y / _YN), _f(z / _ZN)
    return (116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz))


def hex_to_lab(value: str) -> tuple[float, float, float]:
    return rgb_to_lab(hex_to_rgb(value))


def delta_e76(lab1: tuple[float, float, float], lab2: tuple[float, float, float]) -> float:
    """CIE76：实现简单，但对高饱和/低饱和差异不敏感。仅作对照。"""
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(lab1, lab2)))


def delta_e2000(lab1: tuple[float, float, float], lab2: tuple[float, float, float]) -> float:
    """CIEDE2000：生产环境用它做品牌色差判定。"""
    L1, a1, b1 = lab1
    L2, a2, b2 = lab2
    C1 = math.hypot(a1, b1)
    C2 = math.hypot(a2, b2)
    Cbar = (C1 + C2) / 2.0
    Cbar7 = Cbar**7
    G = 0.5 * (1.0 - math.sqrt(Cbar7 / (Cbar7 + 25.0**7))) if Cbar > 0 else 0.0
    a1p = (1.0 + G) * a1
    a2p = (1.0 + G) * a2
    C1p = math.hypot(a1p, b1)
    C2p = math.hypot(a2p, b2)
    h1p = math.degrees(math.atan2(b1, a1p)) % 360.0 if C1p > 0 else 0.0
    h2p = math.degrees(math.atan2(b2, a2p)) % 360.0 if C2p > 0 else 0.0

    dLp = L2 - L1
    dCp = C2p - C1p
    if C1p * C2p == 0:
        dhp = 0.0
    else:
        dh = h2p - h1p
        if dh > 180.0:
            dh -= 360.0
        elif dh < -180.0:
            dh += 360.0
        dhp = dh
    dHp = 2.0 * math.sqrt(C1p * C2p) * math.sin(math.radians(dhp / 2.0))

    Lbarp = (L1 + L2) / 2.0
    Cbarp = (C1p + C2p) / 2.0
    if C1p * C2p == 0:
        hbarp = h1p + h2p
    else:
        if abs(h1p - h2p) <= 180.0:
            hbarp = (h1p + h2p) / 2.0
        elif (h1p + h2p) < 360.0:
            hbarp = (h1p + h2p + 360.0) / 2.0
        else:
            hbarp = (h1p + h2p - 360.0) / 2.0

    T = (
        1.0
        - 0.17 * math.cos(math.radians(hbarp - 30.0))
        + 0.24 * math.cos(math.radians(2.0 * hbarp))
        + 0.32 * math.cos(math.radians(3.0 * hbarp + 6.0))
        - 0.20 * math.cos(math.radians(4.0 * hbarp - 63.0))
    )
    dtheta = 30.0 * math.exp(-(((hbarp - 275.0) / 25.0) ** 2))
    Cbarp7 = Cbarp**7
    Rc = 2.0 * math.sqrt(Cbarp7 / (Cbarp7 + 25.0**7)) if Cbarp > 0 else 0.0
    Sl = 1.0 + (0.015 * (Lbarp - 50.0) ** 2) / math.sqrt(20.0 + (Lbarp - 50.0) ** 2)
    Sc = 1.0 + 0.045 * Cbarp
    Sh = 1.0 + 0.015 * Cbarp * T
    Rt = -math.sin(math.radians(2.0 * dtheta)) * Rc

    term_l = dLp / Sl
    term_c = dCp / Sc
    term_h = dHp / Sh
    return math.sqrt(term_l**2 + term_c**2 + term_h**2 + Rt * term_c * term_h)


def palette_delta(color_hex: str, palette_hex: list[str]) -> tuple[float, str | None]:
    """返回 (与品牌色板的最小 ΔE, 最近的品牌色)。色板为空时返回 (inf, None)。"""
    if not palette_hex:
        return (float("inf"), None)
    lab = hex_to_lab(color_hex)
    best = float("inf")
    best_hex: str | None = None
    for p in palette_hex:
        d = delta_e2000(lab, hex_to_lab(p))
        if d < best:
            best, best_hex = d, p
    return (best, best_hex)
