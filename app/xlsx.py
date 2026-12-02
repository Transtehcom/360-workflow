"""Минимальный писатель .xlsx на стандартной библиотеке: листы, ячейки, фиксированный набор стилей.

Строки пишутся как inlineStr (без sharedStrings), у формул может быть кешированное значение.
Excel пересчитывает их при открытии (fullCalcOnLoad). Поддерживается радар компетенций."""
import io
import re
import zipfile
from dataclasses import dataclass, field
from xml.sax.saxutils import escape

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
XML_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

# Запрещено в XML 1.0: управляющие символы (кроме \t \n \r), ￾, ￿ и одиночные суррогаты.
_BAD_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿\ud800-\udfff]")

# Стили: имя -> номер в cellXfs (0 — стиль по умолчанию, в листах не используется).
STYLE_IDS = {"title": 1, "header": 2, "header_left": 3, "comp": 4, "comp_num": 5, "text": 6, "num": 7}

_FONTS = (
    '<font><sz val="11"/><name val="Calibri"/><family val="2"/></font>'                                 # 0 по умолчанию
    '<font><b/><sz val="12"/><name val="Calibri"/><family val="2"/></font>'                             # 1 жирный 12
    '<font><b/><sz val="12"/><color rgb="FF44546A"/><name val="Calibri"/><family val="2"/></font>'      # 2 жирный 12, #44546A
    '<font><b/><sz val="11"/><name val="Calibri"/><family val="2"/></font>'                             # 3 жирный 11
    '<font><sz val="11"/><name val="Calibri"/><family val="2"/></font>'                                 # 4 обычный 11
)
_FILLS = (
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FFE4EEDB"/><bgColor indexed="64"/></patternFill></fill>'
)
_THIN = '<{0} style="thin"><color indexed="64"/></{0}>'
_BORDERS = (
    '<border><left/><right/><top/><bottom/><diagonal/></border>'
    '<border>' + "".join(_THIN.format(side) for side in ("left", "right", "top", "bottom")) + '<diagonal/></border>'
)


def _xf(num_fmt, font, fill, border, horizontal=None, vertical=None, wrap=False):
    align = "".join((
        f' horizontal="{horizontal}"' if horizontal else "",
        f' vertical="{vertical}"' if vertical else "",
        ' wrapText="1"' if wrap else "",
    ))
    return (f'<xf numFmtId="{num_fmt}" fontId="{font}" fillId="{fill}" borderId="{border}" xfId="0" '
            f'applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
            f'<alignment{align}/></xf>')


_CELL_XFS = (
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'    # 0 по умолчанию
    + _xf(0, 1, 0, 0)                                                   # 1 title
    + _xf(0, 2, 0, 1, "center", "center", True)                         # 2 header
    + _xf(0, 2, 0, 1, "left", "center", True)                           # 3 header_left
    + _xf(0, 3, 2, 1, "left", "top", True)                              # 4 comp
    + _xf(164, 3, 2, 1, "right", "top", True)                           # 5 comp_num
    + _xf(0, 4, 0, 1, "left", "top", True)                              # 6 text
    + _xf(164, 4, 0, 1, "right", "top")                                 # 7 num
)

STYLES_XML = (
    XML_HEAD + f'<styleSheet xmlns="{MAIN_NS}">'
    '<numFmts count="1"><numFmt numFmtId="164" formatCode="0.0"/></numFmts>'
    f'<fonts count="5">{_FONTS}</fonts>'
    f'<fills count="3">{_FILLS}</fills>'
    f'<borders count="2">{_BORDERS}</borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    f'<cellXfs count="{len(STYLE_IDS) + 1}">{_CELL_XFS}</cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    '</styleSheet>'
)


@dataclass
class Cell:
    """Ячейка: текст (str), число или формула без «=» (например, "AVERAGE(D5:F5)"); style — ключ STYLE_IDS."""
    value: str | float | int | None = None
    style: str = "text"
    formula: str | None = None
    cached: str | float | int | None = None


@dataclass
class RadarChart:
    """Радар по компактной таблице: категории в B, заголовки в строке 3."""
    last_row: int
    series_cols: list[int]
    anchor_row: int


@dataclass
class Sheet:
    """Лист: cells — {(строка, колонка): Cell}, строки и колонки с 1; ширины и высоты — в единицах Excel."""
    name: str
    cells: dict[tuple[int, int], Cell]
    col_widths: dict[int, float] = field(default_factory=dict)
    row_heights: dict[int, float] = field(default_factory=dict)
    chart: RadarChart | None = None


def col_letter(n: int) -> str:
    """1 -> A, 26 -> Z, 27 -> AA."""
    letters = ""
    while n > 0:
        n, rest = divmod(n - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def _text(value) -> str:
    """Строка для XML: без запрещённых символов и с экранированием."""
    return escape(_BAD_XML_CHARS.sub("", str(value)))


def _num(value) -> str:
    """Число без лишнего «.0» (28.0 -> «28», 47.25 -> «47.25»)."""
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("В ячейку нельзя записать NaN или бесконечность.")
        return str(int(value)) if value.is_integer() else repr(value)
    return str(value)


def _cell_xml(row: int, col: int, cell: Cell) -> str:
    if cell.style not in STYLE_IDS:
        raise ValueError(f"Неизвестный стиль ячейки: {cell.style}")
    head = f'<c r="{col_letter(col)}{row}" s="{STYLE_IDS[cell.style]}"'
    if cell.formula is not None:
        cached = ""
        if cell.cached is not None:
            if isinstance(cell.cached, str):
                head += ' t="str"'
                cached = f'<v>{_text(cell.cached)}</v>'
            else:
                cached = f'<v>{_num(cell.cached)}</v>'
        return f'{head}><f>{_text(cell.formula)}</f>{cached}</c>'
    if cell.value is None:
        return f'{head}/>'
    if isinstance(cell.value, str):
        return f'{head} t="inlineStr"><is><t xml:space="preserve">{_text(cell.value)}</t></is></c>'
    return f'{head}><v>{_num(cell.value)}</v></c>'


def _sheet_xml(sheet: Sheet) -> str:
    rows: dict[int, dict[int, Cell]] = {}
    for (row, col), cell in sheet.cells.items():
        rows.setdefault(row, {})[col] = cell
    for row in sheet.row_heights:
        rows.setdefault(row, {})
    parts = [XML_HEAD, f'<worksheet xmlns="{MAIN_NS}" xmlns:r="{REL_NS}">',
             '<sheetFormatPr defaultRowHeight="15"/>']
    if sheet.col_widths:
        parts.append("<cols>" + "".join(
            f'<col min="{col}" max="{col}" width="{_num(width)}" customWidth="1"/>'
            for col, width in sorted(sheet.col_widths.items())) + "</cols>")
    parts.append("<sheetData>")
    for row in sorted(rows):
        height = sheet.row_heights.get(row)
        attrs = f' ht="{_num(height)}" customHeight="1"' if height is not None else ""
        parts.append(f'<row r="{row}"{attrs}>'
                     + "".join(_cell_xml(row, col, cell) for col, cell in sorted(rows[row].items())) + "</row>")
    parts.append("</sheetData>")
    if sheet.chart:
        parts.append('<drawing r:id="rId1"/>')
    parts.append("</worksheet>")
    return "".join(parts)


def _chart_xml(sheet):
    chart = sheet.chart
    chart_ns = "http://schemas.openxmlformats.org/drawingml/2006/chart"
    drawing_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
    sheet_ref = "'" + sheet.name.replace("'", "''") + "'!"
    count = chart.last_row - 3
    categories = ''.join(f'<c:pt idx="{i}"><c:v>{_text(sheet.cells[(r, 2)].value)}</c:v></c:pt>'
                         for i, r in enumerate(range(4, chart.last_row + 1)))
    series = []
    colors = ("3A4185", "80B1D3", "FDB462", "B3DE69", "BC80BD", "FB8072", "8DD3C7", "BEBADA")
    for i, col in enumerate(chart.series_cols):
        letter = col_letter(col)
        title = _text(sheet.cells[(3, col)].value)
        points = []
        for idx, row in enumerate(range(4, chart.last_row + 1)):
            cell = sheet.cells[(row, col)]
            value = cell.cached if cell.formula else cell.value
            if isinstance(value, (int, float)):
                points.append(f'<c:pt idx="{idx}"><c:v>{_num(value)}</c:v></c:pt>')
        average = i == len(chart.series_cols) - 1
        color = "2F9A97" if average else colors[i % len(colors)]
        series.append(
            f'<c:ser><c:idx val="{i}"/><c:order val="{i}"/>'
            f'<c:tx><c:strRef><c:f>{_text(sheet_ref)}${letter}$3</c:f>'
            f'<c:strCache><c:ptCount val="1"/><c:pt idx="0"><c:v>{title}</c:v></c:pt></c:strCache>'
            '</c:strRef></c:tx>'
            f'<c:spPr><a:ln w="{28575 if average else 15875}"><a:solidFill><a:srgbClr val="{color}"/>'
            '</a:solidFill></a:ln></c:spPr><c:marker><c:symbol val="none"/></c:marker>'
            f'<c:cat><c:strRef><c:f>{_text(sheet_ref)}$B$4:$B${chart.last_row}</c:f>'
            f'<c:strCache><c:ptCount val="{count}"/>{categories}</c:strCache></c:strRef></c:cat>'
            f'<c:val><c:numRef><c:f>{_text(sheet_ref)}${letter}$4:${letter}${chart.last_row}</c:f>'
            f'<c:numCache><c:formatCode>0.0</c:formatCode><c:ptCount val="{count}"/>'
            + ''.join(points) + '</c:numCache></c:numRef></c:val></c:ser>')
    return (XML_HEAD + f'<c:chartSpace xmlns:c="{chart_ns}" xmlns:a="{drawing_ns}">'
            '<c:lang val="ru-RU"/><c:chart><c:autoTitleDeleted val="1"/><c:plotArea>'
            '<c:layout><c:manualLayout><c:layoutTarget val="inner"/><c:xMode val="edge"/>'
            '<c:yMode val="edge"/><c:wMode val="factor"/><c:hMode val="factor"/>'
            '<c:x val="0.20"/><c:y val="0.10"/><c:w val="0.60"/><c:h val="0.66"/>'
            '</c:manualLayout></c:layout>'
            '<c:radarChart><c:radarStyle val="marker"/><c:varyColors val="0"/>'
            + ''.join(series) + '<c:axId val="1"/><c:axId val="2"/></c:radarChart>'
            '<c:catAx><c:axId val="1"/><c:scaling><c:orientation val="minMax"/></c:scaling>'
            '<c:delete val="0"/><c:axPos val="b"/><c:majorTickMark val="none"/>'
            '<c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/><c:crossAx val="2"/>'
            '<c:crosses val="autoZero"/><c:lblOffset val="100"/></c:catAx>'
            '<c:valAx><c:axId val="2"/><c:scaling><c:orientation val="minMax"/>'
            '<c:max val="5"/><c:min val="0"/></c:scaling><c:delete val="0"/><c:axPos val="l"/>'
            '<c:majorGridlines><c:spPr><a:ln w="9525"><a:solidFill><a:srgbClr val="D9DBE6"/>'
            '</a:solidFill></a:ln></c:spPr></c:majorGridlines>'
            '<c:numFmt formatCode="0.0" sourceLinked="0"/><c:majorTickMark val="none"/>'
            '<c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/>'
            '<c:crossAx val="1"/><c:crosses val="autoZero"/><c:majorUnit val="1"/></c:valAx>'
            '</c:plotArea><c:legend><c:legendPos val="b"/><c:layout><c:manualLayout>'
            '<c:xMode val="edge"/><c:yMode val="edge"/><c:wMode val="factor"/><c:hMode val="factor"/>'
            '<c:x val="0.05"/><c:y val="0.81"/><c:w val="0.90"/><c:h val="0.17"/>'
            '</c:manualLayout></c:layout></c:legend>'
            '<c:plotVisOnly val="1"/><c:dispBlanksAs val="gap"/></c:chart></c:chartSpace>')


def _drawing_xml(index, anchor_row):
    return (XML_HEAD + '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<xdr:oneCellAnchor><xdr:from><xdr:col>1</xdr:col><xdr:colOff>0</xdr:colOff>'
            f'<xdr:row>{anchor_row - 1}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>'
            '<xdr:ext cx="10000000" cy="6500000"/><xdr:graphicFrame macro=""><xdr:nvGraphicFramePr>'
            f'<xdr:cNvPr id="{index}" name="Профиль компетенций"/><xdr:cNvGraphicFramePr/>'
            '</xdr:nvGraphicFramePr><xdr:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
            '</xdr:xfrm><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
            f'<c:chart xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:r="{REL_NS}" '
            'r:id="rId1"/></a:graphicData></a:graphic></xdr:graphicFrame><xdr:clientData/>'
            '</xdr:oneCellAnchor></xdr:wsDr>')


def _relationship(kind, target):
    return (XML_HEAD + f'<Relationships xmlns="{PKG_REL_NS}"><Relationship Id="rId1" '
            f'Type="{REL_NS}/{kind}" Target="{target}"/></Relationships>')


def write_workbook(sheets: list[Sheet]) -> bytes:
    """Собирает книгу .xlsx; листы идут в переданном порядке."""
    if not sheets:
        raise ValueError("В книге должен быть хотя бы один лист.")
    n = len(sheets)
    content_types = (
        XML_HEAD + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
                  'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                  for i in range(1, n + 1))
        + '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>')
    chart_types = ''.join(
        f'<Override PartName="/xl/{kind}{i}.xml" ContentType="{mime}"/>'
        for i, s in enumerate(sheets, 1) if s.chart
        for kind, mime in (("charts/chart", "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"),
                           ("drawings/drawing", "application/vnd.openxmlformats-officedocument.drawing+xml")))
    content_types = content_types.replace('</Types>', chart_types + '</Types>')
    root_rels = (
        XML_HEAD + f'<Relationships xmlns="{PKG_REL_NS}">'
        f'<Relationship Id="rId1" Type="{REL_NS}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    workbook = (
        XML_HEAD + f'<workbook xmlns="{MAIN_NS}" xmlns:r="{REL_NS}"><sheets>'
        + "".join(f'<sheet name="{_text(s.name).replace(chr(34), "&quot;")}" sheetId="{i}" r:id="rId{i}"/>'
                  for i, s in enumerate(sheets, 1))
        + '</sheets><calcPr fullCalcOnLoad="1"/></workbook>')
    workbook_rels = (
        XML_HEAD + f'<Relationships xmlns="{PKG_REL_NS}">'
        + "".join(f'<Relationship Id="rId{i}" Type="{REL_NS}/worksheet" Target="worksheets/sheet{i}.xml"/>'
                  for i in range(1, n + 1))
        + f'<Relationship Id="rId{n + 1}" Type="{REL_NS}/styles" Target="styles.xml"/></Relationships>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", root_rels)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        z.writestr("xl/styles.xml", STYLES_XML)
        for i, sheet in enumerate(sheets, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", _sheet_xml(sheet))
            if sheet.chart:
                z.writestr(f"xl/charts/chart{i}.xml", _chart_xml(sheet))
                z.writestr(f"xl/drawings/drawing{i}.xml", _drawing_xml(i, sheet.chart.anchor_row))
                z.writestr(f"xl/worksheets/_rels/sheet{i}.xml.rels",
                           _relationship("drawing", f"../drawings/drawing{i}.xml"))
                z.writestr(f"xl/drawings/_rels/drawing{i}.xml.rels",
                           _relationship("chart", f"../charts/chart{i}.xml"))
    return buf.getvalue()
