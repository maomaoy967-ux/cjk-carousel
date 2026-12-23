#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cjk-carousel · 中文六页图文卡片渲染器（Pillow 版，1080×1440）

用法：
    python render.py --spec <你的spec.json> --out <输出目录> [--sheet] [--report report.json]

设计原则：
1. 六页角色与顺序固定：cover / case / standard / scope / process / company。
2. 所有文字都走 TextEngine.fit_text()：自动换行、自动缩字号、必要时截断并记录，
   保证文字盒永远落在分配区域内。
3. 图片只做等比缩放 + 等比裁切，不拉伸、不改色；logo 固定在暖白色实底板上。
4. 输出仅依赖 spec 与资产文件：无随机数、无时间戳，重复运行结果一致。
5. 每页渲染后做几何自检：文字不得出画布，文字不得与图片或其它文字重叠。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

from PIL import Image, ImageDraw, ImageFilter, ImageFont


# ---------------------------------------------------------------------------
# 画布与品牌常量
# ---------------------------------------------------------------------------

W, H = 1080, 1440
MARGIN = 80
SAFE_W = W - MARGIN * 2

TITLE_Y = 204
HEADER_LINE_Y = 118
CONTENT_BOTTOM = 1298
IMAGE_BOTTOM = 1300
FOOTER_LINE_Y = 1330
FOOTER_TEXT_Y = 1350

BG = "#0B0B0F"
SURFACE = "#151717"
SURFACE_2 = "#242827"
INK = "#F3F6EF"
MUTED = "#C2CDC5"
WARM = "#F1EACD"
DANGER = "#FF3B30"
ORANGE = "#2563EB"
PINK = "#0EA5E9"
MAGENTA = "#14B8A6"

LINE = "#242827"
GRID = "#141416"
TERTIARY = "#7E8881"          # secondary 与底色混合后的页脚微文案色
DARK_INK = "#141416"          # 只用于暖白底板上的深色字（不是给 logo 改色）

ROLE_ORDER = ("cover", "case", "standard", "scope", "process", "company")
ROLE_FILES = {
    "cover": "01_cover.png",
    "case": "02_case.png",
    "standard": "03_standard.png",
    "scope": "04_scope.png",
    "process": "05_process.png",
    "company": "06_company.png",
}
ROLE_CN = {
    "cover": "封面",
    "case": "案例拆解",
    "standard": "要点清单",
    "scope": "关键词标签",
    "process": "步骤流程",
    "company": "总结行动",
}
ROLE_KICKER = {
    "cover": "INSIGHT / 主题封面",
    "case": "BREAKDOWN / 案例拆解",
    "standard": "KEY POINTS / 要点清单",
    "scope": "KEYWORDS / 关键词标签",
    "process": "WORKFLOW / 步骤流程",
    "company": "TAKEAWAY / 总结行动",
}

# 整宽图片带高度（贴底，文字在其上方）
BAND_H = {
    "cover": 360,
    "case": 400,
    "standard": 300,
    "scope": 320,
    "process": 300,
    "company": 260,
}

# 右侧图片面板 (x, y, w, h)
RIGHT_PANEL = {
    "cover": (664, 210, 336, 1030),
    "case": (664, 250, 336, 620),
    "standard": (664, 250, 336, 620),
    "scope": (664, 240, 336, 660),
    "process": (664, 250, 336, 620),
    "company": (664, 700, 336, 380),
}

# 各页标题 / 副标题排版档位
CFG = {
    "cover": dict(title_h=400, title_max=118, title_min=54, title_lines=4,
                  sub_max=34, sub_min=18, sub_lines=3),
    "case": dict(title_h=280, title_max=96, title_min=44, title_lines=3,
                 sub_max=32, sub_min=17, sub_lines=3),
    "standard": dict(title_h=260, title_max=92, title_min=42, title_lines=3,
                     sub_max=31, sub_min=17, sub_lines=2),
    "scope": dict(title_h=240, title_max=88, title_min=42, title_lines=3,
                  sub_max=31, sub_min=17, sub_lines=2),
    "process": dict(title_h=260, title_max=90, title_min=42, title_lines=3,
                    sub_max=31, sub_min=17, sub_lines=2),
    "company": dict(title_h=360, title_max=92, title_min=46, title_lines=3,
                    sub_max=30, sub_min=16, sub_lines=2),
}

DEFAULT_CTA = "觉得有用欢迎收藏"
DEFAULT_CTA_NOTE = "把你的经验补充在评论区，一起把方法打磨得更实用。"

DEFAULT_BRAND = {
    "name": "内容方法笔记",
    "studio": "内容方法笔记",
    "descriptor": "可复用的内容与增长方法",
    "footer": "示例文案 · 仅作排版演示",
}

# 按 assets 文件名预设裁切焦点 (fx, fy)，用户可在每页用 image_focus 覆盖
IMAGE_FOCUS: dict[str, tuple[float, float]] = {}

SEED = "国Agjy"
# 行首禁则：遇到这些符号时把上一行最后一个字一起下移，避免标点悬挂行首
CLOSING = set("，。、；：？！）】」』》〉”’%…,.!?;:)]}")


# ---------------------------------------------------------------------------
# 颜色与通用图形
# ---------------------------------------------------------------------------

@lru_cache(maxsize=256)
def hex_to_rgb(value: str) -> tuple[int, int, int]:
    s = value.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        raise ValueError(f"无效颜色：{value}")
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02X}{:02X}{:02X}".format(*[max(0, min(255, int(v))) for v in rgb])


def mix(c1: str, c2: str, t: float) -> str:
    """线性混合：t=0 取 c1，t=1 取 c2。"""
    a, b = hex_to_rgb(c1), hex_to_rgb(c2)
    return rgb_to_hex(tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3)))


def gradient_rgb(width: int, height: int, colors: Sequence[str]) -> Image.Image:
    """生成水平渐变图；只用于强调条、渐变文字，不做整页渐变底。"""
    width = max(1, int(width))
    height = max(1, int(height))
    stops = [hex_to_rgb(c) for c in colors]
    row = Image.new("RGB", (width, 1))
    px = row.load()
    if len(stops) == 1:
        for x in range(width):
            px[x, 0] = stops[0]
    else:
        seg = len(stops) - 1
        for x in range(width):
            t = x / max(1, width - 1)
            pos = t * seg
            i = min(seg - 1, int(pos))
            frac = pos - i
            a, b = stops[i], stops[i + 1]
            px[x, 0] = (
                round(a[0] + (b[0] - a[0]) * frac),
                round(a[1] + (b[1] - a[1]) * frac),
                round(a[2] + (b[2] - a[2]) * frac),
            )
    return row.resize((width, height), Image.Resampling.NEAREST)


def gradient_fade(width: int, height: int, colors: Sequence[str], bg: str = BG) -> Image.Image:
    """右端淡出到底色的渐变条，用作页眉分隔线。"""
    width = max(1, int(width))
    height = max(1, int(height))
    base = gradient_rgb(width, 1, colors)
    px = base.load()
    br, bg_g, bb = hex_to_rgb(bg)
    for x in range(width):
        t = x / max(1, width - 1)
        keep = 1.0 - 0.93 * max(0.0, (t - 0.50) / 0.50)
        r, g, b = px[x, 0]
        px[x, 0] = (
            round(r * keep + br * (1 - keep)),
            round(g * keep + bg_g * (1 - keep)),
            round(b * keep + bb * (1 - keep)),
        )
    return base.resize((width, height), Image.Resampling.NEAREST)


@lru_cache(maxsize=64)
def rounded_mask(width: int, height: int, radius: int) -> Image.Image:
    """超采样圆角遮罩，边缘比 PIL 直接画圆角更干净。"""
    width, height = max(1, int(width)), max(1, int(height))
    scale = 4
    big = Image.new("L", (width * scale, height * scale), 0)
    ImageDraw.Draw(big).rounded_rectangle(
        (0, 0, width * scale - 1, height * scale - 1),
        radius=max(0, radius) * scale,
        fill=255,
    )
    return big.resize((width, height), Image.Resampling.LANCZOS)


# ---------------------------------------------------------------------------
# 字体
# ---------------------------------------------------------------------------

class FontBook:
    """字体加载与字重管理：优先 Noto Sans SC 可变字体，回退微软雅黑。"""

    def __init__(self, override: str | None, assets: Path | None = None) -> None:
        candidates: list[Path] = []
        if assets is not None:
            candidates.append(Path(assets) / "fonts" / "NotoSansSC-VF.ttf")
        candidates.append(Path.cwd() / "assets" / "fonts" / "NotoSansSC-VF.ttf")
        candidates += [
            Path(r"C:\Windows\Fonts\msyh.ttc"),
            Path("/System/Library/Fonts/PingFang.ttc"),
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
            Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
            Path("/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf"),
            Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
            Path(r"C:\Windows\Fonts\simhei.ttf"),
        ]
        # Deduplicate while preserving priority
        seen_str: set[str] = set()
        uniq: list[Path] = []
        for c in candidates:
            s = str(c)
            if s not in seen_str:
                seen_str.add(s)
                uniq.append(c)
        candidates = uniq

        if override:
            path = Path(override).expanduser()
            if not path.is_file():
                raise SpecError(f"找不到 --font 指定的字体文件：{path}")
        else:
            path = next((p for p in candidates if p.is_file()), None)
            if path is None:
                raise SpecError(
                    "未找到可用的中文字体。请用 --font 指定一个 .ttf/.ttc/.otf 字体路径"
                    "（或在 assets/fonts/ 放入 NotoSansSC-VF.ttf）。已尝试的常见位置：\n  "
                    + "\n  ".join(str(p) for p in candidates[:10])
                )
        self.path = path
        self.bold_path = path
        bold = path.with_name("msyhbd.ttc")
        if "msyh" in path.name.lower() and bold.is_file():
            self.bold_path = bold
        self._cache: dict[tuple[int, int], ImageFont.FreeTypeFont] = {}
        self._axes_checked = False
        self._axes: list[dict[str, Any]] = []
        self._probe_axes(ImageFont.truetype(str(path), size=12))
        # fallback flag retained for JSON report compatibility (True = static font, no weight axis)
        self.fallback = not self._axes

    def _probe_axes(self, font: ImageFont.FreeTypeFont) -> list[dict[str, Any]]:
        if not self._axes_checked:
            self._axes_checked = True
            try:
                self._axes = list(font.get_variation_axes() or [])
            except (AttributeError, OSError, ValueError):
                self._axes = []
        return self._axes

    def font(self, size: int, weight: int = 500) -> ImageFont.FreeTypeFont:
        size = max(6, int(size))
        weight = max(100, min(900, int(weight)))
        key = (size, weight)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        path = self.bold_path if weight >= 650 else self.path
        font = ImageFont.truetype(str(path), size=size)
        axes = self._probe_axes(font)
        if axes:
            values: list[int] = []
            for axis in axes:
                name = str(axis.get("name", "")).lower()
                if "weight" in name or "wght" in name:
                    lo = int(axis.get("minimum", 100))
                    hi = int(axis.get("maximum", 900))
                    values.append(max(lo, min(hi, weight)))
                else:
                    values.append(int(axis.get("default", axis.get("minimum", 0))))
            try:
                font.set_variation_by_axes(values)
            except (AttributeError, OSError, ValueError):
                pass
        self._cache[key] = font
        return font

    @property
    def label(self) -> str:
        if self._axes:
            return f"{self.path.name}（可变字重）"
        return f"{self.path.name}（静态字体）"


# ---------------------------------------------------------------------------
# 文本：测量、换行、自动缩字号
# ---------------------------------------------------------------------------

@dataclass
class TextBlock:
    name: str
    lines: list[str]
    size: int
    weight: int
    line_height: int
    spacing: int
    width: int
    height: int
    truncated: bool = False

    @property
    def line_count(self) -> int:
        return len(self.lines)


class TextEngine:
    """所有文字的测量与排版入口。fit_text() 是唯一的“自动适配”接口。"""

    def __init__(self, fonts: FontBook) -> None:
        self.fonts = fonts
        self._metric: dict[tuple[int, int], tuple[ImageFont.FreeTypeFont, int, int]] = {}

    # -- 基础测量 ---------------------------------------------------------
    def _metrics(self, size: int, weight: int) -> tuple[ImageFont.FreeTypeFont, int, int]:
        key = (int(size), int(weight))
        cached = self._metric.get(key)
        if cached is not None:
            return cached
        font = self.fonts.font(size, weight)
        ascent, descent = font.getmetrics()
        try:
            ink = int(font.getbbox(SEED)[3])
        except (OSError, ValueError):
            ink = ascent + descent
        result = (font, ascent + descent, max(1, ink))
        self._metric[key] = result
        return result

    def line_height(self, size: int, weight: int, ratio: float = 1.0) -> int:
        _, advance, _ = self._metrics(size, weight)
        return max(1, int(round(advance * ratio)))

    def ink_bottom(self, size: int, weight: int) -> int:
        _, _, ink = self._metrics(size, weight)
        return ink

    def width(self, font: ImageFont.FreeTypeFont, text: str) -> float:
        try:
            ink = font.getbbox(text)[2]
        except (OSError, ValueError):
            ink = font.getlength(text)
        return max(float(font.getlength(text)), float(ink))

    def tracked_width(self, font: ImageFont.FreeTypeFont, text: str, tracking: float) -> float:
        if not text:
            return 0.0
        return sum(font.getlength(ch) for ch in text) + tracking * (len(text) - 1)

    # -- 换行 -------------------------------------------------------------
    @staticmethod
    def _tokens(paragraph: str) -> list[str]:
        tokens: list[str] = []
        buf = ""
        for ch in paragraph:
            ascii_word = ch.isascii() and (ch.isalnum() or ch in "._%+-/:&#@'’")
            if ascii_word:
                buf += ch
            else:
                if buf:
                    tokens.append(buf)
                    buf = ""
                tokens.append(ch)
        if buf:
            tokens.append(buf)
        return tokens

    def _split_long(self, token: str, font: ImageFont.FreeTypeFont, max_width: float) -> list[str]:
        parts: list[str] = []
        buf = ""
        for ch in token:
            if buf and self.width(font, buf + ch) > max_width:
                parts.append(buf)
                buf = ch
            else:
                buf += ch
        if buf:
            parts.append(buf)
        return parts or [token]

    def wrap(self, text: str, font: ImageFont.FreeTypeFont, max_width: float) -> list[str]:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        out: list[str] = []
        for paragraph in text.split("\n"):
            if not paragraph.strip():
                out.append("")
                continue
            cur: list[str] = []
            for token in self._tokens(paragraph):
                if token.isspace():
                    if cur:
                        cur.append(" ")
                    continue
                if not cur:
                    if self.width(font, token) > max_width:
                        pieces = self._split_long(token, font, max_width)
                        out.extend(pieces[:-1])
                        cur = [pieces[-1]]
                    else:
                        cur = [token]
                    continue
                candidate = cur + [token]
                if self.width(font, "".join(candidate)) > max_width:
                    if token in CLOSING and len(cur) >= 2:
                        moved = cur[-1]
                        rest = cur[:-1]
                        if self.width(font, "".join(rest)) <= max_width:
                            out.append("".join(rest).strip())
                            cur = [moved, token]
                        else:
                            out.append("".join(cur).strip())
                            cur = [token]
                    else:
                        out.append("".join(cur).strip())
                        cur = [token]
                    if len(cur) == 1 and self.width(font, cur[0]) > max_width:
                        pieces = self._split_long(cur[0], font, max_width)
                        out.extend(pieces[:-1])
                        cur = [pieces[-1]]
                else:
                    cur = candidate
            if cur:
                out.append("".join(cur).strip())
            elif out and out[-1] != "":
                out.append("")
        while out and out[0] == "":
            out.pop(0)
        return out or [""]

    # -- 单字号尝试 -------------------------------------------------------
    def try_block(
        self,
        text: str,
        size: int,
        weight: int,
        max_width: float,
        max_height: float,
        max_lines: int | None = None,
        ratio: float = 1.0,
        spacing: int = 0,
        name: str = "text",
    ) -> TextBlock | None:
        text = (text or "").strip()
        if not text:
            return self.empty(name)
        if max_width <= 4 or max_height <= 4:
            return None
        font, _, ink = self._metrics(size, weight)
        lines = self.wrap(text, font, max_width)
        if max_lines is not None and len(lines) > max_lines:
            return None
        line_h = self.line_height(size, weight, ratio)
        height = (len(lines) - 1) * (line_h + spacing) + ink
        width = max((self.width(font, line) for line in lines), default=0.0)
        if width <= max_width + 0.5 and height <= max_height + 0.5:
            return TextBlock(
                name=name,
                lines=lines,
                size=int(size),
                weight=int(weight),
                line_height=line_h,
                spacing=int(spacing),
                width=int(math.ceil(width)),
                height=int(math.ceil(height)),
                truncated=False,
            )
        return None

    def empty(self, name: str = "text") -> TextBlock:
        return TextBlock(name=name, lines=[], size=0, weight=400, line_height=0,
                         spacing=0, width=0, height=0, truncated=False)

    def ellipsize(self, line: str, font: ImageFont.FreeTypeFont, max_width: float,
                  suffix: str = "…") -> str:
        if self.width(font, line + suffix) <= max_width:
            return line + suffix
        lo, hi = 0, len(line)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.width(font, line[:mid] + suffix) <= max_width:
                lo = mid
            else:
                hi = mid - 1
        result = line[:lo].rstrip() + suffix
        return result if self.width(font, result) <= max_width else ""

    # -- 自动适配入口 -----------------------------------------------------
    def fit_text(
        self,
        text: str,
        max_width: float,
        max_height: float,
        *,
        max_size: int,
        min_size: int,
        weight: int = 500,
        max_lines: int | None = None,
        ratio: float = 1.0,
        spacing: int = 0,
        name: str = "text",
    ) -> TextBlock:
        """自动换行 + 自动缩字号；必要时按行数/高度截断并标记 truncated。

        保证返回块的 width <= max_width、height <= max_height（调用方应给出
        至少一个行高的空间）。
        """
        text = (text or "").strip()
        if not text:
            return self.empty(name)
        max_size = max(6, int(max_size))
        min_size = max(6, min(int(min_size), max_size))
        for size in range(max_size, min_size - 1, -1):
            block = self.try_block(text, size, weight, max_width, max_height,
                                   max_lines, ratio, spacing, name)
            if block is not None:
                return block
        return self._truncate(text, min_size, weight, max_width, max_height,
                              max_lines, ratio, spacing, name)

    def _truncate(
        self,
        text: str,
        size: int,
        weight: int,
        max_width: float,
        max_height: float,
        max_lines: int | None,
        ratio: float,
        spacing: int,
        name: str,
    ) -> TextBlock:
        size = max(8, int(size))
        font, _, ink = self._metrics(size, weight)
        lines = self.wrap(text, font, max_width)
        line_h = self.line_height(size, weight, ratio)
        # 极端情况下行高本身就超过区域：继续缩字号直到行高可容纳
        while ink > max_height and size > 8:
            size = max(8, int(size * max(0.72, max_height / max(1, ink))))
            font, _, ink = self._metrics(size, weight)
            lines = self.wrap(text, font, max_width)
            line_h = self.line_height(size, weight, ratio)
        capacity = 1 + max(0, int((max_height - ink) // max(1, line_h + spacing)))
        if max_lines is not None:
            capacity = min(capacity, max_lines)
        capacity = max(1, capacity)
        truncated = len(lines) > capacity
        lines = lines[:capacity] or [""]
        if truncated:
            lines[-1] = self.ellipsize(lines[-1], font, max_width)
        fixed: list[str] = []
        for line in lines:
            if self.width(font, line) > max_width:
                line = self.ellipsize(line, font, max_width)
                truncated = True
            fixed.append(line)
        width = max((self.width(font, line) for line in fixed), default=0.0)
        height = (len(fixed) - 1) * (line_h + spacing) + ink
        return TextBlock(
            name=name,
            lines=fixed,
            size=size,
            weight=weight,
            line_height=line_h,
            spacing=spacing,
            width=int(math.ceil(width)),
            height=int(math.ceil(min(height, max_height))),
            truncated=truncated or height > max_height,
        )


def fit_text(engine: TextEngine, text: str, max_width: float, max_height: float, **kwargs: Any) -> TextBlock:
    """可复用入口（README 中引用的 fit_text）：委托给 TextEngine.fit_text。"""
    return engine.fit_text(text, max_width, max_height, **kwargs)


# ---------------------------------------------------------------------------
# 图片资产
# ---------------------------------------------------------------------------

class AssetStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else None
        self._rgba: dict[str, Image.Image | None] = {}
        self._cover: dict[tuple[str, int, int, float, float], Image.Image] = {}

    def path_of(self, name: str) -> Path | None:
        if self.root is None:
            return None
        name = (name or "").replace("\\", "/")
        if not safe_asset_name(name):
            return None
        path = self.root / name
        return path if path.is_file() else None

    def rgba(self, name: str) -> Image.Image | None:
        if name in self._rgba:
            return self._rgba[name]
        path = self.path_of(name)
        if path is None:
            self._rgba[name] = None
            return None
        try:
            im = Image.open(path)
            im.load()
            im = im.convert("RGBA")
        except (OSError, ValueError):
            im = None
        self._rgba[name] = im
        return im

    def cover(self, name: str, width: int, height: int, focus: tuple[float, float]) -> Image.Image | None:
        width, height = max(1, int(width)), max(1, int(height))
        key = (name, width, height, round(float(focus[0]), 4), round(float(focus[1]), 4))
        if key in self._cover:
            return self._cover[key]
        im = self.rgba(name)
        if im is None:
            return None
        scale = max(width / im.width, height / im.height)   # 等比缩放，绝不拉伸
        nw = max(width, int(round(im.width * scale)))
        nh = max(height, int(round(im.height * scale)))
        im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        fx = max(0.0, min(1.0, float(focus[0])))
        fy = max(0.0, min(1.0, float(focus[1])))
        ox = max(0, min(nw - width, int(round((nw - width) * fx))))
        oy = max(0, min(nh - height, int(round((nh - height) * fy))))
        cropped = im.crop((ox, oy, ox + width, oy + height)).convert("RGB")
        self._cover[key] = cropped
        return cropped


# ---------------------------------------------------------------------------
# 页面画布 + 几何自检
# ---------------------------------------------------------------------------

class LayoutError(RuntimeError):
    pass


def _intersects(a: tuple[int, int, int, int], b: tuple[int, int, int, int], pad: int = 1) -> bool:
    return (a[0] < b[2] - pad and b[0] < a[2] - pad and
            a[1] < b[3] - pad and b[1] < a[3] - pad)


class Page:
    def __init__(self, fonts: FontBook, store: AssetStore, accent: str | None, role: str,
                 engine: TextEngine) -> None:
        self.fonts = fonts
        self.store = store
        self.engine = engine
        self.role = role
        self.accent = normalize_accent(accent) or ORANGE
        self.colors = [self.accent, PINK, MAGENTA]
        self.im = Image.new("RGB", (W, H), BG)
        self.draw = ImageDraw.Draw(self.im)
        self.text_boxes: list[tuple[str, tuple[int, int, int, int]]] = []
        self.image_boxes: list[tuple[str, tuple[int, int, int, int]]] = []
        self.image_info: dict[str, Any] = {"file": None, "mode": "none", "box": None, "missing": False}
        self.note_block: TextBlock = engine.empty("note")
        self._background()

    def _background(self) -> None:
        for x in range(0, W + 1, 72):
            self.draw.line((x, 0, x, H), fill=GRID, width=1)
        for y in range(0, H + 1, 72):
            self.draw.line((0, y, W, y), fill=GRID, width=1)
        # 四角定位角标，呼应技术图纸感
        mark = mix(self.accent, BG, 0.45)
        self.draw.line((40, 40, 76, 40), fill=mark, width=2)
        self.draw.line((40, 40, 40, 76), fill=mark, width=2)
        self.draw.line((W - 40, 40, W - 76, 40), fill=mark, width=2)
        self.draw.line((W - 40, 40, W - 40, 76), fill=mark, width=2)
        self.draw.line((40, H - 40, 76, H - 40), fill=mark, width=2)
        self.draw.line((40, H - 40, 40, H - 76), fill=mark, width=2)
        self.draw.line((W - 40, H - 40, W - 76, H - 40), fill=mix(MAGENTA, BG, 0.45), width=2)
        self.draw.line((W - 40, H - 40, W - 40, H - 76), fill=mix(MAGENTA, BG, 0.45), width=2)

    # -- 记录 -------------------------------------------------------------
    def record_text(self, name: str, box: tuple[int, int, int, int]) -> None:
        self.text_boxes.append((name, (int(box[0]), int(box[1]), int(box[2]), int(box[3]))))

    def record_image(self, name: str, box: tuple[int, int, int, int], mode: str,
                     file: str, missing: bool = False) -> None:
        b = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
        self.image_boxes.append((name, b))
        self.image_info = {"file": file, "mode": mode, "box": list(b), "missing": missing}

    def record_decoration_image(self, name: str, box: tuple[int, int, int, int]) -> None:
        """只参与几何自检、不写入 image_info 的图片（如 logo 底板）。"""
        b = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
        self.image_boxes.append((name, b))

    # -- 绘制 -------------------------------------------------------------
    def draw_block(self, block: TextBlock, x: int, y: int, color: str,
                   gradient_last: bool = False, gradient: Sequence[str] | None = None) -> None:
        if not block.lines:
            return
        font = self.fonts.font(block.size, block.weight)
        advance = block.line_height + block.spacing
        for i, line in enumerate(block.lines):
            ly = y + i * advance
            if gradient_last and gradient and i == len(block.lines) - 1 and line:
                self.gradient_text(x, ly, line, font, gradient)
            elif line:
                self.draw.text((x, ly), line, font=font, fill=color)
        self.record_text(block.name, (x, y, x + block.width, y + block.height))

    def gradient_text(self, x: int, y: int, text: str, font: ImageFont.FreeTypeFont,
                      colors: Sequence[str]) -> None:
        try:
            bbox = font.getbbox(text)
            width = int(max(font.getlength(text), bbox[2])) + 4
            height = int(bbox[3]) + 4
        except (OSError, ValueError):
            width = int(font.getlength(text)) + 4
            height = int(font.size * 1.4)
        mask = Image.new("L", (max(1, width), max(1, height)), 0)
        ImageDraw.Draw(mask).text((0, 0), text, font=font, fill=255)
        grad = gradient_rgb(width, height, colors)
        self.im.paste(grad, (int(x), int(y)), mask)

    def card(self, box: tuple[int, int, int, int], radius: int = 18,
             fill: str = SURFACE, border: str = LINE, width: int = 2) -> None:
        self.draw.rounded_rectangle(box, radius=radius, fill=fill, outline=border, width=width)

    def badge_number(self, x: int, y: int, size: int, label: str, fill: str,
                     fg: str, border: str | None = None) -> None:
        self.draw.rounded_rectangle((x, y, x + size, y + size), radius=max(8, size // 4),
                                    fill=fill, outline=border or fill, width=1)
        font_size = max(12, size - 16)
        font = self.fonts.font(font_size, 800)
        tw = font.getlength(label)
        ink = self.engine.ink_bottom(font_size, 800)
        tx = x + (size - tw) / 2
        ty = y + (size - ink) / 2
        self.draw.text((tx, ty), label, font=font, fill=fg)
        self.record_text("badge", (int(tx), int(ty), int(tx + tw), int(ty + ink)))

    def debug_boxes(self) -> None:
        for _, box in self.text_boxes:
            self.draw.rectangle(box, outline="#00E5FF", width=1)
        for _, box in self.image_boxes:
            self.draw.rectangle(box, outline="#FF00FF", width=2)

    # -- 自检 -------------------------------------------------------------
    def validate(self) -> None:
        for name, box in self.text_boxes:
            if box[0] < 0 or box[1] < 0 or box[2] > W or box[3] > H:
                raise LayoutError(f"[{self.role}] 文字“{name}”超出画布：{box}")
        for name, box in self.image_boxes:
            if box[0] < 0 or box[1] < 0 or box[2] > W or box[3] > H:
                raise LayoutError(f"[{self.role}] 图片“{name}”超出画布：{box}")
        for tname, tbox in self.text_boxes:
            for iname, ibox in self.image_boxes:
                if _intersects(tbox, ibox):
                    raise LayoutError(
                        f"[{self.role}] 文字“{tname}”{tbox} 与图片“{iname}”{ibox} 重叠")
        for i in range(len(self.text_boxes)):
            n1, b1 = self.text_boxes[i]
            for j in range(i + 1, len(self.text_boxes)):
                n2, b2 = self.text_boxes[j]
                if _intersects(b1, b2, pad=0):
                    raise LayoutError(f"[{self.role}] 文字“{n1}”{b1} 与“{n2}”{b2} 重叠")


# ---------------------------------------------------------------------------
# 资产绘制：logo / 右侧面板 / 整宽带
# ---------------------------------------------------------------------------

def draw_logo_plate(page: Page, x: int, y: int, height: int = 66,
                    text: str = "", max_text_w: int = 360) -> int:
    """Draw a rounded brand plate dynamically sized to fitted text (never overflows)."""
    pad_x = 18
    block = page.engine.fit_text(
        text or DEFAULT_BRAND["name"], max_text_w, height - 16,
        max_size=25, min_size=14, weight=800, max_lines=1, name="brand_plate_text",
    )
    plate_w = max(72, int(block.width) + pad_x * 2)
    page.draw.rounded_rectangle((x, y, x + plate_w, y + height), radius=14, fill=WARM)
    ty = int(y + max(0, (height - block.height) // 2))
    page.draw_block(block, x + pad_x, ty, DARK_INK)
    return plate_w


def draw_right_panel(page: Page, name: str, box: tuple[int, int, int, int],
                     focus: tuple[float, float]) -> Image.Image | None:
    x, y, w, h = box
    img = page.store.cover(name, w, h, focus)
    if img is None:
        return None
    # 柔和投影，避免图片像直接贴在底上
    shadow = Image.new("RGBA", (w + 96, h + 96), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle((48, 58, 48 + w, 58 + h), radius=30, fill=(0, 0, 0, 150))
    shadow = shadow.filter(ImageFilter.GaussianBlur(20))
    page.im.paste(shadow, (x - 48, y - 48), shadow)
    page.im.paste(img, (x, y), rounded_mask(w, h, 26))
    page.draw.rounded_rectangle((x, y, x + w - 1, y + h - 1), radius=26,
                                outline=mix(page.accent, BG, 0.45), width=2)
    page.record_image("image", (x, y, x + w, y + h), "right", name)
    return img


def draw_full_band(page: Page, name: str, height: int,
                   focus: tuple[float, float]) -> None:
    height = max(120, min(height, H // 2))
    top = IMAGE_BOTTOM - height
    img = page.store.cover(name, W, height, focus)
    if img is None:
        return
    page.im.paste(img, (0, top))
    fade_h = min(60, max(30, height // 6))
    mask = Image.new("L", (W, fade_h), 0)
    md = ImageDraw.Draw(mask)
    for yy in range(fade_h):
        value = int(round(255 * (yy / max(1, fade_h - 1))))
        md.line((0, yy, W, yy), fill=value)
    page.im.paste(Image.new("RGB", (W, fade_h), BG), (0, top), mask)
    page.draw.line((0, top, W, top), fill=mix(page.accent, BG, 0.55), width=2)
    page.record_image("image", (0, top, W, IMAGE_BOTTOM), "full", name)


# ---------------------------------------------------------------------------
# 页眉 / 页脚 / 标题组
# ---------------------------------------------------------------------------

def draw_tracked(draw: ImageDraw.ImageDraw, x: float, y: float, text: str,
                 font: ImageFont.FreeTypeFont, fill: str, tracking: float) -> None:
    cx = x
    for ch in text:
        draw.text((cx, y), ch, font=font, fill=fill)
        cx += font.getlength(ch) + tracking


def draw_chrome(page: Page, spec: "PageSpec", index: int, brand: "Brand") -> None:
    # Compute page-number geometry FIRST so header text width can be bounded safely.
    num = f"{index:02d}"
    total = "/ 06"
    f_num = page.fonts.font(26, 800)
    f_total = page.fonts.font(19, 600)
    w_num = int(math.ceil(f_num.getlength(num)))
    w_total = int(math.ceil(f_total.getlength(total)))
    x_right = W - MARGIN
    total_x = x_right - w_total
    num_x = total_x - 8 - w_num

    role = spec.role
    if role in ("cover", "company"):
        avail = max(80, num_x - MARGIN - 22 - 140)
        plate_w = draw_logo_plate(page, MARGIN, 44, 66, text=brand.name,
                                  max_text_w=min(360, avail))
        desc_x = MARGIN + plate_w + 22
        max_desc_w = max(40, min(420, num_x - desc_x - 20))
        block = page.engine.fit_text(
            brand.descriptor, max_desc_w, 26, max_size=19, min_size=12, weight=600,
            max_lines=1, name="header_desc",
        )
        page.draw_block(block, desc_x, 64, TERTIARY)
    else:
        name_block = page.engine.fit_text(
            brand.name, min(300, max(80, num_x - MARGIN - 180)), 30,
            max_size=24, min_size=16, weight=800,
            max_lines=1, name="header_brand",
        )
        page.draw_block(name_block, MARGIN, 58, INK)
        dot_x = MARGIN + name_block.width + 16
        page.draw.ellipse((dot_x, 70, dot_x + 4, 74), fill=page.accent)
        desc_x = dot_x + 14
        max_desc_w = max(40, min(420, num_x - desc_x - 20))
        desc = page.engine.fit_text(
            brand.descriptor, max_desc_w, 26, max_size=18, min_size=12, weight=500,
            max_lines=1, name="header_desc",
        )
        page.draw_block(desc, desc_x, 64, TERTIARY)
    page.draw.text((num_x, 54), num, font=f_num, fill=INK)
    page.draw.text((total_x, 62), total, font=f_total, fill=TERTIARY)
    page.record_text("page_num", (num_x, 54, num_x + w_num, 54 + page.engine.ink_bottom(26, 800)))
    page.record_text("page_total", (total_x, 62, total_x + w_total, 62 + page.engine.ink_bottom(19, 600)))

    # 页眉分隔线：品牌渐变，右端淡出
    page.im.paste(gradient_fade(SAFE_W, 2, page.colors), (MARGIN, HEADER_LINE_Y))
    draw_footer(page, spec, brand)


def draw_footer(page: Page, spec: "PageSpec", brand: "Brand") -> None:
    page.draw.line((MARGIN, FOOTER_LINE_Y, W - MARGIN, FOOTER_LINE_Y), fill=LINE, width=1)
    note_text = spec.note or brand.footer
    note = page.engine.fit_text(
        note_text, 700, 26, max_size=18, min_size=11, weight=500,
        max_lines=1, name="note",
    )
    page.draw_block(note, MARGIN, FOOTER_TEXT_Y, TERTIARY)
    page.note_block = note
    brand_block = page.engine.fit_text(
        brand.name, 200, 26, max_size=17, min_size=11, weight=700,
        max_lines=1, name="footer_brand",
    )
    page.draw_block(brand_block, W - MARGIN - brand_block.width, FOOTER_TEXT_Y, TERTIARY)


def draw_kicker(page: Page, spec: "PageSpec", max_width: float) -> TextBlock | None:
    text = (spec.kicker or "").strip()
    if not text:
        return None
    size = 20
    tracking = 1.6
    font = page.fonts.font(size, 800)
    while size > 12 and page.engine.tracked_width(font, text, tracking) > max_width:
        size -= 1
        font = page.fonts.font(size, 800)
    tw = page.engine.tracked_width(font, text, tracking)
    if tw > max_width:
        while text and page.engine.tracked_width(font, text + "…", tracking) > max_width:
            text = text[:-1]
        text = text.rstrip() + "…"
        tw = page.engine.tracked_width(font, text, tracking)
    y = 148
    ink = page.engine.ink_bottom(size, 800)
    page.draw.ellipse((MARGIN, y + ink * 0.42, MARGIN + 8, y + ink * 0.42 + 8), fill=page.accent)
    tx = MARGIN + 18
    draw_tracked(page.draw, tx, y, text, font, page.accent, tracking)
    block = TextBlock("kicker", [text], size, 800, page.engine.line_height(size, 800),
                      0, int(math.ceil(tw)), ink, False)
    page.record_text("kicker", (tx, y, tx + int(math.ceil(tw)), y + ink))
    return block


@dataclass
class HeadingResult:
    bottom: int
    title: TextBlock
    sub: TextBlock
    kicker: TextBlock | None


def draw_heading(page: Page, spec: "PageSpec", width: int, cfg: dict[str, int],
                 bottom_limit: int) -> HeadingResult:
    kicker = draw_kicker(page, spec, min(width, 640))
    title = page.engine.fit_text(
        spec.title, width, cfg["title_h"],
        max_size=cfg["title_max"], min_size=cfg["title_min"],
        weight=800, max_lines=cfg["title_lines"], ratio=0.94, name="title",
    )
    page.draw_block(title, MARGIN, TITLE_Y, INK,
                    gradient_last=(len(title.lines) >= 2), gradient=page.colors)
    title_bottom = TITLE_Y + title.height

    bar_y = title_bottom + 20
    page.im.paste(gradient_rgb(72, 4, page.colors), (MARGIN, bar_y))
    sub_y = bar_y + 4 + 24

    sub = page.engine.empty("sub")
    if spec.sub:
        avail = bottom_limit - sub_y
        if avail >= 28:
            cap = min(avail, cfg["sub_max"] * cfg["sub_lines"] * 1.5 + 20)
            sub = page.engine.fit_text(
                spec.sub, width, cap,
                max_size=cfg["sub_max"], min_size=cfg["sub_min"],
                weight=400, max_lines=cfg["sub_lines"], ratio=1.0, name="sub",
            )
            page.draw_block(sub, MARGIN, sub_y, MUTED)

    bottom = (sub_y + sub.height) if sub.lines else (bar_y + 4)
    return HeadingResult(bottom, title, sub, kicker)


# ---------------------------------------------------------------------------
# 条目组：统一字号 + 卡片内自动适配
# ---------------------------------------------------------------------------

@dataclass
class GroupFit:
    head_size: int
    desc_size: int
    heads: list[TextBlock]
    descs: list[TextBlock]
    head_slot: int
    desc_slot: int
    gap: int
    total: int
    truncated: bool


def split_item(text: str) -> tuple[str, str]:
    """支持 "标题｜说明" 或 "标题|说明" 拆成两行；不拆也无妨。"""
    for sep in ("｜", "|"):
        if sep in text:
            head, desc = text.split(sep, 1)
            return head.strip(), desc.strip()
    return text.strip(), ""


def fit_item_group(
    engine: TextEngine,
    items: Sequence[str],
    head_width: float,
    desc_width: float,
    height: float,
    *,
    head_max: int,
    head_min: int,
    head_lines: int,
    desc_max: int,
    desc_min: int,
    desc_lines: int,
    gap: int = 8,
    head_weight: int = 700,
) -> GroupFit:
    """为一组条目找一个“所有条目都放得下”的统一字号。"""
    parts = [split_item(x) for x in items]
    if not parts:
        return GroupFit(0, 0, [], [], 0, 0, gap, 0, False)
    has_desc = any(desc for _, desc in parts)
    height = max(20.0, float(height))

    for head_size in range(int(head_max), int(head_min) - 1, -1):
        heads: list[TextBlock] = []
        ok = True
        for head, _ in parts:
            block = engine.try_block(head, head_size, head_weight, head_width, height,
                                     head_lines, 0.98, 0, "head")
            if block is None:
                ok = False
                break
            heads.append(block)
        if not ok:
            continue
        head_slot = max((b.height for b in heads), default=0)
        if not has_desc:
            if head_slot <= height:
                return GroupFit(head_size, 0, heads, [engine.empty("desc") for _ in parts],
                                head_slot, 0, 0, head_slot, False)
            continue
        remain = height - head_slot - gap
        if remain < 10:
            continue
        dmax = min(int(desc_max), max(int(desc_min), int(head_size * 0.82)))
        for desc_size in range(dmax, int(desc_min) - 1, -1):
            descs: list[TextBlock] = []
            ok = True
            for _, desc in parts:
                if not desc:
                    descs.append(engine.empty("desc"))
                    continue
                block = engine.try_block(desc, desc_size, 400, desc_width, remain,
                                         desc_lines, 1.0, 0, "desc")
                if block is None:
                    ok = False
                    break
                descs.append(block)
            if not ok:
                continue
            desc_slot = max((b.height for b in descs), default=0)
            total = head_slot + gap + desc_slot
            if total <= height:
                return GroupFit(head_size, desc_size, heads, descs, head_slot,
                                desc_slot, gap, total, False)

    # 兜底：最小字号 + 单条截断，确保不溢出
    head_size = int(head_min)
    head_cap = max(12.0, height * 0.65)
    heads = [
        engine.fit_text(head, head_width, head_cap, max_size=head_size, min_size=8,
                        weight=head_weight, max_lines=head_lines, ratio=0.98, name="head")
        for head, _ in parts
    ]
    head_slot = max((b.height for b in heads), default=0)
    remain = max(10.0, height - head_slot - gap)
    desc_size = int(desc_min)
    descs: list[TextBlock] = []
    for _, desc in parts:
        if not desc:
            descs.append(engine.empty("desc"))
        else:
            descs.append(engine.fit_text(desc, desc_width, remain, max_size=desc_size,
                                         min_size=8, weight=400, max_lines=desc_lines,
                                         ratio=1.0, name="desc"))
    desc_slot = max((b.height for b in descs), default=0)
    total = head_slot + gap + desc_slot
    truncated = any(b.truncated for b in heads + descs)
    return GroupFit(head_size, desc_size, heads, descs, head_slot, desc_slot,
                    gap, total, truncated)


def items_metrics(fit: GroupFit, count: int, truncated: bool | None = None) -> dict[str, Any]:
    if count == 0:
        return {"count": 0, "size": 0, "desc_size": 0, "lines": 0, "truncated": False}
    lines = max((b.line_count for b in fit.heads), default=0)
    lines = max(lines, max((b.line_count for b in fit.descs), default=0))
    return {
        "count": count,
        "size": fit.head_size,
        "desc_size": fit.desc_size,
        "lines": lines,
        "truncated": fit.truncated if truncated is None else truncated,
    }


def draw_group_blocks(page: Page, fit: GroupFit, i: int, head_x: int, head_y: int,
                      desc_x: int, desc_y: int) -> None:
    page.draw_block(fit.heads[i], head_x, head_y, INK)
    if fit.descs[i].lines:
        page.draw_block(fit.descs[i], desc_x, desc_y, MUTED)


# ---------------------------------------------------------------------------
# 封面条目：竖排胶囊或横向胶囊流
# ---------------------------------------------------------------------------

def draw_vertical_items(page: Page, items: Sequence[str], x: int, y: int, width: int,
                        max_h: int) -> dict[str, Any]:
    n = len(items)
    if n == 0:
        return {"count": 0, "size": 0, "lines": 0, "truncated": False}
    gap = 10 if n <= 4 else 8
    row_h = max(36, min(58, (max_h - gap * (n - 1)) // max(1, n)))
    size = max(13, min(24, row_h - 26))
    total = row_h * n + gap * (n - 1)
    y0 = y + max(0, (max_h - total) // 2)
    truncated = False
    for i, item in enumerate(items):
        ry = y0 + i * (row_h + gap)
        page.card((x, ry, x + width, ry + row_h), radius=16)
        cy = ry + row_h / 2
        page.draw.ellipse((x + 22, cy - 3.5, x + 29, cy + 3.5), fill=page.colors[i % 3])
        block = page.engine.fit_text(
            item, width - 70, row_h - 14, max_size=size, min_size=10,
            weight=600, max_lines=1, name=f"item{i}",
        )
        page.draw_block(block, x + 44, ry + (row_h - block.height) // 2, MUTED)
        truncated = truncated or block.truncated
    return {"count": n, "size": size, "lines": 1, "truncated": truncated}


def draw_chip_flow(page: Page, items: Sequence[str], x: int, y: int, max_w: int,
                   max_h: int) -> dict[str, Any]:
    n = len(items)
    if n == 0:
        return {"count": 0, "size": 0, "lines": 0, "truncated": False}
    gap = 12
    size = 24
    chip_h = size + 24
    rows: list[list[tuple[str, int, int]]] = []
    while size >= 13:
        chip_h = size + 24
        chips: list[tuple[str, int, int]] = []
        for item in items:
            f = page.fonts.font(size, 700)
            chips.append((item, int(math.ceil(page.engine.width(f, item))) + 52, chip_h))
        packed: list[list[tuple[str, int, int]]] = []
        cur: list[tuple[str, int, int]] = []
        cur_w = 0
        for chip in chips:
            need = chip[1] + (gap if cur else 0)
            if cur and cur_w + need > max_w:
                packed.append(cur)
                cur = [chip]
                cur_w = chip[1]
            else:
                cur.append(chip)
                cur_w += need
        if cur:
            packed.append(cur)
        total_h = len(packed) * chip_h + (len(packed) - 1) * gap
        if total_h <= max_h and all(c[1] <= max_w for c in chips):
            rows = packed
            break
        size -= 1

    truncated = False
    if not rows:
        # 兜底：最小字号、一行一个、必要时截断标签
        size = 13
        chip_h = min(37, max(22, (max_h - gap * (n - 1)) // max(1, n)))
        f = page.fonts.font(size, 700)
        for item in items:
            text = item
            while text and page.engine.width(f, text + "…") > max_w - 52:
                text = text[:-1]
            text = (text.rstrip() + "…") if text else "…"
            rows.append([(text, max_w, chip_h)])
            truncated = truncated or text != item

    total_h = len(rows) * chip_h + (len(rows) - 1) * gap
    y0 = y + max(0, (max_h - total_h) // 2)
    y_cur = y0
    item_index = 0
    for row in rows:
        x_cur = x
        for text, pill_w, row_h in row:
            page.draw.rounded_rectangle((x_cur, y_cur, x_cur + pill_w, y_cur + row_h),
                                        radius=row_h // 2, fill=SURFACE,
                                        outline=LINE, width=1)
            page.draw.ellipse((x_cur + 18, y_cur + row_h / 2 - 3.5,
                               x_cur + 25, y_cur + row_h / 2 + 3.5),
                              fill=page.colors[item_index % 3])
            block = page.engine.fit_text(text, pill_w - 50, row_h - 14, max_size=size,
                                         min_size=9, weight=700, max_lines=1,
                                         name=f"chip{item_index}")
            page.draw_block(block, x_cur + 36, y_cur + (row_h - block.height) // 2, MUTED)
            truncated = truncated or block.truncated
            x_cur += pill_w + gap
            item_index += 1
        y_cur += chip_h + gap
    return {"count": n, "size": size, "lines": 1, "truncated": truncated}


# ---------------------------------------------------------------------------
# 六页布局
# ---------------------------------------------------------------------------

def _setup_image(page: Page, spec: "PageSpec", text_w_right: int = 548) -> tuple[int, int]:
    """绘制图片并返回 (文字宽度, 内容底边)。"""
    mode = spec.image_mode
    if mode == "right" and spec.image:
        panel = RIGHT_PANEL[spec.role]
        if draw_right_panel(page, spec.image, panel, spec.focus) is not None:
            return text_w_right, CONTENT_BOTTOM
    if mode == "full" and spec.image:
        if page.store.rgba(spec.image) is not None:
            draw_full_band(page, spec.image, BAND_H[spec.role], spec.focus)
            return SAFE_W, IMAGE_BOTTOM - BAND_H[spec.role] - 40
    return SAFE_W, CONTENT_BOTTOM


def layout_cover(page: Page, spec: "PageSpec", brand: "Brand") -> dict[str, Any]:
    text_w, content_bottom = _setup_image(page, spec)
    heading = draw_heading(page, spec, text_w, CFG["cover"], content_bottom - 70)
    area_top = heading.bottom + 36
    area_h = max(60, content_bottom - area_top)
    if not spec.items:
        items = {"count": 0, "size": 0, "lines": 0, "truncated": False}
    elif text_w < 760:
        items = draw_vertical_items(page, spec.items, MARGIN, area_top, text_w, area_h)
    else:
        items = draw_chip_flow(page, spec.items, MARGIN, area_top, text_w, area_h)
    return {"title": heading.title, "sub": heading.sub, "items": items}


def layout_case(page: Page, spec: "PageSpec", brand: "Brand") -> dict[str, Any]:
    text_w, content_bottom = _setup_image(page, spec)
    heading = draw_heading(page, spec, text_w, CFG["case"], content_bottom - 70)
    n = len(spec.items)
    if n == 0:
        return {"title": heading.title, "sub": heading.sub,
                "items": {"count": 0, "size": 0, "lines": 0, "truncated": False}}

    top = heading.bottom + 36
    avail = max(80, content_bottom - top)
    gap = 24
    row_gap = 14
    cols = 1
    rows = n
    card_w = text_w
    if text_w < 620:
        card_h = max(60, (avail - row_gap * (n - 1)) // max(1, n))
        card_h = min(176, card_h)
    elif n <= 3:
        cols = n
        rows = 1
        card_w = (text_w - gap * (cols - 1)) // cols
        card_h = min(avail, 330, max(210, int(avail * 0.58)))
    else:
        cols = 2
        rows = int(math.ceil(n / cols))
        card_w = (text_w - gap) // 2
        card_h = min((avail - gap * (rows - 1)) // rows, 250)
    top += max(0, (avail - (rows * card_h + gap * (rows - 1))) // 2)

    use_gap = gap if cols > 1 else row_gap
    total_h = rows * card_h + use_gap * (rows - 1)
    y0 = top + max(0, (avail - total_h) // 2)

    fit = fit_item_group(
        page.engine, spec.items,
        head_width=max(80, card_w - 84), desc_width=max(80, card_w - 40),
        height=max(30, card_h - 44),
        head_max=28, head_min=16, head_lines=1,
        desc_max=21, desc_min=12, desc_lines=3, gap=8,
    )

    for i in range(n):
        if cols == 1:
            cx = MARGIN
            cy = y0 + i * (card_h + row_gap)
        else:
            row, col = divmod(i, cols)
            cx = MARGIN + col * (card_w + gap)
            cy = y0 + row * (card_h + gap)
        box = (cx, cy, cx + card_w, cy + card_h)
        page.card(box, radius=20)
        page.badge_number(cx + 20, cy + 22, 34, f"{i + 1:02d}",
                          mix(page.accent, BG, 0.18), page.colors[i % 3],
                          mix(page.accent, BG, 0.5))
        page.draw_block(fit.heads[i], cx + 64, cy + 24, INK)
        desc_y = cy + 24 + fit.head_slot + fit.gap
        if fit.descs[i].lines:
            page.draw_block(fit.descs[i], cx + 20, desc_y, MUTED)
        if cols == n and i < n - 1:
            mid_y = cy + card_h // 2
            gx1 = cx + card_w + 6
            gx2 = cx + card_w + gap - 6
            arrow = mix(page.accent, BG, 0.5)
            page.draw.line((gx1, mid_y, gx2, mid_y), fill=arrow, width=2)
            page.draw.line((gx2 - 5, mid_y - 4, gx2, mid_y), fill=arrow, width=2)
            page.draw.line((gx2 - 5, mid_y + 4, gx2, mid_y), fill=arrow, width=2)

    return {"title": heading.title, "sub": heading.sub, "items": items_metrics(fit, n)}


def layout_standard(page: Page, spec: "PageSpec", brand: "Brand") -> dict[str, Any]:
    text_w, content_bottom = _setup_image(page, spec)
    heading = draw_heading(page, spec, text_w, CFG["standard"], content_bottom - 70)
    n = len(spec.items)
    if n == 0:
        return {"title": heading.title, "sub": heading.sub,
                "items": {"count": 0, "size": 0, "lines": 0, "truncated": False}}
    top = heading.bottom + 34
    avail = max(80, content_bottom - top)
    if text_w >= 620 and avail / n >= 100:
        items = _standard_rows(page, spec.items, text_w, top, avail, n)
    else:
        items = _standard_grid(page, spec.items, text_w, top, avail, n)
    return {"title": heading.title, "sub": heading.sub, "items": items}


def _standard_rows(page: Page, items: Sequence[str], text_w: int, top: int,
                   avail: int, n: int) -> dict[str, Any]:
    row_h = min(170, avail // n)
    total = row_h * n
    y0 = top + max(0, (avail - total) // 2)
    head_x = MARGIN + 72
    head_w = text_w - 72
    fit = fit_item_group(
        page.engine, items, head_width=head_w, desc_width=head_w,
        height=max(30, row_h - 20),
        head_max=34, head_min=18, head_lines=1,
        desc_max=23, desc_min=12, desc_lines=2, gap=8,
    )
    for i in range(n):
        ry = y0 + i * row_h
        if i < n - 1:
            page.draw.line((MARGIN + 22, ry + 52, MARGIN + 22, ry + row_h + 10),
                           fill=LINE, width=2)
        page.draw.ellipse((MARGIN, ry + 8, MARGIN + 44, ry + 52), fill=page.colors[i % 3])
        num_font = page.fonts.font(17, 800)
        label = f"{i + 1:02d}"
        tw = num_font.getlength(label)
        ink = page.engine.ink_bottom(17, 800)
        nx = MARGIN + 22 - tw / 2
        ny = ry + 30 - ink / 2
        page.draw.text((nx, ny), label, font=num_font, fill=BG)
        page.record_text("step_num", (int(nx), int(ny), int(nx + tw), int(ny + ink)))
        content_y = ry + 10 + max(0, (row_h - 20 - fit.total) // 2)
        page.draw_block(fit.heads[i], head_x, content_y, INK)
        if fit.descs[i].lines:
            page.draw_block(fit.descs[i], head_x, content_y + fit.head_slot + fit.gap, MUTED)
        page.draw.line((head_x, ry + row_h - 8, head_x + head_w, ry + row_h - 8),
                       fill=LINE, width=1)
    return items_metrics(fit, n)


def _pick_cols(n: int, avail: int, text_w: int) -> int:
    """空间够时优先 2 列；文字太宽或高度不足时退到 3 列。"""
    for cols in (2, 3):
        rows = int(math.ceil(n / cols))
        gap = 14
        card_h = (avail - gap * (rows - 1)) // rows
        if card_h >= 135:
            return cols
    return 3 if text_w >= 840 else 2


def _standard_grid(page: Page, items: Sequence[str], text_w: int, top: int,
                   avail: int, n: int) -> dict[str, Any]:
    """横向空间不足（例如整宽带占掉下半页）时，把标准条目改成卡片网格。"""
    cols = _pick_cols(n, avail, text_w)
    rows = int(math.ceil(n / cols))
    gap = 14
    card_w = (text_w - gap * (cols - 1)) // cols
    card_h = (avail - gap * (rows - 1)) // rows
    head_off = 56 if card_h >= 100 else 44
    badge = 28 if card_h >= 100 else 24
    fit = fit_item_group(
        page.engine, items, head_width=max(80, card_w - 40),
        desc_width=max(80, card_w - 40), height=max(20, card_h - head_off - 12),
        head_max=26, head_min=15, head_lines=2,
        desc_max=20, desc_min=11, desc_lines=3, gap=6,
    )
    for i in range(n):
        row, col = divmod(i, cols)
        cx = MARGIN + col * (card_w + gap)
        cy = top + row * (card_h + gap)
        page.card((cx, cy, cx + card_w, cy + card_h), radius=18)
        page.badge_number(cx + 18, cy + 14, badge, f"{i + 1:02d}",
                          mix(page.accent, BG, 0.16), page.colors[i % 3],
                          mix(page.accent, BG, 0.45))
        head_y = cy + head_off
        page.draw_block(fit.heads[i], cx + 20, head_y, INK)
        if fit.descs[i].lines:
            page.draw_block(fit.descs[i], cx + 20, head_y + fit.head_slot + fit.gap, MUTED)
    return items_metrics(fit, n)


def layout_scope(page: Page, spec: "PageSpec", brand: "Brand") -> dict[str, Any]:
    text_w, content_bottom = _setup_image(page, spec)
    heading = draw_heading(page, spec, text_w, CFG["scope"], content_bottom - 70)
    n = len(spec.items)
    if n == 0:
        return {"title": heading.title, "sub": heading.sub,
                "items": {"count": 0, "size": 0, "lines": 0, "truncated": False}}
    top = heading.bottom + 36
    avail = max(80, content_bottom - top)

    if text_w < 620:
        cols = 1
    elif n <= 3:
        cols = n
    elif n in (4, 5):
        cols = 2
    else:
        cols = 3
    rows = int(math.ceil(n / cols))
    gap = 16
    card_w = (text_w - gap * (cols - 1)) // cols
    card_h = min((avail - gap * (rows - 1)) // rows, 300 if rows <= 2 else 220)
    grid_h = rows * card_h + gap * (rows - 1)
    top += max(0, (avail - grid_h) // 2)
    fit = fit_item_group(
        page.engine, spec.items, head_width=max(80, card_w - 40),
        desc_width=max(80, card_w - 40), height=max(30, card_h - 76),
        head_max=30, head_min=16, head_lines=2,
        desc_max=21, desc_min=11, desc_lines=3, gap=8,
    )
    for i in range(n):
        row, col = divmod(i, cols)
        cx = MARGIN + col * (card_w + gap)
        cy = top + row * (card_h + gap)
        page.card((cx, cy, cx + card_w, cy + card_h), radius=20)
        eyebrow_font = page.fonts.font(15, 800)
        num_ink = page.engine.ink_bottom(15, 800)
        desc_h = fit.descs[i].height if fit.descs[i].lines else 0
        block_h = num_ink + 14 + fit.head_slot + (fit.gap + desc_h if desc_h else 0)
        oy = cy + max(18, (card_h - block_h) // 2)
        page.draw.text((cx + 20, oy), f"{i + 1:02d}", font=eyebrow_font,
                       fill=page.colors[i % 3])
        page.record_text("scope_num", (cx + 20, oy,
                                       cx + 20 + int(eyebrow_font.getlength(f"{i + 1:02d}")),
                                       oy + num_ink))
        if card_h >= 170:
            page.im.paste(gradient_rgb(36, 3, page.colors), (cx + 20, oy + num_ink + 4))
        head_y = oy + num_ink + 14
        page.draw_block(fit.heads[i], cx + 20, head_y, INK)
        if fit.descs[i].lines:
            page.draw_block(fit.descs[i], cx + 20, head_y + fit.head_slot + fit.gap, MUTED)
        page.draw.line((cx + 20, cy + card_h - 18, cx + card_w - 20, cy + card_h - 18),
                       fill=LINE, width=1)
    return {"title": heading.title, "sub": heading.sub, "items": items_metrics(fit, n)}


def layout_process(page: Page, spec: "PageSpec", brand: "Brand") -> dict[str, Any]:
    text_w, content_bottom = _setup_image(page, spec)
    heading = draw_heading(page, spec, text_w, CFG["process"], content_bottom - 70)
    n = len(spec.items)
    if n == 0:
        return {"title": heading.title, "sub": heading.sub,
                "items": {"count": 0, "size": 0, "lines": 0, "truncated": False}}
    top = heading.bottom + 34
    avail = max(80, content_bottom - top)
    if text_w >= 620 and avail / n >= 98:
        items = _process_rows(page, spec.items, text_w, top, avail, n)
    else:
        items = _process_grid(page, spec.items, text_w, top, avail, n)
    return {"title": heading.title, "sub": heading.sub, "items": items}


def _process_rows(page: Page, items: Sequence[str], text_w: int, top: int,
                  avail: int, n: int) -> dict[str, Any]:
    row_h = min(160, avail // n)
    total = row_h * n
    y0 = top + max(0, (avail - total) // 2)
    head_x = MARGIN + 76
    head_w = text_w - 76
    fit = fit_item_group(
        page.engine, items, head_width=head_w, desc_width=head_w,
        height=max(30, row_h - 18),
        head_max=32, head_min=17, head_lines=1,
        desc_max=22, desc_min=12, desc_lines=2, gap=8,
    )
    for i in range(n):
        ry = y0 + i * row_h
        node = (MARGIN + 2, ry + 10, MARGIN + 46, ry + 54)
        if i < n - 1:
            page.draw.line((MARGIN + 24, ry + 54, MARGIN + 24, ry + row_h + 10),
                           fill=mix(page.accent, BG, 0.3), width=2)
        page.draw.ellipse(node, fill=SURFACE, outline=page.colors[i % 3], width=2)
        num_font = page.fonts.font(17, 800)
        label = f"{i + 1:02d}"
        tw = num_font.getlength(label)
        ink = page.engine.ink_bottom(17, 800)
        nx = MARGIN + 24 - tw / 2
        ny = ry + 32 - ink / 2
        page.draw.text((nx, ny), label, font=num_font, fill=page.colors[i % 3])
        page.record_text("step_num", (int(nx), int(ny), int(nx + tw), int(ny + ink)))
        content_y = ry + 10 + max(0, (row_h - 18 - fit.total) // 2)
        page.draw_block(fit.heads[i], head_x, content_y, INK)
        if fit.descs[i].lines:
            page.draw_block(fit.descs[i], head_x, content_y + fit.head_slot + fit.gap, MUTED)
        page.draw.line((head_x, ry + row_h - 8, head_x + head_w, ry + row_h - 8),
                       fill=LINE, width=1)
    return items_metrics(fit, n)


def _process_grid(page: Page, items: Sequence[str], text_w: int, top: int,
                  avail: int, n: int) -> dict[str, Any]:
    """纵向空间不足时，把流程改成 2/3 列节点卡。"""
    cols = _pick_cols(n, avail, text_w)
    rows = int(math.ceil(n / cols))
    gap = 14
    card_w = (text_w - gap * (cols - 1)) // cols
    card_h = (avail - gap * (rows - 1)) // rows
    head_off = 56 if card_h >= 100 else 44
    node = 32 if card_h >= 100 else 28
    fit = fit_item_group(
        page.engine, items, head_width=max(80, card_w - 40),
        desc_width=max(80, card_w - 40), height=max(20, card_h - head_off - 12),
        head_max=26, head_min=15, head_lines=2,
        desc_max=20, desc_min=11, desc_lines=2, gap=6,
    )
    for i in range(n):
        row, col = divmod(i, cols)
        cx = MARGIN + col * (card_w + gap)
        cy = top + row * (card_h + gap)
        page.card((cx, cy, cx + card_w, cy + card_h), radius=18)
        page.draw.rounded_rectangle((cx + 18, cy + 14, cx + 18 + node, cy + 14 + node),
                                    radius=12, fill=SURFACE_2,
                                    outline=page.colors[i % 3], width=1)
        f = page.fonts.font(13 if node <= 28 else 15, 800)
        label = f"{i + 1:02d}"
        page.draw.text((cx + 18 + node / 2 - f.getlength(label) / 2, cy + 14 + node / 2 - 8),
                       label, font=f, fill=page.colors[i % 3])
        page.record_text("step_num", (cx + 18, cy + 14, cx + 18 + node, cy + 14 + node))
        head_y = cy + head_off
        page.draw_block(fit.heads[i], cx + 20, head_y, INK)
        if fit.descs[i].lines:
            page.draw_block(fit.descs[i], cx + 20, head_y + fit.head_slot + fit.gap, MUTED)
    return items_metrics(fit, n)


def layout_company(page: Page, spec: "PageSpec", brand: "Brand") -> dict[str, Any]:
    mode = spec.image_mode
    band_top = IMAGE_BOTTOM - BAND_H["company"]
    panel = RIGHT_PANEL["company"]
    if mode == "right" and spec.image:
        if draw_right_panel(page, spec.image, panel, spec.focus) is None:
            mode = "none"
    elif mode == "full" and spec.image:
        if page.store.rgba(spec.image) is None:
            mode = "none"
        else:
            draw_full_band(page, spec.image, BAND_H["company"], spec.focus)

    if mode == "full":
        content_bottom = band_top - 40
        heading_limit = min(content_bottom - 80, 690)
    elif mode == "right":
        heading_limit = panel[1] - 40
        content_bottom = CONTENT_BOTTOM
    else:
        heading_limit = 690
        content_bottom = CONTENT_BOTTOM

    heading = draw_heading(page, spec, SAFE_W, CFG["company"], heading_limit)

    if mode == "full":
        cta_bottom = content_bottom
        cta_h = 170
    else:
        cta_bottom = CONTENT_BOTTOM
        cta_h = 180
    cta_top = cta_bottom - cta_h

    list_top = heading.bottom + 30
    list_bottom = cta_top - 30
    list_w = 548 if mode == "right" else SAFE_W
    items_meta = {"count": 0, "size": 0, "lines": 0, "truncated": False}
    n = len(spec.items)
    if n:
        list_avail = max(40, list_bottom - list_top)
        gap = 8
        two_col = list_w >= 820 and n >= 5
        if two_col:
            cols = 2
            rows = int(math.ceil(n / cols))
            cell_gap = 14
            cell_w = (list_w - cell_gap) // 2
            row_h = max(30, min(86, (list_avail - gap * (rows - 1)) // rows))
            fit = fit_item_group(
                page.engine, spec.items, head_width=max(80, cell_w - 44),
                desc_width=max(80, cell_w - 44), height=max(24, row_h - 8),
                head_max=22, head_min=13, head_lines=1,
                desc_max=17, desc_min=10, desc_lines=1, gap=4,
            )
            total = rows * row_h + gap * (rows - 1)
            y0 = list_top + max(0, (list_avail - total) // 2)
            for i in range(n):
                row, col = divmod(i, cols)
                _draw_check_item(page, fit, i, MARGIN + col * (cell_w + cell_gap),
                                 y0 + row * (row_h + gap), row_h)
        else:
            row_h = max(30, min(86, (list_avail - gap * (n - 1)) // n))
            fit = fit_item_group(
                page.engine, spec.items, head_width=max(80, list_w - 44),
                desc_width=max(80, list_w - 44), height=max(24, row_h - 8),
                head_max=24, head_min=14, head_lines=1,
                desc_max=18, desc_min=11, desc_lines=1, gap=5,
            )
            total = row_h * n + gap * (n - 1)
            y0 = list_top + max(0, (list_avail - total) // 2)
            for i in range(n):
                _draw_check_item(page, fit, i, MARGIN, y0 + i * (row_h + gap), row_h)
        items_meta = items_metrics(fit, n)

    draw_cta(page, spec, MARGIN, cta_top, SAFE_W, cta_h)
    return {"title": heading.title, "sub": heading.sub, "items": items_meta}


def _draw_check_item(page: Page, fit: GroupFit, i: int, x: int, y: int, row_h: int) -> None:
    """公司页的一条要点：实心强调色勾选框 + 粗标题 + 一行说明。"""
    page.draw.rounded_rectangle((x, y + (row_h - 22) // 2,
                                 x + 22, y + (row_h + 22) // 2),
                                radius=7, fill=page.colors[i % 3],
                                outline=page.colors[i % 3], width=1)
    cx, cy = x + 6, y + (row_h - 22) // 2 + 6
    page.draw.line((cx, cy + 4, cx + 4, cy + 8), fill=BG, width=2)
    page.draw.line((cx + 4, cy + 8, cx + 10, cy), fill=BG, width=2)
    page.draw_block(fit.heads[i], x + 38, y + 4, INK)
    if fit.descs[i].lines:
        page.draw_block(fit.descs[i], x + 38, y + 4 + fit.head_slot + fit.gap, MUTED)


def draw_cta(page: Page, spec: "PageSpec", x: int, y: int, w: int, h: int) -> None:
    page.card((x, y, x + w, y + h), radius=22, fill=SURFACE,
              border=mix(page.accent, BG, 0.45), width=2)
    page.im.paste(gradient_rgb(6, h - 40, page.colors), (x + 18, y + 20))
    cta = page.engine.fit_text(
        spec.cta or DEFAULT_CTA, w - 120, h - 76,
        max_size=38, min_size=18, weight=800, max_lines=1, ratio=0.98, name="cta",
    )
    page.draw_block(cta, x + 48, y + 24, INK)
    note_h = max(20, h - 24 - cta.height - 18)
    note = page.engine.fit_text(
        spec.cta_note or DEFAULT_CTA_NOTE, w - 120, note_h,
        max_size=23, min_size=12, weight=400, max_lines=2, ratio=1.0, name="cta_note",
    )
    page.draw_block(note, x + 48, y + 24 + cta.height + 12, MUTED)


LAYOUTS = {
    "cover": layout_cover,
    "case": layout_case,
    "standard": layout_standard,
    "scope": layout_scope,
    "process": layout_process,
    "company": layout_company,
}


# ---------------------------------------------------------------------------
# spec 解析与校验
# ---------------------------------------------------------------------------

class SpecError(ValueError):
    pass


@dataclass
class Brand:
    name: str
    studio: str
    descriptor: str
    footer: str


@dataclass
class PageSpec:
    role: str
    kicker: str
    title: str
    sub: str
    items: list[str]
    note: str
    image: str | None
    image_mode: str
    accent: str | None
    focus: tuple[float, float]
    cta: str
    cta_note: str
    image_missing: bool = False


ACCENT_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def safe_asset_name(name: str) -> bool:
    """只允许 assets 下的相对文件名；拒绝绝对路径、盘符路径与 .. 穿越。"""
    raw = (name or "").replace("\\", "/")
    if not raw:
        return False
    path = Path(raw)
    if path.is_absolute() or path.anchor:
        return False
    pure = PurePosixPath(raw)
    return not pure.is_absolute() and ".." not in pure.parts


def normalize_accent(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not ACCENT_RE.match(value.strip()):
        raise SpecError(f"accent 必须是 #RRGGBB 或 #RGB 形式，收到：{value!r}")
    s = value.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    return "#" + s.upper()


def _as_text(value: Any, field_name: str, index: int) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return "\n".join(x.strip() for x in value).strip()
    raise SpecError(f"第 {index} 页 {field_name} 必须是字符串（title 也允许字符串数组）")


def load_spec(path: Path, assets: Path | None = None) -> tuple[Brand, list[PageSpec]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise SpecError(f"找不到 spec 文件：{path}")
    except json.JSONDecodeError as exc:
        raise SpecError(f"spec JSON 解析失败：{exc}")
    if not isinstance(raw, dict):
        raise SpecError("spec 顶层必须是 JSON 对象")

    brand_raw = raw.get("brand") or {}
    if not isinstance(brand_raw, dict):
        raise SpecError("brand 必须是对象")
    brand = Brand(
        name=str(brand_raw.get("name") or DEFAULT_BRAND["name"]),
        studio=str(brand_raw.get("studio") or DEFAULT_BRAND["studio"]),
        descriptor=str(brand_raw.get("descriptor") or DEFAULT_BRAND["descriptor"]),
        footer=str(brand_raw.get("footer") or DEFAULT_BRAND["footer"]),
    )

    pages_raw = raw.get("pages")
    if not isinstance(pages_raw, list) or len(pages_raw) != 6:
        raise SpecError("pages 必须是长度为 6 的数组（cover/case/standard/scope/process/company）")

    pages: list[PageSpec] = []
    for i, item in enumerate(pages_raw):
        index = i + 1
        if not isinstance(item, dict):
            raise SpecError(f"第 {index} 页必须是对象")
        role = item.get("role")
        expected = ROLE_ORDER[i]
        if role != expected:
            raise SpecError(
                f"第 {index} 页 role 必须是 {expected!r}（当前 {role!r}）；"
                f"六页顺序固定为 {' / '.join(ROLE_ORDER)}"
            )
        title = _as_text(item.get("title"), "title", index)
        if not title:
            raise SpecError(f"第 {index} 页 title 不能为空")
        sub = _as_text(item.get("sub"), "sub", index)
        note = _as_text(item.get("note"), "note", index)
        kicker = _as_text(item.get("kicker"), "kicker", index) or ROLE_KICKER[role]
        raw_items = item.get("items") or []
        if not isinstance(raw_items, list) or any(not isinstance(x, str) for x in raw_items):
            raise SpecError(f"第 {index} 页 items 必须是字符串数组")
        items = [x.strip() for x in raw_items if x.strip()]
        if len(items) > 6:
            raise SpecError(f"第 {index} 页 items 最多 6 条（当前 {len(items)} 条）")

        image = item.get("image")
        image_missing = False
        if image is not None:
            if not isinstance(image, str) or not image.strip():
                raise SpecError(f"第 {index} 页 image 必须是相对 assets 的文件名")
            image = image.strip()
            if not safe_asset_name(image):
                raise SpecError(f"第 {index} 页 image 必须是 assets 下的相对文件名：{image}")
            if assets is None or not (assets / image).is_file():
                image_missing = True

        mode = item.get("image_mode")
        if mode is None:
            mode = "right" if image else "none"
        if mode not in ("full", "right", "none"):
            raise SpecError(f"第 {index} 页 image_mode 必须是 full / right / none，收到 {mode!r}")
        if image_missing:
            mode = "none"

        accent = normalize_accent(item.get("accent"))

        focus_raw = item.get("image_focus")
        focus = IMAGE_FOCUS.get(image or "", (0.5, 0.38))
        if focus_raw is not None:
            if (not isinstance(focus_raw, list) or len(focus_raw) != 2
                    or any(not isinstance(v, (int, float)) for v in focus_raw)):
                raise SpecError(f"第 {index} 页 image_focus 必须是 [x, y] 两个 0~1 数字")
            focus = (max(0.0, min(1.0, float(focus_raw[0]))),
                     max(0.0, min(1.0, float(focus_raw[1]))))

        pages.append(PageSpec(
            role=role, kicker=kicker, title=title, sub=sub, items=items,
            note=note, image=image, image_mode=mode, accent=accent, focus=focus,
            cta=_as_text(item.get("cta"), "cta", index),
            cta_note=_as_text(item.get("cta_note"), "cta_note", index),
            image_missing=image_missing,
        ))
    return brand, pages


# ---------------------------------------------------------------------------
# 渲染与报告
# ---------------------------------------------------------------------------

def block_metrics(block: TextBlock | None) -> dict[str, Any]:
    if block is None or not block.lines:
        return {"size": 0, "lines": 0, "truncated": False}
    return {
        "size": block.size,
        "lines": block.line_count,
        "truncated": block.truncated,
    }


def render_page(spec: PageSpec, index: int, out_dir: Path, fonts: FontBook,
                store: AssetStore, brand: Brand, debug: bool) -> dict[str, Any]:
    engine = TextEngine(fonts)
    page = Page(fonts, store, spec.accent, spec.role, engine)
    draw_chrome(page, spec, index, brand)
    result = LAYOUTS[spec.role](page, spec, brand)
    page.validate()
    if debug:
        page.debug_boxes()
    path = out_dir / ROLE_FILES[spec.role]
    page.im.save(path, format="PNG", compress_level=6)
    return {
        "index": index,
        "role": spec.role,
        "role_cn": ROLE_CN[spec.role],
        "file": ROLE_FILES[spec.role],
        "size": [W, H],
        "accent": page.accent,
        "title": block_metrics(result.get("title")),
        "sub": block_metrics(result.get("sub")),
        "items": result.get("items", {"count": 0, "size": 0, "lines": 0, "truncated": False}),
        "note": block_metrics(page.note_block),
        "image": page.image_info,
        "image_missing": spec.image_missing,
        "boxes": {"text": len(page.text_boxes), "image": len(page.image_boxes)},
    }


def verify_outputs(out_dir: Path) -> list[dict[str, Any]]:
    results = []
    for role in ROLE_ORDER:
        path = out_dir / ROLE_FILES[role]
        if not path.is_file():
            raise LayoutError(f"缺少输出文件：{path}")
        try:
            with Image.open(path) as probe:
                probe.verify()
        except Exception as exc:  # noqa: BLE001 - 把 Pillow 的各类异常转成可读报错
            raise LayoutError(f"PNG 校验失败：{path}（{exc}）")
        with Image.open(path) as im:
            if im.size != (W, H):
                raise LayoutError(f"尺寸错误：{path.name} 为 {im.size}，应为 {(W, H)}")
            if im.mode != "RGB":
                raise LayoutError(f"色彩模式错误：{path.name} 为 {im.mode}，应为 RGB")
            results.append({
                "file": path.name,
                "size": list(im.size),
                "mode": im.mode,
                "bytes": path.stat().st_size,
            })
    return results


def build_sheet(out_dir: Path) -> Path:
    thumb_w, thumb_h = 360, 480
    gap, margin = 24, 40
    sheet_w = margin * 2 + thumb_w * 3 + gap * 2
    sheet_h = margin * 2 + thumb_h * 2 + gap
    sheet = Image.new("RGB", (sheet_w, sheet_h), BG)
    draw = ImageDraw.Draw(sheet)
    for i, role in enumerate(ROLE_ORDER):
        path = out_dir / ROLE_FILES[role]
        with Image.open(path) as im:
            thumb = im.convert("RGB").resize((thumb_w, thumb_h), Image.Resampling.LANCZOS)
        x = margin + (i % 3) * (thumb_w + gap)
        y = margin + (i // 3) * (thumb_h + gap)
        sheet.paste(thumb, (x, y))
        draw.rectangle((x, y, x + thumb_w - 1, y + thumb_h - 1), outline=LINE, width=1)
    path = out_dir / "overview.png"
    sheet.save(path, format="PNG", compress_level=6)
    return path


def print_report(rows: list[dict[str, Any]], fonts: FontBook, out_dir: Path,
                 checks: list[dict[str, Any]], sheet: Path | None, quiet: bool) -> None:
    if quiet:
        return
    print("=" * 78)
    print("cjk-carousel · 中文六页图文卡片 · 排版报告")
    print("=" * 78)
    print(f"字体：{fonts.label}")
    print(f"输出：{out_dir}")
    print("-" * 78)
    for row in rows:
        t, s, it, n = row["title"], row["sub"], row["items"], row["note"]
        img = row["image"]
        img_txt = "none"
        if img.get("box"):
            b = img["box"]
            suffix = "（缺失，已回退 none）" if row.get("image_missing") else ""
            img_txt = f"{img['mode']} {b[2]-b[0]}x{b[3]-b[1]}{suffix}"
        desc = f"+{it['desc_size']}px" if it.get("desc_size") else ""
        print(
            f"[{row['index']:02d}] {row['role']:<9} {row['file']:<16} "
            f"标题 {t['size']}px/{t['lines']}行{'*' if t['truncated'] else ''}  "
            f"副标 {s['size']}px/{s['lines']}行  "
            f"条目 {it['count']}条/{it['size']}px/{it['lines']}行{desc}"
            f"{'*' if it['truncated'] else ''}  "
            f"页脚 {n['size']}px/{n['lines']}行  "
            f"图 {img_txt}"
        )
    print("-" * 78)
    print(f"尺寸校验：{len(checks)}/6 张均为 1080×1440 RGB")
    truncated = [r["file"] for r in rows
                 if r["title"]["truncated"] or r["sub"]["truncated"]
                 or r["items"]["truncated"] or r["note"]["truncated"]]
    print("截断提示：" + ("无" if not truncated else "、".join(truncated) + "（有文字被截断）"))
    missing = [r["file"] for r in rows if r.get("image_missing")]
    if missing:
        print("图片缺失：" + "、".join(missing) + "（已自动回退 image_mode=none）")
    print("几何自检：文字未出画布；文字与图片 / 文字与文字 0 处重叠")
    if sheet:
        print(f"总览拼版：{sheet}")
    print("=" * 78)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="cjk-carousel 中文六页图文渲染器（参数化，1080×1440，Pillow）",
    )
    parser.add_argument("--spec", required=True, help="spec JSON 路径")
    parser.add_argument("--out", required=True, help="输出目录（自动创建）")
    parser.add_argument("--assets", default=None,
                        help="可选：素材目录；默认查找 spec 同目录下的 assets/，没有则按纯文字卡片渲染")
    parser.add_argument("--font", default=None,
                        help="字体路径覆盖（默认自动查找 Noto Sans SC / 微软雅黑 / 苹方 / 思源黑体）")
    parser.add_argument("--report", default=None, help="可选：把排版报告写成 JSON")
    parser.add_argument("--sheet", action="store_true", help="额外生成 3×2 总览图 overview.png")
    parser.add_argument("--debug-boxes", action="store_true", help="在图上画出文字/图片盒，便于排查")
    parser.add_argument("--quiet", action="store_true", help="不打印排版报告")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)

    spec_path = Path(args.spec).expanduser().resolve()
    if args.assets:
        assets: Path | None = Path(args.assets).expanduser().resolve()
        if not assets.is_dir():
            print(f"[资产错误] --assets 指定的目录不存在：{assets}", file=sys.stderr)
            return 2
    else:
        default_assets = spec_path.parent / "assets"
        assets = default_assets if default_assets.is_dir() else None
    out_dir = Path(args.out).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        brand, pages = load_spec(spec_path, assets)
        fonts = FontBook(args.font, assets)
        store = AssetStore(assets)
        rows = [
            render_page(page, i + 1, out_dir, fonts, store, brand, args.debug_boxes)
            for i, page in enumerate(pages)
        ]
        checks = verify_outputs(out_dir)
        sheet = build_sheet(out_dir) if args.sheet else None
        print_report(rows, fonts, out_dir, checks, sheet, args.quiet)

        if args.report:
            report_path = Path(args.report).expanduser()
            report_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "canvas": [W, H],
                "font": {"file": fonts.path.name, "fallback": fonts.fallback,
                         "variable": bool(fonts._axes)},
                "spec": str(spec_path),
                "assets": str(assets) if assets is not None else None,
                "out": str(out_dir),
                "pages": rows,
                "checks": checks,
            }
            report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8")
            if not args.quiet:
                print(f"JSON 报告：{report_path}")
        return 0
    except SpecError as exc:
        print(f"[spec 错误] {exc}", file=sys.stderr)
        return 2
    except LayoutError as exc:
        print(f"[排版错误] {exc}", file=sys.stderr)
        return 3
    except OSError as exc:
        print(f"[文件错误] {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
