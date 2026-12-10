"""Reportes de programación de viajes (PDF A4 y Excel) en blanco y negro.

Incluye cada programación con su detalle: boletos vendidos y gastos
(retenciones) del conductor.
"""
import decimal
import io
from datetime import datetime

from django.contrib.auth.models import User
from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

from apps.users.models import Subsidiary
from apps.users.views import get_subsidiary_by_user
from .models import Programming
from .views import _decorate_programmings, _money, get_programmings

ZERO = decimal.Decimal('0.00')
PAY_LABELS = {'E': 'Efectivo', 'T': 'Tarjeta', 'Y': 'Yape', 'R': 'Transferencia'}
STATUS_LABELS = dict(Programming.STATUS_CHOICES)


# --------------------------------------------------------------------------- data

def _parse_date(value):
    try:
        return datetime.strptime(str(value or ''), '%Y-%m-%d').date()
    except ValueError:
        return None


def _report_context(request):
    """Aplica los mismos filtros que la búsqueda del listado (vía GET)."""
    user_obj = User.objects.get(pk=request.user.id)
    company = user_obj.companyuser.company_rotation
    subsidiary_id = str(request.GET.get('subsidiary') or '').strip()
    start_date = _parse_date(request.GET.get('start-date'))
    end_date = _parse_date(request.GET.get('end-date'))
    service_type = request.GET.get('service_type', '')
    status_filter = request.GET.get('status', '')
    user_filter = str(request.GET.get('user') or '').strip()

    subsidiary = None
    if subsidiary_id.isdigit():
        subsidiary = Subsidiary.objects.filter(pk=int(subsidiary_id)).first()
    if subsidiary is None:
        subsidiary = get_subsidiary_by_user(user_obj)

    if start_date and end_date:
        if start_date > end_date:
            start_date, end_date = end_date, start_date
        qs = Programming.objects.filter(
            subsidiary=subsidiary, departure_date__range=[start_date, end_date],
        )
        if service_type:
            qs = qs.filter(service_type=service_type)
        if status_filter:
            qs = qs.filter(status=status_filter)
        if user_filter.isdigit():
            qs = qs.filter(created_by_id=int(user_filter))
    else:
        qs = get_programmings(
            need_rendering=False, subsidiary_obj=subsidiary, company_obj=company,
        ).filter(service_type='V')

    rows, stats, grand = _decorate_programmings(qs.order_by('departure_date', 'id'))
    ticket_grand = ZERO
    charge_grand = ZERO
    ticket_count = 0
    for row in rows:
        row.ticket_list = list(
            row.tickets.filter(status='E').select_related('seat__cell', 'origin').order_by('id')
        )
        row.charge_list = [
            charge for charge in row.driver_charges.exclude(code__in=['P', 'S']).order_by('id')
            if (charge.amount or 0) > 0
        ]
        ticket_grand += row.ticket_total
        charge_grand += row.retention_total
        ticket_count += len(row.ticket_list)

    return {
        'company': company,
        'subsidiary': subsidiary,
        'start_date': start_date,
        'end_date': end_date,
        'rows': rows,
        'stats': stats,
        'ticket_grand': ticket_grand,
        'charge_grand': charge_grand,
        'ticket_count': ticket_count,
        'grand': grand,
        'generated_by': user_obj.get_full_name() or user_obj.username,
        'generated_at': timezone.localtime() if timezone.is_aware(timezone.now()) else datetime.now(),
    }


def _fmt_date(value):
    return value.strftime('%d/%m/%Y') if value else '—'


def _fmt_time(value):
    if not value:
        return '—'
    if timezone.is_aware(value):
        value = timezone.localtime(value)
    return value.strftime('%H:%M')


def _manifest(row):
    if row.serial or row.correlative:
        sep = '-' if row.serial and row.correlative else ''
        return f'{row.serial or ""}{sep}{row.correlative or ""}'
    return '—'


def _period_label(ctx):
    if ctx['start_date'] and ctx['end_date']:
        if ctx['start_date'] == ctx['end_date']:
            return _fmt_date(ctx['start_date'])
        return f"{_fmt_date(ctx['start_date'])} al {_fmt_date(ctx['end_date'])}"
    return 'Programaciones vigentes'


def _ticket_route(ticket):
    origin = ticket.origin.name if ticket.origin_id else ''
    return f'{origin} → {ticket.destination_name}'.strip(' →')


def _seat(ticket):
    try:
        return str(ticket.seat.cell.label)
    except AttributeError:
        return '—'


def _s(value):
    return f'S/ {_money(value):,.2f}'


def _filename(ctx, ext):
    stamp = ctx['generated_at'].strftime('%Y%m%d_%H%M')
    return f'programacion_viajes_{stamp}.{ext}'


# --------------------------------------------------------------------------- PDF

BLACK = colors.black
DARK = colors.HexColor('#222222')
GRAY = colors.HexColor('#666666')
LIGHT = colors.HexColor('#E6E6E6')
LIGHTER = colors.HexColor('#F4F4F4')
LINE = colors.HexColor('#BBBBBB')

ST = {
    'title': ParagraphStyle('t', fontName='Helvetica-Bold', fontSize=14, leading=17, textColor=BLACK),
    'sub': ParagraphStyle('s', fontName='Helvetica', fontSize=8.5, leading=11, textColor=GRAY),
    'right': ParagraphStyle('r', fontName='Helvetica', fontSize=8, leading=10.5, alignment=TA_RIGHT, textColor=DARK),
    'h2': ParagraphStyle('h2', fontName='Helvetica-Bold', fontSize=10, leading=13, textColor=BLACK),
    'label': ParagraphStyle('l', fontName='Helvetica-Bold', fontSize=6.5, leading=8, textColor=GRAY),
    'val': ParagraphStyle('v', fontName='Helvetica', fontSize=8.5, leading=10.5, textColor=BLACK),
    'cell': ParagraphStyle('c', fontName='Helvetica', fontSize=7.5, leading=9.2, textColor=BLACK),
    'cellc': ParagraphStyle('cc', fontName='Helvetica', fontSize=7.5, leading=9.2, alignment=TA_CENTER),
    'cellr': ParagraphStyle('cr', fontName='Helvetica', fontSize=7.5, leading=9.2, alignment=TA_RIGHT),
    'th': ParagraphStyle('th', fontName='Helvetica-Bold', fontSize=7, leading=9, textColor=BLACK),
    'thr': ParagraphStyle('thr', fontName='Helvetica-Bold', fontSize=7, leading=9, alignment=TA_RIGHT),
    'thc': ParagraphStyle('thc', fontName='Helvetica-Bold', fontSize=7, leading=9, alignment=TA_CENTER),
    'section': ParagraphStyle('sec', fontName='Helvetica-Bold', fontSize=7.5, leading=9.5, textColor=DARK),
    'empty': ParagraphStyle('e', fontName='Helvetica-Oblique', fontSize=7.5, leading=9.5, textColor=GRAY, alignment=TA_CENTER),
    'kpil': ParagraphStyle('kl', fontName='Helvetica-Bold', fontSize=6.5, leading=8, textColor=GRAY, alignment=TA_LEFT),
    'kpiv': ParagraphStyle('kv', fontName='Helvetica-Bold', fontSize=11, leading=14, textColor=BLACK),
    'kpivw': ParagraphStyle('kvw', fontName='Helvetica-Bold', fontSize=11, leading=14, textColor=colors.white),
    'kpilw': ParagraphStyle('klw', fontName='Helvetica-Bold', fontSize=6.5, leading=8, textColor=colors.white),
}

PAGE_W, PAGE_H = A4
MARGIN = 14 * mm
CONTENT_W = PAGE_W - 2 * MARGIN


def _e(text):
    text = '' if text is None else str(text)
    return text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _p(text, style='cell'):
    return Paragraph(_e(text), ST[style])


def _grid_style(header_rows=1, total_row=False):
    cmds = [
        ('LINEABOVE', (0, 0), (-1, 0), 0.9, BLACK),
        ('LINEBELOW', (0, header_rows - 1), (-1, header_rows - 1), 0.6, BLACK),
        ('BACKGROUND', (0, 0), (-1, header_rows - 1), LIGHT),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 2.6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2.6),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('LINEBELOW', (0, header_rows), (-1, -1), 0.25, LINE),
    ]
    if total_row:
        cmds += [
            ('LINEABOVE', (0, -1), (-1, -1), 0.6, BLACK),
            ('LINEBELOW', (0, -1), (-1, -1), 0.9, BLACK),
            ('BACKGROUND', (0, -1), (-1, -1), LIGHTER),
        ]
    return TableStyle(cmds)


def _header_block(ctx):
    company = ctx['company']
    left = [
        _p(company.business_name if company else 'Empresa', 'title'),
        _p(f"RUC {company.ruc}" + (f" · {company.address}" if company and company.address else ''), 'sub'),
        Spacer(1, 4),
        _p('REPORTE DE PROGRAMACIÓN DE VIAJES', 'h2'),
    ]
    right = [
        _rp(f"<b>Sede:</b> {_e(ctx['subsidiary'].name if ctx['subsidiary'] else '—')}", 'right'),
        _rp(f"<b>Periodo:</b> {_e(_period_label(ctx))}", 'right'),
        _rp(f"<b>Emitido:</b> {ctx['generated_at'].strftime('%d/%m/%Y %H:%M')}", 'right'),
        _rp(f"<b>Usuario:</b> {_e(ctx['generated_by'])}", 'right'),
    ]
    t = Table([[left, right]], colWidths=[CONTENT_W * 0.62, CONTENT_W * 0.38])
    t.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('LINEBELOW', (0, 0), (-1, 0), 1.4, BLACK),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    return t


def _rp(text, style):
    """Paragraph con marcado (sin escapar)."""
    return Paragraph(text, ST[style])


def _kpis(ctx):
    items = [
        ('PROGRAMACIONES', str(len(ctx['rows']))),
        ('BOLETOS VENDIDOS', str(ctx['ticket_count'])),
        ('TOTAL PASAJES', _s(ctx['ticket_grand'])),
        ('TOTAL GASTOS', _s(ctx['charge_grand'])),
        ('BALANCE GENERAL', _s(ctx['grand'])),
    ]
    cells = []
    for idx, (label, value) in enumerate(items):
        last = idx == len(items) - 1
        cells.append([
            _p(label, 'kpilw' if last else 'kpil'),
            _p(value, 'kpivw' if last else 'kpiv'),
        ])
    t = Table([cells], colWidths=[CONTENT_W / len(items)] * len(items))
    t.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.8, BLACK),
        ('INNERGRID', (0, 0), (-1, -1), 0.4, LINE),
        ('BACKGROUND', (-1, 0), (-1, 0), BLACK),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
    ]))
    return t


def _summary_table(ctx):
    head = [_p('N°', 'thc'), _p('Vehículo', 'th'), _p('Conductor', 'th'), _p('Salida / Llegada', 'th'),
            _p('Hora salida', 'thc'), _p('Estado', 'th'), _p('Manifiesto', 'th'), _p('Usuario', 'th'),
            _p('Total', 'thr')]
    data = [head]
    for idx, row in enumerate(ctx['rows'], 1):
        data.append([
            _p(idx, 'cellc'),
            _p(row.truck.license_plate if row.truck else '—'),
            _p(row.support_pilot or '—'),
            _p(f'{_fmt_date(row.departure_date)} / {_fmt_date(row.arrival_date)}'),
            _p(_fmt_time(row.truck_exit), 'cellc'),
            _p(STATUS_LABELS.get(row.status, row.status)),
            _p(_manifest(row)),
            _p(row.creator_name),
            _p(_s(row.balance), 'cellr'),
        ])
    data.append(['', _rp('<b>TOTAL GENERAL</b>', 'cell'), '', '', '', '', '', '', _rp(f'<b>{_s(ctx["grand"])}</b>', 'cellr')])
    widths = [7, 18, 36, 37, 13, 19, 19, 24, 20]
    widths = [w * mm for w in widths]
    scale = CONTENT_W / sum(widths)
    t = Table(data, colWidths=[w * scale for w in widths], repeatRows=1)
    style = _grid_style(total_row=True)
    style.add('SPAN', (1, -1), (7, -1))
    t.setStyle(style)
    return t


def _info_grid(row):
    pairs = [
        ('VEHÍCULO', row.truck.license_plate if row.truck else '—'),
        ('CONDUCTOR', row.support_pilot or '—'),
        ('SALIDA / LLEGADA', f'{_fmt_date(row.departure_date)} / {_fmt_date(row.arrival_date)}'),
        ('HORA SALIDA', _fmt_time(row.truck_exit)),
        ('ESTADO', STATUS_LABELS.get(row.status, row.status)),
        ('MANIFIESTO', _manifest(row)),
        ('USUARIO', row.creator_name),
        ('SEDE', row.subsidiary.name if row.subsidiary else '—'),
    ]
    cells = [[_p(label, 'label'), _p(value, 'val')] for label, value in pairs]
    grid = [cells[:4], cells[4:]]
    t = Table(grid, colWidths=[CONTENT_W / 4] * 4)
    t.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.6, BLACK),
        ('INNERGRID', (0, 0), (-1, -1), 0.3, LINE),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    return t


def _tickets_table(row):
    head = [_p('N°', 'thc'), _p('Boleto', 'th'), _p('Asiento', 'thc'), _p('Pasajero', 'th'),
            _p('Documento', 'th'), _p('Ruta', 'th'), _p('Pago', 'th'), _p('Importe', 'thr')]
    data = [head]
    for idx, ticket in enumerate(row.ticket_list, 1):
        doc = ' '.join(x for x in [ticket.document_type, ticket.document_number] if x) or '—'
        data.append([
            _p(idx, 'cellc'), _p(ticket.code()), _p(_seat(ticket), 'cellc'), _p(ticket.passenger_name),
            _p(doc), _p(_ticket_route(ticket)), _p(ticket.payment_label()), _p(_s(ticket.price), 'cellr'),
        ])
    if not row.ticket_list:
        data.append([_p('No hay boletos vendidos en esta programación.', 'empty')] + [''] * 7)
    data.append(['', _rp(f'<b>Subtotal pasajes ({len(row.ticket_list)})</b>', 'cell'), '', '', '', '', '',
                 _rp(f'<b>{_s(row.ticket_total)}</b>', 'cellr')])
    widths = [8, 22, 13, 46, 24, 36, 18, 20]
    scale = CONTENT_W / sum(widths)
    t = Table(data, colWidths=[w * scale for w in widths], repeatRows=1)
    style = _grid_style(total_row=True)
    style.add('SPAN', (1, -1), (6, -1))
    if not row.ticket_list:
        style.add('SPAN', (0, 1), (-1, 1))
    t.setStyle(style)
    return t


def _charges_table(row):
    head = [_p('N°', 'thc'), _p('Concepto', 'th'), _p('Medio de pago', 'th'), _p('Importe', 'thr')]
    data = [head]
    for idx, charge in enumerate(row.charge_list, 1):
        data.append([
            _p(idx, 'cellc'), _p((charge.concept or '').upper()),
            _p(PAY_LABELS.get(charge.payment_method or 'E', 'Efectivo')), _p(_s(charge.amount), 'cellr'),
        ])
    if not row.charge_list:
        data.append([_p('No hay gastos registrados.', 'empty'), '', '', ''])
    data.append(['', _rp(f'<b>Subtotal gastos ({len(row.charge_list)})</b>', 'cell'), '',
                 _rp(f'<b>{_s(row.retention_total)}</b>', 'cellr')])
    widths = [8, 105, 52, 22]
    scale = CONTENT_W / sum(widths)
    t = Table(data, colWidths=[w * scale for w in widths], repeatRows=1)
    style = _grid_style(total_row=True)
    style.add('SPAN', (1, -1), (2, -1))
    if not row.charge_list:
        style.add('SPAN', (0, 1), (-1, 1))
    t.setStyle(style)
    return t


def _balance_line(row):
    t = Table([[
        _rp(f'Pasajes: <b>{_s(row.ticket_total)}</b>', 'cell'),
        _rp(f'Gastos: <b>{_s(row.retention_total)}</b>', 'cell'),
        _rp(f'<font color="white"><b>TOTAL PROGRAMACIÓN: {_s(row.balance)}</b></font>', 'cellr'),
    ]], colWidths=[CONTENT_W * 0.3, CONTENT_W * 0.3, CONTENT_W * 0.4])
    t.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.6, BLACK),
        ('BACKGROUND', (2, 0), (2, 0), BLACK),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    return t


def _grand_total(ctx):
    t = Table([[
        _rp(f'Programaciones: <b>{len(ctx["rows"])}</b>', 'cell'),
        _rp(f'Boletos: <b>{ctx["ticket_count"]}</b>', 'cell'),
        _rp(f'Pasajes: <b>{_s(ctx["ticket_grand"])}</b>', 'cell'),
        _rp(f'Gastos: <b>{_s(ctx["charge_grand"])}</b>', 'cell'),
        _rp(f'<font color="white"><b>TOTAL GENERAL: {_s(ctx["grand"])}</b></font>', 'cellr'),
    ]], colWidths=[
        CONTENT_W * 0.15, CONTENT_W * 0.12, CONTENT_W * 0.23, CONTENT_W * 0.21, CONTENT_W * 0.29,
    ])
    t.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.6, BLACK),
        ('INNERGRID', (0, 0), (-2, -1), 0.3, LINE),
        ('BACKGROUND', (-1, 0), (-1, 0), BLACK),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    return t


def _draw_page(canvas, doc):
    canvas.saveState()
    canvas.setStrokeColor(BLACK)
    canvas.setLineWidth(0.5)
    canvas.line(MARGIN, 11 * mm, PAGE_W - MARGIN, 11 * mm)
    canvas.setFont('Helvetica', 7)
    canvas.setFillColor(GRAY)
    canvas.drawString(MARGIN, 7.5 * mm, getattr(doc, 'footer_text', ''))
    canvas.drawRightString(PAGE_W - MARGIN, 7.5 * mm, f'Página {doc.page}')
    canvas.restoreState()


def programming_report_pdf(request):
    ctx = _report_context(request)
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=12 * mm, bottomMargin=16 * mm,
        title='Reporte de programación de viajes',
        author=ctx['company'].business_name if ctx['company'] else '',
    )
    doc.footer_text = (
        f"{ctx['company'].short_name if ctx['company'] else ''} · Programación de viajes · "
        f"{_period_label(ctx)}"
    )

    story = [_header_block(ctx), Spacer(1, 8), _kpis(ctx), Spacer(1, 10),
             _p('RESUMEN DE PROGRAMACIONES', 'h2'), Spacer(1, 4)]
    if ctx['rows']:
        story.append(_summary_table(ctx))
    else:
        story.append(_p('No hay programaciones para los filtros seleccionados.', 'empty'))

    if ctx['stats']:
        story += [Spacer(1, 10), _p('BALANCE POR USUARIO', 'h2'), Spacer(1, 4)]
        data = [[_p('Usuario', 'th'), _p('Programaciones', 'thc'), _p('Balance', 'thr')]]
        for item in ctx['stats']:
            data.append([_p(item['name']), _p(item['count'], 'cellc'), _p(_s(item['balance']), 'cellr')])
        data.append([_rp('<b>TOTAL</b>', 'cell'), _rp(f"<b>{len(ctx['rows'])}</b>", 'cellc'),
                     _rp(f"<b>{_s(ctx['grand'])}</b>", 'cellr')])
        t = Table(data, colWidths=[CONTENT_W * 0.55, CONTENT_W * 0.2, CONTENT_W * 0.25])
        t.setStyle(_grid_style(total_row=True))
        story.append(t)

    for idx, row in enumerate(ctx['rows'], 1):
        plate = row.truck.license_plate if row.truck else 'Sin unidad'
        title = Table([[
            _rp(f'<b>DETALLE {idx}/{len(ctx["rows"])} · {_e(plate)}</b>', 'h2'),
            _rp(f'{_fmt_date(row.departure_date)} · {_fmt_time(row.truck_exit)}', 'right'),
        ]], colWidths=[CONTENT_W * 0.65, CONTENT_W * 0.35])
        title.setStyle(TableStyle([
            ('LINEBELOW', (0, 0), (-1, 0), 1.2, BLACK),
            ('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (-1, -1), 0),
            ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
        ]))
        block = [title, Spacer(1, 5), _info_grid(row)]
        if row.observation:
            block += [Spacer(1, 3), _p(f'Observaciones: {row.observation}', 'sub')]
        story.append(Spacer(1, 14))
        story.append(KeepTogether(block + [Spacer(1, 7), _p('BOLETOS VENDIDOS', 'section'), Spacer(1, 2)]))
        story.append(_tickets_table(row))
        story.append(Spacer(1, 7))
        story.append(KeepTogether([_p('GASTOS / RETENCIONES DEL CONDUCTOR', 'section'), Spacer(1, 2),
                                   _charges_table(row), Spacer(1, 5), _balance_line(row)]))

    if ctx['rows']:
        story.append(Spacer(1, 16))
        story.append(KeepTogether([
            _p('TOTAL GENERAL DEL REPORTE', 'h2'),
            Spacer(1, 4),
            _grand_total(ctx),
        ]))

    doc.build(story, onFirstPage=_draw_page, onLaterPages=_draw_page)
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{_filename(ctx, "pdf")}"'
    return response


# --------------------------------------------------------------------------- Excel

THIN = Side(style='thin', color='000000')
HAIR = Side(style='thin', color='BFBFBF')
F_TITLE = Font(name='Calibri', size=15, bold=True)
F_SUB = Font(name='Calibri', size=9, color='595959')
F_HEAD = Font(name='Calibri', size=10, bold=True)
F_HEAD_W = Font(name='Calibri', size=10, bold=True, color='FFFFFF')
F_BODY = Font(name='Calibri', size=10)
F_BOLD = Font(name='Calibri', size=10, bold=True)
F_SECTION = Font(name='Calibri', size=11, bold=True)
FILL_HEAD = PatternFill('solid', fgColor='D9D9D9')
FILL_DARK = PatternFill('solid', fgColor='000000')
FILL_LIGHT = PatternFill('solid', fgColor='F2F2F2')
MONEY = '"S/" #,##0.00'
CENTER = Alignment(horizontal='center', vertical='center', wrap_text=True)
LEFT = Alignment(horizontal='left', vertical='center', wrap_text=True)
RIGHT = Alignment(horizontal='right', vertical='center')


def _xl_setup(ws, widths, landscape=False):
    for idx, width in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.orientation = 'landscape' if landscape else 'portrait'
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = ws.page_margins.right = 0.4
    ws.page_margins.top = ws.page_margins.bottom = 0.5
    ws.print_options.horizontalCentered = True
    ws.sheet_view.showGridLines = False
    ws.oddFooter.left.text = '&8Programación de viajes'
    ws.oddFooter.right.text = '&8Página &P de &N'


def _xl_title(ws, ctx, title, ncols):
    company = ctx['company']
    last = get_column_letter(ncols)
    ws.merge_cells(f'A1:{last}1')
    ws['A1'] = company.business_name if company else 'Empresa'
    ws['A1'].font = F_TITLE
    ws.merge_cells(f'A2:{last}2')
    ws['A2'] = f"RUC {company.ruc if company else ''}  ·  {title}"
    ws['A2'].font = F_SECTION
    ws.merge_cells(f'A3:{last}3')
    ws['A3'] = (
        f"Sede: {ctx['subsidiary'].name if ctx['subsidiary'] else '—'}   ·   Periodo: {_period_label(ctx)}   ·   "
        f"Emitido: {ctx['generated_at'].strftime('%d/%m/%Y %H:%M')} por {ctx['generated_by']}"
    )
    ws['A3'].font = F_SUB
    for col in range(1, ncols + 1):
        ws.cell(row=3, column=col).border = Border(bottom=Side(style='medium', color='000000'))
    return 5


def _xl_set(ws, row, col, value):
    cell = ws.cell(row=row, column=col)
    if not isinstance(cell, MergedCell):
        cell.value = value
    return cell


def _xl_header(ws, row, headers):
    for col, text in enumerate(headers, 1):
        cell = _xl_set(ws, row, col, text)
        cell.font = F_HEAD
        cell.fill = FILL_HEAD
        cell.alignment = CENTER
        cell.border = Border(top=THIN, bottom=THIN, left=HAIR, right=HAIR)
    ws.row_dimensions[row].height = 20


def _xl_row(ws, row, values, money_cols=(), center_cols=()):
    for col, value in enumerate(values, 1):
        cell = _xl_set(ws, row, col, value)
        cell.font = F_BODY
        cell.border = Border(bottom=HAIR, left=HAIR, right=HAIR)
        if col in money_cols:
            cell.number_format = MONEY
            cell.alignment = RIGHT
        elif col in center_cols:
            cell.alignment = CENTER
        else:
            cell.alignment = LEFT


def _xl_total(ws, row, ncols, label, value, label_span=None, dark=False):
    label_span = label_span or ncols - 1
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=label_span)
    ws.cell(row=row, column=1, value=label)
    ws.cell(row=row, column=ncols, value=float(value))
    for col in range(1, ncols + 1):
        cell = ws.cell(row=row, column=col)
        cell.font = F_HEAD_W if dark else F_BOLD
        cell.fill = FILL_DARK if dark else FILL_LIGHT
        cell.border = Border(top=THIN, bottom=THIN)
    ws.cell(row=row, column=1).alignment = RIGHT
    ws.cell(row=row, column=ncols).number_format = MONEY
    ws.cell(row=row, column=ncols).alignment = RIGHT


def programming_report_excel(request):
    ctx = _report_context(request)
    wb = Workbook()

    # ---- Hoja 1: resumen
    ws = wb.active
    ws.title = 'Programación'
    headers = ['N°', 'Vehículo', 'Conductor', 'Salida / Llegada', 'Hora salida', 'Estado',
               'Manifiesto', 'Usuario', 'Boletos', 'Pasajes', 'Gastos', 'Total']
    _xl_setup(ws, [5, 11, 28, 24, 10, 11, 13, 22, 9, 13, 13, 14], landscape=True)
    r = _xl_title(ws, ctx, 'REPORTE DE PROGRAMACIÓN DE VIAJES', len(headers))

    kpis = [('Programaciones', len(ctx['rows']), False), ('Boletos', ctx['ticket_count'], False),
            ('Pasajes', ctx['ticket_grand'], True), ('Gastos', ctx['charge_grand'], True),
            ('Balance', ctx['grand'], True)]
    for idx, (label, value, money) in enumerate(kpis):
        col = 1 + idx * 2
        ws.merge_cells(start_row=r, start_column=col, end_row=r, end_column=col + 1)
        ws.merge_cells(start_row=r + 1, start_column=col, end_row=r + 1, end_column=col + 1)
        lc = ws.cell(row=r, column=col, value=label.upper())
        vc = ws.cell(row=r + 1, column=col, value=float(value) if money else value)
        dark = idx == len(kpis) - 1
        lc.font = Font(name='Calibri', size=8, bold=True, color='FFFFFF' if dark else '595959')
        vc.font = Font(name='Calibri', size=13, bold=True, color='FFFFFF' if dark else '000000')
        if money:
            vc.number_format = MONEY
        for rr in (r, r + 1):
            for cc in (col, col + 1):
                cell = ws.cell(row=rr, column=cc)
                cell.border = Border(top=THIN if rr == r else None, bottom=THIN if rr == r + 1 else None,
                                     left=THIN if cc == col else None, right=THIN if cc == col + 1 else None)
                cell.alignment = LEFT
                if dark:
                    cell.fill = FILL_DARK
    r += 3

    _xl_header(ws, r, headers)
    ws.freeze_panes = ws.cell(row=r + 1, column=1)
    ws.print_title_rows = f'{r}:{r}'
    first = r + 1
    for idx, row in enumerate(ctx['rows'], 1):
        r += 1
        _xl_row(ws, r, [
            idx, row.truck.license_plate if row.truck else '—', row.support_pilot or '—',
            f'{_fmt_date(row.departure_date)} / {_fmt_date(row.arrival_date)}',
            _fmt_time(row.truck_exit), STATUS_LABELS.get(row.status, row.status), _manifest(row),
            row.creator_name, len(row.ticket_list), float(row.ticket_total),
            float(row.retention_total), float(row.balance),
        ], money_cols=(10, 11, 12), center_cols=(1, 5, 9))
    r += 1
    if ctx['rows']:
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=8)
        ws.cell(row=r, column=1, value='TOTAL GENERAL').alignment = RIGHT
        ws.cell(row=r, column=9, value=f'=SUM(I{first}:I{r - 1})').alignment = CENTER
        for col, letter in ((10, 'J'), (11, 'K'), (12, 'L')):
            ws.cell(row=r, column=col, value=f'=SUM({letter}{first}:{letter}{r - 1})').number_format = MONEY
        for col in range(1, 13):
            cell = ws.cell(row=r, column=col)
            cell.font = F_HEAD_W
            cell.fill = FILL_DARK
            cell.border = Border(top=THIN, bottom=THIN)
    else:
        ws.cell(row=r, column=1, value='No hay programaciones para los filtros seleccionados.').font = F_SUB

    if ctx['stats']:
        r += 3
        ws.cell(row=r, column=1, value='BALANCE POR USUARIO').font = F_SECTION
        r += 1
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
        _xl_header(ws, r, ['Usuario', '', '', 'Programaciones', 'Balance'])
        for item in ctx['stats']:
            r += 1
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
            _xl_row(ws, r, [item['name'], '', '', item['count'], float(item['balance'])],
                    money_cols=(5,), center_cols=(4,))

    # ---- Hoja 2: detalle por programación
    wd = wb.create_sheet('Detalle')
    dcols = 8
    _xl_setup(wd, [5, 16, 9, 34, 18, 30, 14, 14])
    r = _xl_title(wd, ctx, 'DETALLE DE BOLETOS Y GASTOS', dcols)
    for idx, row in enumerate(ctx['rows'], 1):
        plate = row.truck.license_plate if row.truck else 'Sin unidad'
        wd.merge_cells(start_row=r, start_column=1, end_row=r, end_column=dcols)
        cell = wd.cell(row=r, column=1, value=f'PROGRAMACIÓN {idx}  ·  {plate}  ·  '
                                              f'{_fmt_date(row.departure_date)} {_fmt_time(row.truck_exit)}')
        cell.font = F_HEAD_W
        cell.fill = FILL_DARK
        cell.alignment = LEFT
        wd.row_dimensions[r].height = 20
        r += 1
        info = [
            ('Conductor', row.support_pilot or '—', 'Salida / Llegada',
             f'{_fmt_date(row.departure_date)} / {_fmt_date(row.arrival_date)}'),
            ('Estado', STATUS_LABELS.get(row.status, row.status), 'Hora salida', _fmt_time(row.truck_exit)),
            ('Manifiesto', _manifest(row), 'Usuario', row.creator_name),
        ]
        if row.observation:
            info.append(('Observación', row.observation, '', ''))
        for l1, v1, l2, v2 in info:
            wd.merge_cells(start_row=r, start_column=1, end_row=r, end_column=2)
            wd.merge_cells(start_row=r, start_column=3, end_row=r, end_column=4)
            wd.merge_cells(start_row=r, start_column=6, end_row=r, end_column=8)
            wd.cell(row=r, column=1, value=l1).font = F_BOLD
            wd.cell(row=r, column=3, value=v1).font = F_BODY
            wd.cell(row=r, column=5, value=l2).font = F_BOLD
            wd.cell(row=r, column=6, value=v2).font = F_BODY
            for col in range(1, dcols + 1):
                wd.cell(row=r, column=col).border = Border(bottom=HAIR)
                wd.cell(row=r, column=col).alignment = LEFT
            r += 1

        r += 1
        wd.cell(row=r, column=1, value='BOLETOS VENDIDOS').font = F_SECTION
        r += 1
        _xl_header(wd, r, ['N°', 'Boleto', 'Asiento', 'Pasajero', 'Documento', 'Ruta', 'Pago', 'Importe'])
        start = r + 1
        for tidx, ticket in enumerate(row.ticket_list, 1):
            r += 1
            doc = ' '.join(x for x in [ticket.document_type, ticket.document_number] if x) or '—'
            _xl_row(wd, r, [tidx, ticket.code(), _seat(ticket), ticket.passenger_name, doc,
                            _ticket_route(ticket), ticket.payment_label(), float(_money(ticket.price))],
                    money_cols=(8,), center_cols=(1, 3))
        if not row.ticket_list:
            r += 1
            wd.merge_cells(start_row=r, start_column=1, end_row=r, end_column=dcols)
            wd.cell(row=r, column=1, value='No hay boletos vendidos en esta programación.').font = F_SUB
            wd.cell(row=r, column=1).alignment = CENTER
        r += 1
        _xl_total(wd, r, dcols, f'Subtotal pasajes ({len(row.ticket_list)})', row.ticket_total)
        if row.ticket_list:
            wd.cell(row=r, column=dcols, value=f'=SUM(H{start}:H{r - 1})')

        r += 2
        wd.cell(row=r, column=1, value='GASTOS / RETENCIONES DEL CONDUCTOR').font = F_SECTION
        r += 1
        wd.merge_cells(start_row=r, start_column=2, end_row=r, end_column=5)
        wd.merge_cells(start_row=r, start_column=6, end_row=r, end_column=7)
        _xl_header(wd, r, ['N°', 'Concepto', '', '', '', 'Medio de pago', '', 'Importe'])
        start = r + 1
        for cidx, charge in enumerate(row.charge_list, 1):
            r += 1
            wd.merge_cells(start_row=r, start_column=2, end_row=r, end_column=5)
            wd.merge_cells(start_row=r, start_column=6, end_row=r, end_column=7)
            _xl_row(wd, r, [cidx, (charge.concept or '').upper(), '', '', '',
                            PAY_LABELS.get(charge.payment_method or 'E', 'Efectivo'), '',
                            float(_money(charge.amount))], money_cols=(8,), center_cols=(1,))
        if not row.charge_list:
            r += 1
            wd.merge_cells(start_row=r, start_column=1, end_row=r, end_column=dcols)
            wd.cell(row=r, column=1, value='No hay gastos registrados.').font = F_SUB
            wd.cell(row=r, column=1).alignment = CENTER
        r += 1
        _xl_total(wd, r, dcols, f'Subtotal gastos ({len(row.charge_list)})', row.retention_total)
        if row.charge_list:
            wd.cell(row=r, column=dcols, value=f'=SUM(H{start}:H{r - 1})')
        r += 1
        _xl_total(wd, r, dcols, 'TOTAL PROGRAMACIÓN', row.balance, dark=True)
        r += 3

    if ctx['rows']:
        r += 1
        wd.merge_cells(start_row=r, start_column=1, end_row=r, end_column=dcols)
        title = wd.cell(row=r, column=1, value='TOTAL GENERAL DEL REPORTE')
        title.font = F_SECTION
        title.alignment = LEFT
        r += 1
        wd.merge_cells(start_row=r, start_column=1, end_row=r, end_column=5)
        _xl_header(wd, r, ['', '', '', '', '', 'Pasajes', 'Gastos', 'Balance'])
        r += 1
        wd.merge_cells(start_row=r, start_column=1, end_row=r, end_column=5)
        label = wd.cell(
            row=r, column=1,
            value=f'{len(ctx["rows"])} programaciones · {ctx["ticket_count"]} boletos',
        )
        label.font = F_HEAD_W
        label.alignment = RIGHT
        for col, value in ((6, ctx['ticket_grand']), (7, ctx['charge_grand']), (8, ctx['grand'])):
            cell = wd.cell(row=r, column=col, value=float(value))
            cell.font = F_HEAD_W
            cell.number_format = MONEY
            cell.alignment = RIGHT
        for col in range(1, dcols + 1):
            cell = wd.cell(row=r, column=col)
            cell.fill = FILL_DARK
            cell.border = Border(top=THIN, bottom=THIN)

    if not ctx['rows']:
        wd.cell(row=r, column=1, value='No hay programaciones para los filtros seleccionados.').font = F_SUB

    buffer = io.BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{_filename(ctx, "xlsx")}"'
    return response
