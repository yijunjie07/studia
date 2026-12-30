"""学习通「字体加密」（font-cxsecret）还原。

章节测验页会把题干、选项里的一部分汉字换成别的码位（多是生僻字），再用页内 `style#cxSecretStyle` 里的
Base64 TrueType 字体把这些码位画成原来的字：人看着正常，程序读到的是乱码。这个字体取自思源黑体 CN Normal
1.004（参考客户端那张字形哈希表的字集与 1.004 完全吻合，2.0 新增的 169 个字一个都没有，见
docs/CHAOXING.md §5.5），转成 TrueType 后只留页上用到的字，每页的码位对应都不一样。

还原不靠别人的表，也不要求字形逐字节相同：加密字体里的每个字形和思源黑体画成同样的 16×16 灰度图
（参考图 cx/cxsecret_ref.npz 由 tools/build_cx_font_table.py 从 OFL 授权的字体文件生成），取最像的字。
最像的够像（MAX_DISTANCE）、又和第二像的拉得开（MIN_GAP），才认；认不出的字让那道题照旧停下，绝不猜。
2026-12-13 在全部 20945 个字上试过（每像素均方差，0–1）：转成 TrueType 的误差最大 0.0008，两个不同字
之间最小 0.0026（晝/畫）。
"""
from __future__ import annotations

import base64
import binascii
import re
import threading
from io import BytesIO
from pathlib import Path

TABLE = Path(__file__).with_name("cxsecret_ref.npz")
SIZE = 16            # bitmap edge in pixels
_SCALE = 8           # drawn SIZE*_SCALE wide, then averaged down: anti-aliased edges
_SUBPIXEL = 3        # cv2 fixed-point bits for polygon corners
_STEPS = 8           # line segments per curve
ASCENT = 0.88        # top of the drawn em box (Source Han Sans' ascender), as a share of unitsPerEm
MAX_DISTANCE = 0.0015
MIN_GAP = 0.0010
# Only Han characters are swapped; anything else the font maps stays as the page wrote it.
HAN = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF))

_STYLE = re.compile(r"<style\b[^>]*\bid\s*=\s*['\"]?cxSecretStyle\b[^>]*>(.*?)</style>", re.I | re.S)
_ANY_STYLE = re.compile(r"<style\b[^>]*>(.*?)</style>", re.I | re.S)
_BASE64 = re.compile(r"base64,([A-Za-z0-9+/=\s]+)")
_lock = threading.Lock()
_reference = None


def _is_han(code):
    return any(low <= code <= high for low, high in HAN)


def _contours(draw, glyph_set=None):
    """A glyph's outline as polygons (curves flattened), in font units."""
    from fontTools.pens.basePen import BasePen

    class Flatten(BasePen):
        def __init__(self):
            super().__init__(glyph_set)
            self.contours, self.points = [], []

        def _moveTo(self, pt):
            self.points = [pt]

        def _lineTo(self, pt):
            self.points.append(pt)

        def _curveToOne(self, p1, p2, p3):
            x0, y0 = self.points[-1]
            for i in range(1, _STEPS + 1):
                t = i / _STEPS
                u = 1 - t
                self.points.append((u * u * u * x0 + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t * t * t * p3[0],
                                    u * u * u * y0 + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t * t * t * p3[1]))

        def _qCurveToOne(self, p1, p2):
            x0, y0 = self.points[-1]
            for i in range(1, _STEPS + 1):
                t = i / _STEPS
                u = 1 - t
                self.points.append((u * u * x0 + 2 * u * t * p1[0] + t * t * p2[0],
                                    u * u * y0 + 2 * u * t * p1[1] + t * t * p2[1]))

        def _closePath(self):
            if len(self.points) > 2:
                self.contours.append(self.points)
            self.points = []

        _endPath = _closePath

    pen = Flatten()
    draw(pen)
    return pen.contours


def bitmap(draw, units_per_em, glyph_set=None):
    """One glyph as SIZE*SIZE uint8 grey levels, drawn in the em box (not its own bounds), so where a stroke
    sits and how big it is both count. draw: a glyph's draw(pen). The reference table is made with this too."""
    import cv2
    import numpy as np

    big = SIZE * _SCALE
    scale = big * (1 << _SUBPIXEL) / float(units_per_em)
    top = ASCENT * units_per_em
    canvas = np.zeros((big, big), np.uint8)
    polygons = [np.round(np.array([(x * scale, (top - y) * scale) for x, y in contour])).astype(np.int32)
                for contour in _contours(draw, glyph_set)]
    if polygons:
        cv2.fillPoly(canvas, polygons, 255, lineType=cv2.LINE_8, shift=_SUBPIXEL)
    return cv2.resize(canvas, (SIZE, SIZE), interpolation=cv2.INTER_AREA).reshape(-1)


def reference():
    """(code points, bitmaps as floats 0–1, their squared norms), read once."""
    global _reference
    with _lock:
        if _reference is None:
            import numpy as np

            with np.load(str(TABLE)) as data:
                codes = data["codepoints"].astype(np.int64)
                pictures = data["bitmaps"].astype(np.float32) / 255.0
            _reference = (codes, pictures, (pictures * pictures).sum(1))
        return _reference


class SecretFont:
    """What one page's font draws: chars {encrypted: real}, unknown (encrypted chars nothing matched well)."""

    def __init__(self, chars, diagnostics, glyphs):
        self.chars = chars
        self.unknown = set(diagnostics)
        self.diagnostics = diagnostics
        self.glyphs = glyphs

    def decode(self, text):
        return "".join(self.chars.get(ch, ch) for ch in text or "")

    def unreadable(self, text):
        return "".join(dict.fromkeys(ch for ch in text or "" if ch in self.unknown))


def page_font(page):
    """The TrueType bytes in the page's style#cxSecretStyle (or a font-cxsecret <style>), or None."""
    text = page or ""
    style = _STYLE.search(text)
    block = style.group(1) if style else next(
        (m.group(1) for m in _ANY_STYLE.finditer(text) if "font-cxsecret" in m.group(1)),
        None,
    )
    match = _BASE64.search(block) if block else None
    if not match:
        return None
    try:
        return base64.b64decode("".join(match.group(1).split()), validate=True)
    except (binascii.Error, ValueError):
        return None


def read_font(data):
    """Match every Han code point of an encrypted font against the reference; ValueError if unreadable."""
    import numpy as np
    from fontTools.ttLib import TTFont

    try:
        font = TTFont(BytesIO(data))
        cmap = font.getBestCmap() or {}
        units = font["head"].unitsPerEm
        glyphs = font.getGlyphSet()
        wanted = sorted(code for code in cmap if _is_han(code))
        drawn = [bitmap(glyphs[cmap[code]].draw, units, glyphs) for code in wanted]
    except Exception as exc:
        raise ValueError("加密字体读不出来：%s" % (" ".join(str(exc).split())[:80] or type(exc).__name__)) from exc
    chars, diagnostics, failed_glyphs = {}, {}, {}
    if not wanted:
        return SecretFont(chars, diagnostics, failed_glyphs)
    codes, pictures, norms = reference()
    queries = np.array(drawn, np.float32) / 255.0
    for start in range(0, len(wanted), 256):
        block = queries[start:start + 256]
        with np.errstate(all="ignore"):  # macOS Accelerate flags harmless matmul warnings
            distance = (block * block).sum(1)[:, None] + norms[None, :] - 2.0 * (block @ pictures.T)
        distance = np.maximum(distance, 0.0) / (SIZE * SIZE)
        nearest = np.argpartition(distance, 1, axis=1)[:, :2]
        for row, (first, second) in enumerate(nearest):
            if distance[row, first] > distance[row, second]:
                first, second = second, first
            code = wanted[start + row]
            best, runner_up = distance[row, first], distance[row, second]
            if block[row].max() <= 0:
                reason = "空白字形"
            elif best > MAX_DISTANCE:
                reason = "字形差异过大"
            elif runner_up - best < MIN_GAP:
                reason = "候选字形过于接近"
            else:
                chars[chr(code)] = chr(int(codes[first]))
                continue
            diagnostics[chr(code)] = "%s %s，距离=%.6f，差距=%.6f" % (chr(code), reason, best, runner_up - best)
            # Keep just the grey levels that failed comparison, never the page font.
            failed_glyphs[chr(code)] = drawn[start + row].reshape(SIZE, SIZE)
    return SecretFont(chars, diagnostics, failed_glyphs)
