from django.shortcuts import render

from django.contrib.auth.models import User

from apps.users.user_helpers import get_subsidiary_by_user
from apps.users.roles import user_is_administrator

from apps.users.models import Subsidiary, UserSubsidiary

from django.template import loader

from django.http import HttpResponseForbidden, JsonResponse

from http import HTTPStatus

from .models import *

from .cash_utils import (

    get_open_cash_for_subsidiary,

    get_other_open_cash_same_subsidiary,

    parse_date,

    get_cash_movements_for_day,

)

import decimal
from decimal import Decimal

from django.views.generic import TemplateView

from datetime import datetime

from django.db import DatabaseError

import json

from django.core import serializers
from django.db.models import Count, Q, Sum

from ..comercial.models import Programming


MANAGEABLE_CASH_FLOW_TYPES = ('E', 'S')


def _admin_forbidden_response():
    response = JsonResponse({
        'error': 'Solo los administradores pueden editar o borrar movimientos de caja.',
    })
    response.status_code = HTTPStatus.FORBIDDEN
    return response


def _cash_flow_can_manage(cash_flow):
    return cash_flow.type in MANAGEABLE_CASH_FLOW_TYPES and not cash_flow.order_id


def _sync_day_closing(cash_obj, transaction_date):
    if not cash_obj or not transaction_date:
        return
    closing = CashFlow.objects.filter(
        cash=cash_obj, transaction_date=transaction_date, type='C'
    ).first()
    if not closing:
        return
    sample = CashFlow.objects.filter(
        cash=cash_obj, transaction_date=transaction_date
    ).exclude(type='C').first()
    if sample:
        closing.total = sample.return_balance()
        closing.save(update_fields=['total'])


def _error_response(message, status=HTTPStatus.BAD_REQUEST):
    response = JsonResponse({'error': message})
    response.status_code = status
    return response


def _cash_control_section(flow):
    t = (flow.type or '').upper()
    if t == 'S':
        return 'Salidas'
    if t in ('A', 'C'):
        return 'Apertura / Cierre'
    if t == 'E':
        label = _cash_service_label(flow)
        if label in ('Encomiendas', 'Pasajes'):
            return label
        return 'Otros ingresos'
    return 'Otros movimientos'


def _render_cash_grid(request, id_cash, start_date, user_type, user_obj=None):

    start_date = parse_date(start_date)
    cash_flow_set = get_cash_movements_for_day(
        id_cash,
        start_date,
        user_obj=user_obj,
        all_users=(str(user_type) == '1'),
    )
    opening_flow = CashFlow.objects.filter(
        transaction_date=start_date, cash__id=id_cash, type='A'
    ).first()
    cash_obj = Cash.objects.get(id=id_cash)

    flows = list(cash_flow_set)
    for flow in flows:
        flow.user_label = _movement_user_label(flow.user)
        flow.reference_label = _movement_reference(flow)
        flow.payment_label = _cash_payment_label(flow)
        flow.section_label = _cash_control_section(flow)
        if flow.type in ('S', 'R', 'C'):
            flow.flow_direction = 'out'
        elif flow.type in ('E', 'D', 'A'):
            flow.flow_direction = 'in'
        else:
            flow.flow_direction = 'other'

    # build grouped sections
    section_order = ['Encomiendas', 'Pasajes', 'Salidas', 'Apertura / Cierre', 'Otros ingresos', 'Otros movimientos']
    section_map = {}
    sections = []
    for flow in flows:
        key = flow.section_label
        sec = section_map.get(key)
        if sec is None:
            sec = {
                'label': key,
                'key': key,
                'items': [],
                'count': 0,
                'entries': Decimal('0.00'),
                'exits': Decimal('0.00'),
                'net': Decimal('0.00'),
                'payment_rows': [],
            }
            section_map[key] = sec
            sections.append(sec)
        amount = _money(flow.total)
        sec['items'].append(flow)
        sec['count'] += 1
        if flow.type == 'E':
            sec['entries'] += amount
        elif flow.type == 'S':
            sec['exits'] += amount
        elif flow.type == 'C':
            sec['exits'] += amount
        elif flow.type == 'A':
            sec['entries'] += amount
        sec['net'] = sec['entries'] - sec['exits']

    for sec in sections:
        sec['payment_rows'] = _payment_rows_for_bucket(sec)
    sections.sort(key=lambda s: (section_order.index(s['label']) if s['label'] in section_order else len(section_order), s['label']))

    tpl = loader.get_template('accounting/cash_grid_list.html')
    return tpl.render({
        'cash_flow_set': flows,
        'cash_sections': sections,
        'has_rows': len(flows) > 0,
        'opening_amount': opening_flow.total if opening_flow else decimal.Decimal('0'),
        'cash_name': cash_obj.name,
        'report_date_display': start_date.strftime('%d/%m/%Y'),
        'movement_count': len(flows),
        'is_admin': user_is_administrator(request.user),
    }, request)


def _render_expense_grid(request, id_cash, start_date, user_type, user_obj=None):

    start_date = parse_date(start_date)
    if str(user_type) == '2' and user_obj:
        cash_flow_set = CashFlow.objects.filter(
            transaction_date=start_date, cash__id=id_cash, user=user_obj, type='S'
        ).select_related('cash', 'order', 'user', 'programming', 'company')
    else:
        cash_flow_set = CashFlow.objects.filter(
            transaction_date=start_date, cash__id=id_cash, type='S'
        ).select_related('cash', 'order', 'user', 'programming', 'company')
    sum_total = cash_flow_set.aggregate(totals=Sum('total')).get('totals') or 0
    cash_obj = Cash.objects.get(id=id_cash)
    report_date_display = start_date.strftime('%d/%m/%Y')
    tpl = loader.get_template('accounting/expense_module_grid.html')

    return tpl.render({
        'cash_flow_set': cash_flow_set,
        'sum_total': sum_total,
        'has_rows': cash_flow_set.exists(),
        'report_date': start_date,
        'report_date_display': report_date_display,
        'cash_name': cash_obj.name,
    }, request)


class Home(TemplateView):
    template_name = 'home.html'


def get_cash_control_list(request):
    if request.method == 'GET':
        my_date = datetime.now()
        formatdate = my_date.strftime("%Y-%m-%d")
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        cash_set = Cash.objects.filter(subsidiary=subsidiary_obj, is_bank=False)
        only_cash_set = cash_set
        cash_all_set = Cash.objects.filter(is_bank=False).exclude(subsidiary=subsidiary_obj)
        accounts_banks_set = Cash.objects.filter(is_bank=True)
        is_admin = user_is_administrator(request.user)

        return render(request, 'accounting/cash_list.html', {

            'formatdate': formatdate,
            'only_cash_set': only_cash_set,
            'cash_all_set': cash_all_set,
            'accounts_banks_set': accounts_banks_set,
            'choices_operation_types': CashFlow._meta.get_field('operation_type').choices,
            'user_subsidiary_set': UserSubsidiary.objects.filter(
                subsidiary=subsidiary_obj, rol__in=['A', 'O'], user__is_active=True
            ),
            'is_admin': is_admin,
            'current_user_label': (request.user.get_full_name() or request.user.username).strip(),
        })

    elif request.method == 'POST':
        id_cash = int(request.POST.get('cash'))
        start_date = parse_date(request.POST.get('start-date'))
        is_admin = user_is_administrator(request.user)
        try:
            user_type = int(request.POST.get('user'))
        except (TypeError, ValueError):
            user_type = 2
        if not is_admin:
            user_type = 2
        elif user_type not in (1, 2):
            user_type = 2
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        grid = _render_cash_grid(request, id_cash, start_date, user_type, user_obj)
        return JsonResponse({'grid': grid}, status=HTTPStatus.OK)


def open_cash(request):

    if request.method == 'POST':

        _date = request.POST.get('cash-date')

        _amount = request.POST.get('cash-amount')

        _cash_id = request.POST.get('select-cash')

        user_obj = request.user

        cash_obj = Cash.objects.get(id=int(_cash_id))

        if _amount is None or str(_amount).strip() in ('', 'None'):

            data = {'error': 'Debe ingresar el saldo de apertura.'}

            response = JsonResponse(data)

            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR

            return response

        try:

            opening_total = decimal.Decimal(str(_amount).strip().replace(',', ''))

        except decimal.InvalidOperation:

            data = {'error': 'El saldo de apertura no es válido.'}

            response = JsonResponse(data)

            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR

            return response

        if opening_total < 0:

            data = {'error': 'El saldo de apertura no puede ser negativo.'}

            response = JsonResponse(data)

            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR

            return response

        opening_date = parse_date(_date)

        other_open = get_other_open_cash_same_subsidiary(cash_obj, opening_date, exclude_self=True)

        if other_open:

            data = {

                'error': f'Ya hay una caja abierta en esta sede ({other_open.name}). Solo puede haber una caja abierta por sede.',

            }

            response = JsonResponse(data)

            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR

            return response

        cash_flow_today_set = CashFlow.objects.filter(cash=cash_obj, transaction_date=opening_date, type='A')

        if cash_flow_today_set:

            data = {'error': "Ya existe una Apertura de Caja"}

            response = JsonResponse(data)

            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR

            return response

        last_cash_flow_opening_set = CashFlow.objects.filter(cash=cash_obj, type='A')

        if last_cash_flow_opening_set:

            cash_flow_opening_obj = last_cash_flow_opening_set.last()

            check_closed = CashFlow.objects.filter(

                type='C',

                cash=cash_obj,

                transaction_date=cash_flow_opening_obj.transaction_date,

            )

            if not check_closed:

                data = {'error': "Debes cerrar la caja " + str(cash_flow_opening_obj.transaction_date)}

                response = JsonResponse(data)

                response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR

                return response

        cash_flow_obj = CashFlow(

            transaction_date=opening_date,

            cash=cash_obj,

            description='APERTURA',

            total=opening_total,

            type='A',

            user=user_obj,

        )

        cash_flow_obj.save()

        return JsonResponse({

            'message': 'Apertura de Caja exitosa.',

            'cash_id': cash_obj.id,

            'transaction_date': opening_date.strftime('%Y-%m-%d'),

        }, status=HTTPStatus.OK)

    return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def close_cash(request):

    if request.method == 'GET':

        _pk = request.GET.get('pk')

        _date = request.GET.get('date')

        _status = request.GET.get('status')

        cash_flow_day_obj = CashFlow.objects.get(id=int(_pk))

        if _status == 'A':

            cash_flow_closed_obj = CashFlow.objects.get(

                cash=cash_flow_day_obj.cash,

                transaction_date=cash_flow_day_obj.transaction_date,

                type='C')

            last_cash_flow_closed_set = CashFlow.objects.filter(

                cash=cash_flow_day_obj.cash,

                type='C')

            if last_cash_flow_closed_set:

                last_cash_flow_closed_obj = last_cash_flow_closed_set.last()

                if last_cash_flow_closed_obj == cash_flow_closed_obj:

                    cash_flow_closed_obj.delete()

                else:

                    data = {'error': "Ya no puede aperturar esta Caja"}

                    response = JsonResponse(data)

                    response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR

                    return response

        else:

            cash_flow_obj = CashFlow(

                transaction_date=_date,

                cash=cash_flow_day_obj.cash,

                description='CIERRE',

                total=decimal.Decimal(cash_flow_day_obj.return_balance()),

                type='C')

            cash_flow_obj.save()

        return JsonResponse({

            'message': 'Cierre de Caja exitosa.',

        }, status=HTTPStatus.OK)

    return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def get_cash_form(request):

    if request.method != 'GET':

        return JsonResponse({'error': True}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    user_obj = User.objects.get(pk=request.user.id)

    subsidiary_obj = get_subsidiary_by_user(user_obj)

    tpl = loader.get_template('accounting/cash_modal_form.html')

    return JsonResponse({

        'success': True,

        'grid': tpl.render({

            'subsidiary_obj': subsidiary_obj,

        }, request),

    }, status=HTTPStatus.OK)


def new_entity(request):

    if request.method == 'POST':

        _entity_name = request.POST.get('entity-name', '')

        _entity_subsidiary = request.POST.get('entity-subsidiary', '')

        _entity_initial = request.POST.get('entity-initial', '')

        subsidiary_obj = Subsidiary.objects.get(id=int(_entity_subsidiary))

        try:

            cash_obj = Cash(

                name=str(_entity_name.upper()),

                subsidiary=subsidiary_obj,

                initial=decimal.Decimal(_entity_initial),

                cash_type='O',

                is_bank=False,

            )

            cash_obj.save()

        except DatabaseError as e:

            data = {'error': str(e)}

            response = JsonResponse(data)

            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR

            return response

        return JsonResponse({

            'message': 'Caja registrada correctamente.',

            'cash_id': cash_obj.id,

            'cash_name': cash_obj.name,

        }, status=HTTPStatus.OK)

    return JsonResponse({'error': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def get_entity(request):

    if request.method == 'GET':

        pk = request.GET.get('pk', '')

        cash_obj = Cash.objects.filter(id=pk)

        serialized_obj = serializers.serialize('json', cash_obj)

        return JsonResponse({'obj': serialized_obj}, status=HTTPStatus.OK)

    return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def update_entity(request):

    if request.method == 'POST':

        _entity_id = request.POST.get('entity', '')

        _entity_name = request.POST.get('entity-name', '')

        cash_obj = Cash.objects.get(id=int(_entity_id))

        cash_obj.name = _entity_name.upper()

        cash_obj.save()

        return JsonResponse({

            'message': 'Cambios guardados con exito.',

        }, status=HTTPStatus.OK)

    return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def get_initial_balance(request):

    """Endpoint legado: ya no se usa el cierre anterior como apertura."""

    if request.method == 'GET':

        return JsonResponse({

            'initial_balance': decimal.Decimal('0.00'),

            'message': 'El saldo de apertura debe ser digitado por el usuario.',

        }, status=HTTPStatus.OK)


def get_cash_date(request):

    if request.method == 'GET':

        my_date = datetime.now()

        formatdate = my_date.strftime("%Y-%m-%d")

        user_id = request.user.id

        user_obj = User.objects.get(id=user_id)

        subsidiary_obj = get_subsidiary_by_user(user_obj)

        open_cash = get_open_cash_for_subsidiary(subsidiary_obj, formatdate)

        if open_cash:

            return JsonResponse({

                'cash_date': formatdate,

                'cash_id': open_cash.id,

                'cash_name': open_cash.name,

                'message': 'Caja abierta',

            }, status=HTTPStatus.OK)

        pk = request.GET.get('cash_id', '')

        cash_obj = None

        if pk:

            cash_obj = Cash.objects.filter(id=int(pk), subsidiary=subsidiary_obj, is_bank=False).first()

        if cash_obj:

            last_opening = CashFlow.objects.filter(cash=cash_obj, type='A').order_by('transaction_date').last()

            if last_opening:

                last_date = last_opening.transaction_date.strftime('%Y-%m-%d')

                if last_date != formatdate and not CashFlow.objects.filter(

                    cash=cash_obj, transaction_date=last_opening.transaction_date, type='C'

                ).exists():

                    response = JsonResponse({

                        'error': 'Debe cerrar la caja del día ' + last_date,

                        '_date': last_date,

                    })

                    response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR

                    return response

        response = JsonResponse({

            'error': 'No hay caja abierta para hoy. Apertúrela en Finanzas → Caja y gastos.',

        })

        response.status_code = HTTPStatus.BAD_REQUEST

        return response

    return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def get_last_cash_open(cash_id):

    cash_obj = Cash.objects.get(id=cash_id)

    last_cash = CashFlow.objects.filter(cash=cash_obj, type='A').last()

    return last_cash


def save_cash_flow(

        cash_obj=None,

        order_obj=None,

        user_obj=None,

        cash_flow_transact_date='',

        cash_flow_description='',

        cash_flow_type='',

        cash_flow_operation='',

        cash_flow_programming=None,

        cash_flow_total=0,

        document_type_attached='',

        payment_method=None,

):

    if payment_method is None and order_obj is not None:
        payment_method = getattr(order_obj, 'payment_method', None) or None

    cash_flow_obj = CashFlow(

        transaction_date=cash_flow_transact_date,

        document_type_attached=document_type_attached,

        description=cash_flow_description,

        order=order_obj,

        type=cash_flow_type,

        operation_code=cash_flow_operation,

        programming=cash_flow_programming,

        total=cash_flow_total,

        cash=cash_obj,

        user=user_obj,

        payment_method=payment_method,

    )

    cash_flow_obj.save()
    return cash_flow_obj


def expense_module(request):

    if request.method == 'GET':

        return get_cash_control_list(request)

    elif request.method == 'POST':

        id_cash = request.POST.get('cash')

        start_date = str(request.POST.get('date') or request.POST.get('start-date'))

        user = request.POST.get('user', 'T')

        user_type = '2' if user not in ('T', '1') else '1'

        user_obj = None

        if user_type == '2':

            user_obj = User.objects.get(id=user)

        grid = _render_cash_grid(request, id_cash, start_date, user_type, user_obj)

        return JsonResponse({'grid': grid}, status=HTTPStatus.OK)


def modal_expense(request):
    if request.method != 'GET':
        return JsonResponse({'error': True}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    pk = (request.GET.get('pk') or '').strip()
    cash_flow_obj = None
    cash_id = request.GET.get('cash_id', '')
    formatdate = datetime.now().strftime("%Y-%m-%d")
    edit_total = ''

    if pk:
        if not user_is_administrator(request.user):
            return _admin_forbidden_response()
        cash_flow_obj = CashFlow.objects.select_related('cash').filter(id=int(pk)).first()
        if not cash_flow_obj:
            return _error_response('El movimiento no existe.', HTTPStatus.NOT_FOUND)
        if not _cash_flow_can_manage(cash_flow_obj):
            return _error_response(
                'Este movimiento no se puede editar. Solo se modifican entradas y salidas manuales.'
            )
        cash_id = cash_flow_obj.cash_id
        if cash_flow_obj.transaction_date:
            formatdate = cash_flow_obj.transaction_date.strftime('%Y-%m-%d')
        edit_total = format(cash_flow_obj.total.quantize(decimal.Decimal('0.01')), 'f')

    if not cash_id:
        return _error_response('Seleccione una caja.')

    user_obj = User.objects.get(pk=request.user.id)
    subsidiary_obj = get_subsidiary_by_user(user_obj)
    user_subsidiary_set = UserSubsidiary.objects.filter(
        subsidiary=subsidiary_obj, rol__in=['A', 'O'], user__is_active=True
    )
    cash_obj = Cash.objects.get(id=int(cash_id))
    extra_user = None
    if cash_flow_obj and cash_flow_obj.user_id:
        if not user_subsidiary_set.filter(user_id=cash_flow_obj.user_id).exists():
            extra_user = cash_flow_obj.user
    tpl = loader.get_template('accounting/expense_modal_form.html')
    context = {
        'cash_obj': cash_obj,
        'cash_flow_obj': cash_flow_obj,
        'is_edit': bool(cash_flow_obj),
        'edit_total': edit_total,
        'extra_user': extra_user,
        'formatdate': formatdate,
        'subsidiary_obj': subsidiary_obj,
        'user_subsidiary_set': user_subsidiary_set,
        'cash_set': Cash.objects.filter(
            subsidiary=subsidiary_obj,
            is_bank=False,
        ),
        'choices_payment_methods': CashFlow.PAYMENT_METHOD_CHOICES,
    }
    return JsonResponse({
        'success': True,
        'grid': tpl.render(context, request),
    }, status=HTTPStatus.OK)


def new_expense(request):
    if request.method == 'POST':
        _cash = request.POST.get('cash')
        _user = request.POST.get('user')
        _operation_date = request.POST.get('operation_date')
        _description = request.POST.get('description')
        _total = request.POST.get('total', '')
        _movement_type = (request.POST.get('movement_type') or 'S').upper()
        _payment_method = (request.POST.get('payment_method') or '').strip().upper()
        if _movement_type not in ('E', 'S'):
            data = {'error': 'Tipo de movimiento no válido. Use Entrada o Salida.'}
            response = JsonResponse(data)
            response.status_code = HTTPStatus.BAD_REQUEST
            return response
        payment_method_codes = {code for code, _ in CashFlow.PAYMENT_METHOD_CHOICES}
        if _payment_method not in payment_method_codes:
            data = {'error': 'Seleccione un tipo de pago válido.'}
            response = JsonResponse(data)
            response.status_code = HTTPStatus.BAD_REQUEST
            return response
        try:
            amount = decimal.Decimal(str(_total or '0').strip().replace(',', ''))
        except decimal.InvalidOperation:
            data = {'error': 'El monto ingresado no es válido.'}
            response = JsonResponse(data)
            response.status_code = HTTPStatus.BAD_REQUEST
            return response
        if amount <= 0:
            data = {'error': 'El monto debe ser mayor a cero.'}
            response = JsonResponse(data)
            response.status_code = HTTPStatus.BAD_REQUEST
            return response
        cash_obj = Cash.objects.get(id=int(_cash))
        user_obj = User.objects.get(id=_user)
        cash_flow_obj = CashFlow(
            transaction_date=_operation_date,
            cash=cash_obj,
            description=(_description or '').upper(),
            total=amount,
            subtotal=decimal.Decimal('0'),
            igv=decimal.Decimal('0'),
            operation_type='0',
            document_type_attached='O',
            user=user_obj,
            type=_movement_type,
            payment_method=_payment_method,
        )
        cash_flow_obj.save()
        cash_grid = _render_cash_grid(request, _cash, _operation_date, '1', None)
        label = 'Entrada' if _movement_type == 'E' else 'Salida'
        return JsonResponse({
            'message': f'{label} registrada con éxito.',
            'grid': cash_grid,
        }, status=HTTPStatus.OK)
    return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def _parse_cash_flow_form(request):
    _cash = request.POST.get('cash')
    _user = request.POST.get('user')
    _operation_date = request.POST.get('operation_date')
    _description = request.POST.get('description')
    _total = request.POST.get('total', '')
    _movement_type = (request.POST.get('movement_type') or 'S').upper()
    _payment_method = (request.POST.get('payment_method') or '').strip().upper()
    if _movement_type not in MANAGEABLE_CASH_FLOW_TYPES:
        return None, _error_response('Tipo de movimiento no válido. Use Entrada o Salida.')
    payment_method_codes = {code for code, _ in CashFlow.PAYMENT_METHOD_CHOICES}
    if _payment_method not in payment_method_codes:
        return None, _error_response('Seleccione un tipo de pago válido.')
    try:
        amount = decimal.Decimal(str(_total or '0').strip().replace(',', ''))
    except decimal.InvalidOperation:
        return None, _error_response('El monto ingresado no es válido.')
    if amount <= 0:
        return None, _error_response('El monto debe ser mayor a cero.')
    cash_obj = Cash.objects.get(id=int(_cash))
    user_obj = User.objects.get(id=_user)
    return {
        'cash_obj': cash_obj,
        'user_obj': user_obj,
        'operation_date': parse_date(_operation_date),
        'description': (_description or '').upper(),
        'amount': amount,
        'movement_type': _movement_type,
        'payment_method': _payment_method,
    }, None


def update_cash_flow(request):
    if request.method != 'POST':
        return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)
    if not user_is_administrator(request.user):
        return _admin_forbidden_response()
    pk = request.POST.get('cash_flow_id') or request.POST.get('pk')
    if not pk:
        return _error_response('No se indicó el movimiento a editar.')
    cash_flow_obj = CashFlow.objects.select_related('cash').filter(id=int(pk)).first()
    if not cash_flow_obj:
        return _error_response('El movimiento no existe.', HTTPStatus.NOT_FOUND)
    if not _cash_flow_can_manage(cash_flow_obj):
        return _error_response(
            'Este movimiento no se puede editar. Solo se modifican entradas y salidas manuales.'
        )
    parsed, error = _parse_cash_flow_form(request)
    if error:
        return error
    old_cash = cash_flow_obj.cash
    old_date = cash_flow_obj.transaction_date
    cash_flow_obj.transaction_date = parsed['operation_date']
    cash_flow_obj.cash = parsed['cash_obj']
    cash_flow_obj.description = parsed['description']
    cash_flow_obj.total = parsed['amount']
    cash_flow_obj.user = parsed['user_obj']
    cash_flow_obj.type = parsed['movement_type']
    cash_flow_obj.payment_method = parsed['payment_method']
    cash_flow_obj.save()
    _sync_day_closing(old_cash, old_date)
    if (
        not old_cash
        or old_cash.id != parsed['cash_obj'].id
        or old_date != parsed['operation_date']
    ):
        _sync_day_closing(parsed['cash_obj'], parsed['operation_date'])
    cash_grid = _render_cash_grid(
        request, parsed['cash_obj'].id, parsed['operation_date'], '1', None
    )
    label = 'Entrada' if parsed['movement_type'] == 'E' else 'Salida'
    return JsonResponse({
        'message': f'{label} actualizada con éxito.',
        'grid': cash_grid,
    }, status=HTTPStatus.OK)


def delete_cash_flow(request):
    if request.method != 'POST':
        return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)
    if not user_is_administrator(request.user):
        return _admin_forbidden_response()
    pk = request.POST.get('pk')
    if not pk:
        return _error_response('No se indicó el movimiento a eliminar.')
    cash_flow_obj = CashFlow.objects.select_related('cash').filter(id=int(pk)).first()
    if not cash_flow_obj:
        return _error_response('El movimiento no existe.', HTTPStatus.NOT_FOUND)
    if not _cash_flow_can_manage(cash_flow_obj):
        return _error_response(
            'Este movimiento no se puede eliminar. Solo se borran entradas y salidas manuales.'
        )
    cash_id = cash_flow_obj.cash_id
    transaction_date = cash_flow_obj.transaction_date
    cash_obj = cash_flow_obj.cash
    cash_flow_obj.delete()
    _sync_day_closing(cash_obj, transaction_date)
    user_type = request.POST.get('user', '1')
    cash_grid = _render_cash_grid(
        request, cash_id, transaction_date, user_type, request.user
    )
    return JsonResponse({
        'message': 'Movimiento eliminado con éxito.',
        'grid': cash_grid,
    }, status=HTTPStatus.OK)


CASH_REPORT_MAX_DAYS = 366
CASH_REPORT_MAX_ROWS = 8000
CASH_REPORT_EXCLUDED_TYPES = ('A', 'C')
CASH_REPORT_INFLOW_TYPES = ('E', 'D')
CASH_REPORT_OUTFLOW_TYPES = ('S', 'R')


def _money(value):
    if value is None:
        return Decimal('0.00')
    return Decimal(value)


def _movement_user_label(user):
    if not user:
        return '—'
    workers = list(user.worker_set.all())
    if workers:
        employee = getattr(workers[-1], 'employee', None)
        full_name = getattr(employee, 'full_name', None)
        if full_name:
            return full_name.strip().upper()
    full_name = (user.get_full_name() or '').strip()
    return (full_name or user.username).upper()


def _movement_reference(flow):
    order = flow.order
    if not order:
        return '—'
    if getattr(order, 'type_order', None) == 'P':
        client = getattr(order, 'client', None)
        names = getattr(client, 'names', None)
        return names or '—'
    serial = (order.serial or '').strip()
    number = str(order.correlative_sale or 0).zfill(6)
    if serial:
        return f'{serial}-{number}'
    return number


def _cash_report_forbidden(request):
    message = 'Solo los administradores pueden consultar el reporte de movimientos de caja.'
    if request.method == 'POST':
        response = JsonResponse({'error': message})
        response.status_code = HTTPStatus.FORBIDDEN
        return response
    return HttpResponseForbidden(message)


def _cash_report_filters(request):
    subsidiaries = Subsidiary.objects.filter(is_enabled=True).order_by('name')
    cash_set = Cash.objects.filter(
        is_bank=False,
        subsidiary__is_enabled=True,
    ).select_related('subsidiary').order_by('subsidiary__name', 'name')
    current = get_subsidiary_by_user(request.user)
    today = datetime.now().date()
    return {
        'subsidiaries': subsidiaries,
        'cash_set': cash_set,
        'selected_subsidiary': current.id if current else '',
        'date_start': today.replace(day=1).strftime('%Y-%m-%d'),
        'date_end': today.strftime('%Y-%m-%d'),
        'movement_types': [
            choice for choice in CashFlow.TYPE_CHOICES
            if choice[0] not in CASH_REPORT_EXCLUDED_TYPES
        ],
        'payment_methods': CashFlow.PAYMENT_METHOD_CHOICES,
    }


def _cash_service_label(flow):
    order = getattr(flow, 'order', None)
    order_type = getattr(order, 'type_order', None) if order else None
    if order_type == 'P':
        return 'Pasajes'
    if order_type == 'E':
        return 'Encomiendas'
    cash = getattr(flow, 'cash', None)
    cash_type = getattr(cash, 'cash_type', None)
    if cash_type == 'B':
        return 'Pasajes'
    if cash_type == 'E':
        return 'Encomiendas'
    return 'Otros movimientos'


def _cash_payment_label(flow):
    code = (flow.payment_method or '').strip()
    if not code:
        return 'Sin especificar'
    return dict(CashFlow.PAYMENT_METHOD_CHOICES).get(code, code)


def _new_group_bucket(label, key):
    return {
        'label': label,
        'key': key,
        'items': [],
        'count': 0,
        'entries': Decimal('0.00'),
        'exits': Decimal('0.00'),
        'net': Decimal('0.00'),
        'payment_rows': [],
    }


def _add_to_bucket(bucket, flow, amount):
    bucket['items'].append(flow)
    bucket['count'] += 1
    if flow.flow_direction == 'in':
        bucket['entries'] += amount
    elif flow.flow_direction == 'out':
        bucket['exits'] += amount
    bucket['net'] = bucket['entries'] - bucket['exits']


def _payment_rows_for_bucket(bucket):
    rows = {}
    for flow in bucket['items']:
        label = _cash_payment_label(flow)
        row = rows.setdefault(label, {
            'label': label,
            'count': 0,
            'entries': Decimal('0.00'),
            'exits': Decimal('0.00'),
            'net': Decimal('0.00'),
        })
        amount = _money(flow.total)
        row['count'] += 1
        if flow.flow_direction == 'in':
            row['entries'] += amount
        elif flow.flow_direction == 'out':
            row['exits'] += amount
        row['net'] = row['entries'] - row['exits']
    # stable order: common payment methods first, then others
    order = ['EFECTIVO', 'YAPE', 'TARJETA', 'TRANSFERENCIA', 'Sin especificar']
    def sort_key(item):
        label = item['label']
        return (order.index(label) if label in order else len(order), label)
    return [r for r in sorted(rows.values(), key=sort_key) if r['count'] > 0 and (r['entries'] > 0 or r['exits'] > 0 or r['net'] != 0)]


def _render_cash_movements_report(request, flows, totals, period):
    for flow in flows:
        flow.user_label = _movement_user_label(flow.user)
        flow.reference_label = _movement_reference(flow)
        if flow.type in CASH_REPORT_OUTFLOW_TYPES:
            flow.flow_direction = 'out'
        elif flow.type in CASH_REPORT_INFLOW_TYPES:
            flow.flow_direction = 'in'
        else:
            flow.flow_direction = 'other'
        flow.service_label = _cash_service_label(flow)
        flow.payment_label = _cash_payment_label(flow)
        flow.cash_group_id = flow.cash_id or 0
        flow.cash_group_name = flow.cash.name if flow.cash else 'Sin caja'
        flow.cash_group_subsidiary = (
            flow.cash.subsidiary.name if flow.cash and flow.cash.subsidiary else 'Sin sede'
        )

    cash_groups = []
    cash_groups_map = {}
    for flow in flows:
        key = flow.cash_group_id
        group = cash_groups_map.get(key)
        if group is None:
            group = {
                'cash_id': key,
                'cash_name': flow.cash_group_name,
                'subsidiary_name': flow.cash_group_subsidiary,
                'items': [],
                'count': 0,
                'entries': Decimal('0.00'),
                'exits': Decimal('0.00'),
                'net': Decimal('0.00'),
                'service_groups': [],
                'service_map': {},
                'payment_rows': [],
            }
            cash_groups_map[key] = group
            cash_groups.append(group)

        amount = _money(flow.total)
        group['items'].append(flow)
        group['count'] += 1
        if flow.flow_direction == 'in':
            group['entries'] += amount
        elif flow.flow_direction == 'out':
            group['exits'] += amount
        group['net'] = group['entries'] - group['exits']

        service_key = flow.service_label
        service = group['service_map'].get(service_key)
        if service is None:
            service = _new_group_bucket(service_key, service_key)
            group['service_map'][service_key] = service
            group['service_groups'].append(service)
        _add_to_bucket(service, flow, amount)

    # finalize payment summaries and service ordering
    service_order = ['Encomiendas', 'Pasajes', 'Otros movimientos']
    for group in cash_groups:
        group['payment_rows'] = _payment_rows_for_bucket(group)
        group['service_groups'].sort(key=lambda s: (service_order.index(s['label']) if s['label'] in service_order else len(service_order), s['label']))
        for service in group['service_groups']:
            service['payment_rows'] = _payment_rows_for_bucket(service)

    tpl = loader.get_template('accounting/cash_movements_report_grid.html')
    entries = _money(totals.get('entries'))
    exits = _money(totals.get('exits'))
    return tpl.render({
        'cash_flow_set': flows,
        'cash_groups': cash_groups,
        'movement_count': totals.get('movement_count') or 0,
        'entry_count': totals.get('entry_count') or 0,
        'exit_count': totals.get('exit_count') or 0,
        'entries_total': entries,
        'exits_total': exits,
        'net_total': entries - exits,
        'net_abs': abs(entries - exits),
        'period_label': period['label'],
        'scope_label': period['scope'],
        'excel_filename': period['filename'],
        'generated_at': datetime.now().strftime('%d/%m/%Y %H:%M'),
        'generated_by': request.user.get_full_name() or request.user.username,
    }, request)


def cash_movements_report(request):
    if not user_is_administrator(request.user):
        return _cash_report_forbidden(request)

    if request.method == 'GET':
        return render(request, 'accounting/cash_movements_report.html', _cash_report_filters(request))

    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    start_raw = (request.POST.get('start-date') or '').strip()
    end_raw = (request.POST.get('end-date') or '').strip()
    try:
        start_date = parse_date(start_raw)
        end_date = parse_date(end_raw)
    except (TypeError, ValueError):
        return _error_response('Seleccione un rango de fechas válido.')

    if start_date > end_date:
        return _error_response('La fecha inicial no puede ser posterior a la fecha final.')
    if (end_date - start_date).days > CASH_REPORT_MAX_DAYS:
        return _error_response('El rango no puede superar 366 días.')

    subsidiary_raw = (request.POST.get('subsidiary') or '').strip()
    cash_raw = (request.POST.get('cash') or '').strip()
    movement_type = (request.POST.get('movement_type') or '').strip()
    payment_method = (request.POST.get('payment_method') or '').strip()

    allowed_types = {code for code, _label in CashFlow.TYPE_CHOICES}
    allowed_payments = {code for code, _label in CashFlow.PAYMENT_METHOD_CHOICES}
    if movement_type in CASH_REPORT_EXCLUDED_TYPES:
        return _error_response('Este reporte solo incluye movimientos. No muestra aperturas ni cierres.')
    if movement_type and movement_type not in allowed_types:
        return _error_response('El tipo de movimiento no es válido.')
    if payment_method and payment_method not in allowed_payments:
        return _error_response('El tipo de pago no es válido.')

    scope_parts = []
    qs = CashFlow.objects.filter(
        transaction_date__range=(start_date, end_date),
        cash__is_bank=False,
        cash__subsidiary__is_enabled=True,
    ).exclude(type__in=CASH_REPORT_EXCLUDED_TYPES)

    if subsidiary_raw:
        try:
            subsidiary_id = int(subsidiary_raw)
        except (TypeError, ValueError):
            return _error_response('La sede seleccionada no es válida.')
        subsidiary = Subsidiary.objects.filter(id=subsidiary_id, is_enabled=True).first()
        if not subsidiary:
            return _error_response('La sede seleccionada no está disponible.')
        qs = qs.filter(cash__subsidiary_id=subsidiary.id)
        scope_parts.append(subsidiary.name)
    else:
        scope_parts.append('Todas las sedes')

    if cash_raw:
        try:
            cash_id = int(cash_raw)
        except (TypeError, ValueError):
            return _error_response('La caja seleccionada no es válida.')
        cash_obj = Cash.objects.filter(
            id=cash_id, is_bank=False, subsidiary__is_enabled=True,
        ).select_related('subsidiary').first()
        if not cash_obj:
            return _error_response('La caja seleccionada no está disponible.')
        if subsidiary_raw and cash_obj.subsidiary_id != int(subsidiary_raw):
            return _error_response('La caja no pertenece a la sede seleccionada.')
        qs = qs.filter(cash_id=cash_obj.id)
        scope_parts.append(cash_obj.name)
    else:
        scope_parts.append('Todas las cajas')

    if movement_type:
        qs = qs.filter(type=movement_type)
        scope_parts.append(dict(CashFlow.TYPE_CHOICES).get(movement_type, movement_type))
    if payment_method:
        qs = qs.filter(payment_method=payment_method)
        scope_parts.append(dict(CashFlow.PAYMENT_METHOD_CHOICES).get(payment_method, payment_method))

    totals = qs.aggregate(
        entries=Sum('total', filter=Q(type__in=CASH_REPORT_INFLOW_TYPES)),
        exits=Sum('total', filter=Q(type__in=CASH_REPORT_OUTFLOW_TYPES)),
        entry_count=Count('id', filter=Q(type__in=CASH_REPORT_INFLOW_TYPES)),
        exit_count=Count('id', filter=Q(type__in=CASH_REPORT_OUTFLOW_TYPES)),
        movement_count=Count('id'),
    )
    movement_count = totals.get('movement_count') or 0
    period = {
        'label': f'{start_date.strftime("%d/%m/%Y")} — {end_date.strftime("%d/%m/%Y")}',
        'scope': ' · '.join(scope_parts),
        'filename': f'movimientos_caja_{start_date.strftime("%Y%m%d")}_{end_date.strftime("%Y%m%d")}',
    }

    if movement_count > CASH_REPORT_MAX_ROWS:
        return _error_response(
            'El rango devuelve demasiados movimientos. Acote las fechas, la sede o la caja.'
        )

    flows = []
    if movement_count:
        flows = list(
            qs.select_related('cash', 'cash__subsidiary', 'order', 'order__client', 'user')
            .prefetch_related('user__worker_set__employee')
            .order_by('cash__subsidiary__name', 'cash__name', 'transaction_date', 'id')
        )

    grid = _render_cash_movements_report(request, flows, totals, period)
    payload = {'grid': grid}
    if movement_count == 0:
        payload['info'] = f'No hay movimientos de caja del {period["label"]}.'
    return JsonResponse(payload, status=HTTPStatus.OK)
