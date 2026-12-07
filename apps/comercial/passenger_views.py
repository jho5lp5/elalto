"""Emisión de pasajes: croquis, asientos y boletos de una programación."""
import decimal
import json
from datetime import date
from io import BytesIO

from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

from apps.accounting.cash_utils import get_open_cash_for_subsidiary
from apps.accounting.views import save_cash_flow
from apps.sales.models import Client, ClientAddress, ClientType, Order
from apps.users.models import CompanyUser, DocumentType, Subsidiary, SubsidiarySerial
from apps.users.user_helpers import get_subsidiary_by_user

from .models import PassengerTicket, Programming, ProgrammingSeat, Route, RouteStop, SeatCell, SeatLayout, Truck

PAYMENT_LABELS = {'E': 'Efectivo', 'T': 'Tarjeta', 'Y': 'Yape', 'R': 'Transferencia'}
PAYMENT_ICONS = {
    'E': 'fas fa-money-bill-wave',
    'T': 'fas fa-credit-card',
    'Y': 'fas fa-mobile-alt',
    'R': 'fas fa-university',
}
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
        Programming.objects.select_related('truck', 'truck__seat_layout', 'subsidiary', 'company'),
        pk=pk,
    )
    if programming.service_type != 'V':
        return render(request, 'comercial/passenger_board.html', {
            'programming': programming,
            'layout_missing': True,
            'wrong_service': True,
        })
    if not programming.truck_id or not programming.truck.seat_layout_id:
        return render(request, 'comercial/passenger_board.html', {
            'programming': programming,
            'layout_missing': True,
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
        'layout_missing': False,
        'route_stops': route_stops,
        'route_destination_id': route_destination_id,
        'programming_route': programming_route,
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
            if programming.service_type != 'V' or programming.status == 'C':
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
            cash = _open_cash(subsidiary)
            if cash:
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
            else:
                warning = 'El pasaje se emitió, pero no hay caja abierta en esta sede.'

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
            seat = ProgrammingSeat.objects.select_for_update().get(pk=int(payload.get('seat_id') or 0))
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
            seat = ProgrammingSeat.objects.select_for_update().get(pk=int(payload.get('seat_id') or 0))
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
                'seat', 'order', 'subsidiary',
            ).get(pk=int(payload.get('ticket_id') or 0))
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


@require_POST
def passenger_fees(request, pk):
    programming = get_object_or_404(Programming, pk=pk)
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
        manifest = decimal.Decimal(str(payload.get('manifest_amount') or '0')).quantize(decimal.Decimal('0.01'))
        quota = decimal.Decimal(str(payload.get('daily_quota') or '0')).quantize(decimal.Decimal('0.01'))
    except (decimal.InvalidOperation, ValueError, json.JSONDecodeError):
        return JsonResponse({'success': False, 'message': 'Los montos no son válidos.'}, status=400)
    if manifest < 0 or quota < 0:
        return JsonResponse({'success': False, 'message': 'Los montos no pueden ser negativos.'}, status=400)
    programming.manifest_amount = manifest
    programming.daily_quota = quota
    programming.save(update_fields=['manifest_amount', 'daily_quota'])
    return JsonResponse({'success': True, 'message': 'Montos del viaje actualizados.'})


@require_GET
def passenger_manifest_pdf(request, pk):
    programming = get_object_or_404(
        Programming.objects.select_related('truck', 'subsidiary', 'company'),
        pk=pk,
    )
    tickets = list(programming.tickets.filter(status='E').select_related(
        'seat__cell', 'origin',
    ).order_by('seat__cell__floor', 'seat__cell__row', 'seat__cell__col'))
    company = programming.company
    response = HttpResponse(_manifest_pdf_bytes(programming, tickets, company), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="manifiesto-pasajeros-{pk}.pdf"'
    return response


def _manifest_pdf_bytes(programming, tickets, company):
    import os
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    from elalto import settings

    navy = colors.HexColor('#24506e')
    ink = colors.HexColor('#1c2833')
    muted = colors.HexColor('#5c6b78')
    line = colors.HexColor('#d5dee6')
    zebra = colors.HexColor('#f4f7fb')
    cream = colors.HexColor('#f7f4ef')
    white = colors.white

    def style(name, font='Helvetica', size=8, leading=10, align=TA_LEFT, color=ink):
        return ParagraphStyle(
            name, fontName=font, fontSize=size, leading=leading,
            alignment=align, textColor=color, spaceBefore=0, spaceAfter=0,
        )

    label_style = style('MfLabel', 'Helvetica', 7, 9, TA_LEFT, muted)
    value_style = style('MfValue', 'Helvetica-Bold', 9, 11, TA_LEFT, ink)
    head_style = style('MfHead', 'Helvetica-Bold', 7.5, 9, TA_CENTER, white)
    cell_style = style('MfCell', 'Helvetica', 8, 10, TA_LEFT, ink)
    cell_center = style('MfCellCenter', 'Helvetica-Bold', 8, 10, TA_CENTER, ink)
    cell_right = style('MfCellRight', 'Helvetica', 8, 10, TA_RIGHT, ink)
    title_style = style('MfTitle', 'Helvetica-Bold', 12, 14, TA_RIGHT, navy)
    company_style = style('MfCompany', 'Helvetica-Bold', 11, 13, TA_LEFT, navy)
    small_style = style('MfSmall', 'Helvetica', 8, 10, TA_LEFT, muted)

    def paragraph(text, paragraph_style):
        return Paragraph(escape(str(text or '—')), paragraph_style)

    def money(value):
        amount = value if isinstance(value, decimal.Decimal) else decimal.Decimal(str(value or '0'))
        return f'S/ {amount:.2f}'

    business = company.business_name if company else 'El Alto'
    plate = programming.truck.license_plate if programming.truck_id else 'Sin unidad'
    when = programming.departure_date.strftime('%d/%m/%Y') if programming.departure_date else '—'
    hour = programming.get_exit_time_display() or '—'
    subsidiary = programming.subsidiary.name if programming.subsidiary_id else '—'
    pilot = (programming.support_pilot or '').strip() or '—'
    if (programming.support_copilot or '').strip():
        pilot = f'{pilot} / {programming.support_copilot.strip()}'

    routes = []
    sold = decimal.Decimal('0.00')
    for ticket in tickets:
        sold += ticket.price or decimal.Decimal('0.00')
        label = f'{ticket.origin.name} - {ticket.destination_name or "—"}'
        if label not in routes:
            routes.append(label)

    usable = A4[0] - 28 * mm
    logo = None
    logo_path = os.path.join(str(settings.BASE_DIR), 'static', 'assets', 'elalto_logo.png')
    if os.path.exists(logo_path):
        logo = Image(logo_path, width=22 * mm, height=22 * mm, kind='proportional')
        logo.hAlign = 'LEFT'

    company_bits = [Paragraph(escape(business), company_style)]
    if company and company.ruc:
        company_bits.append(Paragraph(escape(f'RUC {company.ruc}'), small_style))
    if company and company.address:
        company_bits.append(Paragraph(escape(company.address), small_style))
    title_bits = [
        Paragraph('MANIFIESTO DE PASAJEROS', title_style),
        Paragraph(escape(f'{len(tickets)} pasajero{"s" if len(tickets) != 1 else ""}'), style(
            'MfCount', 'Helvetica', 8, 10, TA_RIGHT, muted,
        )),
    ]
    identity = Table(
        [[logo or '', company_bits, title_bits]],
        colWidths=[26 * mm, 100 * mm, usable - 126 * mm],
    )
    identity.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 2),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('ALIGN', (2, 0), (2, 0), 'RIGHT'),
    ]))

    route_text = '  ·  '.join(routes) if routes else 'Sin pasajes emitidos'
    trip_facts = [
        ('FECHA', when),
        ('HORA', hour),
        ('PLACA', plate),
        ('PASAJEROS', str(len(tickets))),
    ]
    people_facts = [
        ('CONDUCTOR', pilot),
        ('SEDE', subsidiary),
        ('RUTA', route_text),
    ]

    def fact_cell(caption, value):
        return [Paragraph(caption, label_style), Paragraph(escape(value), value_style)]

    fact_table = Table(
        [
            [fact_cell(*item) for item in trip_facts],
            [fact_cell(*item) for item in people_facts] + [''],
        ],
        colWidths=[usable * 0.22, usable * 0.18, usable * 0.24, usable * 0.36],
    )
    fact_table.setStyle(TableStyle([
        ('SPAN', (2, 1), (3, 1)),
        ('BACKGROUND', (0, 0), (-1, -1), cream),
        ('BOX', (0, 0), (-1, -1), 0.4, line),
        ('INNERGRID', (0, 0), (-1, -1), 0.3, line),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))

    headers = ['Nro', 'Asiento', 'Pasajero', 'Documento', 'Origen', 'Destino', 'Boleto', 'Importe']
    head = [Paragraph(item, head_style) for item in headers]
    body = [head]
    for index, ticket in enumerate(tickets, start=1):
        seat = ticket.seat.cell.label if ticket.seat_id and ticket.seat.cell_id else '—'
        document = f'{ticket.document_type} {ticket.document_number}'.strip() or '—'
        body.append([
            Paragraph(str(index), cell_center),
            Paragraph(escape(seat), cell_center),
            paragraph(ticket.passenger_name, cell_style),
            paragraph(document, cell_style),
            paragraph(ticket.origin.name if ticket.origin_id else '—', cell_style),
            paragraph(ticket.destination_name, cell_style),
            paragraph(ticket.code(), cell_style),
            Paragraph(money(ticket.price), cell_right),
        ])
    if len(body) == 1:
        body.append([Paragraph('No hay pasajes emitidos en este viaje.', cell_style)] + [''] * 7)

    fixed = [10 * mm, 14 * mm, 26 * mm, 22 * mm, 24 * mm, 24 * mm, 18 * mm]
    widths = [fixed[0], fixed[1], usable - sum(fixed), *fixed[2:]]
    passengers = Table(body, colWidths=widths, repeatRows=1)
    table_style = [
        ('BACKGROUND', (0, 0), (-1, 0), navy),
        ('TEXTCOLOR', (0, 0), (-1, 0), white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('ALIGN', (0, 0), (1, -1), 'CENTER'),
        ('ALIGN', (-1, 1), (-1, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.3, line),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, 0), 5),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 5),
        ('TOPPADDING', (0, 1), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 4),
    ]
    if len(tickets) == 0:
        table_style.append(('SPAN', (0, 1), (-1, 1)))
    for row in range(1, len(body)):
        if row % 2 == 0:
            table_style.append(('BACKGROUND', (0, row), (-1, row), zebra))
    passengers.setStyle(TableStyle(table_style))

    manifest = programming.manifest_amount or decimal.Decimal('0.00')
    quota = programming.daily_quota or decimal.Decimal('0.00')
    charge = manifest + quota
    summary_label = style('MfSumLabel', 'Helvetica', 8, 11, TA_LEFT, ink)
    summary_value = style('MfSumValue', 'Helvetica', 8, 11, TA_RIGHT, ink)
    summary_label_strong = style('MfSumLabelStrong', 'Helvetica-Bold', 9, 12, TA_LEFT, white)
    summary_value_strong = style('MfSumValueStrong', 'Helvetica-Bold', 9, 12, TA_RIGHT, white)
    summary_rows = [
        [Paragraph('Pasajes cobrados', summary_label), Paragraph(money(sold), summary_value)],
        [Paragraph('Monto de manifiesto', summary_label), Paragraph(money(manifest), summary_value)],
        [Paragraph('Cuota diaria', summary_label), Paragraph(money(quota), summary_value)],
        [Paragraph('Cobro del viaje', summary_label_strong), Paragraph(money(charge), summary_value_strong)],
    ]
    summary = Table(summary_rows, colWidths=[48 * mm, 28 * mm])
    summary.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -2), cream),
        ('BACKGROUND', (0, -1), (-1, -1), navy),
        ('BOX', (0, 0), (-1, -1), 0.4, line),
        ('LINEBELOW', (0, 0), (-1, -2), 0.3, line),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    summary_wrap = Table([['', summary]], colWidths=[usable - 76 * mm, 76 * mm])
    summary_wrap.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))

    story = [
        identity,
        Spacer(1, 3 * mm),
        fact_table,
        Spacer(1, 4 * mm),
        passengers,
        Spacer(1, 5 * mm),
        summary_wrap,
    ]

    buffer = BytesIO()

    def footer(pdf, doc):
        pdf.saveState()
        pdf.setStrokeColor(line)
        pdf.setLineWidth(0.4)
        pdf.line(14 * mm, 11 * mm, A4[0] - 14 * mm, 11 * mm)
        pdf.setFillColor(muted)
        pdf.setFont('Helvetica', 8)
        pdf.drawString(14 * mm, 6.5 * mm, business[:80])
        pdf.drawRightString(A4[0] - 14 * mm, 6.5 * mm, f'Página {doc.page}')
        pdf.restoreState()

    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=12 * mm,
        bottomMargin=16 * mm,
        title='Manifiesto de pasajeros',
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
