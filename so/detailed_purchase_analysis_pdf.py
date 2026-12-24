"""PDF export of the Detailed Purchase Analysis list (brand comparison or all line items)."""
from decimal import Decimal
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import CondPageBreak, LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

MARGIN = 10 * mm
WIDTH = landscape(A4)[0] - 2 * MARGIN
# Brand columns per summary table; more brands continue in another table below
BRANDS_PER_TABLE = 6

_styles = getSampleStyleSheet()
_TITLE = _styles['Title']
_SECTION = _styles['Heading3']
_NOTE = ParagraphStyle('note', parent=_styles['Normal'], fontSize=8, leading=10)
_CELL = ParagraphStyle('cell', parent=_styles['Normal'], fontSize=7, leading=8.5)
_NUM = ParagraphStyle('num', parent=_CELL, alignment=TA_RIGHT)
_HEAD = ParagraphStyle('head', parent=_CELL, fontName='Helvetica-Bold', textColor=colors.white)
_HEAD_NUM = ParagraphStyle('head_num', parent=_HEAD, alignment=TA_RIGHT)


def _money(v):
    return f'{v or Decimal("0"):,.2f}'


def _qty(v):
    text = _money(v)
    return text[:-3] if text.endswith('.00') else text


def _para(text, style=_CELL):
    return Paragraph(escape(str(text)), style)


def _table(headers, rows, widths, numeric, total_width=WIDTH):
    """Table with a header repeated on every page; columns in `numeric` are right aligned."""
    data = [[_para(h, _HEAD_NUM if i in numeric else _HEAD) for i, h in enumerate(headers)]]
    scale = total_width / sum(widths)
    widths = [w * scale for w in widths]

    def cell(i, value):
        # Plain strings lay out much faster than Paragraphs, so wrap only text too wide for its column
        text = str(value)
        if stringWidth(text, _CELL.fontName, _CELL.fontSize) <= widths[i] - 6:
            return text
        return _para(text, _NUM if i in numeric else _CELL)

    data += [[cell(i, v) for i, v in enumerate(row)] for row in rows]
    table = LongTable(data, colWidths=widths, repeatRows=1, hAlign='LEFT')
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1e3a5f')),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('FONT', (0, 1), (-1, -1), _CELL.fontName, _CELL.fontSize, _CELL.leading),
        ('LEFTPADDING', (0, 0), (-1, -1), 3),
        ('RIGHTPADDING', (0, 0), (-1, -1), 3),
    ] + [('ALIGN', (i, 1), (i, -1), 'RIGHT') for i in numeric]))
    return table


def _page_number(canvas, doc):
    canvas.setFont('Helvetica', 7)
    canvas.drawRightString(landscape(A4)[0] - MARGIN, 5 * mm, f'Page {doc.page}')


def _build(out, notes, body):
    doc = SimpleDocTemplate(
        out, pagesize=landscape(A4), title='Detailed Purchase Analysis',
        leftMargin=MARGIN, rightMargin=MARGIN, topMargin=MARGIN, bottomMargin=MARGIN,
    )
    story = [Paragraph('Detailed Purchase Analysis', _TITLE)]
    story += [_para(n, _NOTE) for n in notes]
    story.append(Spacer(1, 4 * mm))
    doc.build(story + body, onFirstPage=_page_number, onLaterPages=_page_number)


def build_lines_pdf(out, notes, items, show_price):
    headers = ['Doc No', 'Status', 'Date', 'Supplier Code', 'Supplier Name', 'Item No',
               'Description', 'Brand', 'Whs', 'Qty', 'Open Qty']
    widths = [15, 11, 14, 17, 36, 26, 46, 22, 10, 13, 13]
    if show_price:
        headers += ['Price', 'Pending', 'Row Total']
        widths += [16, 18, 18]
    rows = []
    for item in items:
        po = item.purchaseorder
        row = [
            po.po_number, 'Open' if po.status == 'O' else 'Closed',
            po.posting_date.strftime('%d.%m.%y') if po.posting_date else '-',
            po.supplier_code or '-', po.supplier_name or '', item.item_no or '-', item.description or '',
            item.brand or '-', item.warehouse_code or '-',
            _qty(item.quantity), _qty(item.remaining_open_quantity),
        ]
        if show_price:
            row += [_money(item.price), _money(item.pending_amount), _money(item.row_total)]
        rows.append(row)
    if rows:
        body = [_table(headers, rows, widths, set(range(9, len(headers))))]
    else:
        body = [_para('No purchase order items found.', _NOTE)]
    _build(out, notes, body)


def build_brand_pdf(out, notes, brand_summaries, rank_rows, show_price):
    """Metric summary for all brands, then one ranked item table per brand."""
    metrics = [
        ('Purchase Orders', 'po_count', _qty), ('Open POs', 'open_po', _qty), ('Closed POs', 'closed_po', _qty),
        ('Items', 'item_count', _qty), ('Quantity', 'qty', _qty), ('Open Quantity', 'open_qty', _qty),
    ]
    if show_price:
        metrics += [
            ('Total Value', 'value', _money), ('Pending Value', 'pending', _money),
            ('Average Rate', 'avg_rate', _money), ('Share of Selected', 'share', lambda v: f'{v:.1f}%'),
        ]
    body = [Paragraph('Brand comparison', _SECTION)]
    for start in range(0, len(brand_summaries), BRANDS_PER_TABLE):
        chunk = brand_summaries[start:start + BRANDS_PER_TABLE]
        headers = ['Metric'] + [s['brand'] for s in chunk]
        rows = [[label] + [fmt(s[key]) for s in chunk] for label, key, fmt in metrics]
        # Same column width whatever the number of brands
        width = WIDTH * len(headers) / (BRANDS_PER_TABLE + 1)
        body += [_table(headers, rows, [1] * len(headers), set(range(1, len(headers))), width), Spacer(1, 4 * mm)]

    headers = ['#', 'Item', 'Description', 'Doc No', 'Qty', 'Open Qty']
    widths = [9, 34, 80, 36, 18, 18]
    if show_price:
        headers += ['Current Cost', 'Value', 'Pending']
        widths += [22, 26, 26]
    for index, summary in enumerate(brand_summaries):
        body.append(CondPageBreak(30 * mm))  # don't leave a brand heading alone at the foot of a page
        body.append(Paragraph(escape(summary['brand']), _SECTION))
        rows = []
        for rank in rank_rows:
            c = rank['cells'][index]
            if not c:
                continue
            docs = ', '.join(c['doc_list']) + (f' +{c["doc_more"]} more' if c['doc_more'] else '')
            row = [rank['rank'], c['item_code'] or '-', c['description'], docs, _qty(c['qty']), _qty(c['open_qty'])]
            if show_price:
                cost = c['current_cost']
                row += ['-' if cost is None else _money(cost), _money(c['value']), _money(c['pending'])]
            rows.append(row)
        if rows:
            body.append(_table(headers, rows, widths, set(range(4, len(headers)))))
        else:
            body.append(_para('No purchase orders found for this brand with the selected filters.', _NOTE))
    _build(out, notes, body)
