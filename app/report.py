"""Выгрузка .xlsx с ФИО авторов: диаграмма, сводная таблица, открытые вопросы, комментарии.

В файл попадают только отправленные анкеты. Средние и разрыв — формулы Excel (AVERAGE), чтобы
правка оценки в файле пересчитывала итоги."""
import datetime as dt
import re
import textwrap

from .assessments import get_assessment
from .questionnaire import DONT_KNOW, EXTRA_KEY, EXTRA_TITLE, OPEN_QUESTIONS, blocks_for
from .xlsx import Cell, RadarChart, Sheet, col_letter, write_workbook

FIRST_COL = 4            # D: первая колонка оценивающих (B — компетенция, C — индикатор)
FIRST_ROW = 4            # первая строка данных (строка 3 — шапка)
AVG_TITLE = "Средняя оценка"
GAP_TITLE = "Разрыв (самооценка − средняя)"
_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|]')


def _date(value):
    """ГГГГ-ММ-ДД (или дата) -> ДД.ММ.ГГГГ."""
    if isinstance(value, str):
        value = dt.date.fromisoformat(value)
    return value.strftime("%d.%m.%Y")


def report_columns(con, assessment_id):
    """Отправленные анкеты в порядке колонок выгрузки: роль, затем ФИО."""
    columns = []
    for r in get_assessment(con, assessment_id)["respondents"]:
        if r["status"] != "submitted":
            continue
        header = f"{r['fio']}\n({r['role_title']})"
        columns.append({"assignment_id": r["assignment_id"], "role": r["role"],
                        "fio": r["fio"], "role_title": r["role_title"], "header": header})
    return columns


def _value(cell):
    return cell.cached if cell.formula else cell.value


def _average(cells):
    values = [_value(c) for c in cells if isinstance(_value(c), (int, float))]
    return sum(values) / len(values) if values else ""


def _height(texts, width, minimum=30):
    """Примерная высота для переноса текста без обрезки длинных ответов."""
    lines = max((sum(max(1, len(textwrap.wrap(line, width))) for line in str(t or '').split('\n'))
                 for t in texts), default=1)
    return min(409, max(minimum, lines * 15 + 8))


def _answers(con, columns):
    """{assignment_id: {ключ: значение}} по отправленным анкетам."""
    result = {c["assignment_id"]: {} for c in columns}
    for r in con.execute("SELECT assignment_id, key, value FROM answers"):
        if r["assignment_id"] in result:
            result[r["assignment_id"]][r["key"]] = r["value"]
    return result


def _summary_sheet(title, is_manager, columns, answers):
    n = len(columns)
    cells = {(1, 2): Cell(title, "title"),
             (3, 2): Cell("Компетенция", "header_left"), (3, 3): Cell("Индикатор", "header_left")}
    for i, c in enumerate(columns):
        cells[(3, FIRST_COL + i)] = Cell(c["header"], "header")
    has_self = n > 0 and columns[0]["role"] == "self"
    self_col = FIRST_COL if has_self else None
    others = range(FIRST_COL + (1 if has_self else 0), FIRST_COL + n)  # колонки оценивающих без самооценки
    avg_col = FIRST_COL + n if n else None
    gap_col = avg_col + 1 if has_self else None
    if avg_col:
        cells[(3, avg_col)] = Cell(AVG_TITLE, "header")
    if gap_col:
        cells[(3, gap_col)] = Cell(GAP_TITLE, "header")

    def totals(row, num_style):
        """Колонки «Средняя» и «Разрыв» строки row."""
        if not avg_col:
            return
        if others:
            avg = f"AVERAGE({col_letter(others[0])}{row}:{col_letter(others[-1])}{row})"
            cached = _average(cells[(row, c)] for c in others)
        else:
            avg = f"{col_letter(self_col)}{row}"  # других оценок нет — берётся самооценка
            cached = _value(cells[(row, self_col)])
        formula = f'IFERROR({avg},"")' if others else f'IF(COUNT({avg})=1,{avg},"")'
        cells[(row, avg_col)] = Cell(formula=formula, style=num_style, cached=cached if cached is not None else "")
        if gap_col:
            own = _value(cells[(row, self_col)])
            gap = own - cached if isinstance(own, (int, float)) and isinstance(cached, (int, float)) else ""
            left, right = f"{col_letter(self_col)}{row}", f"{col_letter(avg_col)}{row}"
            cells[(row, gap_col)] = Cell(formula=f'IF(COUNT({left},{right})=2,{left}-{right},"")',
                                         style=num_style, cached=gap)

    row = FIRST_ROW
    for block in blocks_for(is_manager):
        head, items = row, block["items"]
        cells[(head, 2)] = Cell(block["export_title"], "comp")
        cells[(head, 3)] = Cell(None, "comp")
        for k, item in enumerate(items, 1):
            r = head + k
            cells[(r, 2)] = Cell(block["export_title"], "text")
            cells[(r, 3)] = Cell(item["short"], "text")
            for i, c in enumerate(columns):
                value = answers[c["assignment_id"]].get(item["key"])
                cells[(r, FIRST_COL + i)] = Cell(None if value in (None, DONT_KNOW) else int(value), "num")
            totals(r, "num")
        for i in range(n):
            col = FIRST_COL + i
            letter = col_letter(col)
            cells[(head, col)] = Cell(
                formula=f'IFERROR(AVERAGE({letter}{head + 1}:{letter}{head + len(items)}),"")',
                style="comp_num", cached=_average(cells[(r, col)] for r in range(head + 1, head + len(items) + 1)))
        totals(head, "comp_num")
        row = head + len(items) + 1

    widths = {2: 28, 3: 28}
    widths.update({FIRST_COL + i: 24 for i in range(n)})
    for col in (avg_col, gap_col):
        if col:
            widths[col] = 14
    heights = {r: _height([c.value for (rr, col), c in cells.items() if rr == r and col in (2, 3)], 27)
               for r in range(FIRST_ROW, row)}
    heights[3] = _height([c["header"] for c in columns], 23, 47.25)
    return Sheet("Сводная таблица", cells, col_widths=widths, row_heights=heights)


def _diagram_sheet(title, summary):
    """Компактные итоги и радар: ссылки на сводную, без повторения исходных ответов."""
    cells = {(1, 2): Cell(title, "title"), (3, 2): Cell("Компетенция", "header_left")}
    source_cols = sorted(col for (row, col), c in summary.cells.items() if row == 3 and col >= FIRST_COL)
    for col in source_cols:
        cells[(3, col - 1)] = summary.cells[(3, col)]
    row = 4
    for (source_row, col), cell in sorted(summary.cells.items()):
        if col != 2 or cell.style != "comp":
            continue
        cells[(row, 2)] = Cell(cell.value, "comp")
        for source_col in source_cols:
            source = summary.cells[(source_row, source_col)]
            cells[(row, source_col - 1)] = Cell(style="comp_num",
                formula=f"'Сводная таблица'!{col_letter(source_col)}{source_row}", cached=_value(source))
        row += 1
    # Разрыв не является оценкой по шкале 1–5, на радар его не наносим.
    series_cols = [col - 1 for col in source_cols if summary.cells[(3, col)].value != GAP_TITLE]
    chart = RadarChart(row - 1, series_cols, row + 3) if source_cols else None
    cells[(row + 1, 2)] = Cell("Средняя — без самооценки; «Не знаю» не учитывается. "
                               "Если отправлена только самооценка, средняя равна ей.", "title")
    widths = {2: 30, **{c - 1: summary.col_widths[c] for c in source_cols}}
    heights = {r: _height([cells[(r, 2)].value], 28) for r in range(4, row)}
    heights[3] = summary.row_heights[3]
    return Sheet("Диаграмма", cells, col_widths=widths, row_heights=heights, chart=chart)


def _open_questions_sheet(title, columns, answers):
    cells = {(1, 2): Cell(title, "title"), (3, 2): Cell("Открытая обратная связь", "header_left")}
    rows = [(str(num), q["text"], q["key"]) for num, q in enumerate(OPEN_QUESTIONS, 1)]
    rows.append((None, EXTRA_TITLE, EXTRA_KEY))
    # Полностью пустые колонки не добавляем; подпись следует за своим автором.
    columns = [c for c in columns if any((answers[c["assignment_id"]].get(key) or '').strip()
                                       for _, _, key in rows)]
    heights = {3: _height([c["header"] for c in columns], 38, 47.25)}
    for i, c in enumerate(columns):
        cells[(3, 3 + i)] = Cell(c["header"], "header")
    for r, (num, text, key) in enumerate(rows, FIRST_ROW):
        if num is not None:
            cells[(r, 1)] = Cell(int(num), "text")
        cells[(r, 2)] = Cell(text, "text")
        for i, c in enumerate(columns):
            cells[(r, 3 + i)] = Cell(answers[c["assignment_id"]].get(key), "text")
        heights[r] = _height([text] + [answers[c["assignment_id"]].get(key) for c in columns], 38, 45)
    widths = {2: 44}
    widths.update({3 + i: 40 for i in range(len(columns))})
    return Sheet("Открытые вопросы", cells, col_widths=widths, row_heights=heights)


def _comments_sheet(title, is_manager, columns, answers):
    cells = {(1, 2): Cell(title, "title"), (3, 2): Cell("Компетенция", "header_left"),
             (3, 3): Cell("ФИО (роль)", "header_left"), (3, 4): Cell("Комментарий", "header_left")}
    sources = [(b["export_title"], "c:" + b["key"]) for b in blocks_for(is_manager)] + [(EXTRA_TITLE, EXTRA_KEY)]
    row = FIRST_ROW
    heights = {}
    for c in columns:
        for competence, key in sources:
            text = answers[c["assignment_id"]].get(key)
            if text and text.strip():
                cells[(row, 2)] = Cell(competence, "text")
                author = f"{c['fio']} ({c['role_title']})"
                cells[(row, 3)] = Cell(author, "text")
                cells[(row, 4)] = Cell(text, "text")
                heights[row] = max(_height([text], 78), _height([author, competence], 30))
                row += 1
    return Sheet("Комментарии", cells, col_widths={2: 28, 3: 32, 4: 80}, row_heights=heights)


def build_report(con, assessment_id, at=None):
    """Имя файла и содержимое .xlsx с выгрузкой оценки; at — момент выгрузки (по умолчанию сейчас)."""
    at = at or dt.datetime.now()
    a = get_assessment(con, assessment_id)
    columns = report_columns(con, assessment_id)
    answers = _answers(con, columns)
    title = (f"Оценка 360: {a['subject_fio']} · срок {_date(a['deadline'])} · "
             f"заполнили {a['submitted']} из {a['total']} · выгружено {_date(at)} {at:%H:%M}")
    summary = _summary_sheet(title, a["is_manager"], columns, answers)
    data = write_workbook([
        _diagram_sheet(title, summary), summary,
        _open_questions_sheet(title, columns, answers),
        _comments_sheet(title, a["is_manager"], columns, answers),
    ])
    name = _BAD_NAME_CHARS.sub("_", f"Оценка 360 — {a['subject_fio']} — {_date(at)}.xlsx")
    return name, data
