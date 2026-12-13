"""Build cx/cxsecret_ref.npz: the reference pictures cx/font.py matches a 学习通 encrypted font against.

    python -m tools.build_cx_font_table path/to/SourceHanSansCN-Normal.otf

The input is 思源黑体 CN Normal **1.004** (Adobe, SIL Open Font License 1.1), the release the platform's
font is cut from (docs/CHAOXING.md §5.5):
https://github.com/adobe-fonts/source-han-sans/raw/1.004R/SubsetOTF/CN/SourceHanSansCN-Normal.otf
Every CJK Unified Ideograph it has (U+4E00–U+9FFF, 20945 of them) is drawn by cx.font.bitmap, the same
code that draws the page's glyphs, and saved as 16×16 grey levels. The table holds pictures only, no font.

    python -m tools.build_cx_font_table path/to/SourceHanSansCN-Normal.otf --test-font

writes tests/fixtures/cx-secret-font.ttf instead: a page font made the way the platform makes one (glyphs
converted to TrueType, put under other code points), for the real questions in tests/test_cx_font.py.
"""
import hashlib
import sys
from pathlib import Path

from cx.font import SIZE, TABLE, bitmap

EXPECTED_SHA256 = "8f954efef3d3a248fe547a9bd04f9f66dddc209503db12a6acba9b613fed0941"
RANGE = (0x4E00, 0x9FFF)
TEST_FONT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "cx-secret-font.ttf"
# What the 2026-12-13 毛概 chapter test showed for what its page font drew (read off the question text).
TEST_MAP = {"憬": "东", "憳": "提", "憱": "社", "宪": "会", "憭": "设", "憯": "基", "憰": "方",
            "憸": "一", "憵": "极", "忆": "因", "憹": "素", "憴": "服", "懀": "确", "憿": "处",
            "憾": "理", "憺": "人", "憽": "民", "憻": "矛", "憼": "盾", "懆": "以", "澥": "独",
            "懁": "立", "懅": "主", "恳": "索", "懄": "路", "懏": "发", "應": "生", "襖": "力",
            "懋": "实", "懍": "国", "懎": "工", "懐": "业"}
TEST_BOX = "戀"  # drawn as a plain square: a glyph matching no character


def build(source, target=TABLE):
    import numpy as np
    from fontTools.ttLib import TTFont

    data = Path(source).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != EXPECTED_SHA256:
        print("注意：这不是 1.004 版的 SourceHanSansCN-Normal.otf（sha256 %s）" % digest, file=sys.stderr)
    font = TTFont(source)
    cmap = font.getBestCmap()
    units = font["head"].unitsPerEm
    glyphs = font.getGlyphSet()
    codes = [code for code in sorted(cmap) if RANGE[0] <= code <= RANGE[1]]
    pictures = np.array([bitmap(glyphs[cmap[code]].draw, units, glyphs) for code in codes], np.uint8)
    np.savez_compressed(str(target), codepoints=np.array(codes, np.uint32), bitmaps=pictures,
                        size=np.array([SIZE], np.uint8))
    return len(codes)


def test_font(source, target=TEST_FONT):
    from io import BytesIO

    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.cu2quPen import Cu2QuPen
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    from fontTools.ttLib import TTFont

    font = TTFont(source)
    cmap = font.getBestCmap()
    glyphs = font.getGlyphSet()
    shapes = {".notdef": TTGlyphPen(None).glyph()}
    mapping = {}
    for index, (shown, real) in enumerate(sorted(TEST_MAP.items())):
        pen = TTGlyphPen(None)
        glyphs[cmap[ord(real)]].draw(Cu2QuPen(pen, 1.0, reverse_direction=True))
        shapes["g%d" % index] = pen.glyph()
        mapping[ord(shown)] = "g%d" % index
    pen = TTGlyphPen(None)
    for x, y in ((100, -50), (100, 750), (900, 750), (900, -50)):
        (pen.moveTo if x == 100 and y == -50 else pen.lineTo)((x, y))
    pen.closePath()
    shapes["box"] = pen.glyph()
    mapping[ord(TEST_BOX)] = "box"
    order = list(shapes)
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(order)
    builder.setupCharacterMap(mapping)
    builder.setupGlyf(shapes)
    builder.setupHorizontalMetrics({name: (1000, min((x for x, _ in shape.coordinates), default=0)
                                           if shape.numberOfContours > 0 else 0) for name, shape in shapes.items()})
    builder.setupHorizontalHeader(ascent=880, descent=-120)
    builder.setupNameTable({
        "familyName": "cxsecret test", "styleName": "Regular",
        "copyright": "Glyphs from Source Han Sans CN Normal 1.004, (c) 2014 Adobe Systems Incorporated",
        "licenseDescription": "SIL Open Font License, Version 1.1", "licenseInfoURL": "https://openfontlicense.org"})
    builder.setupOS2()
    builder.setupPost()
    out = BytesIO()
    builder.save(out)
    Path(target).write_bytes(out.getvalue())
    return len(order)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[2] == "--test-font":
        print("%d 个字形 → %s" % (test_font(sys.argv[1]), TEST_FONT))
    elif len(sys.argv) == 2:
        print("%d 个字 → %s" % (build(sys.argv[1]), TABLE))
    else:
        sys.exit(__doc__)
