"""合规检查：禁用词、色差、Logo 摆放、授权有效性。

设计原则：
- 每条违规都带 code / severity / 可执行的修复建议，方便前端直接展示与工单化。
- 分数是 0–1 的"合规度"，不是"好看程度"。
- **AI 判定"像素相似"≠ 法律侵权**：这里只做初筛与风险预警，不能替代法务结论。
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any

from .brand import palette_delta
from .models import BrandProfile, License, LogoRules

SEVERITY_WEIGHT = {"blocker": 1.0, "major": 0.6, "minor": 0.25, "info": 0.0}


@dataclasses.dataclass
class Violation:
    code: str
    severity: str  # blocker | major | minor | info
    message: str
    detail: dict[str, Any] = dataclasses.field(default_factory=dict)
    fix_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def compliance_score(violations: list[Violation]) -> float:
    """1.0 = 完全合规；每条违规按严重度扣分，下限 0。"""
    if not violations:
        return 1.0
    penalty = sum(SEVERITY_WEIGHT.get(v.severity, 0.25) for v in violations)
    return max(0.0, round(1.0 - penalty, 4))


def check_banned_words(text: str, brand: BrandProfile) -> list[Violation]:
    """禁用词校验（对应功能清单 FR-012 / FR-021 / E2002）。

    用词边界匹配避免误伤：英文按单词边界，中文按子串（中文无空格分词）。
    """
    out: list[Violation] = []
    if not text or not brand.banned_words:
        return out
    for word in brand.banned_words:
        w = word.strip()
        if not w:
            continue
        if re.fullmatch(r"[A-Za-z0-9_ -]+", w):
            pattern = rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])"
            hit = re.search(pattern, text, flags=re.IGNORECASE)
        else:
            hit = re.search(re.escape(w), text)
        if hit:
            out.append(
                Violation(
                    code="BANNED_WORD",
                    severity="blocker",
                    message=f"内容命中品牌禁用词「{w}」，已拦截",
                    detail={"word": w, "position": hit.start(), "brand_id": brand.brand_id},
                    fix_hint="修改文案后重新生成；如该词不应禁用，去品牌档案调整 banned_words",
                )
            )
    return out


def check_color(color_hex: str, brand: BrandProfile, threshold: float = 5.0) -> list[Violation]:
    """品牌色差校验：CIELAB ΔE2000，阈值默认 5。"""
    if not brand.palette_hex:
        return []
    delta, nearest = palette_delta(color_hex, brand.palette_hex)
    if delta <= threshold:
        return []
    return [
        Violation(
            code="COLOR_OFF_BRAND",
            severity="major" if delta > threshold * 2 else "minor",
            message=f"颜色 {color_hex} 偏离品牌色板（ΔE={delta:.2f} > {threshold}）",
            detail={"color": color_hex, "delta_e": round(delta, 3), "nearest": nearest},
            fix_hint=f"改用最近的品牌色 {nearest}，或走品牌色豁免流程",
        )
    ]


def _zone_of(cx: float, cy: float) -> str:
    col = "left" if cx < 1 / 3 else ("center" if cx < 2 / 3 else "right")
    row = "top" if cy < 1 / 3 else ("center" if cy < 2 / 3 else "bottom")
    if row == "center" and col == "center":
        return "center"
    if row == "center":
        return f"center-{col}"
    if col == "center":
        return f"{row}-center"
    return f"{row}-{col}"


def check_logo_placement(
    bbox: tuple[float, float, float, float],
    image_size: tuple[int, int],
    rules: LogoRules,
) -> tuple[float, list[Violation]]:
    """Logo 几何合规：面积占比 / 长宽比 / 四边距 / 3×3 网格区域，全部命中才算合规。

    返回 (合规分, 违规列表)。合规分 = 合规检测数 / 总检测数。
    """
    x1, y1, x2, y2 = bbox
    w_img, h_img = image_size
    if w_img <= 0 or h_img <= 0:
        return (0.0, [Violation("LOGO_BAD_INPUT", "info", "图像尺寸非法", {}, "检查检测器输出")])
    w_l, h_l = (x2 - x1), (y2 - y1)
    if w_l <= 0 or h_l <= 0:
        return (0.0, [Violation("LOGO_BAD_BBOX", "info", "bbox 非法", {"bbox": list(bbox)}, "检查检测器输出")])

    r_size = (w_l * h_l) / float(w_img * h_img)
    r_ar = w_l / h_l
    d_left, d_top = x1 / w_img, y1 / h_img
    d_right, d_bottom = (w_img - x2) / w_img, (h_img - y2) / h_img
    d_min = min(d_left, d_top, d_right, d_bottom)
    zone = _zone_of(((x1 + x2) / 2) / w_img, ((y1 + y2) / 2) / h_img)

    violations: list[Violation] = []
    checks = 0
    passed = 0

    checks += 1
    if rules.min_size_ratio <= r_size <= rules.max_size_ratio:
        passed += 1
    else:
        violations.append(
            Violation(
                "LOGO_SIZE",
                "major",
                f"Logo 面积占比 {r_size:.4f} 超出 [{rules.min_size_ratio}, {rules.max_size_ratio}]",
                {"size_ratio": round(r_size, 5)},
                "调整 Logo 缩放",
            )
        )

    checks += 1
    if rules.aspect_ratio_min <= r_ar <= rules.aspect_ratio_max:
        passed += 1
    else:
        violations.append(
            Violation(
                "LOGO_ASPECT",
                "major",
                f"Logo 长宽比 {r_ar:.3f} 超出 [{rules.aspect_ratio_min}, {rules.aspect_ratio_max}]",
                {"aspect_ratio": round(r_ar, 4)},
                "禁止拉伸 Logo，按原始比例缩放",
            )
        )

    checks += 1
    if d_min >= rules.min_edge_distance:
        passed += 1
    else:
        violations.append(
            Violation(
                "LOGO_EDGE",
                "minor",
                f"Logo 距边缘 {d_min:.4f} 小于安全边距 {rules.min_edge_distance}",
                {"d_min": round(d_min, 5)},
                "留出安全边距",
            )
        )

    checks += 1
    if zone in rules.allowed_zones:
        passed += 1
    else:
        violations.append(
            Violation(
                "LOGO_ZONE",
                "minor",
                f"Logo 位于 {zone}，不在允许区域 {list(rules.allowed_zones)}",
                {"zone": zone},
                "移动到允许的版面区域",
            )
        )

    return (round(passed / checks, 4), violations)


def check_license(lic: License | None, day: str, channel: str | None = None) -> list[Violation]:
    """授权有效性。**必须在检索前调用**，避免到期素材被引用后才拦截。"""
    if lic is None:
        return [
            Violation(
                "LICENSE_MISSING",
                "major",
                "资产没有授权记录，无法确认可用范围",
                {},
                "补录授权（scope / channels / 有效期）后再入库或引用",
            )
        ]
    out: list[Violation] = []
    if not lic.is_valid_on(day, channel):
        out.append(
            Violation(
                "LICENSE_EXPIRED_OR_SCOPE",
                "blocker",
                f"授权在 {day}"
                + (f" / 渠道 {channel}" if channel else "")
                + " 不可用",
                {"license": lic.to_dict(), "day": day, "channel": channel},
                "更换素材或重新获取授权",
            )
        )
    if lic.scope != "commercial":
        out.append(
            Violation(
                "LICENSE_NOT_COMMERCIAL",
                "major",
                f"授权范围为 {lic.scope}，不可用于商业投放",
                {"scope": lic.scope},
                "如需商用，重新采购授权",
            )
        )
    return out
