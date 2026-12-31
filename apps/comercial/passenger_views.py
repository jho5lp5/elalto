"""Emisión de pasajes: croquis, asientos y boletos de una programación."""
import decimal
import json
from datetime import date, datetime, timedelta
from io import BytesIO

from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

from apps.accounting.cash_utils import cash_is_open_on_date, get_open_cash_for_subsidiary
from apps.accounting.views import save_cash_flow
from apps.sales.models import Client, ClientAddress, ClientType, Order
from apps.users.models import CompanyUser, DocumentType, Subsidiary, SubsidiarySerial
from apps.users.user_helpers import get_subsidiary_by_user

from .models import (
    Driver, PassengerTicket, Programming, ProgrammingDriverCharge, ProgrammingSeat,
    Route, RouteStop, SeatCell, SeatLayout, Truck,
)

PAYMENT_LABELS = {'E': 'Efectivo', 'T': 'Tarjeta', 'Y': 'Yape', 'R': 'Transferencia'}
PAYMENT_ICONS = {
    'E': 'fas fa-money-bill-wave',
    'T': 'fas fa-credit-card',
    'Y': 'fas fa-mobile-alt',
    'R': 'fas fa-university',
}
CASH_CLOSED_MESSAGE = 'La caja se encuentra cerrada. Para vender pasajes, primero debe aperturar caja.'
FLOOR_LABELS = {1: 'Primer piso', 2: 'Segundo piso'}
DOCUMENTS = (
    ('1', 'DNI'),
    ('6', 'RUC'),
    ('4', 'Carné de extranjería'),
    ('7', 'Pasaporte'),
)


def _company_of(user):
    try:
        return user.companyuser.company_rotation
    except (CompanyUser.DoesNotExist, AttributeError):
        return None


def ensure_document_types():
    for code, name in DOCUMENTS:
        DocumentType.objects.get_or_create(id=code, defaults={'name': name, 'sunat_code': code})


def _parse_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return date.today()


def _money(value):
    try:
        amount = decimal.Decimal(str(value or '0')).quantize(decimal.Decimal('0.01'))
    except (decimal.InvalidOperation, ValueError):
        raise ValueError('El importe no es válido.')
    if amount <= 0:
        raise ValueError('El importe del pasaje debe ser mayor a cero.')
    return amount


def build_layout_cells(layout, seats_per_side=2, seats_left=None, seats_right=None):
    """Croquis visto desde atrás, frente arriba.

    Minivan: 2 asientos a la izquierda, pasillo y 1 a la derecha, con copiloto adelante.
    Bus: el mismo ancho a cada lado del pasillo. El baño solo entra en unidades grandes.
    """
    if seats_left is None:
        seats_left = seats_per_side
    if seats_right is None:
        seats_right = seats_per_side
    seats_left = max(1, min(int(seats_left or 1), 3))
    seats_right = max(1, min(int(seats_right or 1), 3))
    SeatCell.objects.filter(layout=layout).delete()
    columns = seats_left + 1 + seats_right
    aisle_col = seats_left + 1
    is_van = layout.floors == 1 and seats_left <= 2 and seats_right == 1
    number = 1
    cells = []

    def add(floor, row, col, kind, label=''):
        cells.append(SeatCell(
            layout=layout, floor=floor, row=row, col=col, kind=kind, label=label,
        ))

    for floor in range(1, layout.floors + 1):
        for col in range(1, columns + 1):
            if col == 1:
                add(floor, 0, col, 'D')
            elif is_van and col == columns:
                add(floor, 0, col, 'S', str(number))
                number += 1
            elif col == columns:
                add(floor, 0, col, 'P')
            else:
                add(floor, 0, col, 'A')
        for row in range(1, layout.rows + 1):
            for col in range(1, columns + 1):
                if col == aisle_col:
                    add(floor, row, col, 'A')
                else:
                    add(floor, row, col, 'S', str(number))
                    number += 1
        if not is_van and (layout.floors > 1 or layout.rows >= 8):
            for cell in reversed(cells):
                if cell.floor == floor and cell.kind == 'S':
                    cell.kind = 'B'
                    cell.label = ''
                    number -= 1
                    break
    SeatCell.objects.bulk_create(cells)
    return number - 1


def sync_programming_seats(programming):
    layout = programming.truck.seat_layout if programming.truck_id else None
    if layout is None:
        return
    existing = set(programming.seats.values_list('cell_id', flat=True))
    missing = [
        ProgrammingSeat(programming=programming, cell=cell, status='L')
        for cell in layout.cells.filter(kind='S')
        if cell.id not in existing
    ]
    if missing:
        ProgrammingSeat.objects.bulk_create(missing)


def _seat_payload(programming):
    seats = {
        seat.cell_id: seat
        for seat in programming.seats.select_related('cell').prefetch_related('tickets')
    }
    layout = programming.truck.seat_layout
    floors = []
    for floor in range(1, layout.floors + 1):
        rows = []
        row_numbers = layout.cells.filter(floor=floor).values_list('row', flat=True).distinct().order_by('row')
        for row in row_numbers:
            cells = []
            for cell in layout.cells.filter(floor=floor, row=row).order_by('col'):
                seat = seats.get(cell.id)
                ticket = None
                if seat is not None:
                    ticket = next((item for item in seat.tickets.all() if item.status == 'E'), None)
                cells.append({
                    'cell_id': cell.id,
                    'seat_id': seat.id if seat else None,
                    'kind': cell.kind,
                    'label': cell.label,
                    'span': 1,
                    'status': seat.status if seat else '',
                    'passenger': (ticket.passenger_name if ticket else (seat.hold_name if seat else '')),
                    'destination': ticket.destination_name if ticket else '',
                    'ticket_id': ticket.id if ticket else None,
                })
            folded = []
            index = 0
            while index < len(cells):
                item = cells[index]
                if (
                    item['kind'] == 'D'
                    and index + 2 < len(cells)
                    and cells[index + 1]['kind'] == 'A'
                    and cells[index + 2]['kind'] == 'A'
                ):
                    item['span'] = 2
                    folded.append(item)
                    index += 2
                    continue
                folded.append(item)
                index += 1
            rows.append({'number': row, 'cols': len(cells), 'cells': folded})
        floors.append({
            'number': floor,
            'label': FLOOR_LABELS.get(floor, f'Piso {floor}'),
            'rows': rows,
        })
    sold = programming.seats.filter(status='V').count()
    reserved = programming.seats.filter(status='R').count()
    free = programming.seats.filter(status='L').count()
    return floors, {'sold': sold, 'reserved': reserved, 'free': free, 'total': sold + reserved + free}


def _open_cash(subsidiary):
    if subsidiary is None:
        return None
    return get_open_cash_for_subsidiary(subsidiary, date.today())


def _store_address(client, address):
    text = (address or '').strip()[:200]
    if not text:
        return
    current = client.clientaddress_set.first()
    if current:
        if (current.address or '') != text:
            current.address = text
            current.save(update_fields=['address'])
        return
    ClientAddress.objects.create(client=client, address=text)


def _client_for(name, document_number, document_type_id, phone, address=''):
    ensure_document_types()
    document_type = DocumentType.objects.filter(pk=str(document_type_id)).first()
    if document_type is None:
        raise ValueError('Tipo de documento no válido.')
    number = (document_number or '').strip()
    if not number:
        raise ValueError('Ingrese el número de documento del pasajero.')
    found = ClientType.objects.filter(
        document_number=number, document_type=document_type,
    ).select_related('client').first()
    if found:
        client = found.client
        if name and (client.names or '').upper() != name.upper():
            client.names = name.upper()[:100]
            client.save(update_fields=['names'])
        _store_address(client, address)
        return client
    client = Client.objects.create(names=name.upper()[:100], phone=(phone or '')[:9] or None)
    ClientType.objects.create(client=client, document_type=document_type, document_number=number)
    _store_address(client, address)
    return client


DEFAULT_PASSENGER_SERIALS = {'B': 'BP01', 'F': 'FP01', 'T': 'TP01'}


def _next_serial(subsidiary, company, doc_type):
    default_serial = DEFAULT_PASSENGER_SERIALS.get(doc_type, 'BP01')
    record = SubsidiarySerial.objects.select_for_update().filter(
        subsidiary=subsidiary, company=company, service_type='V', document_type=doc_type,
    ).first()
    if record is None:
        record = SubsidiarySerial.objects.create(
            subsidiary=subsidiary,
            company=company,
            service_type='V',
            document_type=doc_type,
            serial=default_serial,
            correlative=0,
            active=True,
        )
        record = SubsidiarySerial.objects.select_for_update().get(pk=record.pk)
    record.correlative = (record.correlative or 0) + 1
    if not (record.serial or '').strip():
        record.serial = default_serial
    record.save(update_fields=['correlative', 'serial'])
    return record.serial, str(record.correlative).zfill(6)


def _serial_preview(subsidiary, company, doc_type):
    """Serie y correlativo que se usarían al emitir, sin consumir el correlativo."""
    default_serial = DEFAULT_PASSENGER_SERIALS.get(doc_type, 'BP01')
    if subsidiary is None or company is None:
        return {'serial': default_serial, 'correlative': '000001'}
    record = SubsidiarySerial.objects.filter(
        subsidiary=subsidiary, company=company, service_type='V', document_type=doc_type,
    ).first()
    if record is None:
        return {'serial': default_serial, 'correlative': '000001'}
    return {
        'serial': (record.serial or '').strip() or default_serial,
        'correlative': str((record.correlative or 0) + 1).zfill(6),
    }


@require_GET
def passenger_departures(request):
    search_date = _parse_date(request.GET.get('date'))
    company = _company_of(request.user)
    programmings = Programming.objects.filter(
        service_type='V',
        departure_date=search_date,
        status__in=['P', 'R'],
    ).select_related('truck', 'truck__seat_layout', 'subsidiary', 'company')
    if company:
        programmings = programmings.filter(company=company)
    programmings = programmings.order_by('truck_exit', 'id')
    rows = []
    for programming in programmings:
        sync_programming_seats(programming)
        seats = programming.seats.all()
        rows.append({
            'programming': programming,
            'free': seats.filter(status='L').count(),
            'sold': seats.filter(status='V').count(),
            'reserved': seats.filter(status='R').count(),
            'has_layout': bool(programming.truck_id and programming.truck.seat_layout_id),
        })
    return render(request, 'comercial/passenger_departures.html', {
        'search_date': search_date,
        'rows': rows,
    })


@require_GET
def passenger_board(request, pk):
    programming = get_object_or_404(
        Programming.objects.select_related('truck', 'truck__seat_layout', 'subsidiary', 'company', 'created_by'),
        pk=pk,
    )
    from apps.users.roles import user_is_administrator
    creator_name = _person_name(programming.created_by or request.user)
    can_reopen = user_is_administrator(request.user)
    if programming.service_type != 'V':
        return render(request, 'comercial/passenger_board.html', {
            'programming': programming,
            'layout_missing': True,
            'wrong_service': True,
            'programming_creator': creator_name,
            'can_reopen_programming': can_reopen,
        })
    if not programming.truck_id or not programming.truck.seat_layout_id:
        return render(request, 'comercial/passenger_board.html', {
            'programming': programming,
            'layout_missing': True,
            'programming_creator': creator_name,
            'can_reopen_programming': can_reopen,
        })
    sync_programming_seats(programming)
    floors, stats = _seat_payload(programming)
    ensure_document_types()
    subsidiary = get_subsidiary_by_user(request.user) or programming.subsidiary
    company = programming.company or _company_of(request.user)
    tickets = list(programming.tickets.filter(status='E').select_related(
        'seat__cell', 'origin',
    ).order_by('seat__cell__floor', 'seat__cell__label'))
    price_rows = {}
    liquidation_total = decimal.Decimal('0.00')
    liquidation_count = 0
    for ticket in tickets:
        code = ticket.payment_method if ticket.payment_method in PAYMENT_LABELS else 'E'
        unit = (ticket.price or decimal.Decimal('0.00')).quantize(decimal.Decimal('0.01'))
        method = price_rows.setdefault(code, {})
        line = method.setdefault(unit, {'count': 0, 'total': decimal.Decimal('0.00')})
        line['count'] += 1
        line['total'] += unit
        liquidation_total += unit
        liquidation_count += 1
    liquidation = []
    for code, label in PAYMENT_LABELS.items():
        method = price_rows.get(code)
        if not method:
            continue
        lines = []
        method_total = decimal.Decimal('0.00')
        method_count = 0
        for unit in sorted(method):
            row = method[unit]
            lines.append({'count': row['count'], 'unit': unit, 'total': row['total']})
            method_total += row['total']
            method_count += row['count']
        liquidation.append({
            'code': code,
            'label': label,
            'icon': PAYMENT_ICONS.get(code, 'fas fa-wallet'),
            'count': method_count,
            'total': method_total,
            'lines': lines,
        })
    layout = programming.truck.seat_layout
    max_col = layout.cells.order_by('-col').values_list('col', flat=True).first() or 4
    programming_route = programming.route
    route_stops = []
    route_destination_id = None
    if programming_route:
        route_stops = list(
            programming_route.stops.filter(is_active=True).order_by('name')
        )
        route_destination_id = programming_route.destination_id
    return render(request, 'comercial/passenger_board.html', {
        'programming': programming,
        'floors': floors,
        'show_floors': layout.floors > 1,
        'cabin': 'van' if layout.floors == 1 and max_col <= 4 else 'coach',
        'stats': stats,
        'tickets': tickets,
        'liquidation': liquidation,
        'liquidation_total': liquidation_total,
        'liquidation_count': liquidation_count,
        'subsidiaries': Subsidiary.objects.filter(is_enabled=True).order_by('name'),
        'documents': DOCUMENTS,
        'payments': PAYMENT_LABELS,
        'origin': subsidiary,
        'default_price': programming.price or 0,
        'service_docs': {
            'B': _serial_preview(subsidiary, company, 'B'),
            'F': _serial_preview(subsidiary, company, 'F'),
            'T': _serial_preview(subsidiary, company, 'T'),
        },
        'sale_company': company,
        'cash_open': _open_cash(subsidiary) is not None,
        'cash_closed_message': CASH_CLOSED_MESSAGE,
        'layout_missing': False,
        'route_stops': route_stops,
        'route_destination_id': route_destination_id,
        'programming_route': programming_route,
        'programming_creator': creator_name,
        'can_reopen_programming': can_reopen,
        **_driver_charge_context(programming),
    })


DOC_KIND_BY_TYPE = {'1': 'DNI', '6': 'RUC', '4': 'CE', '7': 'PAS'}


def _doc_kind(document_type):
    value = str(document_type or '').strip()
    if value in ('6', '06'):
        return 'RUC'
    if value in ('4', '04'):
        return 'CE'
    if value in ('7', '07'):
        return 'PAS'
    return 'DNI'


def _join_name(*parts):
    return ' '.join(str(part).strip() for part in parts if part and str(part).strip()).strip()


def _try_dni_api(number):
    """Consulta el DNI en la cadena de APIs usada por get_name_business."""
    try:
        from apps.sales.views_SUNAT import query_apis_net_dni_ruc
        data = query_apis_net_dni_ruc(number, 'DNI') or {}
    except Exception:
        data = {}
    name = _join_name(
        data.get('nombres'), data.get('apellidoPaterno'), data.get('apellidoMaterno'),
    )
    if name:
        return name
    try:
        from apps.sales.views_SUNAT import query_api_peru
        data = query_api_peru(number, 'DNI') or {}
    except Exception:
        data = {}
    if data.get('success'):
        return _join_name(
            data.get('nombres'), data.get('apellido_paterno'), data.get('apellido_materno'),
        )
    return ''


def _try_ruc_api(number):
    """Devuelve (razón social, dirección) probando las mismas APIs que get_name_business."""
    try:
        from apps.sales.views_SUNAT import query_apis_net_dni_ruc
        data = query_apis_net_dni_ruc(number, 'RUC') or {}
    except Exception:
        data = {}
    business = (data.get('razonSocial') or '').strip()
    if business:
        return business, (data.get('direccion') or '').strip()
    try:
        from apps.sales.views_SUNAT import query_api_facturacioncloud
        data = query_api_facturacioncloud(number, 'RUC') or {}
    except Exception:
        data = {}
    business = (data.get('razonSocial') or '').strip()
    if business and (data.get('ruc') in (None, '', number)):
        return business, (data.get('direccion') or '').strip()
    try:
        from apps.sales.views_SUNAT import query_api_peru
        data = query_api_peru(number, 'RUC') or {}
    except Exception:
        data = {}
    business = (data.get('nombre_o_razon_social') or '').strip()
    if business:
        address = data.get('direccion_completa') or data.get('direccion') or ''
        return business, str(address).strip()
    return '', ''


def _lookup_remote(number, document_type):
    kind = _doc_kind(document_type)
    if kind == 'DNI':
        if not number.isdigit() or len(number) != 8:
            return {'found': False, 'message': 'El DNI debe tener 8 dígitos.'}
        name = _try_dni_api(number)
        if not name:
            return {'found': False, 'message': 'No se encontró el DNI. Regístrelo manualmente.'}
        client = _client_for(name, number, '1', '')
        return {
            'found': True,
            'source': 'api',
            'name': client.names or name,
            'business_name': '',
            'document_type': '1',
        }
    if kind == 'RUC':
        if not number.isdigit() or len(number) != 11:
            return {'found': False, 'message': 'El RUC debe tener 11 dígitos.'}
        business, address = _try_ruc_api(number)
        if not business:
            return {'found': False, 'message': 'No se encontró el RUC. Regístrelo manualmente.'}
        client = _client_for(business, number, '6', '', address)
        return {
            'found': True,
            'source': 'api',
            'name': client.names or business,
            'business_name': client.names or business,
            'address': address,
            'document_type': '6',
        }
    return {
        'found': False,
        'message': 'La consulta automática solo está disponible para DNI y RUC.',
    }


@require_GET
def passenger_lookup(request):
    number = (request.GET.get('document') or '').strip()
    document_type = str(request.GET.get('type') or '')
    if not number:
        return JsonResponse({'found': False, 'message': 'Ingrese el número de documento.'})
    found = ClientType.objects.filter(document_number=number).select_related('client').first()
    if found:
        address = ''
        saved = found.client.clientaddress_set.first()
        if saved:
            address = saved.address or ''
        return JsonResponse({
            'found': True,
            'source': 'bd',
            'name': found.client.names or '',
            'business_name': found.client.names or '',
            'phone': found.client.phone or '',
            'address': address,
            'document_type': found.document_type_id,
        })
    return JsonResponse(_lookup_remote(number, document_type))


@require_POST
def passenger_sell(request):
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'message': 'Datos inválidos.'}, status=400)

    try:
        with transaction.atomic():
            seat = ProgrammingSeat.objects.select_for_update(of=('self',)).select_related(
                'programming', 'programming__truck', 'programming__company', 'cell',
            ).get(pk=int(payload.get('seat_id') or 0))
            programming = seat.programming
            if programming.service_type != 'V' or programming.status in ('C', 'E'):
                raise ValueError('La programación no está disponible para vender pasajes.')
            if seat.status == 'V' or seat.tickets.filter(status='E').exists():
                raise ValueError('El asiento ya fue vendido.')
            if seat.status not in ('L', 'R'):
                raise ValueError('El asiento no está libre.')

            passenger_name = (payload.get('passenger_name') or '').strip()
            if len(passenger_name) < 3:
                raise ValueError('Ingrese el nombre completo del pasajero.')
            document_type = str(payload.get('document_type') or '1')
            document_number = (payload.get('document_number') or '').strip()
            if document_type == '1' and (not document_number.isdigit() or len(document_number) != 8):
                raise ValueError('El DNI debe tener 8 dígitos.')
            if document_type == '6' and (not document_number.isdigit() or len(document_number) != 11):
                raise ValueError('El RUC debe tener 11 dígitos.')

            billing = (payload.get('billing') or 'B').upper()
            if billing not in ('B', 'F', 'T'):
                billing = 'B'

            origin = Subsidiary.objects.get(pk=int(payload.get('origin_id') or 0), is_enabled=True)
            destination_name = (payload.get('destination_name') or '').strip()
            if not destination_name:
                raise ValueError('Seleccione el destino.')
            if destination_name == origin.name:
                raise ValueError('El destino debe ser distinto del origen.')
            price = _money(payload.get('price'))
            payment = (payload.get('payment_method') or 'E').upper()
            if payment not in PAYMENT_LABELS:
                payment = 'E'
            phone = (payload.get('phone') or '').strip()
            address = (payload.get('address') or '').strip()
            business_name = (payload.get('business_name') or '').strip()
            billing_document = (payload.get('billing_document') or '').strip()
            if billing == 'F':
                if not billing_document.isdigit() or len(billing_document) != 11:
                    raise ValueError('Ingrese el RUC de la factura (11 dígitos).')
                if len(business_name) < 3:
                    raise ValueError('Ingrese la razón social del RUC.')
                if len(address) < 3:
                    raise ValueError('Ingrese la dirección fiscal del RUC.')

            user = User.objects.get(pk=request.user.id)
            company = programming.company or _company_of(user)
            subsidiary = get_subsidiary_by_user(user) or origin
            if company is None:
                raise ValueError('El usuario no tiene una empresa asignada.')
            cash = _open_cash(subsidiary)
            if cash is None:
                raise ValueError(CASH_CLOSED_MESSAGE)

            # El pasajero siempre queda registrado; en factura el comprobante usa al cliente del RUC.
            passenger_client = _client_for(passenger_name, document_number, document_type, phone, '')
            if billing == 'F':
                client = _client_for(business_name, billing_document, '6', '', address)
            else:
                client = passenger_client
            serial, correlative = _next_serial(subsidiary, company, billing)
            order = Order.objects.create(
                dtg='DE',
                type_order='P',
                type_document=billing,
                service_type='V',
                subsidiary=subsidiary,
                client=client,
                user=user,
                truck=programming.truck,
                status='C',
                transfer_date=programming.departure_date,
                total=price,
                serial=serial,
                correlative_sale=correlative,
                way_to_pay='C',
                payment_method=payment,
                company=company,
                programming=programming,
                observation=f'Pasaje asiento {seat.cell.label} · {origin.name} → {destination_name}',
            )
            ticket = PassengerTicket.objects.create(
                order=order,
                programming=programming,
                seat=seat,
                origin=origin,
                destination_name=destination_name,
                passenger_name=passenger_name.upper(),
                document_type=dict(DOCUMENTS).get(document_type, ''),
                document_number=document_number,
                phone=phone,
                price=price,
                payment_method=payment,
                status='E',
                serial=serial,
                correlative=correlative,
                user=user,
                company=company,
                subsidiary=subsidiary,
            )
            seat.status = 'V'
            seat.hold_name = passenger_name.upper()
            seat.save(update_fields=['status', 'hold_name'])

            warning = ''
            save_cash_flow(
                cash_obj=cash,
                order_obj=order,
                user_obj=user,
                cash_flow_transact_date=date.today(),
                cash_flow_description=f'Pasaje {ticket.code()}'[:100],
                cash_flow_type='E',
                cash_flow_operation='0',
                cash_flow_programming=programming,
                cash_flow_total=price,
                document_type_attached={'B': 'B', 'F': 'F', 'T': 'T'}.get(billing, 'O'),
                payment_method=payment,
            )

            if billing != 'T':
                try:
                    from apps.sales.api_FACT import send_bill_passenger_fact, send_receipt_passenger_fact
                    sender = send_bill_passenger_fact if billing == 'F' else send_receipt_passenger_fact
                    sunat = sender(request, order.id)
                    if not sunat.get('success'):
                        detail = sunat.get('message') or sunat.get('error') or 'SUNAT no aceptó el comprobante.'
                        warning = (warning + ' ' + detail).strip()
                except Exception as exc:
                    warning = (warning + f' No se envió el comprobante: {exc}').strip()

        return JsonResponse({
            'success': True,
            'message': f'Pasaje {ticket.code()} emitido.',
            'warning': warning,
            'ticket_id': ticket.id,
            'print_url': f'/comercial/pasajes/boleto/{ticket.id}/',
        })
    except ProgrammingSeat.DoesNotExist:
        return JsonResponse({'success': False, 'message': 'Asiento no encontrado.'}, status=404)
    except Subsidiary.DoesNotExist:
        return JsonResponse({'success': False, 'message': 'Origen o destino no válido.'}, status=400)
    except ValueError as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=400)
    except Exception as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=400)


@require_POST
def passenger_reserve(request):
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
        with transaction.atomic():
            seat = ProgrammingSeat.objects.select_for_update().select_related('programming').get(
                pk=int(payload.get('seat_id') or 0),
            )
            if seat.programming.status in ('C', 'E'):
                raise ValueError('La programación está cerrada.')
            if seat.status != 'L':
                raise ValueError('Solo se reserva un asiento libre.')
            name = (payload.get('name') or '').strip()
            seat.status = 'R'
            seat.hold_name = name.upper()[:150]
            seat.save(update_fields=['status', 'hold_name'])
        return JsonResponse({'success': True, 'message': f'Asiento {seat.cell.label} reservado.'})
    except ProgrammingSeat.DoesNotExist:
        return JsonResponse({'success': False, 'message': 'Asiento no encontrado.'}, status=404)
    except ValueError as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=400)


@require_POST
def passenger_release(request):
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
        with transaction.atomic():
            seat = ProgrammingSeat.objects.select_for_update().select_related('programming').get(
                pk=int(payload.get('seat_id') or 0),
            )
            if seat.programming.status in ('C', 'E'):
                raise ValueError('La programación está cerrada.')
            if seat.status != 'R':
                raise ValueError('El asiento no está reservado.')
            seat.status = 'L'
            seat.hold_name = ''
            seat.save(update_fields=['status', 'hold_name'])
        return JsonResponse({'success': True, 'message': 'Reserva liberada.'})
    except ProgrammingSeat.DoesNotExist:
        return JsonResponse({'success': False, 'message': 'Asiento no encontrado.'}, status=404)
    except ValueError as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=400)


@require_POST
def passenger_cancel(request):
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
        with transaction.atomic():
            ticket = PassengerTicket.objects.select_for_update(of=('self',)).select_related(
                'seat', 'order', 'subsidiary', 'programming',
            ).get(pk=int(payload.get('ticket_id') or 0))
            if ticket.programming.status in ('C', 'E'):
                raise ValueError('La programación está cerrada.')
            if ticket.status != 'E':
                raise ValueError('El pasaje ya está anulado.')
            ticket.status = 'A'
            ticket.save(update_fields=['status'])
            order = ticket.order
            order.status = 'A'
            order.cancel_motive = (payload.get('motive') or 'Anulación de pasaje')[:500]
            order.save(update_fields=['status', 'cancel_motive', 'update_at'])
            seat = ProgrammingSeat.objects.select_for_update().get(pk=ticket.seat_id)
            seat.status = 'L'
            seat.hold_name = ''
            seat.save(update_fields=['status', 'hold_name'])
            cash = _open_cash(ticket.subsidiary)
            sunat_note = ''
            if order.type_document != 'T':
                try:
                    from apps.sales.api_FACT import annul_passenger_fact
                    sunat = annul_passenger_fact(order.id)
                    if not sunat.get('success'):
                        sunat_note = ' La anulación quedó registrada aquí; SUNAT no confirmó el envío.'
                except Exception:
                    sunat_note = ' La anulación quedó registrada aquí; no se pudo enviar a SUNAT.'
            if cash:
                save_cash_flow(
                    cash_obj=cash,
                    order_obj=order,
                    user_obj=request.user,
                    cash_flow_transact_date=date.today(),
                    cash_flow_description=f'Anulación {ticket.code()}'[:100],
                    cash_flow_type='S',
                    cash_flow_operation='0',
                    cash_flow_programming=ticket.programming,
                    cash_flow_total=ticket.price,
                    document_type_attached='T',
                    payment_method=ticket.payment_method,
                )
        return JsonResponse({'success': True, 'message': f'Pasaje {ticket.code()} anulado.{sunat_note}'})
    except PassengerTicket.DoesNotExist:
        return JsonResponse({'success': False, 'message': 'Pasaje no encontrado.'}, status=404)
    except ValueError as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=400)


@require_GET
def passenger_ticket_print(request, pk):
    ticket = get_object_or_404(
        PassengerTicket.objects.select_related(
            'programming', 'programming__truck', 'programming__subsidiary',
            'seat__cell', 'origin', 'company', 'user', 'subsidiary', 'order__client',
        ),
        pk=pk,
    )
    from .pdf_service_guides import build_bill_passenger
    return build_bill_passenger(ticket, request)


DRIVER_CHARGE_PRESETS = (
    ('M', 'Monto de manifiesto', decimal.Decimal('8.00')),
    ('C', 'Cuota diaria', decimal.Decimal('30.00')),
    ('G', 'GPS', None),
)
DRIVER_CHARGE_LABELS = {code: label for code, label, _default in DRIVER_CHARGE_PRESETS}


def _person_name(user):
    if user is None:
        return ''
    from apps.users.models import Worker
    worker = Worker.objects.filter(user=user).select_related('employee').first()
    if worker and worker.employee_id:
        employee_name = (worker.employee.full_name or '').strip()
        if employee_name:
            return employee_name
    full = (user.get_full_name() or '').strip()
    return full or (user.username or '').strip()


def _money_text(value):
    amount = value if isinstance(value, decimal.Decimal) else decimal.Decimal(str(value or '0'))
    return f'{amount.quantize(decimal.Decimal("0.01")):.2f}'


def _driver_charge_context(programming):
    saved = {
        charge.code: charge
        for charge in programming.driver_charges.exclude(code='')
    }
    presets = []
    for code, label, default in DRIVER_CHARGE_PRESETS:
        charge = saved.get(code)
        if charge:
            amount = charge.amount
        elif code == 'M' and programming.manifest_amount:
            amount = programming.manifest_amount
        elif code == 'C' and programming.daily_quota:
            amount = programming.daily_quota
        else:
            amount = default if default is not None else decimal.Decimal('0.00')
        payment = charge.payment_method if charge and charge.payment_method in PAYMENT_LABELS else 'E'
        presets.append({
            'id': charge.pk if charge else '',
            'code': code,
            'concept': label,
            'amount': _money_text(amount),
            'payment': payment,
            'posted': bool(charge and charge.cash_flow_id and charge.amount),
        })
    extras = []
    for charge in programming.driver_charges.filter(code='').order_by('id'):
        extras.append({
            'id': charge.pk,
            'concept': charge.concept,
            'amount': _money_text(charge.amount),
            'payment': charge.payment_method if charge.payment_method in PAYMENT_LABELS else 'E',
            'posted': bool(charge.cash_flow_id and charge.amount),
        })
    total = sum(
        (decimal.Decimal(row['amount']) for row in presets), decimal.Decimal('0.00'),
    ) + sum((decimal.Decimal(row['amount']) for row in extras), decimal.Decimal('0.00'))
    return {
        'driver_charge_presets': presets,
        'driver_charge_extras': extras,
        'driver_charge_total': total,
    }


def _charge_cash_locked(charge):
    flow = charge.cash_flow
    if not flow or not flow.cash_id or not flow.transaction_date:
        return False
    return not cash_is_open_on_date(flow.cash, flow.transaction_date)


def _sync_charge_cash(charge, programming, cash, user, payment):
    description = f'{charge.concept} · viaje {programming.pk}'
    pilot = (programming.support_pilot or '').strip()
    if pilot:
        description = f'{description} · {pilot}'
    description = description[:100]
    flow = charge.cash_flow
    if charge.amount <= 0:
        if flow:
            if _charge_cash_locked(charge):
                raise ValueError(f'La caja ya cerró el movimiento de {charge.concept}.')
            charge.cash_flow = None
            charge.save(update_fields=['cash_flow'])
            flow.delete()
        return
    if flow:
        if _charge_cash_locked(charge):
            raise ValueError(f'La caja ya cerró el movimiento de {charge.concept}.')
        flow.total = charge.amount
        flow.description = description
        flow.payment_method = payment
        flow.user = user
        flow.save(update_fields=['total', 'description', 'payment_method', 'user'])
        return
    if cash is None:
        raise ValueError('No hay una caja abierta en esta sede. Ábrala en Finanzas antes de registrar el gasto.')
    charge.cash_flow = save_cash_flow(
        cash_obj=cash,
        user_obj=user,
        cash_flow_transact_date=date.today(),
        cash_flow_description=description,
        cash_flow_type='E',
        cash_flow_operation='0',
        cash_flow_programming=programming,
        cash_flow_total=charge.amount,
        document_type_attached='V',
        payment_method=payment,
    )
    charge.save(update_fields=['cash_flow'])


def _charge_payment(item):
    payment = str(item.get('payment_method') or 'E').upper()
    return payment if payment in PAYMENT_LABELS else 'E'


def _parse_driver_charges(payload):
    items = payload.get('charges')
    if not isinstance(items, list):
        raise ValueError('El detalle de gastos no es válido.')
    presets = {}
    extras = []
    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get('code') or '').strip().upper()
        raw_amount = item.get('amount')
        amount = decimal.Decimal('0.00') if raw_amount in (None, '') else decimal.Decimal(str(raw_amount))
        amount = amount.quantize(decimal.Decimal('0.01'))
        if amount < 0:
            raise ValueError('Los importes no pueden ser negativos.')
        payment = _charge_payment(item)
        if code in DRIVER_CHARGE_LABELS:
            presets[code] = {'amount': amount, 'payment': payment}
            continue
        concept = str(item.get('concept') or '').strip().upper()
        if amount > 0 and not concept:
            raise ValueError('Escriba el concepto del gasto adicional.')
        if not concept or amount <= 0:
            continue
        extras.append({
            'id': int(item['id']) if str(item.get('id') or '').isdigit() else None,
            'concept': concept[:80],
            'amount': amount,
            'payment': payment,
        })
    for code, _label, default in DRIVER_CHARGE_PRESETS:
        presets.setdefault(code, {'amount': default or decimal.Decimal('0.00'), 'payment': 'E'})
    return presets, extras


@require_POST
def passenger_fees(request, pk):
    programming = get_object_or_404(
        Programming.objects.select_related('subsidiary'), pk=pk,
    )
    if programming.status in ('C', 'E'):
        return JsonResponse({'success': False, 'message': 'La programación está cerrada.'}, status=400)
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
        presets, extras = _parse_driver_charges(payload)
    except (decimal.InvalidOperation, TypeError, json.JSONDecodeError):
        return JsonResponse({'success': False, 'message': 'Los montos no son válidos.'}, status=400)
    except ValueError as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=400)
    try:
        with transaction.atomic():
            locked = Programming.objects.select_for_update().get(pk=programming.pk)
            if locked.status in ('C', 'E'):
                raise ValueError('La programación está cerrada.')
            current = {
                charge.code: charge
                for charge in locked.driver_charges.select_related('cash_flow').exclude(code='')
            }
            custom = {
                charge.pk: charge
                for charge in locked.driver_charges.select_related('cash_flow').filter(code='')
            }
            cash = _open_cash(locked.subsidiary)
            missing_cash = cash is None and (
                any(
                    item['amount'] > 0 and not (current.get(code) and current[code].cash_flow_id)
                    for code, item in presets.items()
                ) or any(
                    item['amount'] > 0 and not (
                        item['id'] and custom.get(item['id']) and custom[item['id']].cash_flow_id
                    )
                    for item in extras
                )
            )
            if missing_cash:
                raise ValueError(
                    'No hay una caja abierta en esta sede. Ábrala en Finanzas antes de registrar los gastos.'
                )
            for code, item in presets.items():
                amount = item['amount']
                payment = item['payment']
                charge = current.get(code)
                if charge is None:
                    if amount <= 0 and code not in ('M', 'C') and payment == 'E':
                        continue
                    charge = ProgrammingDriverCharge.objects.create(
                        programming=locked,
                        code=code,
                        concept=DRIVER_CHARGE_LABELS[code],
                        amount=amount,
                        payment_method=payment,
                    )
                else:
                    charge.concept = DRIVER_CHARGE_LABELS[code]
                    charge.amount = amount
                    charge.payment_method = payment
                    charge.save(update_fields=['concept', 'amount', 'payment_method'])
                _sync_charge_cash(charge, locked, cash, request.user, payment)
            kept = set()
            for item in extras:
                payment = item['payment']
                charge = custom.get(item['id']) if item['id'] else None
                if charge is None:
                    charge = ProgrammingDriverCharge.objects.create(
                        programming=locked,
                        code='',
                        concept=item['concept'],
                        amount=item['amount'],
                        payment_method=payment,
                    )
                else:
                    charge.concept = item['concept']
                    charge.amount = item['amount']
                    charge.payment_method = payment
                    charge.save(update_fields=['concept', 'amount', 'payment_method'])
                _sync_charge_cash(charge, locked, cash, request.user, payment)
                kept.add(charge.pk)
            for charge_id, charge in custom.items():
                if charge_id in kept:
                    continue
                if _charge_cash_locked(charge):
                    raise ValueError(f'La caja ya cerró el movimiento de {charge.concept}.')
                flow = charge.cash_flow
                charge.delete()
                if flow:
                    flow.delete()
            for charge in locked.driver_charges.select_related('cash_flow').filter(code__in=['P', 'S']):
                if _charge_cash_locked(charge):
                    raise ValueError(f'La caja ya cerró el movimiento de {charge.concept}.')
                flow = charge.cash_flow
                charge.delete()
                if flow:
                    flow.delete()
            locked.manifest_amount = presets['M']['amount']
            locked.daily_quota = presets['C']['amount']
            locked.save(update_fields=['manifest_amount', 'daily_quota'])
    except ValueError as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=400)
    total = sum((item['amount'] for item in presets.values()), decimal.Decimal('0.00')) + sum(
        (item['amount'] for item in extras), decimal.Decimal('0.00'),
    )
    return JsonResponse({
        'success': True,
        'message': 'Gastos registrados en caja.',
        'total': _money_text(total),
    })


@require_POST
def passenger_exit_time(request, pk):
    programming = get_object_or_404(Programming, pk=pk)
    if programming.status in ('C', 'E'):
        return JsonResponse({'success': False, 'message': 'La programación está cerrada.'}, status=400)
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'message': 'La hora no es válida.'}, status=400)
    raw = str(payload.get('exit_time') or '').strip()
    manual = str(payload.get('manual') or '').strip() in ('1', 'true', 'True')
    if not raw:
        programming.truck_exit = None
        programming.exit_time_manual = False
        programming.save(update_fields=['truck_exit', 'exit_time_manual'])
        return JsonResponse({
            'success': True, 'message': 'Hora de salida quitada.', 'exit_time': '', 'manual': False,
        })
    try:
        parsed = datetime.strptime(raw, '%H:%M').time()
    except ValueError:
        return JsonResponse({'success': False, 'message': 'Ingrese una hora válida.'}, status=400)
    base = programming.departure_date or timezone.localdate()
    moment = datetime.combine(base, parsed)
    if timezone.is_naive(moment):
        moment = timezone.make_aware(moment, timezone.get_current_timezone())
    if not manual:
        # El reloj en curso solo se muestra en pantalla: nunca pisa la hora guardada.
        return JsonResponse({
            'success': True,
            'message': 'La hora guardada se mantiene.',
            'exit_time': programming.get_exit_time_display(),
            'manual': programming.truck_exit is not None,
        })
    programming.truck_exit = moment
    programming.exit_time_manual = True
    programming.save(update_fields=['truck_exit', 'exit_time_manual'])
    return JsonResponse({
        'success': True,
        'message': 'Hora de salida actualizada.',
        'exit_time': parsed.strftime('%H:%M'),
        'manual': True,
    })


@require_POST
def passenger_close(request, pk):
    programming = get_object_or_404(Programming, pk=pk)
    if programming.status == 'C':
        return JsonResponse({'success': False, 'message': 'La programación está cancelada.'}, status=400)
    if programming.status == 'E':
        return JsonResponse({
            'success': True,
            'message': 'La programación ya está cerrada.',
            'status': 'E',
        })
    if not programming.tickets.filter(status='E').exists():
        return JsonResponse({
            'success': False,
            'message': 'Debe vender al menos un asiento antes de cerrar la programación.',
        }, status=400)
    programming.status = 'E'
    fields = ['status']
    if programming.truck_exit is None:
        # Sin hora programada, la salida es el momento del cierre.
        now = timezone.localtime()
        moment = datetime.combine(
            programming.departure_date or now.date(), now.time().replace(second=0, microsecond=0),
        )
        programming.truck_exit = timezone.make_aware(moment, timezone.get_current_timezone())
        fields.append('truck_exit')
    elif not programming.exit_time_manual:
        programming.exit_time_manual = True
        fields.append('exit_time_manual')
    programming.save(update_fields=fields)
    return JsonResponse({
        'success': True,
        'message': 'Programación cerrada.',
        'status': 'E',
        'exit_time': programming.get_exit_time_display(),
    })


@require_POST
def passenger_reopen(request, pk):
    from apps.users.roles import user_is_administrator
    if not user_is_administrator(request.user):
        return JsonResponse(
            {'success': False, 'message': 'Solo un administrador puede reabrir la programación.'},
            status=403,
        )
    programming = get_object_or_404(Programming, pk=pk)
    if programming.status != 'E':
        return JsonResponse({'success': False, 'message': 'La programación no está cerrada.'}, status=400)
    programming.status = 'P'
    programming.save(update_fields=['status'])
    return JsonResponse({'success': True, 'message': 'Programación reabierta.', 'status': 'P'})


MANIFEST_RESOLUTION = 'RESOLUCIÓN SUB-GERENCIAL 0663-2015 GRA-GRTC SGTT'
DEFAULT_ROUTE_SHEET_SERIAL = 'H001'
DEFAULT_RETENTION_SERIAL = '001'


def _active_drivers_by_name():
    return {driver.full_name.upper(): driver for driver in Driver.objects.filter(is_active=True)}


def _driver_license(drivers, name):
    driver = drivers.get((name or '').strip().upper())
    license_number = (driver.license_number or '').strip() if driver else ''
    if not license_number or license_number.upper() == 'PENDIENTE':
        return '-'
    return license_number


@require_GET
def passenger_manifest_pdf(request, pk):
    programming = get_object_or_404(
        Programming.objects.select_related(
            'truck__truck_model__truck_brand', 'truck__seat_layout', 'subsidiary', 'company',
            'route__origin', 'route__destination',
        ),
        pk=pk,
    )
    tickets = list(programming.tickets.filter(status='E').select_related(
        'seat__cell', 'origin', 'order__client',
    ).order_by('seat__cell__floor', 'seat__cell__row', 'seat__cell__col'))
    company = programming.company
    response = HttpResponse(_manifest_pdf_bytes(programming, tickets, company), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="manifiesto-pasajeros-{pk}.pdf"'
    return response


def _manifest_pdf_bytes(programming, tickets, company):
    import os
    from xml.sax.saxutils import escape

    from django.utils import timezone
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import HRFlowable, Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    from elalto import settings

    black = colors.black
    white = colors.white
    zero = decimal.Decimal('0.00')

    def style(name, size=8, align=TA_LEFT, color=black, leading=None):
        return ParagraphStyle(
            name, fontName='Helvetica-Bold', fontSize=size, leading=leading or size + 1.8,
            alignment=align, textColor=color, spaceBefore=0, spaceAfter=0,
        )

    def text(value, paragraph_style):
        value = str(value).strip() if value not in (None, '') else ''
        return Paragraph(escape((value or '-').upper()), paragraph_style)

    def money(value):
        amount = value if isinstance(value, decimal.Decimal) else decimal.Decimal(str(value or '0'))
        return f'S/ {amount:.2f}'

    def amount_label(value):
        return str(int(value)) if value == value.to_integral_value() else f'{value:.2f}'

    company_style = style('MfCompany', 10.5)
    info_style = style('MfInfo', 7, leading=8.2)
    box_title_style = style('MfBoxTitle', 7.5, TA_CENTER, white)
    box_ruc_style = style('MfBoxRuc', 8, TA_CENTER)
    box_number_style = style('MfBoxNumber', 13, TA_CENTER, leading=15)
    section_style = style('MfSection', 7)
    label_style = style('MfLabel', 5.5, leading=6.5)
    value_style = style('MfValue', 8.5, leading=10)
    chip_label_style = style('MfChipLabel', 6.5)
    chip_value_style = style('MfChipValue', 9, TA_RIGHT)
    head_style = style('MfHead', 7, color=white)
    head_center = style('MfHeadCenter', 7, TA_CENTER, white)
    head_right = style('MfHeadRight', 7, TA_RIGHT, white)
    head_small = style('MfHeadSmall', 5.5, TA_CENTER, white)
    cell_style = style('MfCell', 8)
    cell_center = style('MfCellCenter', 8, TA_CENTER)
    cell_right = style('MfCellRight', 8, TA_RIGHT)
    cell_small = style('MfCellSmall', 6.5)
    cell_index = style('MfCellIndex', 7)
    total_style = style('MfTotal', 10, leading=12)
    note_style = style('MfNote', 7)
    sign_style = style('MfSign', 7)
    sign_right = style('MfSignRight', 7, TA_RIGHT)

    business = (company.business_name if company else '') or 'El Alto'
    route = programming.route if programming.route_id else None
    truck = programming.truck if programming.truck_id else None

    origin = route.origin.name if route else (programming.subsidiary.name if programming.subsidiary_id else '')
    destination = route.destination.name if route else ''
    if not destination and tickets:
        destination = tickets[-1].destination_name
    route_name = route.display_name() if route else f'{origin} - {destination}'.strip(' -')
    route_label = f'{route_name} · Nº {programming.pk}' if route_name else f'Nº {programming.pk}'

    unit_label = 'Sin unidad'
    if truck:
        brand = ''
        if truck.truck_model_id and truck.truck_model.truck_brand_id:
            brand = truck.truck_model.truck_brand.name or ''
        unit_label = f'{truck.license_plate} · {brand}' if brand else truck.license_plate

    scheduled = programming.departure_date.strftime('%d/%m/%Y') if programming.departure_date else '-'
    if programming.get_exit_time_display():
        scheduled = f'{scheduled} {programming.get_exit_time_display()}'

    drivers = _active_drivers_by_name()

    def crew_member(role, name):
        name = (name or '').strip()
        if not name:
            return ''
        return f'{role}: {name} (LIC. {_driver_license(drivers, name)})'

    crew = ' · '.join(filter(None, [
        crew_member('Conductor', programming.support_pilot),
        crew_member('Copiloto', programming.support_copilot),
    ])) or '-'

    capacity = 0
    if truck:
        if truck.seat_layout_id:
            capacity = truck.seat_layout.seat_count
        if not capacity and (truck.nro_passengers or '').isdigit():
            capacity = int(truck.nro_passengers)
    passengers_count = len(tickets)
    occupancy = f'{passengers_count} pasajero(s)'
    if capacity:
        occupancy = f'{occupancy} · {round(passengers_count * 100 / capacity)} %'
    free_seats = str(max(capacity - passengers_count, 0)) if capacity else '-'
    issued = timezone.localtime().strftime('%d/%m/%Y %H:%M')

    fares = sum((ticket.price or zero for ticket in tickets), zero)
    cargo_orders = list(Order.objects.filter(
        programming=programming, type_order='E', status__in=['S', 'T', 'C'],
    ).prefetch_related('orderdetail_set'))
    freight = sum((order.total or zero for order in cargo_orders), zero)
    cargo_weight = sum(
        (detail.weight or zero for order in cargo_orders for detail in order.orderdetail_set.all()),
        zero,
    )

    margin = 10 * mm
    usable = A4[0] - 2 * margin - 12

    logo = None
    logo_path = os.path.join(str(settings.BASE_DIR), 'static', 'assets', 'elalto_logo.png')
    if os.path.exists(logo_path):
        logo = Image(logo_path, width=30 * mm, height=13 * mm, kind='proportional')
        logo.hAlign = 'LEFT'

    company_bits = []
    if logo:
        company_bits += [logo, Spacer(1, 2 * mm)]
    company_bits.append(text(business, company_style))
    if company and company.address:
        company_bits.append(text(company.address, info_style))
    phone = (company.phone if company else '') or (
        programming.subsidiary.phone if programming.subsidiary_id else ''
    )
    if phone:
        company_bits.append(text(f'Tel. {phone}', info_style))
    company_bits.append(text(MANIFEST_RESOLUTION, style('MfResolution', 6.5)))

    serial = (programming.serial or '').strip()
    correlative = (programming.correlative or '').strip()
    number = f'{serial}-{correlative.zfill(6)}' if serial and correlative else f'Nº {programming.pk}'
    box_width = 64 * mm
    number_box = Table(
        [
            [Paragraph('MANIFIESTO DE PASAJEROS', box_title_style)],
            [text(f'RUC {company.ruc}' if company and company.ruc else '', box_ruc_style)],
            [text(number, box_number_style)],
        ],
        colWidths=[box_width],
    )
    number_box.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), black),
        ('BOX', (0, 0), (-1, -1), 0.8, black),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, 0), 4),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 4),
        ('TOPPADDING', (0, 1), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 2),
        ('BOTTOMPADDING', (0, -1), (-1, -1), 4),
    ]))
    header = Table([[company_bits, number_box]], colWidths=[usable - box_width, box_width])
    header.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (0, 0), 8),
        ('RIGHTPADDING', (1, 0), (1, 0), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))

    def fact(caption, value):
        return [Paragraph(caption, label_style), text(value, value_style)]

    trip = Table(
        [
            [Paragraph('DATOS DEL VIAJE', section_style), '', '', ''],
            [fact('RUTA', route_label), '', fact('ORIGEN', origin), fact('DESTINO', destination)],
            [fact('UNIDAD', unit_label), '', fact('SALIDA PROGRAMADA', scheduled), fact('SALIDA EFECTIVA', 'Sin registrar')],
            [fact('TRIPULACIÓN', crew), '', '', fact('CAPACIDAD', f'{capacity} plazas' if capacity else '-')],
            [fact('OCUPACIÓN', occupancy), fact('LIBRES', free_seats), fact('EMITIDO', issued), ''],
        ],
        colWidths=[usable / 4] * 4,
    )
    trip.setStyle(TableStyle([
        ('SPAN', (0, 0), (-1, 0)),
        ('SPAN', (0, 1), (1, 1)),
        ('SPAN', (0, 2), (1, 2)),
        ('SPAN', (0, 3), (2, 3)),
        ('BOX', (0, 0), (-1, -1), 0.6, black),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 7),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('TOPPADDING', (0, 0), (-1, 0), 5),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 6),
        ('BOTTOMPADDING', (0, -1), (-1, -1), 7),
    ]))

    gap = 4 * mm
    chip_width = (usable - 3 * gap) / 4

    def chip(caption, value):
        box = Table(
            [[Paragraph(caption, chip_label_style), text(value, chip_value_style)]],
            colWidths=[chip_width * 0.45, chip_width * 0.55],
        )
        box.setStyle(TableStyle([
            ('BOX', (0, 0), (-1, -1), 0.6, black),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('TOPPADDING', (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ]))
        return box

    chips = Table(
        [[
            chip('PASAJEROS', str(passengers_count)), '',
            chip('TARIFAS', money(fares)), '',
            chip('CARGA', f'{len(cargo_orders)} · {amount_label(cargo_weight)} kg'), '',
            chip('FLETES', money(freight)),
        ]],
        colWidths=[chip_width, gap, chip_width, gap, chip_width, gap, chip_width],
    )
    chips.setStyle(TableStyle([
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))

    def age_of(ticket):
        client = ticket.order.client if ticket.order_id else None
        born = client.birthday if client else None
        if not born:
            return '-'
        today = date.today()
        return str(today.year - born.year - ((today.month, today.day) < (born.month, born.day)))

    def short_place(name):
        name = (name or '').strip()
        return f'{name[:5]}.' if len(name) > 6 else name

    body = [[
        Paragraph('N°', head_style),
        Paragraph('PASAJERO', head_style),
        Paragraph('DOCUMENTO', head_style),
        Paragraph('EDAD', head_small),
        Paragraph('AS.', head_center),
        Paragraph('RECIBO', head_style),
        Paragraph('DESTINO', head_style),
        Paragraph('ESTADO', head_style),
        Paragraph('IMPORTE', head_right),
    ]]
    for index, ticket in enumerate(tickets, start=1):
        seat = ticket.seat.cell.label if ticket.seat_id and ticket.seat.cell_id else '-'
        body.append([
            Paragraph(str(index), cell_index),
            text(ticket.passenger_name, cell_style),
            text(ticket.document_number, cell_style),
            text(age_of(ticket), cell_center),
            text(seat, cell_center),
            text(ticket.code(), cell_style),
            text(short_place(ticket.destination_name), cell_style),
            text(ticket.get_status_display(), cell_small),
            Paragraph(money(ticket.price), cell_right),
        ])
    if len(body) == 1:
        body.append([text('No hay pasajes emitidos en este viaje.', cell_style)] + [''] * 8)

    shares = [0.034, 0.355, 0.105, 0.048, 0.044, 0.115, 0.09, 0.096]
    widths = [usable * share for share in shares]
    widths.append(usable - sum(widths))
    passengers = Table(body, colWidths=widths, repeatRows=1)
    table_style = [
        ('BACKGROUND', (0, 0), (-1, 0), black),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 3),
        ('RIGHTPADDING', (0, 0), (-1, -1), 3),
        ('TOPPADDING', (0, 0), (-1, 0), 5),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 6),
        ('TOPPADDING', (0, 1), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 3),
        ('TOPPADDING', (0, 1), (-1, 1), 5),
    ]
    if not tickets:
        table_style.append(('SPAN', (0, 1), (-1, 1)))
    passengers.setStyle(TableStyle(table_style))

    gross = fares + freight
    signature_width = 70 * mm
    signatures = Table(
        [
            ['', '', ''],
            [Paragraph('CONDUCTOR', sign_style), '', Paragraph('RESPONSABLE DE OPERACIONES', sign_right)],
        ],
        colWidths=[signature_width, usable - 2 * signature_width, signature_width],
        rowHeights=[16 * mm, None],
    )
    signatures.setStyle(TableStyle([
        ('LINEBELOW', (0, 0), (0, 0), 0.6, black),
        ('LINEBELOW', (2, 0), (2, 0), 0.6, black),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 1), (-1, 1), 4),
    ]))

    story = [
        header,
        Spacer(1, 5 * mm),
        trip,
        Spacer(1, 5 * mm),
        chips,
        Spacer(1, 4 * mm),
        passengers,
        Spacer(1, 8 * mm),
        HRFlowable(width='100%', thickness=0.6, color=black, spaceAfter=2 * mm),
        text(
            f'Recaudación bruta: {money(gross)} (tarifas {money(fares)} + fletes {money(freight)})',
            total_style,
        ),
        Spacer(1, 1 * mm),
        text(
            'No descuenta peajes, viáticos ni combustible: el resultado del viaje está en la liquidación.',
            note_style,
        ),
        signatures,
    ]

    buffer = BytesIO()
    footer_text = f'{business} · MANIFIESTO'.upper()

    def footer(pdf, doc):
        pdf.saveState()
        pdf.setFillColor(black)
        pdf.setFont('Helvetica-Bold', 7)
        pdf.drawCentredString(A4[0] / 2, 9 * mm, footer_text[:110])
        if doc.page > 1:
            pdf.drawRightString(A4[0] - margin - 6, 9 * mm, f'PÁG. {doc.page}')
        pdf.restoreState()

    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=16 * mm,
        title='Manifiesto de pasajeros',
    )
    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def _assign_route_sheet_number(programming):
    """Reserva serie y correlativo de hoja de ruta la primera vez que se imprime el viaje."""
    if programming.route_sheet_number() or not programming.subsidiary_id or not programming.company_id:
        return
    with transaction.atomic():
        locked = Programming.objects.select_for_update().get(pk=programming.pk)
        if not locked.route_sheet_number():
            record = SubsidiarySerial.objects.select_for_update().filter(
                subsidiary_id=locked.subsidiary_id, company_id=locked.company_id,
                service_type='H', document_type='T',
            ).first()
            if record is None:
                record = SubsidiarySerial.objects.create(
                    subsidiary_id=locked.subsidiary_id,
                    company_id=locked.company_id,
                    service_type='H',
                    document_type='T',
                    serial=DEFAULT_ROUTE_SHEET_SERIAL,
                    correlative=0,
                    active=True,
                )
                record = SubsidiarySerial.objects.select_for_update().get(pk=record.pk)
            record.correlative = (record.correlative or 0) + 1
            if not (record.serial or '').strip():
                record.serial = DEFAULT_ROUTE_SHEET_SERIAL
            record.save(update_fields=['correlative', 'serial'])
            locked.route_sheet_serial = record.serial
            locked.route_sheet_correlative = str(record.correlative).zfill(6)
            locked.save(update_fields=['route_sheet_serial', 'route_sheet_correlative'])
    programming.route_sheet_serial = locked.route_sheet_serial
    programming.route_sheet_correlative = locked.route_sheet_correlative


def _assign_retention_number(programming):
    """Reserva serie y correlativo de retenciones la primera vez que se imprime."""
    if programming.retention_number() or not programming.subsidiary_id or not programming.company_id:
        return
    with transaction.atomic():
        locked = Programming.objects.select_for_update().get(pk=programming.pk)
        if not locked.retention_number():
            record = SubsidiarySerial.objects.select_for_update().filter(
                subsidiary_id=locked.subsidiary_id, company_id=locked.company_id,
                service_type='R', document_type='T',
            ).first()
            if record is None:
                record = SubsidiarySerial.objects.create(
                    subsidiary_id=locked.subsidiary_id,
                    company_id=locked.company_id,
                    service_type='R',
                    document_type='T',
                    serial=DEFAULT_RETENTION_SERIAL,
                    correlative=0,
                    active=True,
                )
                record = SubsidiarySerial.objects.select_for_update().get(pk=record.pk)
            record.correlative = (record.correlative or 0) + 1
            if not (record.serial or '').strip():
                record.serial = DEFAULT_RETENTION_SERIAL
            record.save(update_fields=['correlative', 'serial'])
            locked.retention_serial = record.serial
            locked.retention_correlative = str(record.correlative).zfill(6)
            locked.save(update_fields=['retention_serial', 'retention_correlative'])
    programming.retention_serial = locked.retention_serial
    programming.retention_correlative = locked.retention_correlative


@require_GET
def passenger_retention_pdf(request, pk):
    programming = get_object_or_404(
        Programming.objects.select_related('truck', 'subsidiary', 'company', 'created_by'),
        pk=pk,
    )
    if programming.created_by_id is None:
        programming.created_by = request.user
        programming.save(update_fields=['created_by'])
    _assign_retention_number(programming)
    charges = list(programming.driver_charges.exclude(code__in=['P', 'S']).order_by('id'))
    from .pdf_service_guides import build_retention_ticket
    response = HttpResponse(
        build_retention_ticket(programming, charges),
        content_type='application/pdf',
    )
    response['Content-Disposition'] = f'inline; filename="retenciones-{pk}.pdf"'
    return response


@require_GET
def passenger_route_sheet_pdf(request, pk):
    programming = get_object_or_404(
        Programming.objects.select_related(
            'truck__truck_model__truck_brand', 'subsidiary', 'company', 'route__origin', 'route__destination',
        ),
        pk=pk,
    )
    _assign_route_sheet_number(programming)
    tickets = list(programming.tickets.filter(status='E'))
    response = HttpResponse(_route_sheet_pdf_bytes(programming, tickets), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="hoja-ruta-{pk}.pdf"'
    return response


def _route_sheet_pdf_bytes(programming, tickets):
    import os
    from xml.sax.saxutils import escape

    from django.utils import timezone
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import HRFlowable, Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    from elalto import settings

    black = colors.black

    def style(name, size=8, align=TA_LEFT, leading=None):
        return ParagraphStyle(
            name, fontName='Helvetica-Bold', fontSize=size, leading=leading or size + 1.8,
            alignment=align, textColor=black, spaceBefore=0, spaceAfter=0,
        )

    def upper(value):
        return escape(str(value or '').strip().upper())

    company_style = style('RsCompany', 13, TA_CENTER, 15)
    company_info = style('RsCompanyInfo', 7, TA_CENTER, 8.5)
    title_style = style('RsTitle', 18, TA_CENTER, 21)
    number_style = style('RsNumber', 12, TA_CENTER, 14)
    field_style = style('RsField', 8, leading=10)
    head_style = style('RsHead', 7, TA_CENTER, 8.5)
    cell_center = style('RsCellCenter', 8, TA_CENTER)
    cell_style = style('RsCell', 7.5)
    legal_style = style('RsLegal', 7, leading=8.5)

    company = programming.company if programming.company_id else None
    route = programming.route if programming.route_id else None
    truck = programming.truck if programming.truck_id else None
    business = (company.business_name if company else '') or 'El Alto'

    margin = 10 * mm
    usable = A4[0] - 2 * margin - 12

    def field(caption, value):
        return Paragraph(f'{caption}:&nbsp;&nbsp;{upper(value)}', field_style)

    def blank_field(caption, width):
        label_width = len(caption) * 4.9 + 10
        line = Table([[Paragraph(f'{caption}:', field_style), '']], colWidths=[label_width, width - label_width])
        line.setStyle(TableStyle([
            ('LINEBELOW', (1, 0), (1, 0), 0.6, black),
            ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
        ]))
        return line

    logo = None
    logo_path = os.path.join(str(settings.BASE_DIR), 'static', 'assets', 'elalto_logo.png')
    if os.path.exists(logo_path):
        logo = Image(logo_path, width=30 * mm, height=16 * mm, kind='proportional')

    company_bits = [Paragraph(upper(business), company_style)]
    if company and company.address:
        company_bits.append(Paragraph(upper(company.address), company_info))
    contact = []
    if company and company.ruc:
        contact.append(f'RUC {company.ruc}')
    phone = (company.phone if company else '') or (programming.subsidiary.phone if programming.subsidiary_id else '')
    if phone:
        contact.append(f'TEL. {phone}')
    if contact:
        company_bits.append(Paragraph(upper(' · '.join(contact)), company_info))
    company_bits.append(Paragraph(upper(MANIFEST_RESOLUTION), company_info))

    logo_width = 34 * mm
    header = Table([[logo or '', company_bits]], colWidths=[logo_width, usable - logo_width])
    header.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))

    origin = route.origin.name if route else (programming.subsidiary.name if programming.subsidiary_id else '')
    destination = route.destination.name if route else ''
    brand = ''
    if truck and truck.truck_model_id and truck.truck_model.truck_brand_id:
        brand = truck.truck_model.truck_brand.name or ''
    exit_time = programming.get_exit_time_display()

    col_widths = [usable * 0.485, usable * 0.265, usable * 0.25]
    rows, spans = [], []

    def add_row(cells):
        """cells: lista de (flowable, columnas que ocupa)."""
        row, col = [], 0
        for flowable, size in cells:
            row.append(flowable)
            row.extend([''] * (size - 1))
            if size > 1:
                spans.append(('SPAN', (col, len(rows)), (col + size - 1, len(rows))))
            col += size
        row.extend([''] * (3 - col))
        rows.append(row)

    first = []
    if truck:
        first.append((field('PLACA DE VEHÍCULO N°', truck.license_plate), 1))
    if brand:
        first.append((field('MARCA', brand), 1))
    if programming.departure_date:
        first.append((field('FECHA', programming.departure_date.strftime('%d/%m/%Y')), 3 - len(first)))
    if first:
        add_row(first)

    places = []
    if origin:
        places.append((field('ORIGEN', origin), 1))
    if destination:
        places.append((field('DESTINO', destination), 2))
    if places:
        add_row(places)

    times = []
    if exit_time:
        times.append((field('HORA DE SALIDA', f'{exit_time} (PROGRAMADA)'), 1))
    times.append((blank_field('HORA FIN DE RECORRIDO', col_widths[1] + col_widths[2]), 2))
    add_row(times)

    drivers = _active_drivers_by_name()
    crew = [name.strip() for name in (programming.support_pilot, programming.support_copilot) if (name or '').strip()]
    for index, name in enumerate(crew, start=1):
        add_row([
            (field(f'CONDUCTOR({index:02d})', name), 2),
            (field('LIC. N°', _driver_license(drivers, name)), 1),
        ])

    add_row([(field('CANTIDAD DE USUARIOS TRANSPORTADOS', len(tickets)), 3)])

    facts = Table(rows, colWidths=col_widths)
    facts.setStyle(TableStyle([
        *spans,
        ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
    ]))

    driver_rows = [[
        Paragraph('N°', head_style),
        Paragraph('NOMBRE Y APELLIDO DEL CONDUCTOR', head_style),
        Paragraph('HORA<br/>INICIO', head_style),
        Paragraph('HORA<br/>TÉRMINO', head_style),
        Paragraph('FIRMA', head_style),
    ]]
    for index in range(max(3, len(crew))):
        name = crew[index] if index < len(crew) else ''
        driver_rows.append([Paragraph(str(index + 1), cell_center), Paragraph(upper(name), cell_center), '', '', ''])
    driver_shares = [0.05, 0.485, 0.13, 0.13]
    driver_widths = [usable * share for share in driver_shares]
    driver_widths.append(usable - sum(driver_widths))
    drivers_table = Table(
        driver_rows, colWidths=driver_widths,
        rowHeights=[22] + [18] * (len(driver_rows) - 1),
    )
    drivers_table.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.6, black),
        ('INNERGRID', (0, 0), (-1, -1), 0.6, black),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))

    incident_rows = [[Paragraph('INCIDENCIAS DURANTE EL VIAJE', cell_style), '']]
    incident_rows += [[Paragraph(f'{index:02d}', cell_style), ''] for index in range(1, 6)]
    incidents = Table(
        incident_rows, colWidths=[usable * 0.05, usable * 0.95],
        rowHeights=[18] + [16] * 5,
    )
    incidents.setStyle(TableStyle([
        ('SPAN', (0, 0), (-1, 0)),
        ('BOX', (0, 0), (-1, -1), 0.6, black),
        ('INNERGRID', (0, 0), (-1, -1), 0.6, black),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
    ]))

    issued = timezone.localtime().strftime('%d/%m/%Y %H:%M')
    trip_line = f'EMITIDA EL {issued} · VIAJE {programming.pk}'
    route_name = route.display_name() if route else ''
    if route_name:
        trip_line = f'{trip_line} · RUTA: {route_name}'

    story = [
        header,
        HRFlowable(width='100%', thickness=0.8, color=black, spaceBefore=1 * mm, spaceAfter=1.5 * mm),
        Paragraph('HOJA DE RUTA', title_style),
        HRFlowable(width='100%', thickness=0.6, color=black, spaceBefore=1.5 * mm, spaceAfter=1.5 * mm),
    ]
    if programming.route_sheet_number():
        story.append(Paragraph(upper(programming.route_sheet_number()), number_style))
    story += [
        Spacer(1, 5 * mm),
        facts,
        Spacer(1, 6 * mm),
        drivers_table,
        Spacer(1, 6 * mm),
        incidents,
        Spacer(1, 3 * mm),
        Paragraph(
            'LA PRESENTE HOJA DE RUTA SE ELABORA A MÉRITO DEL ART. 81.1 Y ART. 81.3 DEL D.S. 017-2009 MTC.<br/>'
            'REGLAMENTO NACIONAL DE ADMINISTRACIÓN DE TRANSPORTES Y SUS MODIFICATORIAS.<br/>'
            f'{upper(trip_line)}',
            legal_style,
        ),
    ]

    buffer = BytesIO()
    footer_text = f'{business} · HOJA DE RUTA'.upper()

    def footer(pdf, doc):
        pdf.saveState()
        pdf.setFillColor(black)
        pdf.setFont('Helvetica-Bold', 7)
        pdf.drawCentredString(A4[0] / 2, 9 * mm, footer_text[:110])
        pdf.restoreState()

    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=12 * mm,
        bottomMargin=16 * mm,
        title='Hoja de ruta',
    )
    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


@require_GET
def passenger_manifest(request, pk):
    programming = get_object_or_404(
        Programming.objects.select_related('truck', 'subsidiary', 'company'),
        pk=pk,
    )
    tickets = list(programming.tickets.filter(status='E').select_related(
        'seat__cell', 'origin',
    ).order_by('seat__cell__floor', 'seat__cell__row', 'seat__cell__col'))
    sold = sum((ticket.price or decimal.Decimal('0.00') for ticket in tickets), decimal.Decimal('0.00'))
    manifest = programming.manifest_amount or decimal.Decimal('0.00')
    quota = programming.daily_quota or decimal.Decimal('0.00')
    routes = []
    for ticket in tickets:
        label = f'{ticket.origin.name} - {ticket.destination_name or "—"}'
        if label not in routes:
            routes.append(label)
    return render(request, 'comercial/passenger_manifest.html', {
        'programming': programming,
        'tickets': tickets,
        'sold': sold,
        'manifest_amount': manifest,
        'daily_quota': quota,
        'trip_charge': manifest + quota,
        'routes': routes,
        'company': programming.company,
    })


CELL_KINDS = {'S', 'A', 'D', 'P', 'B', 'E'}


def _grid_from_cells(cells, default_rows=6, default_cols=4):
    cells = [cell for cell in cells if cell.floor == 1]
    if not cells:
        return [
            [{'id': None, 'kind': 'E', 'label': ''} for _col in range(default_cols)]
            for _row in range(default_rows)
        ]
    min_row = min(cell.row for cell in cells)
    max_row = max(cell.row for cell in cells)
    max_col = max(cell.col for cell in cells)
    grid = [
        [{'id': None, 'kind': 'E', 'label': ''} for _col in range(max_col)]
        for _row in range(min_row, max_row + 1)
    ]
    for cell in cells:
        grid[cell.row - min_row][cell.col - 1] = {
            'id': cell.id,
            'kind': cell.kind,
            'label': cell.label or '',
        }
    return grid


@require_GET
def seat_layouts(request):
    layouts = SeatLayout.objects.filter(is_active=True).prefetch_related('cells', 'trucks')
    items = []
    for layout in layouts:
        grid = _grid_from_cells(layout.cells.all(), default_rows=0, default_cols=0)
        items.append({
            'layout': layout,
            'grid': grid,
            'cols': len(grid[0]) if grid else 0,
        })
    return render(request, 'comercial/seat_layouts.html', {'items': items})


@require_GET
def seat_layout_editor(request, pk=None):
    layout = None
    name = ''
    grid = _grid_from_cells([])
    if pk:
        layout = get_object_or_404(SeatLayout.objects.prefetch_related('cells'), pk=pk)
        name = layout.name
        grid = _grid_from_cells(layout.cells.all())
    else:
        copy_id = request.GET.get('copia')
        if copy_id:
            source = get_object_or_404(SeatLayout.objects.prefetch_related('cells'), pk=copy_id)
            name = f'{source.name} copia'[:80]
            grid = _grid_from_cells(source.cells.all())
            for row in grid:
                for cell in row:
                    cell['id'] = None
    company = getattr(getattr(request.user, 'companyuser', None), 'company_rotation', None)
    trucks = Truck.objects.filter(is_active=True).select_related('driver').order_by('license_plate')
    if company is not None:
        trucks = trucks.filter(owner__ruc=company.ruc)
    return render(request, 'comercial/seat_layout_editor.html', {
        'layout': layout,
        'layout_name': name,
        'grid': grid,
        'trucks': trucks,
    })


@require_POST
def save_seat_layout(request):
    try:
        payload = json.loads(request.body.decode() or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'message': 'El croquis no se pudo leer.'}, status=400)
    name = (payload.get('name') or '').strip()
    grid = payload.get('grid') or []
    if len(name) < 3:
        return JsonResponse({'success': False, 'message': 'Indique un nombre de al menos 3 letras.'}, status=400)
    if not grid or not isinstance(grid, list) or not grid[0]:
        return JsonResponse({'success': False, 'message': 'El croquis está vacío.'}, status=400)
    cols = len(grid[0])
    if len(grid) > 16 or cols > 8 or cols < 2:
        return JsonResponse({'success': False, 'message': 'Use entre 2 y 8 columnas y hasta 16 filas.'}, status=400)
    labels = []
    seen_ids = set()
    for row in grid:
        if not isinstance(row, list) or len(row) != cols:
            return JsonResponse({'success': False, 'message': 'Todas las filas deben tener las mismas columnas.'}, status=400)
        for cell in row:
            kind = (cell.get('kind') or 'E').strip()
            if kind not in CELL_KINDS:
                return JsonResponse({'success': False, 'message': 'Hay una casilla con un tipo desconocido.'}, status=400)
            cell['kind'] = kind
            label = str(cell.get('label') or '').strip()[:6]
            cell['label'] = label if kind == 'S' else ''
            if kind == 'S':
                if not label:
                    return JsonResponse({'success': False, 'message': 'Hay un asiento sin número.'}, status=400)
                labels.append(label)
            raw_id = cell.get('id') or None
            cell_id = None
            if raw_id:
                try:
                    cell_id = int(raw_id)
                except (TypeError, ValueError):
                    cell_id = None
            if cell_id:
                if cell_id in seen_ids:
                    return JsonResponse({'success': False, 'message': 'El croquis repite una casilla.'}, status=400)
                seen_ids.add(cell_id)
            cell['id'] = cell_id
    repeated = sorted({label for label in labels if labels.count(label) > 1})
    if repeated:
        return JsonResponse({
            'success': False,
            'message': 'Hay números repetidos: ' + ', '.join(repeated) + '.',
        }, status=400)

    try:
        with transaction.atomic():
            layout_id = payload.get('id') or None
            if layout_id:
                layout = get_object_or_404(SeatLayout, pk=layout_id)
            else:
                layout = SeatLayout.objects.create(
                    name=name[:80], floors=1, rows=len(grid), columns=cols,
                )
            existing = {cell.id: cell for cell in layout.cells.filter(floor=1)}
            incoming = {cell['id'] for row in grid for cell in row if cell['id'] in existing}
            protected = []
            for cell_id, cell in existing.items():
                if cell_id in incoming:
                    continue
                busy = cell.programming_seats.filter(status__in=('V', 'R')).exists()
                sold = cell.programming_seats.filter(tickets__status='E').exists()
                if busy or sold:
                    protected.append(cell.label or str(cell_id))
            if protected:
                raise ValueError(
                    'No se puede quitar los asientos '
                    + ', '.join(protected)
                    + ' porque ya tienen pasajes o reservas.'
                )
            for cell_id, cell in list(existing.items()):
                if cell_id in incoming:
                    continue
                cell.programming_seats.all().delete()
                cell.delete()
                existing.pop(cell_id)
            for cell in existing.values():
                cell.row = 5000 + cell.id
                cell.col = 1
                cell.save(update_fields=['row', 'col'])
            saved = []
            seat_count = 0
            for row_index, row in enumerate(grid):
                saved_row = []
                for col_index, item in enumerate(row):
                    cell = existing.get(item['id']) if item['id'] else None
                    if cell is None:
                        cell = SeatCell(layout=layout, floor=1)
                    cell.row = row_index
                    cell.col = col_index + 1
                    cell.kind = item['kind']
                    cell.label = item['label']
                    cell.save()
                    if cell.kind == 'S':
                        seat_count += 1
                    saved_row.append({'id': cell.id, 'kind': cell.kind, 'label': cell.label})
                saved.append(saved_row)
            layout.name = name[:80]
            layout.rows = len(grid)
            layout.columns = cols
            if not layout.cells.filter(floor__gt=1).exists():
                layout.floors = 1
            layout.description = f'{seat_count} asientos'
            layout.save()
            truck_ids = []
            for raw in payload.get('trucks') or []:
                try:
                    truck_ids.append(int(raw))
                except (TypeError, ValueError):
                    continue
            conflicts = Truck.objects.filter(
                pk__in=truck_ids, is_active=True, seat_layout__isnull=False,
            ).exclude(seat_layout=layout).select_related('seat_layout')
            if conflicts:
                detail = '; '.join(
                    f'{truck.license_plate} ya está en "{truck.seat_layout.name}"'
                    for truck in conflicts
                )
                raise ValueError(
                    'Una unidad no puede tener dos planos. '
                    + detail
                    + '. Quítela del otro croquis antes de asignarla aquí.'
                )
            Truck.objects.filter(seat_layout=layout).exclude(pk__in=truck_ids).update(seat_layout=None)
            if truck_ids:
                Truck.objects.filter(pk__in=truck_ids, is_active=True).update(seat_layout=layout)
    except ValueError as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=400)
    return JsonResponse({
        'success': True,
        'id': layout.id,
        'grid': saved,
        'message': f'Croquis "{layout.name}" guardado con {seat_count} asientos.',
    })
