"""Supply the Brands glyph absent from the Solid master used by epass-fonts."""
import sys

from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.svgLib.path import parse_path
from fontTools.ttLib import TTFont, newTable
from fontTools.ttLib.tables._c_m_a_p import CmapSubtable

# Font Awesome Free 7.2.0 by Fonticons, Inc. (SIL OFL 1.1).
# Unscaled bluetooth-b outline from Font-Awesome-7-Brands-Regular-400.otf.
OUTLINE = (
    "M165 188 258 291 112 448V242L25 328L-6 296L102 188L-6 80L25 48L112 134L114 -64L263 85L165 188Z"
    "M206 291 156 241V341L206 291ZM156 135 206 85 156 35V135Z"
)


def add_bluetooth(path):
    with TTFont(path, recalcTimestamp=False) as font:
        # A Bluetooth-only subset can have no remaining Unicode mappings.
        if "cmap" not in font:
            font["cmap"] = newTable("cmap")
            font["cmap"].tableVersion = 0
            font["cmap"].tables = []
        if 0xF294 in (font.getBestCmap() or {}):
            return
        if font["head"].unitsPerEm != 512:
            raise ValueError("Bluetooth outline requires 512 units per em")
        top = font["CFF "].cff.topDictIndex[0]
        name = "bluetooth-b"
        pen = T2CharStringPen(256 - top.Private.nominalWidthX, None)
        parse_path(OUTLINE, pen)
        strings = top.CharStrings
        strings.charStrings[name] = len(strings.charStringsIndex)
        strings.charStringsIndex.append(pen.getCharString(private=top.Private))
        top.charset.append(name)
        font.setGlyphOrder(top.charset)
        font["hmtx"][name] = (256, -6)
        maps = [table for table in font["cmap"].tables
                if table.isUnicode() and table.format in (4, 12)]
        if not maps:
            table = CmapSubtable.newSubtable(4)
            table.platformID, table.platEncID, table.language = 3, 1, 0
            table.cmap = {}
            font["cmap"].tables.append(table)
            maps.append(table)
        for table in maps:
            table.cmap[0xF294] = name
        font.save(path)


if __name__ == "__main__":
    add_bluetooth(sys.argv[1])
