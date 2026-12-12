import os
from pathlib import Path

from fpdf import FPDF

CJK_FONTS = (
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)

PERIOD_COLUMNS = (
    ["租户", "计量线", "账期起", "账期止", "上期读数", "本期读数", "用量",
     "单价", "应收(元)", "已收(元)", "未收(元)"],
    ["Household", "Line", "Start", "End", "Prev", "Curr", "Usage",
     "Price", "Due", "Paid", "Unpaid"],
    [18, 26, 18, 18, 21, 21, 12, 10, 15, 15, 15],
)
PAYMENT_COLUMNS = (
    ["缴费日期", "总表", "类型", "账单读数", "单价", "金额(元)", "备注"],
    ["Date", "Meter", "Type", "Reading", "Price", "Amount", "Note"],
    [24, 34, 12, 26, 20, 24, 50],
)


def _reading_text(value, r1, r2, r3) -> str:
    head = f"{value:,}"
    return f"{head} {r1}/{r2}/{r3}" if r1 is not None else head


def _font_path() -> str | None:
    candidates = (os.environ.get("SDF_PDF_FONT", "C:/Windows/Fonts/simhei.ttf"), *CJK_FONTS)
    return next((p for p in candidates if Path(p).exists()), None)


def _document(title: str, headers, widths, rows, font_size: float = 8.0):
    line_h = font_size * 0.55
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_margins(8, 8, 8)
    pdf.set_auto_page_break(auto=True, margin=10)
    pdf.add_page()

    font = _font_path()
    if font:
        pdf.add_font("cjk", fname=font)
        family = "cjk"
    else:
        family = "Helvetica"
    pdf.set_font(family, size=12)
    pdf.cell(0, 9, title, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(family, size=font_size)

    def wrap(text, width):
        return pdf.multi_cell(width, line_h, str(text), border=0, align="C",
                              dry_run=True, output="LINES") or [""]

    def draw(cells, height=None, fill=False):
        lines = [wrap(t, w) for t, w in zip(cells, widths)]
        row_h = height or max(len(x) for x in lines) * line_h + 1.2
        if pdf.get_y() + row_h > pdf.page_break_trigger:
            pdf.add_page()
            draw(headers, height=6.0, fill=True)
        y, x = pdf.get_y(), pdf.l_margin
        if fill:
            pdf.set_fill_color(242, 245, 250)
        for text, w, cell_lines in zip(cells, widths, lines):
            pdf.set_xy(x, y)
            pdf.multi_cell(w, line_h, str(text), border=0, align="C", fill=fill,
                           max_line_height=line_h, new_x="RIGHT", new_y="TOP")
            pdf.rect(x, y, w, row_h)
            x += w
        pdf.set_y(y + row_h)

    draw(headers, height=6.0, fill=True)
    for cells in rows:
        draw(cells)
    return bytes(pdf.output())


def period_report(rows) -> bytes:
    chinese, english, widths = PERIOD_COLUMNS
    cjk = _font_path() is not None
    cells = [[
        x["household_name"], x.get("display_name") or x.get("meter_name") or "",
        x.get("start", ""), x["end"],
        _reading_text(x["start_value"], x["start_r1"], x["start_r2"], x["start_r3"]),
        _reading_text(x["end_value"], x["end_r1"], x["end_r2"], x["end_r3"]),
        f"{x['usage']:,}", x["unit_price"], f"{x['amount']:,.2f}",
        f"{x['paid']:,.2f}", f"{x['outstanding']:,.2f}",
    ] for x in rows]
    return _document("水电费统计报表" if cjk else "Utility Bill Report",
                     chinese if cjk else english, widths, cells)


def payment_report(rows) -> bytes:
    chinese, english, widths = PAYMENT_COLUMNS
    cjk = _font_path() is not None
    cells = [[
        x["payment_date"], x["meter_name"], x["type_name"],
        "-" if x["reading_value"] is None
        else _reading_text(x["reading_value"], x.get("r1"), x.get("r2"), x.get("r3")),
        "-" if x["unit_price"] is None else x["unit_price"],
        f"{x['amount']:,.2f}", x["note"] or "",
    ] for x in rows]
    return _document("部门缴费统计报表" if cjk else "Utility Payment Report",
                     chinese if cjk else english, widths, cells)
