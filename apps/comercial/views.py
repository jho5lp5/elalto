import decimal
import json
import random
import string
from datetime import date, datetime, time, timedelta
from http import HTTPStatus

from django.contrib.auth.models import User
from django.core import serializers
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Prefetch, Q, Sum
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, render, redirect
from django.template import loader
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import View, TemplateView, UpdateView, CreateView

from apps.accounting.cash_utils import get_open_cash_for_subsidiary
from apps.accounting.views import Cash, CashFlow, save_cash_flow
from apps.comercial.guide_helpers import get_serial_service, get_correlative_service
from apps.comercial.money import unit_price_from_amount
from apps.comercial.service_helpers import (
    get_service_destiny_label,
    filter_report_orders,
    prefetch_orders_for_report,
    report_filter_url_value,
    save_service_for_order,
)
from apps.comercial.serial_helpers import (
    get_serial_manifest,
    get_serial_manifest_and_commodity,
    get_serial_subsidiary_company,
)
from apps.comercial.view_correlative import (
    get_correlative_commodity,
    get_correlative_manifest,
    update_correlative_commodity,
    update_correlative_manifest_passenger,
    update_correlative_service_order,
)
from apps.sales.api_FACT import (
    _client_address_info,
    _client_document_info,
    _driver_from_employee_name,
    _route_point,
    annul_invoice,
    get_sale_by_id,
    send_bill_commodity_fact,
    send_guide_transportation_fact,
    send_receipt_commodity_fact,
)
from apps.sales.models import (
    DeliveryDestination,
    GUIDE_TYPE_CHOICES,
    Order,
    OrderAction,
    OrderAddressee,
    OrderBill,
    OrderCommodity,
    OrderDetail,
    PAYMENT_METHOD_CHOICES,
    SERVICE_TYPE_CHOICES,
    TYPE_COMMODITY_CHOICES,
    Unit,
    WAY_TO_PAY_CHOICES,
)
from apps.sales.views import Client, ClientAddress, ClientType, Manifest
from apps.sales.views_SUNAT import (
    query_api_facturacioncloud,
    query_apis_net_dni_ruc,
)
from apps.users.models import (
    DocumentType,
    Employee,
    Nationality,
    Subsidiary,
    SubsidiarySerial,
    UserSubsidiary,
)
from apps.users.document_types import document_type_ids, sunat_document_code, ui_document_code
from apps.users.subsidiary_serial_helpers import get_serial
from apps.users.roles import user_is_administrator
from apps.users.views import CompanyUser, get_subsidiary_by_user
from .forms import FormDriver, FormProgramming, FormTruck
from .guide_assignment import (
    ASSIGNABLE_PROGRAMMING_TYPES,
    assign_order_to_programming,
    create_cargo_manifest_for_programming,
    route_final_destination,
    unique_destination_labels,
    unassign_order_from_programming,
)
from .models import (
    CargoManifest,
    CarrierRemissionGuide,
    Driver,
    Owner,
    Programming,
    Route,
    Truck,
    TruckBrand,
    TruckModel,
)

class Index(TemplateView):
    # template_name = 'dashboard.html'
    # template_name = 'vetstore/home.html'
    template_name = 'dashboard.html'


# ---------------------------------------Truck-----------------------------------
class TruckList(View):
    model = Truck
    form_class = FormTruck
    template_name = 'comercial/truck_list.html'

    def get_queryset(self):
        return self.model.objects.select_related(
            'subsidiary', 'driver', 'truck_model', 'truck_model__truck_brand',
        )

    def get_context_data(self, **kwargs):
        user_obj = self.request.user
        company = user_obj.companyuser.company_rotation
        context = {
            'trucks': self.get_queryset(),
            'form': self.form_class,
            'employee_set': Employee.objects.all(),
            'subsidiary_set': Subsidiary.objects.all(),
            'company': company,
        }
        return context

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, self.get_context_data())


class TruckCreate(CreateView):
    model = Truck
    form_class = FormTruck

    def get(self, request, *args, **kwargs):
        return redirect('comercial:truck_list')


def get_company_owner(company):
    owner, _ = Owner.objects.get_or_create(
        ruc=company.ruc,
        defaults={
            'name': company.business_name,
            'address': company.address or '',
        },
    )
    if owner.name != company.business_name:
        owner.name = company.business_name
        owner.save(update_fields=['name'])
    return owner


def get_truck_form(request):
    if request.method != 'GET':
        return JsonResponse({'error': True, 'message': 'Método no permitido.'}, status=405)

    pk = request.GET.get('pk', '')
    user_obj = User.objects.get(pk=request.user.id)
    company = user_obj.companyuser.company_rotation
    default_owner = get_company_owner(company)

    truck_obj = None
    if pk:
        truck_obj = Truck.objects.get(pk=int(pk))
        form = FormTruck(instance=truck_obj)
    else:
        form = FormTruck(initial={'owner': default_owner.pk, 'is_active': True})

    tpl = loader.get_template('comercial/truck_modal_form.html')
    context = {
        'form': form,
        'brands': TruckBrand.objects.all(),
        'models': TruckModel.objects.all(),
        'company': company,
        'default_owner': default_owner,
        'truck_obj': truck_obj,
        'truck_id': pk,
    }
    return JsonResponse({'success': True, 'grid': tpl.render(context, request)})


@csrf_exempt
def save_truck(request):
    if request.method != 'POST':
        return JsonResponse({'error': True, 'message': 'Método no permitido.'}, status=405)

    user_obj = User.objects.get(pk=request.user.id)
    default_owner = get_company_owner(user_obj.companyuser.company_rotation)
    pk = request.POST.get('truck_id', '')

    post_data = request.POST.copy()
    post_data['owner'] = str(default_owner.pk)

    truck_obj = None
    if pk:
        truck_obj = Truck.objects.get(pk=int(pk))

    form = FormTruck(post_data, instance=truck_obj)
    if not form.is_valid():
        errors = '; '.join(
            f'{field}: {", ".join(msg_list)}' for field, msg_list in form.errors.items()
        )
        return JsonResponse({'error': True, 'message': errors or 'Datos inválidos.'}, status=400)

    truck = form.save()
    truck_model_id = request.POST.get('truck_model')
    if truck_model_id:
        truck.truck_model_id = int(truck_model_id)
        truck.save(update_fields=['truck_model'])

    return JsonResponse({
        'success': True,
        'message': 'Unidad guardada correctamente.',
    })


class TruckUpdate(UpdateView):
    model = Truck
    form_class = FormTruck

    def get(self, request, *args, **kwargs):
        return redirect('comercial:truck_list')


# ---------------------------------------Driver-----------------------------------


class DriverList(View):
    model = Driver
    form_class = FormDriver
    template_name = 'comercial/driver_list.html'

    def get(self, request, *args, **kwargs):
        drivers = self.model.objects.all()
        return render(request, self.template_name, {
            'drivers': drivers,
            'form': self.form_class,
            'drivers_active_count': drivers.filter(is_active=True).count(),
            'drivers_total_count': drivers.count(),
        })


def get_driver_form(request):
    if request.method != 'GET':
        return JsonResponse({'error': True, 'message': 'Método no permitido.'}, status=405)

    pk = request.GET.get('pk', '')
    driver_obj = None
    if pk:
        driver_obj = Driver.objects.get(pk=int(pk))
        form = FormDriver(instance=driver_obj)
    else:
        form = FormDriver(initial={'is_active': True, 'license_type': 'A3b'})

    tpl = loader.get_template('comercial/driver_modal_form.html')
    context = {
        'form': form,
        'driver_obj': driver_obj,
        'driver_id': pk,
    }
    return JsonResponse({'success': True, 'grid': tpl.render(context, request)})


@csrf_exempt
def save_driver(request):
    if request.method != 'POST':
        return JsonResponse({'error': True, 'message': 'Método no permitido.'}, status=405)

    pk = request.POST.get('driver_id', '')
    driver_obj = None
    if pk:
        driver_obj = Driver.objects.get(pk=int(pk))

    form = FormDriver(request.POST, instance=driver_obj)
    if not form.is_valid():
        errors = '; '.join(
            f'{field}: {", ".join(msg_list)}' for field, msg_list in form.errors.items()
        )
        return JsonResponse({'error': True, 'message': errors or 'Datos inválidos.'}, status=400)

    form.save()
    return JsonResponse({
        'success': True,
        'message': 'Conductor guardado correctamente.',
    })


# ----------------------------------------Programming-------------------------------


class ProgrammingCreate(CreateView):
    model = Programming
    form_class = FormProgramming
    template_name = 'comercial/programming_list.html'
    success_url = reverse_lazy('comercial:programming_list')


class ProgrammingList(View):
    model = Programming
    form_class = FormProgramming
    template_name = 'comercial/programming_module.html'

    def get_context_data(self, **kwargs):
        user_id = self.request.user.id
        user_obj = User.objects.get(pk=int(user_id))
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        company_rotation_obj = user_obj.companyuser.company_rotation
        company_obj = company_rotation_obj
        serial_manifest = get_serial(subsidiary_obj, company_rotation_obj, 'P', 'T')
        correlative_manifest = get_correlative_manifest(
            subsidiary_obj=subsidiary_obj, company_rotation_obj=company_rotation_obj
        ) or ''

        my_date = datetime.now()
        formatdate = my_date.strftime("%Y-%m-%d")
        context = {
            'drivers': Driver.objects.filter(is_active=True),
            'trucks': Truck.objects.filter(
                is_active=True,
                owner__ruc=company_obj.ruc
            ),
            'choices_status': Programming.STATUS_CHOICES,
            'service_types': Programming.SERVICE_TYPE_CHOICES,
            'current_date': formatdate,
            'formatdate': formatdate,
            'subsidiary_origin': subsidiary_obj,
            'subsidiary_set': Subsidiary.objects.filter(is_enabled=True),
            'programmings': None,
            'show_edit': True,
            'show_plan': False,
            'show_lp': False,
            'serial': serial_manifest,
            'correlative': correlative_manifest,
        }
        rows, stats, grand = _decorate_programmings(get_programmings(
            need_rendering=False,
            subsidiary_obj=subsidiary_obj,
            company_obj=company_obj,
            show_edit=False, show_plan=False, show_lp=False,
        ).filter(service_type='V'))
        context['programmings'] = rows
        context['user_stats'] = stats
        context['grand_total'] = grand
        context['programming_users'] = _programming_user_choices(subsidiary_obj)
        return context

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, self.get_context_data())


def _parse_truck_exit(departure_date, truck_exit_time):
    """Combina fecha de salida + hora (HH:MM) en un datetime para truck_exit."""
    time_str = (truck_exit_time or '').strip()
    if not time_str:
        return None
    date_str = (departure_date or '').strip() or datetime.now().strftime('%Y-%m-%d')
    for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S'):
        try:
            moment = datetime.strptime(f'{date_str} {time_str}', fmt)
        except ValueError:
            continue
        if timezone.is_naive(moment):
            moment = timezone.make_aware(moment, timezone.get_current_timezone())
        return moment
    return None


def _manifest_default(subsidiary):
    blob = ''
    if subsidiary is not None:
        blob = f'{subsidiary.name or ""} {subsidiary.short_name or ""}'.upper()
    if 'AREQUIPA' in blob:
        return decimal.Decimal('15.00')
    return decimal.Decimal('8.00')


def _posted_money(value, fallback):
    try:
        amount = decimal.Decimal(str(value)).quantize(decimal.Decimal('0.01'))
    except (decimal.InvalidOperation, ValueError, TypeError):
        return fallback
    if amount < 0:
        return fallback
    return amount


@csrf_exempt
def new_programming(request):
    if request.method == 'POST':

        truck = request.POST.get('truck', '')
        departure_date = request.POST.get('departure_date')
        arrival_date = request.POST.get('arrival_date') or None
        subsidiary_origin = request.POST.get('origin', '')
        status = request.POST.get('status', 'P')
        service_type = request.POST.get('service_type', 'E')
        truck_exit_time = request.POST.get('truck_exit', '')
        observation = (request.POST.get('observation', '') or '').strip() or None

        user_id = request.user.id
        user_obj = User.objects.get(pk=int(user_id))
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        company_obj = user_obj.companyuser.company_rotation

        pilot = request.POST.get('pilot', '')
        copilot = request.POST.get('copilot', '')

        serial = request.POST.get('serial', '')
        correlative = request.POST.get('correlative', '')
        price = request.POST.get('price', '0.00')
        subsidiary_origin_obj = Subsidiary.objects.get(id=subsidiary_origin)

        if not pilot or not truck:
            return JsonResponse({'error': True, 'message': 'Seleccione vehículo y conductor.'})

        try:
            pilot_obj = Driver.objects.get(pk=int(pilot), is_active=True)
        except (Driver.DoesNotExist, ValueError, TypeError):
            return JsonResponse({'error': True, 'message': 'Conductor no válido.'})

        truck_obj = Truck.objects.get(id=truck)
        copilot_name = ''
        if copilot:
            try:
                copilot_name = Driver.objects.get(pk=int(copilot), is_active=True).full_name
            except (Driver.DoesNotExist, ValueError, TypeError):
                return JsonResponse({'error': True, 'message': 'Copiloto no válido.'})

        data_programming = {
            'departure_date': departure_date,
            'arrival_date': arrival_date,
            'service_type': service_type,
            'truck': truck_obj,
            'subsidiary': subsidiary_origin_obj,
            'status': status,
            'serial': serial,
            'correlative': correlative,
            'company': company_obj,
            'price': price,
            'manifest_amount': _posted_money(
                request.POST.get('manifest_amount'), _manifest_default(subsidiary_origin_obj),
            ) if request.POST.get('manifest_amount') not in (None, '') else _manifest_default(subsidiary_origin_obj),
            'daily_quota': _posted_money(request.POST.get('daily_quota'), decimal.Decimal('30.00'))
            if request.POST.get('daily_quota') not in (None, '') else decimal.Decimal('30.00'),
            'support_pilot': pilot_obj.full_name,
            'support_copilot': copilot_name or None,
            'truck_exit': _parse_truck_exit(departure_date, truck_exit_time),
            'exit_time_manual': bool((truck_exit_time or '').strip()),
            'observation': observation,
            'created_by': user_obj,
        }
        programming_obj = Programming.objects.create(**data_programming)

        # Assign route if provided
        route_id = request.POST.get('route', '')
        if route_id:
            try:
                programming_obj.route = Route.objects.get(pk=int(route_id))
                programming_obj.save(update_fields=['route'])
            except (Route.DoesNotExist, ValueError, TypeError):
                pass

        update_correlative_manifest_passenger(programming_obj=programming_obj)

        return JsonResponse({
            'success': True,
            'message': 'Programación registrada correctamente.',
            'grid': get_programmings(
                need_rendering=True,
                subsidiary_obj=subsidiary_obj,
                company_obj=company_obj,
                show_edit=True, show_plan=False),
            })
    return JsonResponse({'error': True, 'message': 'Error de peticion.'})


def _match_driver_by_stored_name(full_name):
    """Resuelve un Driver a partir del nombre guardado en Programming."""
    if not full_name:
        return None
    name = str(full_name).strip()
    if not name:
        return None
    drivers = Driver.objects.filter(is_active=True)
    name_upper = name.upper()
    for driver in drivers:
        if driver.full_name.upper() == name_upper:
            return driver
    token = name.split()[0]
    if token:
        match = drivers.filter(names__icontains=token).first()
        if match:
            return match
        match = drivers.filter(paternal_last_name__icontains=token).first()
        if match:
            return match
    return None


def _programming_form_context(user_obj, programming_obj=None):
    subsidiary_obj = get_subsidiary_by_user(user_obj)
    company_ruc = user_obj.companyuser.company_rotation.ruc
    company_rotation_obj = user_obj.companyuser.company_rotation
    serial_manifest = get_serial(subsidiary_obj, company_rotation_obj, 'P', 'T')
    correlative_manifest = get_correlative_manifest(
        subsidiary_obj=subsidiary_obj, company_rotation_obj=company_rotation_obj
    ) or ''
    if programming_obj and programming_obj.serial:
        serial_manifest = programming_obj.serial
    if programming_obj and programming_obj.correlative:
        correlative_manifest = programming_obj.correlative
    my_date = datetime.now()
    drivers = Driver.objects.filter(is_active=True).order_by('paternal_last_name', 'names')
    selected_pilot_id = None
    selected_copilot_id = None
    selected_pilot_license = ''
    selected_copilot_license = ''
    if programming_obj and programming_obj.support_pilot:
        pilot_match = _match_driver_by_stored_name(programming_obj.support_pilot)
        if pilot_match:
            selected_pilot_id = pilot_match.id
            selected_pilot_license = pilot_match.license_number
    if programming_obj and programming_obj.support_copilot:
        copilot_match = _match_driver_by_stored_name(programming_obj.support_copilot)
        if copilot_match:
            selected_copilot_id = copilot_match.id
            selected_copilot_license = copilot_match.license_number
    return {
        'programming_obj': programming_obj,
        'selected_pilot_id': selected_pilot_id,
        'selected_copilot_id': selected_copilot_id,
        'selected_pilot_license': selected_pilot_license,
        'selected_copilot_license': selected_copilot_license,
        'drivers': drivers,
        'subsidiary_origin': subsidiary_obj,
        'trucks': Truck.objects.filter(
            is_active=True, owner__ruc=company_ruc,
        ).select_related('driver').order_by('license_plate'),
        'choices_status': Programming.STATUS_CHOICES,
        'service_types': Programming.SERVICE_TYPE_CHOICES,
        'current_date': my_date.strftime('%Y-%m-%d'),
        'manifest_default': _manifest_default(
            programming_obj.subsidiary if programming_obj and programming_obj.subsidiary_id else subsidiary_obj
        ),
        'serial': serial_manifest,
        'correlative': correlative_manifest,
        'available_routes': Route.objects.filter(
            origin=subsidiary_obj, is_active=True
        ).select_related('destination'),
    }


def get_programming_form(request):
    if request.method != 'GET':
        return JsonResponse({'error': True}, status=405)
    pk = request.GET.get('programming', '')
    user_obj = User.objects.get(pk=request.user.id)
    programming_obj = None
    if pk:
        programming_obj = Programming.objects.get(pk=int(pk))
    tpl = loader.get_template('comercial/programming_modal_form.html')
    ctx = _programming_form_context(user_obj, programming_obj)
    ctx['is_edit'] = bool(pk)
    return JsonResponse({'success': True, 'grid': tpl.render(ctx, request)})


def update_programming(request):
    if request.method == 'POST':
        id_programming = request.POST.get('programming', '')
        programming_obj = Programming.objects.get(id=int(id_programming))

        id_subsidiary_origin = request.POST.get('origin', '')
        id_pilot = request.POST.get('pilot', '')
        id_copilot = request.POST.get('copilot', '')
        id_truck = request.POST.get('truck', '')
        departure_date = request.POST.get('departure_date', '')
        arrival_date = request.POST.get('arrival_date', '') or None
        status = request.POST.get('status', '')
        service_type = request.POST.get('service_type', 'E')
        serial = request.POST.get('serial', '')
        correlative = request.POST.get('correlative', '')
        price = request.POST.get('price', '0.00')
        truck_exit_time = request.POST.get('truck_exit', '')
        observation = (request.POST.get('observation', '') or '').strip() or None

        if id_pilot:
            try:
                pilot_obj = Driver.objects.get(pk=int(id_pilot))
                programming_obj.support_pilot = pilot_obj.full_name
            except (Driver.DoesNotExist, ValueError, TypeError):
                return JsonResponse({'error': True, 'message': 'Conductor no válido.'})

        if id_copilot:
            try:
                programming_obj.support_copilot = Driver.objects.get(pk=int(id_copilot)).full_name
            except (Driver.DoesNotExist, ValueError, TypeError):
                return JsonResponse({'error': True, 'message': 'Copiloto no válido.'})
        else:
            programming_obj.support_copilot = None

        if len(id_truck) > 0:
            truck_obj = Truck.objects.get(id=int(id_truck))
            programming_obj.truck = truck_obj

        if len(id_subsidiary_origin) > 0:
            programming_obj.subsidiary = Subsidiary.objects.get(pk=int(id_subsidiary_origin))

        programming_obj.status = status
        programming_obj.service_type = service_type
        programming_obj.departure_date = departure_date
        programming_obj.arrival_date = arrival_date
        programming_obj.serial = serial
        programming_obj.correlative = correlative
        programming_obj.price = price
        if request.POST.get('manifest_amount') not in (None, ''):
            programming_obj.manifest_amount = _posted_money(
                request.POST.get('manifest_amount'), programming_obj.manifest_amount,
            )
        if request.POST.get('daily_quota') not in (None, ''):
            programming_obj.daily_quota = _posted_money(
                request.POST.get('daily_quota'), programming_obj.daily_quota or decimal.Decimal('30.00'),
            )
        programming_obj.truck_exit = _parse_truck_exit(departure_date, truck_exit_time)
        programming_obj.exit_time_manual = programming_obj.truck_exit is not None
        programming_obj.observation = observation
        route_id_upd = request.POST.get('route', '')
        if route_id_upd:
            try:
                programming_obj.route = Route.objects.get(pk=int(route_id_upd))
            except (Route.DoesNotExist, ValueError, TypeError):
                pass
        else:
            programming_obj.route = None
        programming_obj.save()

        user_id = request.user.id
        user_obj = User.objects.get(pk=int(user_id))
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        company_obj = user_obj.companyuser.company_rotation
        return JsonResponse({
            'success': True,
            'message': 'La Programacion se guardo correctamente.',
            'grid': get_programmings(
                need_rendering=True,
                subsidiary_obj=subsidiary_obj,
                company_obj=company_obj,
                show_edit=True,
                show_plan=False),
        })
    return JsonResponse({'error': True, 'message': 'Error de peticion.'})


def _employee_names(user_ids):
    from apps.users.models import Worker
    names = {}
    if not user_ids:
        return names
    workers = Worker.objects.filter(user_id__in=user_ids).select_related('employee')
    for worker in workers:
        label = (worker.employee.full_name or '').strip()
        if label and worker.user_id not in names:
            names[worker.user_id] = label
    return names


def _user_label(user, employee_names=None):
    if user is None:
        return 'Sin usuario'
    if employee_names and user.pk in employee_names:
        return employee_names[user.pk]
    if employee_names is None:
        found = _employee_names([user.pk]).get(user.pk)
        if found:
            return found
    full = (user.get_full_name() or '').strip()
    return full or user.username or 'Sin usuario'


def _money(value):
    amount = value if isinstance(value, decimal.Decimal) else decimal.Decimal(str(value or '0'))
    return amount.quantize(decimal.Decimal('0.01'))


def _programming_user_choices(subsidiary_obj):
    ids = set()
    if subsidiary_obj is not None:
        ids.update(UserSubsidiary.objects.filter(
            subsidiary=subsidiary_obj, user__is_active=True,
        ).values_list('user_id', flat=True))
        ids.update(Programming.objects.filter(
            subsidiary=subsidiary_obj, created_by__isnull=False,
        ).values_list('created_by_id', flat=True))
    users = list(User.objects.filter(pk__in=ids).order_by('first_name', 'last_name', 'username'))
    employee_names = _employee_names([user.pk for user in users])
    return [{'id': user.pk, 'name': _user_label(user, employee_names)} for user in users]


def _decorate_programmings(programmings):
    from .models import PassengerTicket, ProgrammingDriverCharge

    rows = list(programmings.select_related('truck', 'subsidiary', 'created_by'))
    ids = [row.pk for row in rows]
    ticket_totals = {}
    retention_totals = {}
    if ids:
        ticket_totals = {
            item['programming_id']: item['total'] or decimal.Decimal('0')
            for item in PassengerTicket.objects.filter(programming_id__in=ids, status='E')
            .order_by().values('programming_id').annotate(total=Sum('price'))
        }
        retention_totals = {
            item['programming_id']: item['total'] or decimal.Decimal('0')
            for item in ProgrammingDriverCharge.objects.filter(
                programming_id__in=ids, amount__gt=0,
            ).exclude(code__in=['P', 'S']).order_by().values('programming_id').annotate(total=Sum('amount'))
        }
    employee_names = _employee_names([row.created_by_id for row in rows if row.created_by_id])
    grouped = {}
    for row in rows:
        tickets = _money(ticket_totals.get(row.pk))
        retentions = _money(retention_totals.get(row.pk))
        row.ticket_total = tickets
        row.retention_total = retentions
        row.balance = tickets + retentions
        row.creator_name = _user_label(row.created_by, employee_names) if row.created_by_id else 'Sin usuario'
        key = row.created_by_id or 0
        bucket = grouped.setdefault(key, {
            'name': row.creator_name,
            'count': 0,
            'balance': decimal.Decimal('0.00'),
        })
        bucket['count'] += 1
        bucket['balance'] += row.balance
    stats = sorted(grouped.values(), key=lambda item: item['name'])
    grand = sum((row.balance for row in rows), decimal.Decimal('0.00'))
    return rows, stats, grand


def _programming_grid_html(programmings, show_edit=False, show_plan=False, show_lp=False):
    rows, stats, grand = _decorate_programmings(programmings)
    tpl = loader.get_template('comercial/programming_list.html')
    return tpl.render({
        'programmings': rows,
        'user_stats': stats,
        'grand_total': grand,
        'show_edit': show_edit,
        'show_plan': show_plan,
        'show_lp': show_lp,
    })


def get_programmings(need_rendering, subsidiary_obj=None, company_obj=None, show_edit=False, show_plan=False,
                     show_lp=False):
    my_date = datetime.now()
    formatdate = my_date.strftime("%Y-%m-%d")
    if subsidiary_obj is None:
        programmings = Programming.objects.filter(
            departure_date__gte=formatdate, truck__owner__ruc=company_obj.ruc,
            status__in=['P', 'R']
        ).order_by('departure_date')
    else:
        programmings = Programming.objects.filter(
            subsidiary=subsidiary_obj, truck__owner__ruc=company_obj.ruc,
            departure_date__gte=formatdate,
            status__in=['P', 'R']
        ).order_by('departure_date')
    if need_rendering:
        return _programming_grid_html(programmings, show_edit, show_plan, show_lp)
    return programmings


# ----------------------------------------Guide------------------------------------

def new_guide(request):
    user_id = request.user.id
    user_obj = User.objects.get(id=user_id)
    company_rotation_obj = user_obj.companyuser.company_rotation
    subsidiary_obj = get_subsidiary_by_user(user_obj)
    company_user_set = CompanyUser.objects.filter(user=user_obj)
    user_subsidiary_set = UserSubsidiary.objects.filter(subsidiary=subsidiary_obj, rol__in=['A', 'O'],
                                                        user__is_active=True)

    if company_user_set.exists():
        company_user_obj = company_user_set.last()
        company_user_obj.company_rotation = company_rotation_obj
        company_user_obj.save()

    document_types = DocumentType.objects.all()
    units_set = Unit.objects.filter(is_enabled=True).order_by('id')
    default_unit = units_set.filter(
        Q(description__icontains='unidad') | Q(name__icontains='unidad')
    ).first() or units_set.first()
    destination_subsidiaries = Subsidiary.objects.all().order_by('id')
    if subsidiary_obj is not None:
        destination_subsidiaries = destination_subsidiaries.exclude(pk=subsidiary_obj.pk)
    mydate = datetime.now()
    formatdate = mydate.strftime("%Y-%m-%d")
    formattime = mydate.strftime("%H:%M")

    cash_set = Cash.objects.filter(subsidiary=subsidiary_obj, is_bank=False)
    open_cash = get_open_cash_for_subsidiary(subsidiary_obj, formatdate)
    service_type = 'E'
    service_docs = {'E': {}}
    for doc_type in ('T', 'B', 'F'):
        service_docs['E'][doc_type] = {
            'serial': get_serial_service(subsidiary_obj, company_rotation_obj, 'E', doc_type) or '',
            'correlative': get_correlative_service(subsidiary_obj, company_rotation_obj, 'E', doc_type) or '',
        }
    allow_reparto = bool(company_rotation_obj and company_rotation_obj.allow_reparto)
    choices_type_guide = [
        item for item in OrderCommodity._meta.get_field('type_guide').choices
        if allow_reparto or item[0] != 'R'
    ]
    delivery_destinations = (
        DeliveryDestination.objects.filter(
            is_enabled=True,
        ).select_related('district').order_by('name')
        if allow_reparto
        else DeliveryDestination.objects.none()
    )
    return render(request, 'comercial/guide.html', {
        'document_types': document_types,
        'subsidiaries': Subsidiary.objects.all().order_by('id'),
        'destination_subsidiaries': destination_subsidiaries,
        'subsidiary_origin': subsidiary_obj,
        'choices_type_payments': Order._meta.get_field('way_to_pay').choices,
        'choices_payment_methods': PAYMENT_METHOD_CHOICES,
        'choices_type_guide': choices_type_guide,
        'allow_reparto': allow_reparto,
        'cash_set': cash_set,
        'open_cash_id': open_cash.id if open_cash else None,
        'date': formatdate,
        'time': formattime,
        'user_subsidiary_set': user_subsidiary_set,
        'service_type': service_type,
        'service_docs': service_docs,
        'service_docs_json': json.dumps(service_docs),
        'units': units_set,
        'default_unit': default_unit,
        'delivery_destinations': delivery_destinations,
    })


def get_guide_document(request):
    if request.method == 'GET':
        service_type = request.GET.get('service_type', 'E')
        doc_type = request.GET.get('document_type', 'T')
        user_obj = User.objects.get(id=request.user.id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        company_obj = user_obj.companyuser.company_rotation
        return JsonResponse({
            'serial': get_serial_service(subsidiary_obj, company_obj, service_type, doc_type) or '',
            'correlative': get_correlative_service(subsidiary_obj, company_obj, service_type, doc_type) or '',
        }, status=HTTPStatus.OK)
    return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def create_order(request):
    if request.method == 'GET':
        orders_request = request.GET.get('orders', '')
        data_orders = json.loads(orders_request)
        # print(data_orders)
        user_id = request.user.id
        user_obj = User.objects.get(pk=int(user_id))
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        company_obj = user_obj.companyuser.company_rotation
        _document_type = 'G'
        serial = str(data_orders["Serial"])
        correlative = str(data_orders["Correlative"])
        client_obj_addressee = None
        client_obj_sender = None
        client_obj_addressee_obj = None
        client_sender_addressee_obj = None
        client_sender_name = str(data_orders["Client_Sender"])
        client_sender_phone = str(data_orders["Client_Sender_phone"])
        subsidiary_origin = str(data_orders["Subsidiary_origin"])
        subsidiary_destiny = str(data_orders.get("Subsidiary_destiny") or '0')
        service_type = 'E'
        way_to_pay = str(data_orders.get('Way_to_pay') or data_orders.get('Way_to_Pay') or 'C')
        type_document = str(data_orders.get('Type') or 'T')
        payment_method_codes = {code for code, _ in PAYMENT_METHOD_CHOICES}
        payment_method = str(data_orders.get('Payment_Method') or data_orders.get('payment_method') or '').strip().upper()
        if way_to_pay == 'C' and type_document == 'T':
            return JsonResponse({
                'message': 'Al contado solo se permite boleta o factura.',
            }, status=HTTPStatus.BAD_REQUEST)
        if way_to_pay == 'D' and type_document != 'T':
            return JsonResponse({
                'message': 'Pago destino solo permite ticket de encomienda.',
            }, status=HTTPStatus.BAD_REQUEST)
        if way_to_pay == 'C':
            if payment_method not in payment_method_codes:
                return JsonResponse({
                    'message': 'Seleccione el tipo de pago (efectivo, tarjeta, yape o transferencia).',
                }, status=HTTPStatus.BAD_REQUEST)
        else:
            payment_method = None

        type_guide = str(data_orders["Type_Guide"])
        address_delivery = str(data_orders.get("Address_Delivery") or '').strip().upper()
        ubigeo_delivery = str(data_orders.get("Ubigeo_Delivery") or '').strip()
        delivery_destination_id = str(data_orders.get("Delivery_Destination") or '').strip()
        delivery_destination_obj = None
        subsidiary_destiny_obj = None

        if subsidiary_origin in ('0', '', 'None'):
            subsidiary_origin_obj = subsidiary_obj
        else:
            subsidiary_origin_obj = Subsidiary.objects.get(id=subsidiary_origin)

        if type_guide == 'R':
            if not (company_obj and company_obj.allow_reparto):
                return JsonResponse(
                    {'message': 'La empresa no tiene habilitado el permiso de encomiendas de reparto.'},
                    status=HTTPStatus.FORBIDDEN,
                )
            if not delivery_destination_id or delivery_destination_id in ('0', 'None'):
                return JsonResponse(
                    {'message': 'En reparto debe seleccionar un destino de reparto.'},
                    status=HTTPStatus.BAD_REQUEST,
                )
            if not address_delivery:
                return JsonResponse(
                    {'message': 'En reparto debe indicar la dirección de entrega.'},
                    status=HTTPStatus.BAD_REQUEST,
                )
            try:
                delivery_destination_obj = DeliveryDestination.objects.select_related(
                    'district',
                ).get(pk=int(delivery_destination_id), is_enabled=True)
            except (DeliveryDestination.DoesNotExist, ValueError, TypeError):
                return JsonResponse(
                    {'message': 'El destino de reparto seleccionado no es válido.'},
                    status=HTTPStatus.BAD_REQUEST,
                )
            ubigeo_delivery = delivery_destination_obj.ubigeo
            if not ubigeo_delivery or not ubigeo_delivery.isdigit() or len(ubigeo_delivery) != 6:
                return JsonResponse(
                    {'message': 'El destino de reparto no tiene un ubigeo de distrito válido.'},
                    status=HTTPStatus.BAD_REQUEST,
                )
        else:
            address_delivery = ''
            ubigeo_delivery = ''
            delivery_destination_obj = None
            if subsidiary_destiny in ('0', '', 'None'):
                return JsonResponse(
                    {'message': 'Seleccione el punto de llegada.'},
                    status=HTTPStatus.BAD_REQUEST,
                )
            subsidiary_destiny_obj = Subsidiary.objects.get(id=subsidiary_destiny)

        client_sender_nro_document = str(data_orders["Client_Sender_nro_document"])
        code = str(data_orders.get("Code") or "").strip() or "0000"
        type_document = str(data_orders["Type"])

        arrival_time = str(data_orders["Arrival_Time"])
        user = int(data_orders["User"])
        # type_guide / address_delivery / ubigeo_delivery ya validados arriba

        user_selected_obj = User.objects.get(pk=int(user))

        user_subsidiary_set = UserSubsidiary.objects.filter(user=user_selected_obj)

        user_subsidiary_subsidiary = None
        user_subsidiary_office = None
        user_subsidiary_printer = None
        if user_subsidiary_set.exists():
            user_subsidiary_obj = user_subsidiary_set.last()
            user_subsidiary_subsidiary = str(user_subsidiary_obj.subsidiary.id)
            user_subsidiary_office = user_subsidiary_obj.office
            user_subsidiary_printer = user_subsidiary_obj.printer

        # Serie y correlativo de la orden de servicio: todas las encomiendas lo llevan (fila 'T')
        order_serial = get_serial_service(subsidiary_obj, company_obj, service_type, 'T')
        order_correlative = get_correlative_service(
            subsidiary_obj=subsidiary_obj,
            company_obj=company_obj,
            service_type=service_type,
            doc_type='T',
        )

        if type_document in ('B', 'F'):
            # Al contado: ademas de la orden de servicio, correlativo propio de boleta/factura
            serial = get_serial_service(subsidiary_obj, company_obj, service_type, type_document) or serial
            new_correlative = get_correlative_service(
                subsidiary_obj=subsidiary_obj,
                company_obj=company_obj,
                service_type=service_type,
                doc_type=type_document,
            )
        else:
            # Pago destino: solo serie/correlativo de la orden de servicio
            serial = order_serial
            new_correlative = order_correlative

        search_commodity_set = Order.objects.filter(
            serial=serial, correlative_sale=new_correlative, type_order='E',
            company=company_obj, subsidiary=subsidiary_obj,
            type_document=type_document, service_type=service_type,
        )
        if search_commodity_set.exists():
            data = {'error': "Servicio ya registrado con esta serie y correlativo"}
            response = JsonResponse(data)
            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
            return response

        if client_sender_nro_document != '':
            client_sender_set = Client.objects.filter(clienttype__document_number=client_sender_nro_document)
            if client_sender_set:
                client_obj_sender = client_sender_set.first()
                client_obj_sender.phone = client_sender_phone
                if client_obj_sender.names != client_sender_name:
                    client_obj_sender.names = client_sender_name
                client_obj_sender.save()

            else:
                client_sender_type = str(data_orders["Client_Sender_type"])
                client_obj_sender = Client(
                    names=client_sender_name.upper(),
                    phone=client_sender_phone
                )
                client_obj_sender.save()
                client_type_sender_obj = ClientType(
                    client=client_obj_sender,
                    document_number=client_sender_nro_document.upper(),
                    document_type=get_document_type(client_sender_type),
                )
                client_type_sender_obj.save()
                client_sender_address = str(data_orders["Client_Address_Sender"])
                if client_sender_address:
                    client_address_sender_obj = ClientAddress(
                        address=client_sender_address,
                        client=client_obj_sender,
                    )
                    client_address_sender_obj.save()

        else:
            client_sender_addressee_obj = OrderAddressee(
                names=client_sender_name.upper(),
                phone=client_sender_phone
            )
            client_sender_addressee_obj.save()

        _type = str(data_orders["Type"])
        transfer_date = str(data_orders["Date_transfer"])
        way_to_pay = str(data_orders["Way_to_pay"])
        igv = str(data_orders["Igv"])
        sub_total = str(data_orders["Sub_total"])
        total = str(data_orders["Total"])
        is_demo = bool(int(data_orders["Demo"]))
        msg_sunat = ''
        sunat_pdf = ''

        value_is_demo = ''
        if is_demo:
            value_is_demo = 'D'
        else:
            value_is_demo = 'P'

        _dtg = ''
        if _type == 'T':
            _dtg = 'GE'
        else:
            _dtg = 'DE'

        # Guardando la cabecera Orden
        order_obj = Order(
            transfer_date=transfer_date,
            way_to_pay=way_to_pay,
            payment_method=payment_method,
            correlative_sale=new_correlative,
            serial=serial,
            order_serial=order_serial,
            order_correlative=order_correlative,
            user=user_selected_obj,
            subsidiary=subsidiary_obj,
            type_order='E',
            type_document=type_document,
            dtg=_dtg,
            total=total,
            company=company_obj,
            service_type=service_type,
            observation=str(data_orders.get('Observation') or '').strip().upper(),
        )
        order_obj.save()

        # Siempre avanza el correlativo de la orden de servicio; el de boleta/factura solo al contado
        update_correlative_service_order(order_obj=order_obj)
        if type_document in ('B', 'F'):
            update_correlative_commodity(order_obj=order_obj)

        for data_addressee in data_orders['Addressees']:
            document_type_addressee = str(data_addressee['DocumentType'])
            document_number_addressee = str(data_addressee['DocumentNumber'])
            name_addressee = str(data_addressee['Name'])
            phone_addressee = str(data_addressee['Phone'])
            if document_number_addressee:
                client_obj_addressee_set = Client.objects.filter(clienttype__document_number=document_number_addressee)
                if client_obj_addressee_set.exists():
                    client_obj_addressee_obj = client_obj_addressee_set.first()
                    if client_obj_addressee_obj.names != name_addressee:
                        client_obj_addressee_obj.names = name_addressee
                    # if client_obj_addressee.phone is None:
                    client_obj_addressee_obj.phone = phone_addressee
                    client_obj_addressee_obj.save()
                else:
                    client_obj_addressee_obj = Client(
                        names=name_addressee.upper(),
                        phone=phone_addressee
                    )
                    client_obj_addressee_obj.save()
                    client_type_addressee_obj = ClientType(
                        client=client_obj_addressee_obj,
                        document_number=document_number_addressee.upper(),
                        document_type=get_document_type(document_type_addressee),
                    )
                    client_type_addressee_obj.save()

                order_action_addressee_obj = OrderAction(
                    client=client_obj_addressee_obj,
                    order=order_obj,
                    type='D'
                )
                order_action_addressee_obj.save()

            else:
                client_addressee_obj = OrderAddressee(
                    names=name_addressee,
                    phone=phone_addressee
                )
                client_addressee_obj.save()

                order_action_addressee_obj = OrderAction(
                    order=order_obj,
                    type='D',
                    order_addressee=client_addressee_obj
                )
                order_action_addressee_obj.save()

        if service_type == 'E':
            save_service_for_order(
                order_obj,
                service_type,
                subsidiary_origin=subsidiary_origin_obj,
                subsidiary_destiny=subsidiary_destiny_obj,
                type_guide=type_guide,
                arrival_time=arrival_time,
                address_delivery=address_delivery,
                ubigeo_delivery=ubigeo_delivery,
                code=code,
                delivery_destination=delivery_destination_obj,
            )

        # Guardando el orden action

        if client_sender_nro_document:
            order_action_sender_obj = OrderAction(
                client=client_obj_sender,
                order=order_obj,
                type='R'
            )
            order_action_sender_obj.save()

        else:
            order_action_sender_obj = OrderAction(
                order=order_obj,
                type='R',
                order_addressee=client_sender_addressee_obj,
            )
            order_action_sender_obj.save()

        # Guardando el detalle de la orden
        for detail in data_orders['Details']:
            quantity = decimal.Decimal(detail['Quantity'])
            description = str(detail['Description'])
            amount = decimal.Decimal(detail['Amount'])
            # Recalcular P/U desde el importe cobrado. El frontend muestra el
            # precio a 2 decimales (3 × 13.33 = 39.99) aunque el total sea 40.00.
            price_unit = unit_price_from_amount(amount, quantity)
            raw_weight = detail.get('Weight', '')
            try:
                weight = decimal.Decimal(str(raw_weight).strip() or '0')
            except (decimal.InvalidOperation, TypeError, ValueError):
                weight = decimal.Decimal('0')
            unit_obj = resolve_order_unit(detail.get('Unit'))

            new_item_order = OrderDetail(
                order=order_obj,
                quantity=quantity,
                price_unit=price_unit,
                description=description,
                amount=amount,
                weight=weight,
                unit=unit_obj,
            )
            new_item_order.save()

        plate = str(data_orders.get("Plate", "")).strip()
        if plate:
            truck_obj = Truck.objects.filter(license_plate=plate).last()
            if truck_obj:
                order_obj.truck = truck_obj
                order_obj.save(update_fields=['truck'])

        if _type == 'F':
            r = send_bill_commodity_fact(request, order_obj.id)
            _document_type = 'F'
            if r.get('success'):
                order_bill_obj = OrderBill(order=order_obj,
                                           serial=r.get('serie'),
                                           type=r.get('tipo_de_comprobante'),
                                           user=user_obj,
                                           n_receipt=r.get('numero'),
                                           status='E',
                                           created_at=order_obj.create_at,
                                           invoice_id=r.get('operationId'),
                                           company=order_obj.company
                                           )
                order_bill_obj.save()
            else:
                objects_to_delete = OrderDetail.objects.filter(order=order_obj)
                objects_to_delete.delete()
                order_obj.delete()
                data = {'error': _bill_error_message(r)}
                response = JsonResponse(data)
                response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                return response

        elif _type == 'B':
            r = send_receipt_commodity_fact(request, order_obj.id)
            _document_type = 'B'
            if r.get('success'):
                order_bill_obj = OrderBill(order=order_obj,
                                           serial=r.get('serie'),
                                           type=r.get('tipo_de_comprobante'),
                                           user=user_obj,
                                           n_receipt=r.get('numero'),
                                           status='E',
                                           created_at=order_obj.create_at,
                                           invoice_id=r.get('operationId'),
                                           company=order_obj.company
                                           )
                order_bill_obj.save()
            else:
                objects_to_delete = OrderDetail.objects.filter(order=order_obj)
                objects_to_delete.delete()
                order_obj.delete()
                data = {'error': _bill_error_message(r)}
                response = JsonResponse(data)
                response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                return response


        open_cash = get_open_cash_for_subsidiary(subsidiary_obj, transfer_date)
        if not open_cash:
            data = {'error': "No existe una Apertura de Caja"}
            response = JsonResponse(data)
            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
            return response

        cash_obj = open_cash

        serial_description_cash = 'PAGO DE LA ENCOMIENDA {}-{}'.format(order_obj.serial,
                                                                       order_obj.correlative_sale.zfill(6))

        if way_to_pay == 'C':
            save_cash_flow(cash_obj=cash_obj, order_obj=order_obj, user_obj=user_obj,
                           cash_flow_transact_date=transfer_date,
                           cash_flow_description=str(serial_description_cash),
                           cash_flow_type='E',
                           cash_flow_total=total)

        return JsonResponse({
            'message': 'Cambios guardados con exito.',
            'msg_sunat': msg_sunat,
            'document_type': order_obj.type_document or _document_type,
            'way_to_pay': way_to_pay,
            'payment_method': order_obj.payment_method or '',
            'sunat_pdf': sunat_pdf,
            'order_id': order_obj.id,
            'serial': order_obj.serial,
            'correlative': order_obj.correlative_sale,
            'order_serial': order_obj.order_serial,
            'order_correlative': order_obj.order_correlative,
            'total': str(order_obj.total),
            'userSubsidiary': user_subsidiary_subsidiary,
            'userOffice': user_subsidiary_office,
            'userPrinter': user_subsidiary_printer,
        }, status=HTTPStatus.OK)

    return JsonResponse({
        'message': 'Se guardo la guia correctamente.',
    }, status=HTTPStatus.OK)


def generate_code():
    character = string.ascii_uppercase + string.digits
    return ''.join(random.choices(character, k=4))


def get_address_subsidiary_by_id(request):
    if request.method == 'GET':
        pk = request.GET.get('subsidiary_id', '')
        subsidiary_obj = Subsidiary.objects.get(id=pk)
        address_subsidiary = subsidiary_obj.address

        return JsonResponse({'address_subsidiary': address_subsidiary, 'color': subsidiary_obj.color},
                            status=HTTPStatus.OK)
    return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def calculate_age(birthdate):
    today = date.today()
    age = today.year - birthdate.year - ((today.month, today.day) < (birthdate.month, birthdate.day))
    return age
    # # Driver code
    # print(calculateAge(date(1997, 2, 3)), "years")


DOCUMENT_TYPE_SUNAT = {
    '01': 'DNI',
    '04': 'C. EXTRANJERÍA',
    '06': 'RUC',
    '07': 'PASAPORTE',
}

def _bill_error_message(result):
    """Mensaje legible cuando falla la emisión de boleta/factura."""
    result = result or {}
    message = result.get('errors') or result.get('error') or result.get('message')
    return str(message) if message else 'No se pudo emitir el comprobante electrónico.'


GENERIC_BILLING_DOCUMENT = '00000000'
GENERIC_BILLING_DOCUMENT_TYPE = '01'
GENERIC_BILLING_NAME = 'CLIENTES VARIOS'


def get_document_type(doc_code):
    """Resuelve el tipo de documento por código SUNAT (ej. 01, 06)."""
    sunat_code = sunat_document_code(doc_code)
    ids = document_type_ids(doc_code)
    document_type = (
        DocumentType.objects.filter(id=sunat_code).first()
        or DocumentType.objects.filter(id__in=ids).first()
        or DocumentType.objects.filter(sunat_code__in=ids).first()
    )
    if document_type is None:
        name = DOCUMENT_TYPE_SUNAT.get(ui_document_code(doc_code), f'Documento {sunat_code}')
        document_type, _ = DocumentType.objects.get_or_create(
            id=sunat_code,
            defaults={'name': name, 'sunat_code': sunat_code},
        )
    return document_type


def resolve_order_unit(unit_value):
    if unit_value in (None, '', 0, '0'):
        return None
    try:
        unit_id = int(unit_value)
    except (TypeError, ValueError):
        return None
    if unit_id <= 0:
        return None
    return Unit.objects.filter(id=unit_id, is_enabled=True).first()


def get_name_business(request):
    if request.method == 'GET':
        nro_document = request.GET.get('nro_document', '')
        type_document = str(request.GET.get('type', ''))
        result = ''
        address = ''
        age = ''
        phone = ''
        client_obj_search = Client.objects.filter(clienttype__document_number=nro_document)

        if client_obj_search.exists():
            if type_document == '01':
                names = client_obj_search.first().names
                birthday = client_obj_search.first().birthday
                phone = client_obj_search.first().phone
                if birthday is not None:
                    age = calculate_age(birthday)
                return JsonResponse({'result': names, 'address': address, 'age': age, 'phone': phone},
                                    status=HTTPStatus.OK)

            elif type_document == '06':
                client_obj = client_obj_search.first()
                address_search = ClientAddress.objects.filter(client=client_obj).first()
                names = client_obj.names
                address = address_search.address if address_search else ''
                return JsonResponse({'result': names, 'address': address}, status=HTTPStatus.OK)

            elif type_document == '04' or type_document == '07':
                names = client_obj_search.first().names
                nationality = client_obj_search.first().nationality.id
                phone = client_obj_search.first().phone
                return JsonResponse({'result': names, 'nationality': nationality, 'phone': phone}, status=HTTPStatus.OK)

            else:
                data = {
                    'error': 'PROBLEMAS CON LA CONSULTA A LA RENIEC, FAVOR DE INTENTAR MAS TARDE O REGISTRE MANUALMENTE'}
                response = JsonResponse(data)
                response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                return response
        else:
            if type_document == '01':
                type_name = 'DNI'
                r = query_apis_net_dni_ruc(nro_document, type_name)
                name = r.get('nombres')
                paternal_name = r.get('apellidoPaterno')
                maternal_name = r.get('apellidoMaterno')

                if paternal_name is not None and len(paternal_name) > 0:
                    # print('client find in query_apis_net_dni_ruc')
                    result = name + ' ' + paternal_name + ' ' + maternal_name

                    if len(result.strip()) != 0:
                        client_obj = Client(
                            names=result,
                        )
                        client_obj.save()

                        client_type_obj = ClientType(
                            document_number=nro_document,
                            client=client_obj,
                            document_type=get_document_type(type_document),
                        )
                        client_type_obj.save()

                    else:
                        data = {'error': 'NO EXISTE DNI. REGISTRE MANUALMENTE'}
                        response = JsonResponse(data)
                        response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                        return response

                else:
                    data = {
                        'error': 'NO EXISTE DNI. REGISTRE MANUALMENTE / FALLO RENIEC'}
                    response = JsonResponse(data)
                    response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                    return response
            elif type_document == '06':

                type_name = 'RUC'

                r = query_apis_net_dni_ruc(nro_document, type_name)

                if r.get('numeroDocumento') == nro_document:
                    business_name = r.get('razonSocial')
                    address_business = r.get('direccion')
                    result = business_name
                    address = address_business

                    client_obj = Client(
                        names=result,
                    )
                    client_obj.save()

                    client_type_obj = ClientType(
                        document_number=nro_document,
                        client=client_obj,
                        document_type=get_document_type(type_document),
                    )
                    client_type_obj.save()

                    client_address_obj = ClientAddress(
                        address=address,
                        client=client_obj
                    )
                    client_address_obj.save()

                else:

                    # r = query_api_free_optimize_ruc(nro_document, type_name)
                    r = query_api_facturacioncloud(nro_document, type_name)
                    # if r.get('statusMessage') != 'SERVICIO SE VENCIO' and r.get('razonSocial') is not None:
                    if r.get('statusMessage') != 'SERVICIO SE VENCIO' and r.get('errors') is None:

                        if r.get('ruc') == nro_document:
                            business_name = r.get('razonSocial')
                            address_business = r.get('direccion')
                            result = business_name
                            address = address_business

                            client_obj = Client(
                                names=result,
                            )
                            client_obj.save()

                            client_type_obj = ClientType(
                                document_number=nro_document,
                                client=client_obj,
                                document_type=get_document_type(type_document),
                            )
                            client_type_obj.save()

                            client_address_obj = ClientAddress(
                                address=address,
                                client=client_obj
                            )
                            client_address_obj.save()
                    else:

                        data = {'error': 'NO EXISTE RUC. REGISTRE MANUAL O CORREGIRLO'}
                        response = JsonResponse(data)
                        response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                        return response
            else:
                data = {
                    'error': 'No esta registrado en la Base de Datos, favor de registrar manualmente'}
                response = JsonResponse(data)
                response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                return response

        return JsonResponse({'result': result, 'address': address, 'age': age}, status=HTTPStatus.OK)
    return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def get_phone_number_by_name_addressee(request):
    if request.method == 'GET':
        name_addressee = str(request.GET.get('name_addressee', ''))
        client_obj_search = OrderAddressee.objects.filter(names=name_addressee)
        if client_obj_search.exists():
            phone = client_obj_search.first().phone
            return JsonResponse({'phone': phone},
                                status=HTTPStatus.OK)
        else:
            data = {
                'error': 'No tiene telefono registrado'}
            response = JsonResponse(data)
            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
            return response
    return JsonResponse({'message': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)


def get_programming_query_list(request):
    if request.method == 'GET':
        return redirect('comercial:programming_list')
    elif request.method == 'POST':
        id_subsidiary = int(request.POST.get('subsidiary'))
        start_date = str(request.POST.get('start-date'))
        end_date = str(request.POST.get('end-date'))
        service_type = request.POST.get('service_type', '')
        status_filter = request.POST.get('status', '')
        user_filter = str(request.POST.get('user') or '').strip()

        programming_set = Programming.objects.filter(subsidiary__id=id_subsidiary)
        if start_date == end_date:
            programming_set = programming_set.filter(departure_date=start_date)
        else:
            programming_set = programming_set.filter(departure_date__range=[start_date, end_date])
        if service_type:
            programming_set = programming_set.filter(service_type=service_type)
        if status_filter:
            programming_set = programming_set.filter(status=status_filter)
        if user_filter.isdigit():
            programming_set = programming_set.filter(created_by_id=int(user_filter))
        programming_set = programming_set.order_by('-departure_date', 'id')

        if not programming_set.exists():
            return JsonResponse({'error': 'No hay programaciones en el rango seleccionado.'},
                                status=HTTPStatus.INTERNAL_SERVER_ERROR)

        return JsonResponse({
            'grid': _programming_grid_html(programming_set, show_edit=True),
            'message': f'{programming_set.count()} programación(es) encontrada(s).',
        }, status=HTTPStatus.OK)


def programming_trip_summary(request, pk):
    programming = get_object_or_404(
        Programming.objects.select_related('truck', 'subsidiary', 'created_by'),
        pk=pk,
    )
    tickets = list(
        programming.tickets.filter(status='E').select_related('seat__cell', 'origin').order_by('id')
    )
    charges = [
        charge for charge in programming.driver_charges.exclude(code__in=['P', 'S']).order_by('id')
        if (charge.amount or 0) > 0
    ]
    pay_labels = {'E': 'Efectivo', 'T': 'Tarjeta', 'Y': 'Yape', 'R': 'Transferencia'}
    for charge in charges:
        charge.pay_label = pay_labels.get(charge.payment_method or 'E', 'Efectivo')
    ticket_total = sum((_money(ticket.price) for ticket in tickets), decimal.Decimal('0.00'))
    retention_total = sum((_money(charge.amount) for charge in charges), decimal.Decimal('0.00'))
    return render(request, 'comercial/programming_trip_summary.html', {
        'programming': programming,
        'tickets': tickets,
        'charges': charges,
        'ticket_total': ticket_total,
        'retention_total': retention_total,
        'balance': ticket_total + retention_total,
        'creator_name': _user_label(programming.created_by),
    })


def _general_commodity_report_context(request, subsidiary_obj, start_date, end_date, service_type, user_selected, way_to_pay, destiny):
    order_set = Order.objects.filter(
        subsidiary=subsidiary_obj,
        type_order='E',
        transfer_date__range=[start_date, end_date],
    ).exclude(encomienda__type_guide='R')
    if service_type and service_type.upper() not in ('T', 'ALL'):
        order_set = order_set.filter(service_type=service_type)
    if user_selected.isdigit():
        order_set = order_set.filter(user_id=int(user_selected))
    if way_to_pay and way_to_pay.upper() not in ('T', 'ALL'):
        order_set = order_set.filter(way_to_pay=way_to_pay)
    if destiny.isdigit():
        order_set = order_set.filter(encomienda__office_destination_id=int(destiny))

    order_set = prefetch_orders_for_report(order_set).order_by('-transfer_date', '-id')
    order_dict = get_order_comodity_values(order_set=order_set)

    recaudo_rows = _recaudo_rows(_recaudos_cashflows_for_subsidiary(subsidiary_obj, start_date, end_date))
    recaudo_total = _recaudos_total(recaudo_rows)

    context = _report_grid_context(order_dict, start_date, end_date, user_selected, way_to_pay, destiny)
    context.update({
        'recaudo_rows': recaudo_rows,
        'recaudo_count': len(recaudo_rows),
        'recaudo_total': recaudo_total,
        'subsidiary': subsidiary_obj,
    })
    return context, order_dict, recaudo_rows


def report_comodity_grid(request):
    if request.method == 'GET':
        user_obj = request.user
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        date_now = datetime.now().strftime("%Y-%m-%d")
        subsidiaries_set = Subsidiary.objects.all().exclude(id=subsidiary_obj.id)
        user_set = UserSubsidiary.objects.filter(
            subsidiary=subsidiary_obj, rol__in=['A', 'O'], user__is_active=True
        ).select_related('user')

        return render(request, 'comercial/report_services.html', {
            'date_now': date_now,
            'subsidiaries_set': subsidiaries_set,
            'user_set': user_set,
            'subsidiary': subsidiary_obj,
            'service_types': SERVICE_TYPE_CHOICES,
            'way_to_pay_choices': WAY_TO_PAY_CHOICES,
        })

    if request.method == 'POST':
        start_date = (request.POST.get('start-date') or '').strip()
        end_date = (request.POST.get('end-date') or '').strip()
        service_type = (request.POST.get('service_type') or '').strip()
        user_selected = (request.POST.get('user') or '').strip()
        way_to_pay = (request.POST.get('way_to_pay') or '').strip()
        destiny = (request.POST.get('destiny') or '').strip()
        subsidiary_obj = get_subsidiary_by_user(request.user)

        # Base: encomiendas OFICINA emitidas en la sede (REPARTO va a su propio reporte).
        # "Todos" llega vac�o / T / ALL  NO se agrega ese filtro.
        order_set = Order.objects.filter(
            subsidiary=subsidiary_obj,
            type_order='E',
            transfer_date__range=[start_date, end_date],
        ).exclude(encomienda__type_guide='R')
        if service_type and service_type.upper() not in ('T', 'ALL'):
            order_set = order_set.filter(service_type=service_type)
        if user_selected.isdigit():
            order_set = order_set.filter(user_id=int(user_selected))
        if way_to_pay and way_to_pay.upper() not in ('T', 'ALL'):
            order_set = order_set.filter(way_to_pay=way_to_pay)
        if destiny.isdigit():
            order_set = order_set.filter(encomienda__office_destination_id=int(destiny))

        order_set = prefetch_orders_for_report(order_set).order_by('-transfer_date', '-id')
        order_dict = get_order_comodity_values(order_set=order_set)
        tpl = loader.get_template('comercial/report_services_grid.html')
        context = _report_grid_context(
            order_dict, start_date, end_date, user_selected, way_to_pay, destiny,
        )
        if not order_dict:
            return JsonResponse({
                'error': (
                    f'No hay encomiendas emitidas en {subsidiary_obj.name} '
                    f'del {start_date} al {end_date}.'
                ),
                'grid': (
                    '<div class="rv-report-empty"><i class="fas fa-inbox"></i>'
                    f'<p>No hay encomiendas emitidas en <strong>{subsidiary_obj.name}</strong> '
                    f'del {start_date} al {end_date}.</p></div>'
                ),
            }, status=HTTPStatus.OK)

        return JsonResponse({'grid': tpl.render(context, request)}, status=HTTPStatus.OK)


def report_general_comodity_grid(request):
    if request.method == 'GET':
        user_obj = request.user
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        date_now = datetime.now().strftime("%Y-%m-%d")
        subsidiaries_set = Subsidiary.objects.all().exclude(id=subsidiary_obj.id)
        user_set = UserSubsidiary.objects.filter(
            subsidiary=subsidiary_obj, rol__in=['A', 'O'], user__is_active=True
        ).select_related('user')

        return render(request, 'comercial/report_general_services.html', {
            'date_now': date_now,
            'subsidiaries_set': subsidiaries_set,
            'user_set': user_set,
            'subsidiary': subsidiary_obj,
            'service_types': SERVICE_TYPE_CHOICES,
            'way_to_pay_choices': WAY_TO_PAY_CHOICES,
        })

    if request.method == 'POST':
        start_date = (request.POST.get('start-date') or '').strip()
        end_date = (request.POST.get('end-date') or '').strip()
        service_type = (request.POST.get('service_type') or '').strip()
        user_selected = (request.POST.get('user') or '').strip()
        way_to_pay = (request.POST.get('way_to_pay') or '').strip()
        destiny = (request.POST.get('destiny') or '').strip()
        subsidiary_obj = get_subsidiary_by_user(request.user)

        context, order_dict, recaudo_rows = _general_commodity_report_context(
            request, subsidiary_obj, start_date, end_date, service_type, user_selected, way_to_pay, destiny,
        )
        tpl = loader.get_template('comercial/report_general_services_grid.html')

        if not order_dict and not recaudo_rows:
            return JsonResponse({
                'error': (
                    f'No hay encomiendas ni recaudos en {subsidiary_obj.name} '
                    f'del {start_date} al {end_date}.'
                ),
                'grid': (
                    '<div class="rv-report-empty"><i class="fas fa-inbox"></i>'
                    f'<p>No hay encomiendas ni recaudos en <strong>{subsidiary_obj.name}</strong> '
                    f'del {start_date} al {end_date}.</p></div>'
                ),
            }, status=HTTPStatus.OK)

        return JsonResponse({'grid': tpl.render(context, request)}, status=HTTPStatus.OK)


def _destination_recipient(order_obj):
    """Destinatario principal usado para la búsqueda y el comprobante."""
    with_client = order_obj.orderaction_set.filter(type='D', client__isnull=False).select_related(
        'client',
    ).prefetch_related(
        'client__clienttype_set__document_type',
        'client__clientaddress_set',
    ).first()
    if with_client:
        return with_client
    return order_obj.orderaction_set.filter(type='D').select_related(
        'client', 'order_addressee',
    ).prefetch_related(
        'client__clienttype_set__document_type',
        'client__clientaddress_set',
    ).first()


def _order_sender(order_obj):
    """Remitente principal de la encomienda."""
    return order_obj.orderaction_set.filter(type='R').select_related(
        'client', 'order_addressee',
    ).prefetch_related(
        'client__clienttype_set__document_type',
    ).first()


def _client_party_payload(action):
    """Datos legibles de remitente/destinatario para modales de recepción."""
    if not action:
        return {'names': '', 'document_type': '', 'document_number': '', 'phone': ''}
    client = action.client if action.client_id else None
    if client:
        client_type = client.clienttype_set.select_related('document_type').first()
        return {
            'names': (client.names or '').upper(),
            'document_type': ui_document_code(client_type.document_type_id) if client_type else '',
            'document_number': client_type.document_number if client_type else '',
            'phone': client.phone or '',
        }
    addressee = action.order_addressee if action.order_addressee_id else None
    return {
        'names': ((addressee.names if addressee else '') or '').upper(),
        'document_type': '',
        'document_number': '',
        'phone': (addressee.phone if addressee else '') or '',
    }


def _normalize_delivery_filter(value):
    raw = (value or 'pending').strip().lower()
    if raw in ('delivered', 'entregadas', 'e'):
        return 'delivered'
    if raw in ('all', 'todas', 't'):
        return 'all'
    return 'pending'


def _orders_in_local_date_range(start_date, end_date):
    """
    Incluye la orden si la fecha de traslado O la fecha local de registro
    caen en el rango (ambos extremos inclusive).

    Evita perder encomiendas creadas un día con traslado al día siguiente:
    create_at se guarda en UTC y transfer_date puede diferir del día de emisión.
    """
    tz = timezone.get_current_timezone()
    start_dt = timezone.make_aware(datetime.combine(start_date, time.min), tz)
    end_dt = timezone.make_aware(datetime.combine(end_date, time.max), tz)
    return Q(transfer_date__range=[start_date, end_date]) | Q(
        create_at__range=(start_dt, end_dt),
    )


def _apply_reception_type_commodity(encomienda, type_commodity):
    """Actualiza type_commodity y alinea status_transport cuando se entrega."""
    code = (type_commodity or '').strip().upper()
    valid_codes = {choice[0] for choice in TYPE_COMMODITY_CHOICES}
    if code not in valid_codes:
        raise ValueError('Seleccione un estado de encomienda válido.')
    encomienda.type_commodity = code
    update_fields = ['type_commodity']
    if code == 'E':
        encomienda.status_transport = 'E'
        update_fields.append('status_transport')
    encomienda.save(update_fields=update_fields)
    return code


def _reception_orders(
    subsidiary_obj, company_obj, start_date=None, end_date=None, dni='', delivery_filter='pending',
):
    # Solo OFICINA: REPARTO no tiene office_destination y usa el reporte de reparto.
    orders = Order.objects.filter(
        type_order='E',
        company=company_obj,
        encomienda__office_destination=subsidiary_obj,
    ).exclude(encomienda__type_guide='R')
    if dni:
        orders = orders.filter(
            orderaction__type='D',
            orderaction__client__clienttype__document_number=dni,
        )
    elif start_date and end_date:
        orders = orders.filter(_orders_in_local_date_range(start_date, end_date))

    delivery_filter = _normalize_delivery_filter(delivery_filter)
    if delivery_filter == 'delivered':
        orders = orders.filter(encomienda__type_commodity='E')
    elif delivery_filter == 'pending':
        orders = orders.filter(encomienda__type_commodity='S')

    return prefetch_orders_for_report(
        orders.select_related('orderbill').distinct()
    ).order_by('-transfer_date', '-id')


def _reception_order_values(order_set):
    rows = get_order_comodity_values(order_set)
    orders_by_id = {order.id: order for order in order_set}
    for row in rows:
        order_obj = orders_by_id[row['id']]
        encomienda = order_obj.encomienda
        recipient_action = _destination_recipient(order_obj)
        recipient = recipient_action.client if recipient_action else None
        client_type = recipient.clienttype_set.select_related('document_type').first() if recipient else None
        order_bill = getattr(order_obj, 'orderbill', None)
        origin_office = encomienda.office_origin
        type_commodity = encomienda.type_commodity or 'S'
        can_collect = (
            order_obj.status != 'A'
            and order_obj.way_to_pay == 'D'
            and order_bill is None
        )
        is_delivered = type_commodity == 'E'
        row.update({
            'origin_office': (
                (origin_office.name or origin_office.short_name) if origin_office else '—'
            ),
            'recipient_document': client_type.document_number if client_type else '',
            'recipient_document_type': ui_document_code(client_type.document_type_id) if client_type else '',
            'recipient_phone': recipient.phone if recipient else '',
            'status_transport_code': encomienda.status_transport,
            'status_transport_label': encomienda.get_status_transport_display(),
            'type_commodity': type_commodity,
            'type_commodity_label': encomienda.get_type_commodity_display(),
            'is_cash': order_obj.way_to_pay == 'C',
            'is_delivered': is_delivered,
            'can_collect': can_collect,
            'bill_pdf_available': order_bill is not None and order_bill.status == 'E',
        })
    return rows


def reception_report(request):
    """Reporte de encomiendas cuyo destino es la sede activa del usuario."""
    user_obj = request.user
    subsidiary_obj = get_subsidiary_by_user(user_obj)
    company_obj = user_obj.companyuser.company_rotation
    date_now = timezone.localdate()

    if request.method == 'GET':
        return render(request, 'comercial/reception_report.html', {
            'date_now': date_now.strftime('%Y-%m-%d'),
            'month_start': date_now.replace(day=1).strftime('%Y-%m-%d'),
            'subsidiary': subsidiary_obj,
            'type_commodity_choices': TYPE_COMMODITY_CHOICES,
        })

    start_date_raw = (request.POST.get('start-date') or '').strip()
    end_date_raw = (request.POST.get('end-date') or '').strip()
    dni = ''.join(ch for ch in (request.POST.get('dni') or '').strip() if ch.isdigit())
    delivery_filter = _normalize_delivery_filter(request.POST.get('delivery-status'))

    if dni and len(dni) != 8:
        return JsonResponse(
            {'error': 'El DNI del destinatario debe contener exactamente 8 dígitos.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    start_date = end_date = None
    if not dni:
        try:
            start_date = date.fromisoformat(start_date_raw)
            end_date = date.fromisoformat(end_date_raw)
        except ValueError:
            return JsonResponse(
                {'error': 'Seleccione un rango de fechas válido o ingrese el DNI del destinatario.'},
                status=HTTPStatus.BAD_REQUEST,
            )
        if start_date > end_date:
            return JsonResponse(
                {'error': 'La fecha inicial no puede ser posterior a la fecha final.'},
                status=HTTPStatus.BAD_REQUEST,
            )

    order_set = list(_reception_orders(
        subsidiary_obj, company_obj, start_date, end_date, dni, delivery_filter,
    ))
    rows = _reception_order_values(order_set)
    grid = loader.get_template('comercial/reception_report_grid.html').render({
        'order_set': rows,
        'count': len(rows),
        'subsidiary': subsidiary_obj,
        'dni': dni,
        'f1': start_date,
        'f2': end_date,
        'delivery_filter': delivery_filter,
    }, request)
    return JsonResponse({'grid': grid, 'count': len(rows)}, status=HTTPStatus.OK)


def _reparto_orders(
    subsidiary_obj, company_obj, start_date=None, end_date=None, dni='', delivery_filter='pending',
):
    """
    Encomiendas REPARTO de la empresa: las emitidas en esta sede y las
    recibidas de otras. El cobro/entrega en destino sigue restringido a
    origen distinto (ver _order_is_accessible_for_destination_actions).
    """
    orders = Order.objects.filter(
        type_order='E',
        company=company_obj,
        encomienda__type_guide='R',
    )
    if dni:
        orders = orders.filter(
            orderaction__type='D',
            orderaction__client__clienttype__document_number=dni,
        )
    elif start_date and end_date:
        orders = orders.filter(_orders_in_local_date_range(start_date, end_date))

    delivery_filter = _normalize_delivery_filter(delivery_filter)
    if delivery_filter == 'delivered':
        orders = orders.filter(encomienda__type_commodity='E')
    elif delivery_filter == 'pending':
        orders = orders.filter(encomienda__type_commodity='S')

    return prefetch_orders_for_report(
        orders.select_related('orderbill').distinct()
    ).order_by('-transfer_date', '-id')


def _reparto_order_values(order_set, subsidiary_obj=None):
    rows = _reception_order_values(order_set)
    orders_by_id = {order.id: order for order in order_set}
    subsidiary_id = subsidiary_obj.id if subsidiary_obj is not None else None
    for row in rows:
        order_obj = orders_by_id[row['id']]
        encomienda = order_obj.encomienda
        delivery = encomienda.delivery_destination
        origin_id = encomienda.office_origin_id or order_obj.subsidiary_id
        is_own_origin = subsidiary_id is not None and origin_id == subsidiary_id
        can_operate = not is_own_origin
        row.update({
            'destiny_label': encomienda.effective_destination_label(),
            'address_delivery': (encomienda.address_delivery or '').strip(),
            'delivery_destination_name': (delivery.name if delivery else '') or '',
            'is_own_origin': is_own_origin,
            'can_operate': can_operate,
        })
    return rows


def reparto_report(request):
    """Reporte de encomiendas REPARTO (emitidas aquí o recibidas de otras sedes)."""
    user_obj = request.user
    subsidiary_obj = get_subsidiary_by_user(user_obj)
    company_obj = user_obj.companyuser.company_rotation
    date_now = timezone.localdate()

    if not (company_obj and company_obj.allow_reparto):
        if request.method == 'GET':
            return HttpResponseForbidden('La empresa no tiene habilitado el permiso de encomiendas de reparto.')
        return JsonResponse(
            {'error': 'La empresa no tiene habilitado el permiso de encomiendas de reparto.'},
            status=HTTPStatus.FORBIDDEN,
        )

    if request.method == 'GET':
        return render(request, 'comercial/reparto_report.html', {
            'date_now': date_now.strftime('%Y-%m-%d'),
            'month_start': date_now.replace(day=1).strftime('%Y-%m-%d'),
            'subsidiary': subsidiary_obj,
            'type_commodity_choices': TYPE_COMMODITY_CHOICES,
        })

    start_date_raw = (request.POST.get('start-date') or '').strip()
    end_date_raw = (request.POST.get('end-date') or '').strip()
    dni = ''.join(ch for ch in (request.POST.get('dni') or '').strip() if ch.isdigit())
    delivery_filter = _normalize_delivery_filter(request.POST.get('delivery-status'))

    if dni and len(dni) != 8:
        return JsonResponse(
            {'error': 'El DNI del destinatario debe contener exactamente 8 dígitos.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    start_date = end_date = None
    if not dni:
        try:
            start_date = date.fromisoformat(start_date_raw)
            end_date = date.fromisoformat(end_date_raw)
        except ValueError:
            return JsonResponse(
                {'error': 'Seleccione un rango de fechas válido o ingrese el DNI del destinatario.'},
                status=HTTPStatus.BAD_REQUEST,
            )
        if start_date > end_date:
            return JsonResponse(
                {'error': 'La fecha inicial no puede ser posterior a la fecha final.'},
                status=HTTPStatus.BAD_REQUEST,
            )

    order_set = list(_reparto_orders(
        subsidiary_obj, company_obj, start_date, end_date, dni, delivery_filter,
    ))
    rows = _reparto_order_values(order_set, subsidiary_obj)
    grid = loader.get_template('comercial/reparto_report_grid.html').render({
        'order_set': rows,
        'count': len(rows),
        'subsidiary': subsidiary_obj,
        'dni': dni,
        'f1': start_date,
        'f2': end_date,
        'delivery_filter': delivery_filter,
    }, request)
    return JsonResponse({'grid': grid, 'count': len(rows)}, status=HTTPStatus.OK)


# Grupos del reporte total. El color de cada uno vive en la clase CSS
# .rv-total-group-<css>; no se hardcodea hex aquí para no romper el tema.
TOTAL_REPORT_GROUPS = (
    {
        'code': 'O',
        'css': 'oficina',
        'label': 'Encomiendas de oficina',
        'short': 'Oficina',
        'icon': 'fa-building',
    },
    {
        'code': 'R',
        'css': 'reparto',
        'label': 'Encomiendas de reparto',
        'short': 'Reparto',
        'icon': 'fa-truck',
    },
)


def _active_total_report_groups(company_obj):
    if company_obj and company_obj.allow_reparto:
        return TOTAL_REPORT_GROUPS
    return tuple(group for group in TOTAL_REPORT_GROUPS if group['code'] != 'R')


def _normalize_type_guide_filter(value):
    raw = (value or '').strip().upper()
    return raw if raw in ('O', 'R') else ''


def _total_report_orders(
    subsidiary_obj, company_obj, start_date=None, end_date=None, dni='',
    type_guide='', way_to_pay='', user_selected='', origin_subsidiary='',
    delivery_filter='all',
):
    """
    Todas las encomiendas de la empresa en el rango, sin separar OFICINA de REPARTO.
    La partición por tipo de guía se hace en Python para que ambos grupos provengan
    de una sola consulta y los totales sean consistentes entre ellos.
    """
    active_groups = _active_total_report_groups(company_obj)
    orders = Order.objects.filter(
        type_order='E',
        company=company_obj,
        encomienda__type_guide__in=[group['code'] for group in active_groups],
    )
    if dni:
        orders = orders.filter(
            orderaction__type='D',
            orderaction__client__clienttype__document_number=dni,
        )
    elif start_date and end_date:
        orders = orders.filter(_orders_in_local_date_range(start_date, end_date))

    type_guide = _normalize_type_guide_filter(type_guide)
    if type_guide:
        orders = orders.filter(encomienda__type_guide=type_guide)

    way_to_pay = (way_to_pay or '').strip()
    if way_to_pay and way_to_pay.upper() not in ('T', 'ALL'):
        orders = orders.filter(way_to_pay=way_to_pay)

    user_selected = (user_selected or '').strip()
    if user_selected.isdigit():
        orders = orders.filter(user_id=int(user_selected))

    # El origen real es office_origin y, si no se registro, la sede de la orden.
    origin_subsidiary = (origin_subsidiary or '').strip()
    if origin_subsidiary.isdigit():
        origin_id = int(origin_subsidiary)
        orders = orders.filter(
            Q(encomienda__office_origin_id=origin_id)
            | Q(encomienda__office_origin_id__isnull=True, subsidiary_id=origin_id)
        )

    delivery_filter = _normalize_delivery_filter(delivery_filter)
    if delivery_filter == 'delivered':
        orders = orders.filter(encomienda__type_commodity='E')
    elif delivery_filter == 'pending':
        orders = orders.filter(encomienda__type_commodity='S')

    return prefetch_orders_for_report(
        orders.select_related('orderbill').distinct()
    ).order_by('-transfer_date', '-id')


def _total_report_row_values(order_set, subsidiary_obj=None):
    """
    Filas del reporte total con los datos de destino de cada guía.

    Replica el enriquecimiento de _reception_order_values / _reparto_order_values
    pero resolviendo en lote lo que allí se consulta orden por orden. Este reporte
    abarca todas las encomiendas de la empresa, así que el N+1 de la versión
    original convertía la consulta en varios minutos contra una BD remota.
    """
    orders_by_id = {order.id: order for order in order_set}
    recipients = _batch_destination_recipients(order_set)
    documents = _batch_client_documents(recipients.values())
    groups_by_code = {group['code']: group for group in TOTAL_REPORT_GROUPS}
    subsidiary_id = subsidiary_obj.id if subsidiary_obj is not None else None

    rows = get_order_comodity_values(
        order_set, totals=_batch_order_totals(order_set),
    )
    for row in rows:
        order_obj = orders_by_id[row['id']]
        encomienda = order_obj.encomienda
        recipient_action = recipients.get(row['id'])
        recipient = recipient_action.client if recipient_action else None
        document = documents.get(recipient_action.client_id) if recipient_action else None
        order_bill = getattr(order_obj, 'orderbill', None)
        origin_office = encomienda.office_origin
        type_commodity = encomienda.type_commodity or 'S'
        origin_id = encomienda.office_origin_id or order_obj.subsidiary_id
        code = (encomienda.type_guide or 'O').upper()
        group = groups_by_code.get(code) or groups_by_code['O']

        row.update({
            'origin_office': (
                (origin_office.name or origin_office.short_name) if origin_office else '—'
            ),
            'recipient_document': document[1] if document else '',
            'recipient_document_type': document[0] if document else '',
            'recipient_phone': recipient.phone if recipient else '',
            'status_transport_code': encomienda.status_transport,
            'status_transport_label': encomienda.get_status_transport_display(),
            'type_commodity': type_commodity,
            'type_commodity_label': encomienda.get_type_commodity_display(),
            'is_cash': order_obj.way_to_pay == 'C',
            'is_delivered': type_commodity == 'E',
            'can_collect': (
                order_obj.status != 'A'
                and order_obj.way_to_pay == 'D'
                and order_bill is None
            ),
            'bill_pdf_available': order_bill is not None and order_bill.status == 'E',
            'destiny_label': encomienda.effective_destination_label(),
            'address_delivery': (encomienda.address_delivery or '').strip(),
            'delivery_destination_name': (
                (encomienda.delivery_destination.name
                 if encomienda.delivery_destination_id else '') or ''
            ),
            'is_own_origin': subsidiary_id is not None and origin_id == subsidiary_id,
            'type_guide': group['code'],
            'type_guide_label': encomienda.get_type_guide_display(),
            'group_css': group['css'],
            'group_short': group['short'],
            'order_code_track': (encomienda.code_track or '').strip(),
        })
    return rows


def _row_counts_for_totals(row):
    """La fila suma al reporte: se excluyen anuladas y canjes de encomienda."""
    return row.get('status') != 'A' and not row.get('type_commodity_destiny')


def _total_report_group_totals(rows):
    total_cash, total_destination = _report_payment_totals(rows)
    valid = [row for row in rows if _row_counts_for_totals(row)]
    return {
        'count': len(rows),
        'total_cash': total_cash,
        'total_destination': total_destination,
        'total': total_cash + total_destination,
        'pending': sum(1 for row in valid if row.get('type_commodity') == 'S'),
        'delivered': sum(1 for row in valid if row.get('type_commodity') == 'E'),
        'interned': sum(1 for row in valid if row.get('type_commodity') == 'I'),
        'cancelled': sum(1 for row in rows if row.get('status') == 'A'),
    }


def _total_report_group_rows(rows, company_obj=None):
    """Agrupa las filas por tipo de guía conservando el orden de TOTAL_REPORT_GROUPS."""
    grouped = []
    for group in _active_total_report_groups(company_obj):
        items = [row for row in rows if row.get('type_guide') == group['code']]
        grouped.append(dict(group, rows=items, **_total_report_group_totals(items)))
    return grouped


def total_commodity_report(request):
    """Reporte total: encomiendas de OFICINA y de REPARTO en una sola tabla por grupos."""
    user_obj = request.user
    subsidiary_obj = get_subsidiary_by_user(user_obj)
    company_obj = user_obj.companyuser.company_rotation
    date_now = timezone.localdate()

    if request.method == 'GET':
        # Arranca en el dia de hoy y acotado a la sede del usuario: es el uso
        # mas frecuente y el rango se amplía desde ahi si hace falta.
        # La sede activa siempre debe poder quedar seleccionada, aunque este
        # deshabilitada o aun no tenga serie para la empresa.
        subsidiary_filter = Q(serials__company=company_obj, is_enabled=True)
        if subsidiary_obj:
            subsidiary_filter |= Q(id=subsidiary_obj.id)
        subsidiaries_set = Subsidiary.objects.filter(subsidiary_filter).distinct()

        allow_reparto = bool(company_obj and company_obj.allow_reparto)
        type_guide_choices = [
            item for item in GUIDE_TYPE_CHOICES
            if allow_reparto or item[0] != 'R'
        ]
        return render(request, 'comercial/total_commodity_report.html', {
            'date_now': date_now.strftime('%Y-%m-%d'),
            'subsidiary': subsidiary_obj,
            'company': company_obj,
            'allow_reparto': allow_reparto,
            'type_guide_choices': type_guide_choices,
            'way_to_pay_choices': WAY_TO_PAY_CHOICES,
            'subsidiaries_set': subsidiaries_set.order_by('name'),
            'user_set': UserSubsidiary.objects.filter(
                subsidiary=subsidiary_obj, rol__in=['A', 'O'], user__is_active=True,
            ).select_related('user'),
        })

    start_date_raw = (request.POST.get('start-date') or '').strip()
    end_date_raw = (request.POST.get('end-date') or '').strip()
    dni = ''.join(ch for ch in (request.POST.get('dni') or '').strip() if ch.isdigit())
    type_guide = _normalize_type_guide_filter(request.POST.get('type-guide'))
    way_to_pay = (request.POST.get('way_to_pay') or '').strip()
    user_selected = (request.POST.get('user') or '').strip()
    delivery_filter = _normalize_delivery_filter(request.POST.get('delivery-status') or 'all')
    origin_subsidiary = (request.POST.get('origin-subsidiary') or '').strip()

    if dni and len(dni) != 8:
        return JsonResponse(
            {'error': 'El DNI del destinatario debe contener exactamente 8 dígitos.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    start_date = end_date = None
    if not dni:
        try:
            start_date = date.fromisoformat(start_date_raw)
            end_date = date.fromisoformat(end_date_raw)
        except ValueError:
            return JsonResponse(
                {'error': 'Seleccione un rango de fechas válido o ingrese el DNI del destinatario.'},
                status=HTTPStatus.BAD_REQUEST,
            )
        if start_date > end_date:
            return JsonResponse(
                {'error': 'La fecha inicial no puede ser posterior a la fecha final.'},
                status=HTTPStatus.BAD_REQUEST,
            )

    order_set = list(_total_report_orders(
        subsidiary_obj, company_obj, start_date, end_date, dni,
        type_guide, way_to_pay, user_selected, origin_subsidiary, delivery_filter,
    ))

    rows = _total_report_row_values(order_set, subsidiary_obj)
    groups = _total_report_group_rows(rows, company_obj)
    grand_total_cash = sum((group['total_cash'] for group in groups), decimal.Decimal('0.00'))
    grand_total_destination = sum(
        (group['total_destination'] for group in groups), decimal.Decimal('0.00'),
    )

    grid = loader.get_template('comercial/total_commodity_report_grid.html').render({
        'groups': groups,
        'count': len(rows),
        'subsidiary': subsidiary_obj,
        'company': company_obj,
        'dni': dni,
        'f1': start_date,
        'f2': end_date,
        'type_guide': type_guide,
        'way_to_pay': report_filter_url_value(way_to_pay),
        'user_selected': report_filter_url_value(user_selected),
        'origin_subsidiary': origin_subsidiary,
        'delivery_filter': delivery_filter,
        'total_cash': grand_total_cash.quantize(
            decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN,
        ),
        'total_destination': grand_total_destination.quantize(
            decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN,
        ),
        'total_general': (grand_total_cash + grand_total_destination).quantize(
            decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN,
        ),
    }, request)
    return JsonResponse({'grid': grid, 'count': len(rows)}, status=HTTPStatus.OK)


def _order_is_accessible_for_destination_actions(order_obj, subsidiary_obj):
    """
    True si la sede puede cobrar/entregar la orden:
    - OFICINA: office_destination = sede activa
    - REPARTO: type_guide R y origen distinto de la sede activa
    """
    try:
        encomienda = order_obj.encomienda
    except ObjectDoesNotExist:
        return False
    if encomienda.type_guide == 'R':
        origin_id = encomienda.office_origin_id
        if origin_id is None:
            origin_id = order_obj.subsidiary_id
        return origin_id != subsidiary_obj.id
    return encomienda.office_destination_id == subsidiary_obj.id


def _get_destination_side_order(order_id, company_obj, subsidiary_obj, *, for_update=False, select_related=None):
    """Obtiene una orden accesible desde recepción (OFICINA) o reporte REPARTO."""
    related = select_related or (
        'company', 'encomienda__office_destination', 'encomienda__office_origin',
        'encomienda__delivery_destination',
    )
    if for_update:
        # PostgreSQL rechaza FOR UPDATE sobre el lado anulable de un OUTER JOIN
        # (office_origin / office_destination / delivery_destination son null=True).
        # Bloquear solo Order; encomienda basta para validar acceso y actualizar estado.
        qs = (
            Order.objects
            .select_related('encomienda')
            .select_for_update(of=('self',))
        )
    else:
        qs = Order.objects.select_related(*related)
    order_obj = qs.get(
        pk=int(order_id),
        type_order='E',
        company=company_obj,
    )
    if not _order_is_accessible_for_destination_actions(order_obj, subsidiary_obj):
        raise Order.DoesNotExist
    return order_obj


def _order_collect_amount(order_obj):
    """Importe a cobrar: total de detalles o total de la orden, siempre a 2 decimales."""
    amount = order_obj.sum_total_details()
    if amount is None or amount == 0:
        amount = order_obj.total or decimal.Decimal('0')
    return decimal.Decimal(amount).quantize(decimal.Decimal('0.01'), rounding=decimal.ROUND_HALF_EVEN)


def _is_destination_payment_collected(order_obj):
    """
    Indica si un pago destino ya se cobró en la sede de destino.

    No se usa way_to_pay (debe permanecer 'D'): el cobro queda registrado
    con OrderBill y el CashFlow de entrada en la caja del destino.
    """
    if getattr(order_obj, 'orderbill', None) is not None:
        return True
    if OrderBill.objects.filter(order_id=order_obj.pk).exists():
        return True
    return CashFlow.objects.filter(order_id=order_obj.pk, type='E').exists()


def _get_generic_billing_client():
    """Cliente genérico CLIENTES VARIOS (00000000) para cobros en destino sin DNI."""
    client_type = (
        ClientType.objects.filter(document_number=GENERIC_BILLING_DOCUMENT)
        .select_related('client')
        .first()
    )
    if not client_type or not client_type.client_id:
        raise ValueError(
            'No se encontró el cliente genérico CLIENTES VARIOS (00000000). '
            'Regístrelo para cobrar encomiendas sin DNI.'
        )
    return client_type.client


def _generic_billing_client_payload():
    try:
        client = _get_generic_billing_client()
    except ValueError:
        return {
            'names': GENERIC_BILLING_NAME,
            'document_type': GENERIC_BILLING_DOCUMENT_TYPE,
            'document_number': GENERIC_BILLING_DOCUMENT,
            'address': '',
        }
    client_type = client.clienttype_set.select_related('document_type').first()
    address_obj = client.clientaddress_set.first()
    return {
        'names': ((client.names or GENERIC_BILLING_NAME).strip().upper()),
        'document_type': ui_document_code(
            client_type.document_type_id if client_type else GENERIC_BILLING_DOCUMENT_TYPE
        ) or GENERIC_BILLING_DOCUMENT_TYPE,
        'document_number': (
            (client_type.document_number if client_type else '') or GENERIC_BILLING_DOCUMENT
        ),
        'address': ((address_obj.address if address_obj else '') or ''),
    }


def _destination_billing_client_payload(recipient):
    """Datos de facturación: si no hay DNI, usa CLIENTES VARIOS."""
    client_type = (
        recipient.clienttype_set.select_related('document_type').first()
        if recipient else None
    )
    document_number = ((client_type.document_number if client_type else '') or '').strip()
    if not document_number:
        return _generic_billing_client_payload(), True
    address_obj = recipient.clientaddress_set.first() if recipient else None
    return {
        'names': (recipient.names if recipient else '') or '',
        'document_type': (
            ui_document_code(client_type.document_type_id) if client_type else GENERIC_BILLING_DOCUMENT_TYPE
        ),
        'document_number': document_number,
        'address': (address_obj.address if address_obj else '') or '',
    }, False


def _resolve_billing_client(*, names, document_type_code, document_number, address=''):
    """Crea o actualiza el cliente de facturación con los datos editados en el modal."""
    names = (names or '').strip().upper()
    document_type_code = ui_document_code(document_type_code)
    document_number = (document_number or '').strip().upper()
    address = (address or '').strip().upper()

    if not document_number or document_number == GENERIC_BILLING_DOCUMENT:
        return _get_generic_billing_client()

    if not names:
        raise ValueError('Ingrese el nombre o razón social del cliente.')
    if document_type_code not in ('01', '04', '06', '07'):
        raise ValueError('Seleccione un tipo de documento válido.')
    if document_type_code == '01' and len(document_number) != 8:
        raise ValueError('El DNI debe contener exactamente 8 dígitos.')
    if document_type_code == '06' and len(document_number) != 11:
        raise ValueError('El RUC debe contener exactamente 11 dígitos.')

    document_type = get_document_type(document_type_code)
    client_type = ClientType.objects.filter(document_number=document_number).select_related('client').first()
    if client_type:
        client_obj = client_type.client
        client_obj.names = names
        client_obj.save(update_fields=['names'])
        if client_type.document_type_id != document_type.id:
            client_type.document_type = document_type
            client_type.save(update_fields=['document_type'])
    else:
        nationality_obj = Nationality.objects.filter(id='9589').first() if document_type_code == '01' else None
        client_obj = Client(names=names, nationality=nationality_obj)
        client_obj.save()
        ClientType.objects.create(
            client=client_obj,
            document_number=document_number,
            document_type=document_type,
        )

    if address:
        address_obj = client_obj.clientaddress_set.first()
        if address_obj:
            address_obj.address = address
            address_obj.save(update_fields=['address'])
        else:
            ClientAddress.objects.create(client=client_obj, address=address)

    return client_obj


def reception_billing_data(request):
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    subsidiary_obj = get_subsidiary_by_user(request.user)
    company_obj = request.user.companyuser.company_rotation
    try:
        order_obj = _get_destination_side_order(
            request.GET.get('order_id', 0),
            company_obj,
            subsidiary_obj,
            select_related=(
                'company', 'encomienda__office_destination', 'encomienda__office_origin',
                'encomienda__delivery_destination',
            ),
        )
    except (Order.DoesNotExist, TypeError, ValueError):
        return JsonResponse(
            {'error': 'La encomienda no existe o no está disponible para su sede.'},
            status=HTTPStatus.NOT_FOUND,
        )

    if (
        order_obj.status == 'A'
        or order_obj.way_to_pay != 'D'
        or _is_destination_payment_collected(order_obj)
    ):
        return JsonResponse(
            {'error': 'La encomienda ya fue cobrada o no está pendiente de pago en destino.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    recipient_action = _destination_recipient(order_obj)
    recipient = recipient_action.client if recipient_action else None
    client_payload, used_generic_client = _destination_billing_client_payload(recipient)
    serials = {
        row.document_type: row.serial
        for row in SubsidiarySerial.objects.filter(
            subsidiary=subsidiary_obj,
            company=company_obj,
            service_type='E',
            document_type__in=['B', 'F'],
            active=True,
        )
    }
    cash_obj = get_open_cash_for_subsidiary(subsidiary_obj, timezone.localdate())
    amount = _order_collect_amount(order_obj)
    encomienda = order_obj.encomienda
    origin = encomienda.office_origin

    return JsonResponse({
        'order_id': order_obj.id,
        'order_number': _order_service_label(order_obj),
        'amount': f'{amount:.2f}',
        'origin_office': (origin.name or origin.short_name) if origin else '—',
        'type_commodity': encomienda.type_commodity or 'S',
        'type_commodity_choices': [
            {'code': code, 'label': label.title()} for code, label in TYPE_COMMODITY_CHOICES
        ],
        'delivery_url': (
            reverse('comercial:print_ticket_order_commodity', kwargs={'pk': order_obj.id})
            + '?delivery=1&download=1'
        ),
        'sender': _client_party_payload(_order_sender(order_obj)),
        'recipient': _client_party_payload(recipient_action),
        'client': client_payload,
        'used_generic_client': used_generic_client,
        'document_types': [
            {'id': '01', 'label': 'DNI'},
            {'id': '06', 'label': 'RUC'},
            {'id': '04', 'label': 'C. Extranjería'},
            {'id': '07', 'label': 'Pasaporte'},
        ],
        'serials': {
            'B': serials.get('B', ''),
            'F': serials.get('F', ''),
        },
        'cash': {
            'is_open': bool(cash_obj),
            'name': cash_obj.name if cash_obj else '',
            'message': (
                f'La caja “{cash_obj.name}” está abierta y validada para hoy. '
                'El cobro se registrará automáticamente como una entrada.'
                if cash_obj else
                'No existe una caja abierta y validada para hoy. Apertúrela en Finanzas → Caja y gastos antes de cobrar.'
            ),
        },
    }, status=HTTPStatus.OK)


def reception_delivery_data(request):
    """Datos del modal de entrega para encomiendas al contado."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    subsidiary_obj = get_subsidiary_by_user(request.user)
    company_obj = request.user.companyuser.company_rotation
    try:
        order_id = int(request.GET.get('order_id', 0))
        order_obj = Order.objects.select_related(
            'company', 'orderbill',
            'encomienda__office_destination', 'encomienda__office_origin',
            'encomienda__delivery_destination',
        ).prefetch_related(
            'orderdetail_set__unit',
            Prefetch(
                'orderaction_set',
                queryset=OrderAction.objects.select_related('client', 'order_addressee').prefetch_related(
                    'client__clienttype_set__document_type',
                ),
            ),
        ).get(
            pk=order_id,
            type_order='E',
            company=company_obj,
        )
        if not _order_is_accessible_for_destination_actions(order_obj, subsidiary_obj):
            raise Order.DoesNotExist
    except (Order.DoesNotExist, TypeError, ValueError):
        return JsonResponse(
            {'error': 'La encomienda no existe o no está disponible para su sede.'},
            status=HTTPStatus.NOT_FOUND,
        )

    if order_obj.status == 'A':
        return JsonResponse(
            {'error': 'La encomienda está anulada.'},
            status=HTTPStatus.BAD_REQUEST,
        )
    if order_obj.way_to_pay != 'C':
        return JsonResponse(
            {'error': 'Esta acción aplica solo a encomiendas al contado.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    encomienda = order_obj.encomienda
    origin = encomienda.office_origin
    destination = encomienda.office_destination
    order_bill = getattr(order_obj, 'orderbill', None)
    bill_available = order_bill is not None and order_bill.status == 'E'
    details = []
    for detail in order_obj.orderdetail_set.all():
        unit_label = ''
        if detail.unit_id:
            unit_label = detail.unit.description or detail.unit.name or ''
        details.append({
            'description': (detail.description or 'Encomienda').upper(),
            'quantity': float(detail.quantity or 0),
            'weight': float(detail.weight or 0) if detail.weight is not None else None,
            'unit': unit_label.upper(),
        })

    if encomienda.type_guide == 'R':
        destination_office = encomienda.effective_destination_label()
    else:
        destination_office = (
            (destination.name or destination.short_name) if destination else '—'
        )

    return JsonResponse({
        'order_id': order_obj.id,
        'order_number': _order_service_label(order_obj),
        'amount': f'{_order_collect_amount(order_obj):.2f}',
        'way_to_pay_label': (order_obj.get_way_to_pay_display() or '').title(),
        'origin_office': (origin.name or origin.short_name) if origin else '—',
        'destination_office': destination_office,
        'transfer_date': order_obj.transfer_date.strftime('%d/%m/%Y') if order_obj.transfer_date else '—',
        'create_date': (
            timezone.localtime(order_obj.create_at).strftime('%d/%m/%Y %I:%M %p')
            if order_obj.create_at else '—'
        ),
        'status_transport_label': encomienda.get_status_transport_display(),
        'type_guide_label': encomienda.get_type_guide_display(),
        'observation': (order_obj.observation or '').strip(),
        'type_commodity': encomienda.type_commodity or 'S',
        'type_commodity_choices': [
            {'code': code, 'label': label.title()} for code, label in TYPE_COMMODITY_CHOICES
        ],
        'delivery_url': (
            reverse('comercial:print_ticket_order_commodity', kwargs={'pk': order_obj.id})
            + '?delivery=1&download=1'
        ),
        'order_service_url': reverse(
            'comercial:print_ticket_order_commodity', kwargs={'pk': order_obj.id},
        ),
        'bill_pdf_available': bill_available,
        'bill_label': (
            f'{(order_obj.get_type_document_display() or "").title()} '
            f'{order_obj.serial or ""}-{order_obj.correlative_sale or ""}'
        ).strip() if bill_available else '',
        'bill_pdf_url': (
            reverse('comercial:print_bill_order_commodity', kwargs={'pk': order_obj.id})
            if bill_available else ''
        ),
        'sender': _client_party_payload(_order_sender(order_obj)),
        'recipient': _client_party_payload(_destination_recipient(order_obj)),
        'details': details,
    }, status=HTTPStatus.OK)


def update_reception_type_commodity(request):
    """Actualiza el estado type_commodity desde recepción (contado o destino)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    subsidiary_obj = get_subsidiary_by_user(request.user)
    company_obj = request.user.companyuser.company_rotation
    type_commodity = (request.POST.get('type_commodity') or '').strip().upper()

    try:
        with transaction.atomic():
            order_obj = _get_destination_side_order(
                request.POST.get('order_id', 0),
                company_obj,
                subsidiary_obj,
                for_update=True,
                select_related=('encomienda', 'encomienda__office_origin', 'encomienda__office_destination'),
            )
            if order_obj.status == 'A':
                raise ValueError('No se puede actualizar una encomienda anulada.')
            code = _apply_reception_type_commodity(order_obj.encomienda, type_commodity)
    except Order.DoesNotExist:
        return JsonResponse(
            {'error': 'La encomienda no existe o no pertenece a su sede.'},
            status=HTTPStatus.NOT_FOUND,
        )
    except (TypeError, ValueError) as exc:
        return JsonResponse({'error': str(exc)}, status=HTTPStatus.BAD_REQUEST)

    label = dict(TYPE_COMMODITY_CHOICES).get(code, code)
    return JsonResponse({
        'message': f'Estado actualizado a “{label.title()}”.',
        'order_id': order_obj.id,
        'type_commodity': code,
        'type_commodity_label': label.title(),
        'is_delivered': code == 'E',
        'delivery_url': (
            reverse('comercial:print_ticket_order_commodity', kwargs={'pk': order_obj.id})
            + '?delivery=1&download=1'
        ),
    }, status=HTTPStatus.OK)


def collect_destination_payment(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    document_type = (request.POST.get('document_type') or '').strip().upper()
    if document_type not in ('B', 'F'):
        return JsonResponse(
            {'error': 'Seleccione boleta o factura.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    payment_method = (request.POST.get('payment_method') or '').strip().upper()
    payment_method_codes = {code for code, _ in PAYMENT_METHOD_CHOICES}
    if payment_method not in payment_method_codes:
        return JsonResponse(
            {'error': 'Seleccione el tipo de pago (efectivo, tarjeta, yape o transferencia).'},
            status=HTTPStatus.BAD_REQUEST,
        )

    type_commodity = (request.POST.get('type_commodity') or 'S').strip().upper()
    subsidiary_obj = get_subsidiary_by_user(request.user)
    company_obj = request.user.companyuser.company_rotation
    today = timezone.localdate()

    try:
        with transaction.atomic():
            order_obj = _get_destination_side_order(
                request.POST.get('order_id', 0),
                company_obj,
                subsidiary_obj,
                for_update=True,
                select_related=('encomienda', 'encomienda__office_origin', 'encomienda__office_destination'),
            )

            if order_obj.status == 'A':
                raise ValueError('No se puede cobrar una encomienda anulada.')
            if order_obj.way_to_pay != 'D' or _is_destination_payment_collected(order_obj):
                raise ValueError('La encomienda ya fue cobrada o no está pendiente de pago en destino.')

            cash_obj = get_open_cash_for_subsidiary(subsidiary_obj, today)
            if not cash_obj:
                raise ValueError(
                    'No existe una caja abierta y validada para hoy. '
                    'Apertúrela en Finanzas → Caja y gastos antes de confirmar el cobro.'
                )

            client_names = (request.POST.get('client_names') or '').strip()
            client_document_type = (request.POST.get('client_document_type') or '').strip()
            client_document_number = (request.POST.get('client_document_number') or '').strip()
            client_address = (request.POST.get('client_address') or '').strip()

            billing_client = _resolve_billing_client(
                names=client_names,
                document_type_code=client_document_type,
                document_number=client_document_number,
                address=client_address,
            )
            if document_type == 'F':
                if ui_document_code(client_document_type) != '06' or len(client_document_number) != 11:
                    raise ValueError('Para emitir factura, el cliente debe tener un RUC válido.')
                if not client_address:
                    raise ValueError('Para emitir factura, indique la dirección del cliente.')

            serial_record = SubsidiarySerial.objects.select_for_update().filter(
                subsidiary=subsidiary_obj,
                company=company_obj,
                service_type='E',
                document_type=document_type,
                active=True,
            ).first()
            if not serial_record or not serial_record.serial:
                raise ValueError(
                    f'La sede {subsidiary_obj.name} no tiene una serie activa de '
                    f'{"boleta" if document_type == "B" else "factura"}.'
                )

            correlative = str(serial_record.correlative + 1).zfill(4)
            api_kwargs = {
                'billing_client': billing_client,
                'serial_override': serial_record.serial,
                'correlative_override': correlative,
                'emission_date': today,
            }
            if document_type == 'F':
                result = send_bill_commodity_fact(request, order_obj.id, **api_kwargs)
            else:
                result = send_receipt_commodity_fact(request, order_obj.id, **api_kwargs)

            if not result.get('success'):
                details = result.get('errors') or result.get('error') or result.get('message')
                raise RuntimeError(str(details or '4Fact rechazó la emisión del comprobante.'))

            # way_to_pay permanece 'D': el dinero entra a la caja del destino (CashFlow)
            # y el cobro se valida con OrderBill, no cambiando la forma de pago a contado.
            order_obj.type_document = document_type
            order_obj.serial = serial_record.serial
            order_obj.correlative_sale = correlative
            order_obj.client = billing_client
            order_obj.payment_method = payment_method
            order_obj.save(update_fields=[
                'type_document', 'serial', 'correlative_sale', 'client', 'payment_method', 'update_at',
            ])

            serial_record.correlative = int(correlative)
            serial_record.save(update_fields=['correlative'])

            OrderBill.objects.create(
                order=order_obj,
                serial=serial_record.serial,
                type=result.get('tipo_de_comprobante') or ('1' if document_type == 'F' else '2'),
                user=request.user,
                n_receipt=int(correlative),
                status='E',
                created_at=timezone.now(),
                invoice_id=result.get('operationId') or 0,
                company=company_obj,
            )

            total = _order_collect_amount(order_obj)
            save_cash_flow(
                cash_obj=cash_obj,
                order_obj=order_obj,
                user_obj=request.user,
                cash_flow_transact_date=today,
                cash_flow_description=(
                    f'COBRO EN DESTINO OS {_order_service_label(order_obj)} '
                    f'- {serial_record.serial}-{correlative}'
                )[:100],
                cash_flow_type='E',
                cash_flow_total=total,
                document_type_attached=document_type,
            )

            applied_type = _apply_reception_type_commodity(order_obj.encomienda, type_commodity)

    except Order.DoesNotExist:
        return JsonResponse(
            {'error': 'La encomienda no existe o no pertenece a su sede.'},
            status=HTTPStatus.NOT_FOUND,
        )
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=HTTPStatus.BAD_REQUEST)
    except RuntimeError as exc:
        return JsonResponse(
            {'error': f'No se pudo emitir el comprobante en 4Fact: {exc}'},
            status=HTTPStatus.BAD_GATEWAY,
        )

    type_label = dict(TYPE_COMMODITY_CHOICES).get(applied_type, applied_type)
    return JsonResponse({
        'message': (
            f'Cobro registrado correctamente en la caja “{cash_obj.name}”. '
            f'El comprobante {serial_record.serial}-{correlative} fue emitido satisfactoriamente. '
            f'Estado de encomienda: {type_label.title()}.'
        ),
        'order_id': order_obj.id,
        'document_number': f'{serial_record.serial}-{correlative}',
        'type_commodity': applied_type,
        'pdf_url': reverse('comercial:print_bill_order_commodity', kwargs={'pk': order_obj.id}),
    }, status=HTTPStatus.OK)


def check_commodity_destiny(o):
    type_commodity_destiny = False
    for oa in o.orderaction_set.all():
        if oa.type == 'D':
            if oa.client is None and oa.order_addressee.names == '':
                type_commodity_destiny = True
    return type_commodity_destiny


def _quantize_money(value):
    return decimal.Decimal(value).quantize(decimal.Decimal('0.00'),
                                           rounding=decimal.ROUND_HALF_EVEN)


def _order_row_total(order_obj, totals=None):
    """
    Importe de la fila. Reproduce Order.sum_total_details(): la suma de los
    detalles y, si no hay detalles, el total guardado en la orden.
    """
    if totals is not None:
        amount = totals.get(order_obj.id)
    else:
        amount = order_obj.sum_total_details()
    if amount is None:
        amount = order_obj.total or decimal.Decimal('0')
    return _quantize_money(amount)


def _batch_order_totals(order_set):
    """Suma de detalles de todas las órdenes en una sola consulta."""
    order_ids = [order.id for order in order_set]
    if not order_ids:
        return {}
    sums = dict(
        OrderDetail.objects
        .filter(order_id__in=order_ids)
        .values_list('order_id')
        .annotate(total_amount=Sum('amount'))
        .values_list('order_id', 'total_amount')
    )
    return {order_id: _quantize_money(amount) for order_id, amount in sums.items()}


def _batch_destination_recipients(order_set):
    """
    Destinatario principal por orden usando el orderaction_set ya prefetcheado.
    Mismo criterio que _destination_recipient: primero la acción 'D' con
    cliente registrado; si no, la primera acción 'D'.
    """
    recipients = {}
    for order_obj in order_set:
        addressees = [action for action in order_obj.orderaction_set.all() if action.type == 'D']
        with_client = next((action for action in addressees if action.client_id), None)
        recipients[order_obj.id] = with_client or (addressees[0] if addressees else None)
    return recipients


def _batch_client_documents(recipient_actions):
    """Documento del destinatario por cliente, en una sola consulta."""
    client_ids = {
        action.client_id for action in recipient_actions if action is not None and action.client_id
    }
    if not client_ids:
        return {}
    documents = {}
    queryset = ClientType.objects.filter(client_id__in=client_ids).order_by('id')
    for client_type in queryset:
        # setdefault replica el .first() por pk de la versión por orden.
        documents.setdefault(client_type.client_id, (
            client_type.document_type_id, client_type.document_number,
        ))
    return documents


def get_order_comodity_values(order_set=None, totals=None):
    """
    Normaliza las órdenes a filas de reporte.

    `totals` es opcional: si se entrega un mapa {order_id: Decimal} con la suma
    de los detalles, se evita un aggregate por orden. El reporte total lo usa
    porque consulta toda la empresa y el aggregate por orden lo hace inviable.
    """
    order_dict = []
    # cont_counted = 0
    for o in order_set:

        type_commodity_destiny = False

        item_detail_order = []
        item_route_destiny = []
        item_action_addressee = []
        item_action_sender = []
        item_set_employee = []

        for od in o.orderdetail_set.all():
            item_detail = {
                'id': od.id,
                'quantity': od.quantity,
                'unit_id': od.unit.id if od.unit_id else None,
                'weight': od.weight,
                'unit_description': (od.unit.description or od.unit.name) if od.unit_id else 'SIN UND',
                'description': od.description
            }

            item_detail_order.append(item_detail)

        destiny_label = get_service_destiny_label(o)
        if destiny_label != '—':
            item_route_destiny.append({'id': 0, 'type': 'D', 'subsidiary': destiny_label})

        for oa in o.orderaction_set.all():

            if oa.type == 'D':
                if oa.client_id:
                    _client_names = oa.client.names or ''
                else:
                    _client_names = (oa.order_addressee.names if oa.order_addressee_id else '') or ''
                    if not _client_names:
                        type_commodity_destiny = True
                        _client_names = 'CANJE DE ENCOMIENDA'

                item_action_addressee.append({
                    'id': oa.id,
                    'client_names': _client_names,
                })

            elif oa.type == 'R':
                if oa.client_id:
                    _client_sender_names = oa.client.names or ''
                else:
                    _client_sender_names = (oa.order_addressee.names if oa.order_addressee_id else '') or ''

                item_action_sender.append({
                    'id': oa.id,
                    'client_names': _client_sender_names,
                })

        if o.truck_id:
            item_set_employee.append({
                'id': o.truck_id,
                'names': o.truck.license_plate,
            })

        order_bill = getattr(o, 'orderbill', None)
        # Pago destino cobrado en sede destino: se marca con OrderBill, sin cambiar way_to_pay.
        destination_collected = (
            o.way_to_pay == 'D'
            and order_bill is not None
            and order_bill.status == 'E'
        )

        order_item = {
            'id': o.id,
            'company': o.company.short_name if o.company_id else '',
            'transfer_date': o.transfer_date,
            'create_date': o.create_at,
            'order_service_number': _order_service_label(o),
            'type_document': o.type_document,
            'type_document_label': o.get_type_document_display(),
            'service_type': o.service_type,
            'service_type_label': o.get_service_type_display(),
            'serial': o.serial,
            'correlative_sale': o.correlative_sale,
            'total': _order_row_total(o, totals),
            'way_to_pay': o.way_to_pay,
            'way_to_pay_label': o.get_way_to_pay_display(),
            'destination_collected': destination_collected,
            'status': o.status,
            'status_label': o.get_status_display(),
            'status_transport': (
                o.encomienda.get_status_transport_display()
                if getattr(o, 'encomienda', None)
                else '—'
            ),
            'destiny_label': destiny_label,
            'user': o.user.username if o.user_id else '',
            'item_detail_order': item_detail_order,
            'item_route_destiny': item_route_destiny,
            'item_action_addressee': item_action_addressee,
            'item_action_sender': item_action_sender,
            'item_set_employee': item_set_employee,
            'type_commodity_destiny': type_commodity_destiny,
        }
        order_dict.append(order_item)

    return order_dict


def report_manifest_grid(request):
    if request.method == 'GET':
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        company_rotation_obj = user_obj.companyuser.company_rotation
        date_now = datetime.now().strftime("%Y-%m-%d")
        serials = get_serial_subsidiary_company(subsidiary_obj=subsidiary_obj,
                                                company_rotation_obj=company_rotation_obj)
        serial_commodity = serials.get('serial_commodity')
        programmings = get_programmings(False, subsidiary_obj=subsidiary_obj, company_obj=company_rotation_obj)
        # programmings = Programming.objects.filter(status__in=['P'], subsidiary=subsidiary_obj, departure_date=date_now).order_by('id')
        return render(request, 'comercial/report_manifest.html', {
            'date_now': date_now,
            'programmings': programmings,
            'serial': serial_commodity
        })

    elif request.method == 'POST':
        start_date = str(request.POST.get('start-date'))
        end_date = str(request.POST.get('end-date'))
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)

        if start_date == end_date:
            # op_set = OrderProgramming.objects.filter(manifest__subsidiary=subsidiary_obj, manifest__created_at__date=start_date, manifest__isnull=False).annotate(Sum('manifest_id')).first()
            manifest_set = Manifest.objects.filter(subsidiary=subsidiary_obj, created_at__date=start_date)
        else:
            manifest_set = Manifest.objects.filter(subsidiary=subsidiary_obj,
                                                   created_at__date__range=[start_date, end_date])
            # op_set = OrderProgramming.objects.filter(manifest__subsidiary=subsidiary_obj, manifest__created_at__date__range=[start_date, end_date], manifest__isnull=False).annotate(Sum('manifest_id')).first()

        has_rows = False
        if manifest_set:
            has_rows = True
        else:
            data = {'error': "No hay manifiestos registradas"}
            response = JsonResponse(data)
            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
            return response

        tpl = loader.get_template('comercial/report_manifest_grid.html')
        context = ({
            'manifest_set': manifest_set,
            'has_rows': has_rows
        })
        return JsonResponse({
            'grid': tpl.render(context, request),
        }, status=HTTPStatus.OK)


def get_truck(request):
    if request.method == 'GET':
        pk = request.GET.get('pk', '')

        truck_set = Truck.objects.filter(id=pk)
        truck_serialized_data = serializers.serialize('json', truck_set)
        return JsonResponse({
            'success': True,
            'truck_serialized': truck_serialized_data,
        })
    return JsonResponse({'error': True, 'message': 'Error de peticion.'})


def cancel_commodity(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)

    user_obj = request.user

    reason = str(request.POST.get('reason', '')).strip()
    if not reason:
        return JsonResponse({'error': 'Debe indicar el motivo de anulación.'},
                            status=HTTPStatus.BAD_REQUEST)

    try:
        order_obj = Order.objects.get(pk=int(request.POST.get('pk', 0)), type_order='E')
    except (Order.DoesNotExist, ValueError):
        return JsonResponse({'error': 'La encomienda no existe.'}, status=HTTPStatus.NOT_FOUND)

    if order_obj.status == 'A':
        return JsonResponse({'error': 'La encomienda ya está anulada.'},
                            status=HTTPStatus.BAD_REQUEST)

    message = 'Encomienda anulada correctamente.'

    # Boleta/factura emitida electrónicamente: primero se anula en SUNAT
    if order_obj.type_document in ('B', 'F') and OrderBill.objects.filter(order=order_obj.id).exists():
        r = annul_invoice(order_obj.id)
        if not r.get('success'):
            sunat_msg = (r.get('message') or '').strip()
            error_msg = sunat_msg or 'Error de anulación en SUNAT. Actualice o vuelva a intentarlo.'
            return JsonResponse(
                {'error': error_msg},
                status=HTTPStatus.INTERNAL_SERVER_ERROR)
        message = 'Encomienda anulada correctamente en SUNAT.'

    order_obj.status = 'A'
    order_obj.cancel_motive = reason
    order_obj.save()
    CashFlow.objects.filter(order=order_obj).delete()

    # Re-render de la grilla con los mismos filtros del reporte
    start_date = (request.POST.get('start-date') or '').strip()
    end_date = (request.POST.get('end-date') or '').strip()
    user_selected = request.POST.get('user')
    way_to_pay = request.POST.get('way_to_pay')
    destiny = request.POST.get('destiny')
    service_type = request.POST.get('service_type')

    subsidiary_obj = get_subsidiary_by_user(user_obj)
    order_set = filter_report_orders(
        subsidiary_obj, start_date, end_date,
        service_type=service_type,
        user_selected=user_selected,
        way_to_pay=way_to_pay,
        destiny=destiny,
    )
    order_dict = get_order_comodity_values(order_set=order_set)

    tpl = loader.get_template('comercial/report_services_grid.html')
    context = _report_grid_context(
        order_dict, start_date, end_date, user_selected, way_to_pay, destiny,
    )
    return JsonResponse({
        'message': message,
        'grid': tpl.render(context, request)
    }, status=HTTPStatus.OK)


def get_modal_change(request):
    if request.method == 'GET':
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        _subsidiary_origin = request.GET.get('_subsidiary_origin', '')
        _order_id = request.GET.get('_order_id', '')
        subsidiary_set = ''
        # if subsidiary_obj.id == 1:

        subsidiary_set = Subsidiary.objects.all().exclude(id=subsidiary_obj.id)

        tpl = loader.get_template('comercial/new_destiny_comodity.html')
        context = ({
            'subsidiary_set': subsidiary_set,
            'subsidiary_origin': _subsidiary_origin,
            'order_id': _order_id,
        })
        return JsonResponse({
            'grid': tpl.render(context, request),
        }, status=HTTPStatus.OK)


def change_destiny(request):
    if request.method == 'POST':
        order_id = request.POST.get('orden', '')
        new_destiny = int(request.POST.get('new_destiny', ''))
        new_subsidiary_destiny_obj = Subsidiary.objects.get(id=new_destiny)
        order_obj = Order.objects.get(id=int(order_id))
        commodity_obj = OrderCommodity.objects.filter(order=order_obj).first()
        if commodity_obj is None:
            commodity_obj = OrderCommodity(order=order_obj)
        commodity_obj.office_destination = new_subsidiary_destiny_obj
        commodity_obj.save()

        return JsonResponse({
            'message': 'Sucursal actualizada correctamente',
            'destiny': new_subsidiary_destiny_obj.name,
        }, status=HTTPStatus.OK)


def get_modal_way_pay(request):
    if request.method == 'GET':
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        way_to_pay = request.GET.get('way_to_pay', '')
        _order_id = request.GET.get('_order_id', '')
        tpl = loader.get_template('comercial/new_way_to_pay_modal.html')

        context = ({
            'choices_type_payments': Order._meta.get_field('way_to_pay').choices,
            'order_id': _order_id,
        })
        return JsonResponse({
            'grid': tpl.render(context, request),
        }, status=HTTPStatus.OK)


def change_way_to_pay(request):
    if request.method == 'POST':
        order_id = request.POST.get('orden', '')
        way_to_pay = str(request.POST.get('way_to_pay', ''))
        order_obj = Order.objects.get(id=int(order_id))
        order_obj.way_to_pay = way_to_pay
        order_obj.save()
        return JsonResponse({
            'message': 'Cambio actualizado correctamente',
            'way_to_pay': way_to_pay,
            'total': order_obj.total,
        }, status=HTTPStatus.OK)


def save_truck_exit(request):
    if request.method == 'GET':
        programming_id = request.GET.get('programming_id', '')
        truck_exit = request.GET.get('truck_exit', '')
        programming_obj = Programming.objects.get(id=int(programming_id))
        programming_obj.truck_exit = truck_exit
        programming_obj.save()

        return JsonResponse({
            'success': True,
        })
    return JsonResponse({'error': True, 'message': 'Error de peticion.'})


def check_bill(request):
    if request.method == 'GET':
        order_id = request.GET.get('order_id', '')
        try:
            order_bill = OrderBill.objects.get(order_id=order_id)
        except OrderBill.DoesNotExist:
            return JsonResponse({'success': False, 'message': 'Orden no encontrada.'}, status=HTTPStatus.NOT_FOUND)

        if not (order_bill.link_xml and order_bill.link_cdr):
            result = get_sale_by_id(order_bill.invoice_id)
            if not result.get('success'):
                return JsonResponse({'success': False, 'message': 'Orden sin comprobante electrónico'},
                                    status=HTTPStatus.OK)

            order_bill.link_xml = result.get('linkXml')
            order_bill.link_cdr = result.get('linkCdr')
            order_bill.save()

        return JsonResponse({
            'success': True,
            'linkXml': order_bill.link_xml,
            'linkCdr': order_bill.link_cdr,
        }, status=HTTPStatus.OK)
    return JsonResponse({'error': True, 'message': 'Error de peticion.'})


def get_all_programmings(request):
    if request.method == 'GET':
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        my_date = datetime.now()
        formatdate = my_date.strftime("%Y-%m-%d")
        
        # Obtener fecha de la URL si se proporciona
        date_param = request.GET.get('date', formatdate)
        
        # Convertir la fecha a objeto datetime
        try:
            search_date = datetime.strptime(date_param, "%Y-%m-%d").date()
        except ValueError:
            search_date = my_date.date()
        
        # Obtener todas las programaciones SOLO de trucks para la fecha especificada
        programmings = Programming.objects.filter(
            departure_date=search_date,
            truck__isnull=False
        ).select_related('truck', 'subsidiary')
        
        # Agrupar por placa
        trucks_programmings = {}
        for programming in programmings:
            license_plate = programming.truck.license_plate
            if license_plate not in trucks_programmings:
                trucks_programmings[license_plate] = {
                    'truck': programming.truck,
                    'programmings': []
                }
            trucks_programmings[license_plate]['programmings'].append(programming)

        return render(request, 'comercial/get_trucks_programmings.html', {
            'subsidiary_obj': subsidiary_obj,
            'user_obj': user_obj,
            'date_now': formatdate,
            'search_date': search_date,
            'trucks_programmings': trucks_programmings,
        })


def get_trucks_programming_grid(request):
    if request.method == 'GET':
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        my_date = datetime.now()
        formatdate = my_date.strftime("%Y-%m-%d")
        
        # Obtener parámetros de la URL
        date_param = request.GET.get('date', formatdate)
        license_plate = request.GET.get('plate', '')
        
        # Convertir la fecha a objeto datetime
        try:
            search_date = datetime.strptime(date_param, "%Y-%m-%d").date()
        except ValueError:
            search_date = my_date.date()
        
        # Obtener programaciones para la placa y fecha específicas
        programmings = Programming.objects.filter(
            departure_date=search_date
        ).select_related('truck', 'subsidiary')

        if license_plate:
            programmings = programmings.filter(truck__license_plate=license_plate)

        vehicle_info = None
        if license_plate:
            truck = Truck.objects.filter(license_plate=license_plate).first()
            if truck:
                vehicle_info = {'truck': truck}

        return render(request, 'comercial/get_trucks_programming_grid.html', {
            'subsidiary_obj': subsidiary_obj,
            'user_obj': user_obj,
            'date_now': formatdate,
            'search_date': search_date,
            'license_plate': license_plate,
            'vehicle_info': vehicle_info,
            'programmings': programmings,
        })


# ----------------------- Remission guides assignment -----------------------

class GuideAssignmentView(TemplateView):
    """Asignación de órdenes de encomienda a una programación, sin guías de remisión."""
    template_name = 'comercial/guide_assignment.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_obj = self.request.user
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        today = date.today()
        date_param = self.request.GET.get('date') or today.strftime('%Y-%m-%d')
        try:
            search_date = datetime.strptime(date_param, '%Y-%m-%d').date()
        except ValueError:
            search_date = today

        programmings = Programming.objects.filter(
            subsidiary=subsidiary_obj,
            departure_date=search_date,
            service_type__in=ASSIGNABLE_PROGRAMMING_TYPES,
            status__in=['P', 'R'],
        ).select_related(
            'truck',
            'truck__truck_model',
            'truck__truck_model__truck_brand',
            'subsidiary',
            'company',
            'route__destination',
            'cargo_manifest',
        ).prefetch_related(
            'assigned_orders__encomienda__office_destination',
            'assigned_orders__encomienda__delivery_destination',
        ).order_by('truck_exit', 'id')
        programmings = list(programmings)
        requested_id = self.request.GET.get('programming') or ''
        selected_programming_id = int(requested_id) if str(requested_id).isdigit() else None
        if selected_programming_id not in {item.id for item in programmings}:
            selected_programming_id = programmings[0].id if programmings else None
        for programming in programmings:
            cargo_orders = [
                order for order in programming.assigned_orders.all()
                if order.type_order == 'E' and order.status in ('S', 'T')
            ]
            programming.assigned_count = len(cargo_orders)
            programming.route_destination = route_final_destination(programming)
            programming.is_selected = programming.id == selected_programming_id
            programming.manifest_destinations_json = json.dumps(
                unique_destination_labels(cargo_orders),
            )

        subsidiary_destinations = []
        seen_destinations = set()
        for sub in Subsidiary.objects.filter(is_enabled=True).order_by('short_name', 'name'):
            label = (sub.name or sub.short_name or '').strip().upper()
            if label and label not in seen_destinations:
                seen_destinations.add(label)
                subsidiary_destinations.append(label)

        pending_orders = Order.objects.filter(
            subsidiary=subsidiary_obj,
            type_order='E',
            service_type='E',
            status='P',
            programming__isnull=True,
        ).select_related(
            'encomienda__office_destination',
            'client',
            'user',
            'orderbill',
        ).prefetch_related(
            'orderaction_set__client',
            'orderdetail_set',
        ).order_by('-id')[:200]

        assigned_orders = Order.objects.filter(
            type_order='E',
            status__in=['S', 'T'],
            programming__departure_date=search_date,
            programming__subsidiary=subsidiary_obj,
            programming__service_type__in=ASSIGNABLE_PROGRAMMING_TYPES,
        ).select_related(
            'orderbill', 'encomienda__office_destination',
            'programming', 'programming__truck', 'truck',
        ).order_by('-id')

        cargo_manifests = CargoManifest.objects.filter(
            programming__departure_date=search_date,
            programming__subsidiary=subsidiary_obj,
            programming__service_type__in=ASSIGNABLE_PROGRAMMING_TYPES,
        ).exclude(status='X').select_related(
            'programming', 'truck',
        )

        context.update({
            'search_date': search_date,
            'selected_programming_id': selected_programming_id,
            'programmings': programmings,
            'pending_orders': pending_orders,
            'assigned_orders': assigned_orders,
            'cargo_manifests': cargo_manifests,
            'subsidiary': subsidiary_obj,
            'manifest_subsidiary_destinations_json': json.dumps(subsidiary_destinations),
        })
        return context


def _order_service_label(order_obj):
    """Etiqueta legible de la orden de servicio: serie-correlativo o OS-id."""
    if (order_obj.order_serial or '').strip() and (order_obj.order_correlative or '').strip():
        return f'{order_obj.order_serial}-{order_obj.order_correlative}'
    return f'OS-{order_obj.id}'



def _money_value(value):
    if value is None:
        return decimal.Decimal('0.00')
    return decimal.Decimal(value).quantize(decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN)


def _payment_method_label_local(method):
    mapping = {
        'E': 'EFECTIVO',
        'T': 'TARJETA',
        'Y': 'YAPE',
        'R': 'TRANSFERENCIA',
        'D': 'DEPOSITO',
        'P': 'PLIN',
    }
    code = (method or '').strip().upper()
    if not code:
        return 'SIN ESPECIFICAR'
    return mapping.get(code, code)


def _user_display_name(user_obj):
    if not user_obj:
        return '-'
    try:
        worker = user_obj.worker_set.select_related('employee').last()
        if worker and worker.employee_id and (worker.employee.full_name or '').strip():
            return worker.employee.full_name.strip().upper()
    except Exception:
        pass
    full = (user_obj.get_full_name() or '').strip()
    return (full or user_obj.username or '-').upper()


def _recaudos_cashflows_for_subsidiary(subsidiary_obj, start_date, end_date):
    """Cobros realizados en esta sede por encomiendas emitidas en otras sedes."""
    return CashFlow.objects.filter(
        cash__subsidiary=subsidiary_obj,
        type='E',
        order__type_order='E',
        order__isnull=False,
        transaction_date__range=[start_date, end_date],
    ).exclude(
        order__subsidiary=subsidiary_obj,
    ).select_related(
        'order', 'order__subsidiary', 'order__user', 'order__company', 'order__orderbill',
        'order__encomienda__office_destination', 'order__encomienda__office_origin',
        'order__encomienda__delivery_destination', 'order__client', 'cash', 'user',
    ).prefetch_related(
        Prefetch('order__orderdetail_set', queryset=OrderDetail.objects.select_related('unit')),
        Prefetch('order__orderaction_set', queryset=OrderAction.objects.select_related('client', 'order_addressee')),
    ).order_by('transaction_date', 'id')


def _recaudo_rows(cashflow_qs):
    rows = []
    seen = set()
    for cf in cashflow_qs:
        order = cf.order
        if not order:
            continue
        key = cf.id
        if key in seen:
            continue
        seen.add(key)

        sender = ''
        addressee = ''
        for oa in order.orderaction_set.all():
            if oa.type == 'R' and not sender:
                sender = (oa.client.names if oa.client_id else (oa.order_addressee.names if oa.order_addressee_id else '')) or ''
            elif oa.type == 'D' and not addressee:
                addressee = (oa.client.names if oa.client_id else (oa.order_addressee.names if oa.order_addressee_id else '')) or ''

        detail = ''
        detail_obj = next(iter(order.orderdetail_set.all()), None)
        if detail_obj:
            detail = (detail_obj.description or '').strip()

        origin_name = ''
        encomienda = getattr(order, 'encomienda', None)
        if encomienda and encomienda.office_origin_id:
            origin_name = encomienda.office_origin.name or encomienda.office_origin.short_name or ''
        elif order.subsidiary_id:
            origin_name = order.subsidiary.name or ''

        collector = _user_display_name(cf.user) if cf.user_id else _user_display_name(order.user)
        amount = _money_value(cf.total)
        doc_label = '-'
        if (order.serial or '').strip() and order.correlative_sale:
            doc_label = f"{order.serial}-{str(order.correlative_sale).zfill(6)}"
        elif order.correlative_sale:
            doc_label = str(order.correlative_sale).zfill(6)

        rows.append({
            'id': cf.id,
            'order_id': order.id,
            'date': cf.transaction_date,
            'order_service_number': _order_service_label(order),
            'serial': order.serial or '',
            'correlative_sale': order.correlative_sale or '',
            'document_label': doc_label,
            'sender': (sender or '-').upper(),
            'addressee': (addressee or '-').upper(),
            'detail': (detail or '-').upper(),
            'origin': (origin_name or '-').upper(),
            'collector': collector or '-',
            'payment_method': _payment_method_label_local(cf.payment_method),
            'total': amount,
            'total_display': f"{amount:.2f}",
            'status': order.status,
        })
    return rows


def _recaudos_total(rows):
    total = decimal.Decimal('0.00')
    for row in rows:
        if row.get('status') == 'A':
            continue
        total += _money_value(row.get('total'))
    return total.quantize(decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN)

def report_comodity_grid(request):
    if request.method == 'GET':
        user_obj = request.user
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        date_now = datetime.now().strftime("%Y-%m-%d")
        subsidiaries_set = Subsidiary.objects.all().exclude(id=subsidiary_obj.id)
        user_set = UserSubsidiary.objects.filter(
            subsidiary=subsidiary_obj, rol__in=['A', 'O'], user__is_active=True
        ).select_related('user')

        return render(request, 'comercial/report_services.html', {
            'date_now': date_now,
            'subsidiaries_set': subsidiaries_set,
            'user_set': user_set,
            'subsidiary': subsidiary_obj,
            'service_types': SERVICE_TYPE_CHOICES,
            'way_to_pay_choices': WAY_TO_PAY_CHOICES,
        })

    if request.method == 'POST':
        start_date = (request.POST.get('start-date') or '').strip()
        end_date = (request.POST.get('end-date') or '').strip()
        service_type = (request.POST.get('service_type') or '').strip()
        user_selected = (request.POST.get('user') or '').strip()
        way_to_pay = (request.POST.get('way_to_pay') or '').strip()
        destiny = (request.POST.get('destiny') or '').strip()
        subsidiary_obj = get_subsidiary_by_user(request.user)

        # Base: encomiendas OFICINA emitidas en la sede (REPARTO va a su propio reporte).
        # "Todos" llega vacío / T / ALL → NO se agrega ese filtro.
        order_set = Order.objects.filter(
            subsidiary=subsidiary_obj,
            type_order='E',
            transfer_date__range=[start_date, end_date],
        ).exclude(encomienda__type_guide='R')
        if service_type and service_type.upper() not in ('T', 'ALL'):
            order_set = order_set.filter(service_type=service_type)
        if user_selected.isdigit():
            order_set = order_set.filter(user_id=int(user_selected))
        if way_to_pay and way_to_pay.upper() not in ('T', 'ALL'):
            order_set = order_set.filter(way_to_pay=way_to_pay)
        if destiny.isdigit():
            order_set = order_set.filter(encomienda__office_destination_id=int(destiny))

        order_set = prefetch_orders_for_report(order_set).order_by('-transfer_date', '-id')
        order_dict = get_order_comodity_values(order_set=order_set)
        tpl = loader.get_template('comercial/report_services_grid.html')
        context = _report_grid_context(
            order_dict, start_date, end_date, user_selected, way_to_pay, destiny,
        )
        if not order_dict:
            return JsonResponse({
                'error': (
                    f'No hay encomiendas emitidas en {subsidiary_obj.name} '
                    f'del {start_date} al {end_date}.'
                ),
                'grid': (
                    '<div class="rv-report-empty"><i class="fas fa-inbox"></i>'
                    f'<p>No hay encomiendas emitidas en <strong>{subsidiary_obj.name}</strong> '
                    f'del {start_date} al {end_date}.</p></div>'
                ),
            }, status=HTTPStatus.OK)

        return JsonResponse({'grid': tpl.render(context, request)}, status=HTTPStatus.OK)


def _destination_recipient(order_obj):
    """Destinatario principal usado para la búsqueda y el comprobante."""
    with_client = order_obj.orderaction_set.filter(type='D', client__isnull=False).select_related(
        'client',
    ).prefetch_related(
        'client__clienttype_set__document_type',
        'client__clientaddress_set',
    ).first()
    if with_client:
        return with_client
    return order_obj.orderaction_set.filter(type='D').select_related(
        'client', 'order_addressee',
    ).prefetch_related(
        'client__clienttype_set__document_type',
        'client__clientaddress_set',
    ).first()


def _order_sender(order_obj):
    """Remitente principal de la encomienda."""
    return order_obj.orderaction_set.filter(type='R').select_related(
        'client', 'order_addressee',
    ).prefetch_related(
        'client__clienttype_set__document_type',
    ).first()


def _client_party_payload(action):
    """Datos legibles de remitente/destinatario para modales de recepción."""
    if not action:
        return {'names': '', 'document_type': '', 'document_number': '', 'phone': ''}
    client = action.client if action.client_id else None
    if client:
        client_type = client.clienttype_set.select_related('document_type').first()
        return {
            'names': (client.names or '').upper(),
            'document_type': ui_document_code(client_type.document_type_id) if client_type else '',
            'document_number': client_type.document_number if client_type else '',
            'phone': client.phone or '',
        }
    addressee = action.order_addressee if action.order_addressee_id else None
    return {
        'names': ((addressee.names if addressee else '') or '').upper(),
        'document_type': '',
        'document_number': '',
        'phone': (addressee.phone if addressee else '') or '',
    }


def _normalize_delivery_filter(value):
    raw = (value or 'pending').strip().lower()
    if raw in ('delivered', 'entregadas', 'e'):
        return 'delivered'
    if raw in ('all', 'todas', 't'):
        return 'all'
    return 'pending'


def _orders_in_local_date_range(start_date, end_date):
    """
    Incluye la orden si la fecha de traslado O la fecha local de registro
    caen en el rango (ambos extremos inclusive).

    Evita perder encomiendas creadas un día con traslado al día siguiente:
    create_at se guarda en UTC y transfer_date puede diferir del día de emisión.
    """
    tz = timezone.get_current_timezone()
    start_dt = timezone.make_aware(datetime.combine(start_date, time.min), tz)
    end_dt = timezone.make_aware(datetime.combine(end_date, time.max), tz)
    return Q(transfer_date__range=[start_date, end_date]) | Q(
        create_at__range=(start_dt, end_dt),
    )


def _apply_reception_type_commodity(encomienda, type_commodity):
    """Actualiza type_commodity y alinea status_transport cuando se entrega."""
    code = (type_commodity or '').strip().upper()
    valid_codes = {choice[0] for choice in TYPE_COMMODITY_CHOICES}
    if code not in valid_codes:
        raise ValueError('Seleccione un estado de encomienda válido.')
    encomienda.type_commodity = code
    update_fields = ['type_commodity']
    if code == 'E':
        encomienda.status_transport = 'E'
        update_fields.append('status_transport')
    encomienda.save(update_fields=update_fields)
    return code


def _reception_orders(
    subsidiary_obj, company_obj, start_date=None, end_date=None, dni='', delivery_filter='pending',
):
    # Solo OFICINA: REPARTO no tiene office_destination y usa el reporte de reparto.
    orders = Order.objects.filter(
        type_order='E',
        company=company_obj,
        encomienda__office_destination=subsidiary_obj,
    ).exclude(encomienda__type_guide='R')
    if dni:
        orders = orders.filter(
            orderaction__type='D',
            orderaction__client__clienttype__document_number=dni,
        )
    elif start_date and end_date:
        orders = orders.filter(_orders_in_local_date_range(start_date, end_date))

    delivery_filter = _normalize_delivery_filter(delivery_filter)
    if delivery_filter == 'delivered':
        orders = orders.filter(encomienda__type_commodity='E')
    elif delivery_filter == 'pending':
        orders = orders.filter(encomienda__type_commodity='S')

    return prefetch_orders_for_report(
        orders.select_related('orderbill').distinct()
    ).order_by('-transfer_date', '-id')


def _reception_order_values(order_set):
    rows = get_order_comodity_values(order_set)
    orders_by_id = {order.id: order for order in order_set}
    for row in rows:
        order_obj = orders_by_id[row['id']]
        encomienda = order_obj.encomienda
        recipient_action = _destination_recipient(order_obj)
        recipient = recipient_action.client if recipient_action else None
        client_type = recipient.clienttype_set.select_related('document_type').first() if recipient else None
        order_bill = getattr(order_obj, 'orderbill', None)
        origin_office = encomienda.office_origin
        type_commodity = encomienda.type_commodity or 'S'
        can_collect = (
            order_obj.status != 'A'
            and order_obj.way_to_pay == 'D'
            and order_bill is None
        )
        is_delivered = type_commodity == 'E'
        row.update({
            'origin_office': (
                (origin_office.name or origin_office.short_name) if origin_office else '—'
            ),
            'recipient_document': client_type.document_number if client_type else '',
            'recipient_document_type': ui_document_code(client_type.document_type_id) if client_type else '',
            'recipient_phone': recipient.phone if recipient else '',
            'status_transport_code': encomienda.status_transport,
            'status_transport_label': encomienda.get_status_transport_display(),
            'type_commodity': type_commodity,
            'type_commodity_label': encomienda.get_type_commodity_display(),
            'is_cash': order_obj.way_to_pay == 'C',
            'is_delivered': is_delivered,
            'can_collect': can_collect,
            'bill_pdf_available': order_bill is not None and order_bill.status == 'E',
        })
    return rows


def reception_report(request):
    """Reporte de encomiendas cuyo destino es la sede activa del usuario."""
    user_obj = request.user
    subsidiary_obj = get_subsidiary_by_user(user_obj)
    company_obj = user_obj.companyuser.company_rotation
    date_now = timezone.localdate()

    if request.method == 'GET':
        return render(request, 'comercial/reception_report.html', {
            'date_now': date_now.strftime('%Y-%m-%d'),
            'month_start': date_now.replace(day=1).strftime('%Y-%m-%d'),
            'subsidiary': subsidiary_obj,
            'type_commodity_choices': TYPE_COMMODITY_CHOICES,
        })

    start_date_raw = (request.POST.get('start-date') or '').strip()
    end_date_raw = (request.POST.get('end-date') or '').strip()
    dni = ''.join(ch for ch in (request.POST.get('dni') or '').strip() if ch.isdigit())
    delivery_filter = _normalize_delivery_filter(request.POST.get('delivery-status'))

    if dni and len(dni) != 8:
        return JsonResponse(
            {'error': 'El DNI del destinatario debe contener exactamente 8 dígitos.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    start_date = end_date = None
    if not dni:
        try:
            start_date = date.fromisoformat(start_date_raw)
            end_date = date.fromisoformat(end_date_raw)
        except ValueError:
            return JsonResponse(
                {'error': 'Seleccione un rango de fechas válido o ingrese el DNI del destinatario.'},
                status=HTTPStatus.BAD_REQUEST,
            )
        if start_date > end_date:
            return JsonResponse(
                {'error': 'La fecha inicial no puede ser posterior a la fecha final.'},
                status=HTTPStatus.BAD_REQUEST,
            )

    order_set = list(_reception_orders(
        subsidiary_obj, company_obj, start_date, end_date, dni, delivery_filter,
    ))
    rows = _reception_order_values(order_set)
    grid = loader.get_template('comercial/reception_report_grid.html').render({
        'order_set': rows,
        'count': len(rows),
        'subsidiary': subsidiary_obj,
        'dni': dni,
        'f1': start_date,
        'f2': end_date,
        'delivery_filter': delivery_filter,
    }, request)
    return JsonResponse({'grid': grid, 'count': len(rows)}, status=HTTPStatus.OK)


def _reparto_orders(
    subsidiary_obj, company_obj, start_date=None, end_date=None, dni='', delivery_filter='pending',
):
    """
    Encomiendas REPARTO de la empresa: las emitidas en esta sede y las
    recibidas de otras. El cobro/entrega en destino sigue restringido a
    origen distinto (ver _order_is_accessible_for_destination_actions).
    """
    orders = Order.objects.filter(
        type_order='E',
        company=company_obj,
        encomienda__type_guide='R',
    )
    if dni:
        orders = orders.filter(
            orderaction__type='D',
            orderaction__client__clienttype__document_number=dni,
        )
    elif start_date and end_date:
        orders = orders.filter(_orders_in_local_date_range(start_date, end_date))

    delivery_filter = _normalize_delivery_filter(delivery_filter)
    if delivery_filter == 'delivered':
        orders = orders.filter(encomienda__type_commodity='E')
    elif delivery_filter == 'pending':
        orders = orders.filter(encomienda__type_commodity='S')

    return prefetch_orders_for_report(
        orders.select_related('orderbill').distinct()
    ).order_by('-transfer_date', '-id')


def _reparto_order_values(order_set, subsidiary_obj=None):
    rows = _reception_order_values(order_set)
    orders_by_id = {order.id: order for order in order_set}
    subsidiary_id = subsidiary_obj.id if subsidiary_obj is not None else None
    for row in rows:
        order_obj = orders_by_id[row['id']]
        encomienda = order_obj.encomienda
        delivery = encomienda.delivery_destination
        origin_id = encomienda.office_origin_id or order_obj.subsidiary_id
        is_own_origin = subsidiary_id is not None and origin_id == subsidiary_id
        can_operate = not is_own_origin
        row.update({
            'destiny_label': encomienda.effective_destination_label(),
            'address_delivery': (encomienda.address_delivery or '').strip(),
            'delivery_destination_name': (delivery.name if delivery else '') or '',
            'is_own_origin': is_own_origin,
            'can_operate': can_operate,
        })
    return rows


def reparto_report(request):
    """Reporte de encomiendas REPARTO (emitidas aquí o recibidas de otras sedes)."""
    user_obj = request.user
    subsidiary_obj = get_subsidiary_by_user(user_obj)
    company_obj = user_obj.companyuser.company_rotation
    date_now = timezone.localdate()

    if not (company_obj and company_obj.allow_reparto):
        if request.method == 'GET':
            return HttpResponseForbidden('La empresa no tiene habilitado el permiso de encomiendas de reparto.')
        return JsonResponse(
            {'error': 'La empresa no tiene habilitado el permiso de encomiendas de reparto.'},
            status=HTTPStatus.FORBIDDEN,
        )

    if request.method == 'GET':
        return render(request, 'comercial/reparto_report.html', {
            'date_now': date_now.strftime('%Y-%m-%d'),
            'month_start': date_now.replace(day=1).strftime('%Y-%m-%d'),
            'subsidiary': subsidiary_obj,
            'type_commodity_choices': TYPE_COMMODITY_CHOICES,
        })

    start_date_raw = (request.POST.get('start-date') or '').strip()
    end_date_raw = (request.POST.get('end-date') or '').strip()
    dni = ''.join(ch for ch in (request.POST.get('dni') or '').strip() if ch.isdigit())
    delivery_filter = _normalize_delivery_filter(request.POST.get('delivery-status'))

    if dni and len(dni) != 8:
        return JsonResponse(
            {'error': 'El DNI del destinatario debe contener exactamente 8 dígitos.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    start_date = end_date = None
    if not dni:
        try:
            start_date = date.fromisoformat(start_date_raw)
            end_date = date.fromisoformat(end_date_raw)
        except ValueError:
            return JsonResponse(
                {'error': 'Seleccione un rango de fechas válido o ingrese el DNI del destinatario.'},
                status=HTTPStatus.BAD_REQUEST,
            )
        if start_date > end_date:
            return JsonResponse(
                {'error': 'La fecha inicial no puede ser posterior a la fecha final.'},
                status=HTTPStatus.BAD_REQUEST,
            )

    order_set = list(_reparto_orders(
        subsidiary_obj, company_obj, start_date, end_date, dni, delivery_filter,
    ))
    rows = _reparto_order_values(order_set, subsidiary_obj)
    grid = loader.get_template('comercial/reparto_report_grid.html').render({
        'order_set': rows,
        'count': len(rows),
        'subsidiary': subsidiary_obj,
        'dni': dni,
        'f1': start_date,
        'f2': end_date,
        'delivery_filter': delivery_filter,
    }, request)
    return JsonResponse({'grid': grid, 'count': len(rows)}, status=HTTPStatus.OK)


# Grupos del reporte total. El color de cada uno vive en la clase CSS
# .rv-total-group-<css>; no se hardcodea hex aquí para no romper el tema.
TOTAL_REPORT_GROUPS = (
    {
        'code': 'O',
        'css': 'oficina',
        'label': 'Encomiendas de oficina',
        'short': 'Oficina',
        'icon': 'fa-building',
    },
    {
        'code': 'R',
        'css': 'reparto',
        'label': 'Encomiendas de reparto',
        'short': 'Reparto',
        'icon': 'fa-truck',
    },
)


def _active_total_report_groups(company_obj):
    if company_obj and company_obj.allow_reparto:
        return TOTAL_REPORT_GROUPS
    return tuple(group for group in TOTAL_REPORT_GROUPS if group['code'] != 'R')


def _normalize_type_guide_filter(value):
    raw = (value or '').strip().upper()
    return raw if raw in ('O', 'R') else ''


def _total_report_orders(
    subsidiary_obj, company_obj, start_date=None, end_date=None, dni='',
    type_guide='', way_to_pay='', user_selected='', origin_subsidiary='',
    delivery_filter='all',
):
    """
    Todas las encomiendas de la empresa en el rango, sin separar OFICINA de REPARTO.
    La partición por tipo de guía se hace en Python para que ambos grupos provengan
    de una sola consulta y los totales sean consistentes entre ellos.
    """
    active_groups = _active_total_report_groups(company_obj)
    orders = Order.objects.filter(
        type_order='E',
        company=company_obj,
        encomienda__type_guide__in=[group['code'] for group in active_groups],
    )
    if dni:
        orders = orders.filter(
            orderaction__type='D',
            orderaction__client__clienttype__document_number=dni,
        )
    elif start_date and end_date:
        orders = orders.filter(_orders_in_local_date_range(start_date, end_date))

    type_guide = _normalize_type_guide_filter(type_guide)
    if type_guide:
        orders = orders.filter(encomienda__type_guide=type_guide)

    way_to_pay = (way_to_pay or '').strip()
    if way_to_pay and way_to_pay.upper() not in ('T', 'ALL'):
        orders = orders.filter(way_to_pay=way_to_pay)

    user_selected = (user_selected or '').strip()
    if user_selected.isdigit():
        orders = orders.filter(user_id=int(user_selected))

    # El origen real es office_origin y, si no se registro, la sede de la orden.
    origin_subsidiary = (origin_subsidiary or '').strip()
    if origin_subsidiary.isdigit():
        origin_id = int(origin_subsidiary)
        orders = orders.filter(
            Q(encomienda__office_origin_id=origin_id)
            | Q(encomienda__office_origin_id__isnull=True, subsidiary_id=origin_id)
        )

    delivery_filter = _normalize_delivery_filter(delivery_filter)
    if delivery_filter == 'delivered':
        orders = orders.filter(encomienda__type_commodity='E')
    elif delivery_filter == 'pending':
        orders = orders.filter(encomienda__type_commodity='S')

    return prefetch_orders_for_report(
        orders.select_related('orderbill').distinct()
    ).order_by('-transfer_date', '-id')


def _total_report_row_values(order_set, subsidiary_obj=None):
    """
    Filas del reporte total con los datos de destino de cada guía.

    Replica el enriquecimiento de _reception_order_values / _reparto_order_values
    pero resolviendo en lote lo que allí se consulta orden por orden. Este reporte
    abarca todas las encomiendas de la empresa, así que el N+1 de la versión
    original convertía la consulta en varios minutos contra una BD remota.
    """
    orders_by_id = {order.id: order for order in order_set}
    recipients = _batch_destination_recipients(order_set)
    documents = _batch_client_documents(recipients.values())
    groups_by_code = {group['code']: group for group in TOTAL_REPORT_GROUPS}
    subsidiary_id = subsidiary_obj.id if subsidiary_obj is not None else None

    rows = get_order_comodity_values(
        order_set, totals=_batch_order_totals(order_set),
    )
    for row in rows:
        order_obj = orders_by_id[row['id']]
        encomienda = order_obj.encomienda
        recipient_action = recipients.get(row['id'])
        recipient = recipient_action.client if recipient_action else None
        document = documents.get(recipient_action.client_id) if recipient_action else None
        order_bill = getattr(order_obj, 'orderbill', None)
        origin_office = encomienda.office_origin
        type_commodity = encomienda.type_commodity or 'S'
        origin_id = encomienda.office_origin_id or order_obj.subsidiary_id
        code = (encomienda.type_guide or 'O').upper()
        group = groups_by_code.get(code) or groups_by_code['O']

        row.update({
            'origin_office': (
                (origin_office.name or origin_office.short_name) if origin_office else '—'
            ),
            'recipient_document': document[1] if document else '',
            'recipient_document_type': document[0] if document else '',
            'recipient_phone': recipient.phone if recipient else '',
            'status_transport_code': encomienda.status_transport,
            'status_transport_label': encomienda.get_status_transport_display(),
            'type_commodity': type_commodity,
            'type_commodity_label': encomienda.get_type_commodity_display(),
            'is_cash': order_obj.way_to_pay == 'C',
            'is_delivered': type_commodity == 'E',
            'can_collect': (
                order_obj.status != 'A'
                and order_obj.way_to_pay == 'D'
                and order_bill is None
            ),
            'bill_pdf_available': order_bill is not None and order_bill.status == 'E',
            'destiny_label': encomienda.effective_destination_label(),
            'address_delivery': (encomienda.address_delivery or '').strip(),
            'delivery_destination_name': (
                (encomienda.delivery_destination.name
                 if encomienda.delivery_destination_id else '') or ''
            ),
            'is_own_origin': subsidiary_id is not None and origin_id == subsidiary_id,
            'type_guide': group['code'],
            'type_guide_label': encomienda.get_type_guide_display(),
            'group_css': group['css'],
            'group_short': group['short'],
            'order_code_track': (encomienda.code_track or '').strip(),
        })
    return rows


def _row_counts_for_totals(row):
    """La fila suma al reporte: se excluyen anuladas y canjes de encomienda."""
    return row.get('status') != 'A' and not row.get('type_commodity_destiny')


def _total_report_group_totals(rows):
    total_cash, total_destination = _report_payment_totals(rows)
    valid = [row for row in rows if _row_counts_for_totals(row)]
    return {
        'count': len(rows),
        'total_cash': total_cash,
        'total_destination': total_destination,
        'total': total_cash + total_destination,
        'pending': sum(1 for row in valid if row.get('type_commodity') == 'S'),
        'delivered': sum(1 for row in valid if row.get('type_commodity') == 'E'),
        'interned': sum(1 for row in valid if row.get('type_commodity') == 'I'),
        'cancelled': sum(1 for row in rows if row.get('status') == 'A'),
    }


def _total_report_group_rows(rows, company_obj=None):
    """Agrupa las filas por tipo de guía conservando el orden de TOTAL_REPORT_GROUPS."""
    grouped = []
    for group in _active_total_report_groups(company_obj):
        items = [row for row in rows if row.get('type_guide') == group['code']]
        grouped.append(dict(group, rows=items, **_total_report_group_totals(items)))
    return grouped


def total_commodity_report(request):
    """Reporte total: encomiendas de OFICINA y de REPARTO en una sola tabla por grupos."""
    user_obj = request.user
    subsidiary_obj = get_subsidiary_by_user(user_obj)
    company_obj = user_obj.companyuser.company_rotation
    date_now = timezone.localdate()

    if request.method == 'GET':
        # Arranca en el dia de hoy y acotado a la sede del usuario: es el uso
        # mas frecuente y el rango se amplía desde ahi si hace falta.
        # La sede activa siempre debe poder quedar seleccionada, aunque este
        # deshabilitada o aun no tenga serie para la empresa.
        subsidiary_filter = Q(serials__company=company_obj, is_enabled=True)
        if subsidiary_obj:
            subsidiary_filter |= Q(id=subsidiary_obj.id)
        subsidiaries_set = Subsidiary.objects.filter(subsidiary_filter).distinct()

        allow_reparto = bool(company_obj and company_obj.allow_reparto)
        type_guide_choices = [
            item for item in GUIDE_TYPE_CHOICES
            if allow_reparto or item[0] != 'R'
        ]
        return render(request, 'comercial/total_commodity_report.html', {
            'date_now': date_now.strftime('%Y-%m-%d'),
            'subsidiary': subsidiary_obj,
            'company': company_obj,
            'allow_reparto': allow_reparto,
            'type_guide_choices': type_guide_choices,
            'way_to_pay_choices': WAY_TO_PAY_CHOICES,
            'subsidiaries_set': subsidiaries_set.order_by('name'),
            'user_set': UserSubsidiary.objects.filter(
                subsidiary=subsidiary_obj, rol__in=['A', 'O'], user__is_active=True,
            ).select_related('user'),
        })

    start_date_raw = (request.POST.get('start-date') or '').strip()
    end_date_raw = (request.POST.get('end-date') or '').strip()
    dni = ''.join(ch for ch in (request.POST.get('dni') or '').strip() if ch.isdigit())
    type_guide = _normalize_type_guide_filter(request.POST.get('type-guide'))
    way_to_pay = (request.POST.get('way_to_pay') or '').strip()
    user_selected = (request.POST.get('user') or '').strip()
    delivery_filter = _normalize_delivery_filter(request.POST.get('delivery-status') or 'all')
    origin_subsidiary = (request.POST.get('origin-subsidiary') or '').strip()

    if dni and len(dni) != 8:
        return JsonResponse(
            {'error': 'El DNI del destinatario debe contener exactamente 8 dígitos.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    start_date = end_date = None
    if not dni:
        try:
            start_date = date.fromisoformat(start_date_raw)
            end_date = date.fromisoformat(end_date_raw)
        except ValueError:
            return JsonResponse(
                {'error': 'Seleccione un rango de fechas válido o ingrese el DNI del destinatario.'},
                status=HTTPStatus.BAD_REQUEST,
            )
        if start_date > end_date:
            return JsonResponse(
                {'error': 'La fecha inicial no puede ser posterior a la fecha final.'},
                status=HTTPStatus.BAD_REQUEST,
            )

    order_set = list(_total_report_orders(
        subsidiary_obj, company_obj, start_date, end_date, dni,
        type_guide, way_to_pay, user_selected, origin_subsidiary, delivery_filter,
    ))

    rows = _total_report_row_values(order_set, subsidiary_obj)
    groups = _total_report_group_rows(rows, company_obj)
    grand_total_cash = sum((group['total_cash'] for group in groups), decimal.Decimal('0.00'))
    grand_total_destination = sum(
        (group['total_destination'] for group in groups), decimal.Decimal('0.00'),
    )

    grid = loader.get_template('comercial/total_commodity_report_grid.html').render({
        'groups': groups,
        'count': len(rows),
        'subsidiary': subsidiary_obj,
        'company': company_obj,
        'dni': dni,
        'f1': start_date,
        'f2': end_date,
        'type_guide': type_guide,
        'way_to_pay': report_filter_url_value(way_to_pay),
        'user_selected': report_filter_url_value(user_selected),
        'origin_subsidiary': origin_subsidiary,
        'delivery_filter': delivery_filter,
        'total_cash': grand_total_cash.quantize(
            decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN,
        ),
        'total_destination': grand_total_destination.quantize(
            decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN,
        ),
        'total_general': (grand_total_cash + grand_total_destination).quantize(
            decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN,
        ),
    }, request)
    return JsonResponse({'grid': grid, 'count': len(rows)}, status=HTTPStatus.OK)


def _order_is_accessible_for_destination_actions(order_obj, subsidiary_obj):
    """
    True si la sede puede cobrar/entregar la orden:
    - OFICINA: office_destination = sede activa
    - REPARTO: type_guide R y origen distinto de la sede activa
    """
    try:
        encomienda = order_obj.encomienda
    except ObjectDoesNotExist:
        return False
    if encomienda.type_guide == 'R':
        origin_id = encomienda.office_origin_id
        if origin_id is None:
            origin_id = order_obj.subsidiary_id
        return origin_id != subsidiary_obj.id
    return encomienda.office_destination_id == subsidiary_obj.id


def _get_destination_side_order(order_id, company_obj, subsidiary_obj, *, for_update=False, select_related=None):
    """Obtiene una orden accesible desde recepción (OFICINA) o reporte REPARTO."""
    related = select_related or (
        'company', 'encomienda__office_destination', 'encomienda__office_origin',
        'encomienda__delivery_destination',
    )
    if for_update:
        # PostgreSQL rechaza FOR UPDATE sobre el lado anulable de un OUTER JOIN
        # (office_origin / office_destination / delivery_destination son null=True).
        # Bloquear solo Order; encomienda basta para validar acceso y actualizar estado.
        qs = (
            Order.objects
            .select_related('encomienda')
            .select_for_update(of=('self',))
        )
    else:
        qs = Order.objects.select_related(*related)
    order_obj = qs.get(
        pk=int(order_id),
        type_order='E',
        company=company_obj,
    )
    if not _order_is_accessible_for_destination_actions(order_obj, subsidiary_obj):
        raise Order.DoesNotExist
    return order_obj


def _order_collect_amount(order_obj):
    """Importe a cobrar: total de detalles o total de la orden, siempre a 2 decimales."""
    amount = order_obj.sum_total_details()
    if amount is None or amount == 0:
        amount = order_obj.total or decimal.Decimal('0')
    return decimal.Decimal(amount).quantize(decimal.Decimal('0.01'), rounding=decimal.ROUND_HALF_EVEN)


def _is_destination_payment_collected(order_obj):
    """
    Indica si un pago destino ya se cobró en la sede de destino.

    No se usa way_to_pay (debe permanecer 'D'): el cobro queda registrado
    con OrderBill y el CashFlow de entrada en la caja del destino.
    """
    if getattr(order_obj, 'orderbill', None) is not None:
        return True
    if OrderBill.objects.filter(order_id=order_obj.pk).exists():
        return True
    return CashFlow.objects.filter(order_id=order_obj.pk, type='E').exists()


def _get_generic_billing_client():
    """Cliente genérico CLIENTES VARIOS (00000000) para cobros en destino sin DNI."""
    client_type = (
        ClientType.objects.filter(document_number=GENERIC_BILLING_DOCUMENT)
        .select_related('client')
        .first()
    )
    if not client_type or not client_type.client_id:
        raise ValueError(
            'No se encontró el cliente genérico CLIENTES VARIOS (00000000). '
            'Regístrelo para cobrar encomiendas sin DNI.'
        )
    return client_type.client


def _generic_billing_client_payload():
    try:
        client = _get_generic_billing_client()
    except ValueError:
        return {
            'names': GENERIC_BILLING_NAME,
            'document_type': GENERIC_BILLING_DOCUMENT_TYPE,
            'document_number': GENERIC_BILLING_DOCUMENT,
            'address': '',
        }
    client_type = client.clienttype_set.select_related('document_type').first()
    address_obj = client.clientaddress_set.first()
    return {
        'names': ((client.names or GENERIC_BILLING_NAME).strip().upper()),
        'document_type': ui_document_code(
            client_type.document_type_id if client_type else GENERIC_BILLING_DOCUMENT_TYPE
        ) or GENERIC_BILLING_DOCUMENT_TYPE,
        'document_number': (
            (client_type.document_number if client_type else '') or GENERIC_BILLING_DOCUMENT
        ),
        'address': ((address_obj.address if address_obj else '') or ''),
    }


def _destination_billing_client_payload(recipient):
    """Datos de facturación: si no hay DNI, usa CLIENTES VARIOS."""
    client_type = (
        recipient.clienttype_set.select_related('document_type').first()
        if recipient else None
    )
    document_number = ((client_type.document_number if client_type else '') or '').strip()
    if not document_number:
        return _generic_billing_client_payload(), True
    address_obj = recipient.clientaddress_set.first() if recipient else None
    return {
        'names': (recipient.names if recipient else '') or '',
        'document_type': (
            ui_document_code(client_type.document_type_id) if client_type else GENERIC_BILLING_DOCUMENT_TYPE
        ),
        'document_number': document_number,
        'address': (address_obj.address if address_obj else '') or '',
    }, False


def _resolve_billing_client(*, names, document_type_code, document_number, address=''):
    """Crea o actualiza el cliente de facturación con los datos editados en el modal."""
    names = (names or '').strip().upper()
    document_type_code = ui_document_code(document_type_code)
    document_number = (document_number or '').strip().upper()
    address = (address or '').strip().upper()

    if not document_number or document_number == GENERIC_BILLING_DOCUMENT:
        return _get_generic_billing_client()

    if not names:
        raise ValueError('Ingrese el nombre o razón social del cliente.')
    if document_type_code not in ('01', '04', '06', '07'):
        raise ValueError('Seleccione un tipo de documento válido.')
    if document_type_code == '01' and len(document_number) != 8:
        raise ValueError('El DNI debe contener exactamente 8 dígitos.')
    if document_type_code == '06' and len(document_number) != 11:
        raise ValueError('El RUC debe contener exactamente 11 dígitos.')

    document_type = get_document_type(document_type_code)
    client_type = ClientType.objects.filter(document_number=document_number).select_related('client').first()
    if client_type:
        client_obj = client_type.client
        client_obj.names = names
        client_obj.save(update_fields=['names'])
        if client_type.document_type_id != document_type.id:
            client_type.document_type = document_type
            client_type.save(update_fields=['document_type'])
    else:
        nationality_obj = Nationality.objects.filter(id='9589').first() if document_type_code == '01' else None
        client_obj = Client(names=names, nationality=nationality_obj)
        client_obj.save()
        ClientType.objects.create(
            client=client_obj,
            document_number=document_number,
            document_type=document_type,
        )

    if address:
        address_obj = client_obj.clientaddress_set.first()
        if address_obj:
            address_obj.address = address
            address_obj.save(update_fields=['address'])
        else:
            ClientAddress.objects.create(client=client_obj, address=address)

    return client_obj


def reception_billing_data(request):
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    subsidiary_obj = get_subsidiary_by_user(request.user)
    company_obj = request.user.companyuser.company_rotation
    try:
        order_obj = _get_destination_side_order(
            request.GET.get('order_id', 0),
            company_obj,
            subsidiary_obj,
            select_related=(
                'company', 'encomienda__office_destination', 'encomienda__office_origin',
                'encomienda__delivery_destination',
            ),
        )
    except (Order.DoesNotExist, TypeError, ValueError):
        return JsonResponse(
            {'error': 'La encomienda no existe o no está disponible para su sede.'},
            status=HTTPStatus.NOT_FOUND,
        )

    if (
        order_obj.status == 'A'
        or order_obj.way_to_pay != 'D'
        or _is_destination_payment_collected(order_obj)
    ):
        return JsonResponse(
            {'error': 'La encomienda ya fue cobrada o no está pendiente de pago en destino.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    recipient_action = _destination_recipient(order_obj)
    recipient = recipient_action.client if recipient_action else None
    client_payload, used_generic_client = _destination_billing_client_payload(recipient)
    serials = {
        row.document_type: row.serial
        for row in SubsidiarySerial.objects.filter(
            subsidiary=subsidiary_obj,
            company=company_obj,
            service_type='E',
            document_type__in=['B', 'F'],
            active=True,
        )
    }
    cash_obj = get_open_cash_for_subsidiary(subsidiary_obj, timezone.localdate())
    amount = _order_collect_amount(order_obj)
    encomienda = order_obj.encomienda
    origin = encomienda.office_origin

    return JsonResponse({
        'order_id': order_obj.id,
        'order_number': _order_service_label(order_obj),
        'amount': f'{amount:.2f}',
        'origin_office': (origin.name or origin.short_name) if origin else '—',
        'type_commodity': encomienda.type_commodity or 'S',
        'type_commodity_choices': [
            {'code': code, 'label': label.title()} for code, label in TYPE_COMMODITY_CHOICES
        ],
        'delivery_url': (
            reverse('comercial:print_ticket_order_commodity', kwargs={'pk': order_obj.id})
            + '?delivery=1&download=1'
        ),
        'sender': _client_party_payload(_order_sender(order_obj)),
        'recipient': _client_party_payload(recipient_action),
        'client': client_payload,
        'used_generic_client': used_generic_client,
        'document_types': [
            {'id': '01', 'label': 'DNI'},
            {'id': '06', 'label': 'RUC'},
            {'id': '04', 'label': 'C. Extranjería'},
            {'id': '07', 'label': 'Pasaporte'},
        ],
        'serials': {
            'B': serials.get('B', ''),
            'F': serials.get('F', ''),
        },
        'cash': {
            'is_open': bool(cash_obj),
            'name': cash_obj.name if cash_obj else '',
            'message': (
                f'La caja “{cash_obj.name}” está abierta y validada para hoy. '
                'El cobro se registrará automáticamente como una entrada.'
                if cash_obj else
                'No existe una caja abierta y validada para hoy. Apertúrela en Finanzas → Caja y gastos antes de cobrar.'
            ),
        },
    }, status=HTTPStatus.OK)


def reception_delivery_data(request):
    """Datos del modal de entrega para encomiendas al contado."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Método no permitido.'}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    subsidiary_obj = get_subsidiary_by_user(request.user)
    company_obj = request.user.companyuser.company_rotation
    try:
        order_id = int(request.GET.get('order_id', 0))
        order_obj = Order.objects.select_related(
            'company', 'orderbill',
            'encomienda__office_destination', 'encomienda__office_origin',
            'encomienda__delivery_destination',
        ).prefetch_related(
            'orderdetail_set__unit',
            Prefetch(
                'orderaction_set',
                queryset=OrderAction.objects.select_related('client', 'order_addressee').prefetch_related(
                    'client__clienttype_set__document_type',
                ),
            ),
        ).get(
            pk=order_id,
            type_order='E',
            company=company_obj,
        )
        if not _order_is_accessible_for_destination_actions(order_obj, subsidiary_obj):
            raise Order.DoesNotExist
    except (Order.DoesNotExist, TypeError, ValueError):
        return JsonResponse(
            {'error': 'La encomienda no existe o no está disponible para su sede.'},
            status=HTTPStatus.NOT_FOUND,
        )

    if order_obj.status == 'A':
        return JsonResponse(
            {'error': 'La encomienda está anulada.'},
            status=HTTPStatus.BAD_REQUEST,
        )
    if order_obj.way_to_pay != 'C':
        return JsonResponse(
            {'error': 'Esta acción aplica solo a encomiendas al contado.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    encomienda = order_obj.encomienda
    origin = encomienda.office_origin
    destination = encomienda.office_destination
    order_bill = getattr(order_obj, 'orderbill', None)
    bill_available = order_bill is not None and order_bill.status == 'E'
    details = []
    for detail in order_obj.orderdetail_set.all():
        unit_label = ''
        if detail.unit_id:
            unit_label = detail.unit.description or detail.unit.name or ''
        details.append({
            'description': (detail.description or 'Encomienda').upper(),
            'quantity': float(detail.quantity or 0),
            'weight': float(detail.weight or 0) if detail.weight is not None else None,
            'unit': unit_label.upper(),
        })

    if encomienda.type_guide == 'R':
        destination_office = encomienda.effective_destination_label()
    else:
        destination_office = (
            (destination.name or destination.short_name) if destination else '—'
        )

    return JsonResponse({
        'order_id': order_obj.id,
        'order_number': _order_service_label(order_obj),
        'amount': f'{_order_collect_amount(order_obj):.2f}',
        'way_to_pay_label': (order_obj.get_way_to_pay_display() or '').title(),
        'origin_office': (origin.name or origin.short_name) if origin else '—',
        'destination_office': destination_office,
        'transfer_date': order_obj.transfer_date.strftime('%d/%m/%Y') if order_obj.transfer_date else '—',
        'create_date': (
            timezone.localtime(order_obj.create_at).strftime('%d/%m/%Y %I:%M %p')
            if order_obj.create_at else '—'
        ),
        'status_transport_label': encomienda.get_status_transport_display(),
        'type_guide_label': encomienda.get_type_guide_display(),
        'observation': (order_obj.observation or '').strip(),
        'type_commodity': encomienda.type_commodity or 'S',
        'type_commodity_choices': [
            {'code': code, 'label': label.title()} for code, label in TYPE_COMMODITY_CHOICES
        ],
        'delivery_url': (
            reverse('comercial:print_ticket_order_commodity', kwargs={'pk': order_obj.id})
            + '?delivery=1&download=1'
        ),
        'order_service_url': reverse(
            'comercial:print_ticket_order_commodity', kwargs={'pk': order_obj.id},
        ),
        'bill_pdf_available': bill_available,
        'bill_label': (
            f'{(order_obj.get_type_document_display() or "").title()} '
            f'{order_obj.serial or ""}-{order_obj.correlative_sale or ""}'
        ).strip() if bill_available else '',
        'bill_pdf_url': (
            reverse('comercial:print_bill_order_commodity', kwargs={'pk': order_obj.id})
            if bill_available else ''
        ),
        'sender': _client_party_payload(_order_sender(order_obj)),
        'recipient': _client_party_payload(_destination_recipient(order_obj)),
        'details': details,
    }, status=HTTPStatus.OK)


def update_reception_type_commodity(request):
    """Actualiza el estado type_commodity desde recepción (contado o destino)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    subsidiary_obj = get_subsidiary_by_user(request.user)
    company_obj = request.user.companyuser.company_rotation
    type_commodity = (request.POST.get('type_commodity') or '').strip().upper()

    try:
        with transaction.atomic():
            order_obj = _get_destination_side_order(
                request.POST.get('order_id', 0),
                company_obj,
                subsidiary_obj,
                for_update=True,
                select_related=('encomienda', 'encomienda__office_origin', 'encomienda__office_destination'),
            )
            if order_obj.status == 'A':
                raise ValueError('No se puede actualizar una encomienda anulada.')
            code = _apply_reception_type_commodity(order_obj.encomienda, type_commodity)
    except Order.DoesNotExist:
        return JsonResponse(
            {'error': 'La encomienda no existe o no pertenece a su sede.'},
            status=HTTPStatus.NOT_FOUND,
        )
    except (TypeError, ValueError) as exc:
        return JsonResponse({'error': str(exc)}, status=HTTPStatus.BAD_REQUEST)

    label = dict(TYPE_COMMODITY_CHOICES).get(code, code)
    return JsonResponse({
        'message': f'Estado actualizado a “{label.title()}”.',
        'order_id': order_obj.id,
        'type_commodity': code,
        'type_commodity_label': label.title(),
        'is_delivered': code == 'E',
        'delivery_url': (
            reverse('comercial:print_ticket_order_commodity', kwargs={'pk': order_obj.id})
            + '?delivery=1&download=1'
        ),
    }, status=HTTPStatus.OK)


def collect_destination_payment(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=HTTPStatus.METHOD_NOT_ALLOWED)

    document_type = (request.POST.get('document_type') or '').strip().upper()
    if document_type not in ('B', 'F'):
        return JsonResponse(
            {'error': 'Seleccione boleta o factura.'},
            status=HTTPStatus.BAD_REQUEST,
        )

    payment_method = (request.POST.get('payment_method') or '').strip().upper()
    payment_method_codes = {code for code, _ in PAYMENT_METHOD_CHOICES}
    if payment_method not in payment_method_codes:
        return JsonResponse(
            {'error': 'Seleccione el tipo de pago (efectivo, tarjeta, yape o transferencia).'},
            status=HTTPStatus.BAD_REQUEST,
        )

    type_commodity = (request.POST.get('type_commodity') or 'S').strip().upper()
    subsidiary_obj = get_subsidiary_by_user(request.user)
    company_obj = request.user.companyuser.company_rotation
    today = timezone.localdate()

    try:
        with transaction.atomic():
            order_obj = _get_destination_side_order(
                request.POST.get('order_id', 0),
                company_obj,
                subsidiary_obj,
                for_update=True,
                select_related=('encomienda', 'encomienda__office_origin', 'encomienda__office_destination'),
            )

            if order_obj.status == 'A':
                raise ValueError('No se puede cobrar una encomienda anulada.')
            if order_obj.way_to_pay != 'D' or _is_destination_payment_collected(order_obj):
                raise ValueError('La encomienda ya fue cobrada o no está pendiente de pago en destino.')

            cash_obj = get_open_cash_for_subsidiary(subsidiary_obj, today)
            if not cash_obj:
                raise ValueError(
                    'No existe una caja abierta y validada para hoy. '
                    'Apertúrela en Finanzas → Caja y gastos antes de confirmar el cobro.'
                )

            client_names = (request.POST.get('client_names') or '').strip()
            client_document_type = (request.POST.get('client_document_type') or '').strip()
            client_document_number = (request.POST.get('client_document_number') or '').strip()
            client_address = (request.POST.get('client_address') or '').strip()

            billing_client = _resolve_billing_client(
                names=client_names,
                document_type_code=client_document_type,
                document_number=client_document_number,
                address=client_address,
            )
            if document_type == 'F':
                if ui_document_code(client_document_type) != '06' or len(client_document_number) != 11:
                    raise ValueError('Para emitir factura, el cliente debe tener un RUC válido.')
                if not client_address:
                    raise ValueError('Para emitir factura, indique la dirección del cliente.')

            serial_record = SubsidiarySerial.objects.select_for_update().filter(
                subsidiary=subsidiary_obj,
                company=company_obj,
                service_type='E',
                document_type=document_type,
                active=True,
            ).first()
            if not serial_record or not serial_record.serial:
                raise ValueError(
                    f'La sede {subsidiary_obj.name} no tiene una serie activa de '
                    f'{"boleta" if document_type == "B" else "factura"}.'
                )

            correlative = str(serial_record.correlative + 1).zfill(4)
            api_kwargs = {
                'billing_client': billing_client,
                'serial_override': serial_record.serial,
                'correlative_override': correlative,
                'emission_date': today,
            }
            if document_type == 'F':
                result = send_bill_commodity_fact(request, order_obj.id, **api_kwargs)
            else:
                result = send_receipt_commodity_fact(request, order_obj.id, **api_kwargs)

            if not result.get('success'):
                details = result.get('errors') or result.get('error') or result.get('message')
                raise RuntimeError(str(details or '4Fact rechazó la emisión del comprobante.'))

            # way_to_pay permanece 'D': el dinero entra a la caja del destino (CashFlow)
            # y el cobro se valida con OrderBill, no cambiando la forma de pago a contado.
            order_obj.type_document = document_type
            order_obj.serial = serial_record.serial
            order_obj.correlative_sale = correlative
            order_obj.client = billing_client
            order_obj.payment_method = payment_method
            order_obj.save(update_fields=[
                'type_document', 'serial', 'correlative_sale', 'client', 'payment_method', 'update_at',
            ])

            serial_record.correlative = int(correlative)
            serial_record.save(update_fields=['correlative'])

            OrderBill.objects.create(
                order=order_obj,
                serial=serial_record.serial,
                type=result.get('tipo_de_comprobante') or ('1' if document_type == 'F' else '2'),
                user=request.user,
                n_receipt=int(correlative),
                status='E',
                created_at=timezone.now(),
                invoice_id=result.get('operationId') or 0,
                company=company_obj,
            )

            total = _order_collect_amount(order_obj)
            save_cash_flow(
                cash_obj=cash_obj,
                order_obj=order_obj,
                user_obj=request.user,
                cash_flow_transact_date=today,
                cash_flow_description=(
                    f'COBRO EN DESTINO OS {_order_service_label(order_obj)} '
                    f'- {serial_record.serial}-{correlative}'
                )[:100],
                cash_flow_type='E',
                cash_flow_total=total,
                document_type_attached=document_type,
            )

            applied_type = _apply_reception_type_commodity(order_obj.encomienda, type_commodity)

    except Order.DoesNotExist:
        return JsonResponse(
            {'error': 'La encomienda no existe o no pertenece a su sede.'},
            status=HTTPStatus.NOT_FOUND,
        )
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=HTTPStatus.BAD_REQUEST)
    except RuntimeError as exc:
        return JsonResponse(
            {'error': f'No se pudo emitir el comprobante en 4Fact: {exc}'},
            status=HTTPStatus.BAD_GATEWAY,
        )

    type_label = dict(TYPE_COMMODITY_CHOICES).get(applied_type, applied_type)
    return JsonResponse({
        'message': (
            f'Cobro registrado correctamente en la caja “{cash_obj.name}”. '
            f'El comprobante {serial_record.serial}-{correlative} fue emitido satisfactoriamente. '
            f'Estado de encomienda: {type_label.title()}.'
        ),
        'order_id': order_obj.id,
        'document_number': f'{serial_record.serial}-{correlative}',
        'type_commodity': applied_type,
        'pdf_url': reverse('comercial:print_bill_order_commodity', kwargs={'pk': order_obj.id}),
    }, status=HTTPStatus.OK)


def check_commodity_destiny(o):
    type_commodity_destiny = False
    for oa in o.orderaction_set.all():
        if oa.type == 'D':
            if oa.client is None and oa.order_addressee.names == '':
                type_commodity_destiny = True
    return type_commodity_destiny


def _quantize_money(value):
    return decimal.Decimal(value).quantize(decimal.Decimal('0.00'),
                                           rounding=decimal.ROUND_HALF_EVEN)


def _order_row_total(order_obj, totals=None):
    """
    Importe de la fila. Reproduce Order.sum_total_details(): la suma de los
    detalles y, si no hay detalles, el total guardado en la orden.
    """
    if totals is not None:
        amount = totals.get(order_obj.id)
    else:
        amount = order_obj.sum_total_details()
    if amount is None:
        amount = order_obj.total or decimal.Decimal('0')
    return _quantize_money(amount)


def _batch_order_totals(order_set):
    """Suma de detalles de todas las órdenes en una sola consulta."""
    order_ids = [order.id for order in order_set]
    if not order_ids:
        return {}
    sums = dict(
        OrderDetail.objects
        .filter(order_id__in=order_ids)
        .values_list('order_id')
        .annotate(total_amount=Sum('amount'))
        .values_list('order_id', 'total_amount')
    )
    return {order_id: _quantize_money(amount) for order_id, amount in sums.items()}


def _batch_destination_recipients(order_set):
    """
    Destinatario principal por orden usando el orderaction_set ya prefetcheado.
    Mismo criterio que _destination_recipient: primero la acción 'D' con
    cliente registrado; si no, la primera acción 'D'.
    """
    recipients = {}
    for order_obj in order_set:
        addressees = [action for action in order_obj.orderaction_set.all() if action.type == 'D']
        with_client = next((action for action in addressees if action.client_id), None)
        recipients[order_obj.id] = with_client or (addressees[0] if addressees else None)
    return recipients


def _batch_client_documents(recipient_actions):
    """Documento del destinatario por cliente, en una sola consulta."""
    client_ids = {
        action.client_id for action in recipient_actions if action is not None and action.client_id
    }
    if not client_ids:
        return {}
    documents = {}
    queryset = ClientType.objects.filter(client_id__in=client_ids).order_by('id')
    for client_type in queryset:
        # setdefault replica el .first() por pk de la versión por orden.
        documents.setdefault(client_type.client_id, (
            client_type.document_type_id, client_type.document_number,
        ))
    return documents


def get_order_comodity_values(order_set=None, totals=None):
    """
    Normaliza las órdenes a filas de reporte.

    `totals` es opcional: si se entrega un mapa {order_id: Decimal} con la suma
    de los detalles, se evita un aggregate por orden. El reporte total lo usa
    porque consulta toda la empresa y el aggregate por orden lo hace inviable.
    """
    order_dict = []
    # cont_counted = 0
    for o in order_set:

        type_commodity_destiny = False

        item_detail_order = []
        item_route_destiny = []
        item_action_addressee = []
        item_action_sender = []
        item_set_employee = []

        for od in o.orderdetail_set.all():
            item_detail = {
                'id': od.id,
                'quantity': od.quantity,
                'unit_id': od.unit.id if od.unit_id else None,
                'weight': od.weight,
                'unit_description': (od.unit.description or od.unit.name) if od.unit_id else 'SIN UND',
                'description': od.description
            }

            item_detail_order.append(item_detail)

        destiny_label = get_service_destiny_label(o)
        if destiny_label != '—':
            item_route_destiny.append({'id': 0, 'type': 'D', 'subsidiary': destiny_label})

        for oa in o.orderaction_set.all():

            if oa.type == 'D':
                if oa.client_id:
                    _client_names = oa.client.names or ''
                else:
                    _client_names = (oa.order_addressee.names if oa.order_addressee_id else '') or ''
                    if not _client_names:
                        type_commodity_destiny = True
                        _client_names = 'CANJE DE ENCOMIENDA'

                item_action_addressee.append({
                    'id': oa.id,
                    'client_names': _client_names,
                })

            elif oa.type == 'R':
                if oa.client_id:
                    _client_sender_names = oa.client.names or ''
                else:
                    _client_sender_names = (oa.order_addressee.names if oa.order_addressee_id else '') or ''

                item_action_sender.append({
                    'id': oa.id,
                    'client_names': _client_sender_names,
                })

        if o.truck_id:
            item_set_employee.append({
                'id': o.truck_id,
                'names': o.truck.license_plate,
            })

        order_bill = getattr(o, 'orderbill', None)
        # Pago destino cobrado en sede destino: se marca con OrderBill, sin cambiar way_to_pay.
        destination_collected = (
            o.way_to_pay == 'D'
            and order_bill is not None
            and order_bill.status == 'E'
        )

        order_item = {
            'id': o.id,
            'company': o.company.short_name if o.company_id else '',
            'transfer_date': o.transfer_date,
            'create_date': o.create_at,
            'order_service_number': _order_service_label(o),
            'type_document': o.type_document,
            'type_document_label': o.get_type_document_display(),
            'service_type': o.service_type,
            'service_type_label': o.get_service_type_display(),
            'serial': o.serial,
            'correlative_sale': o.correlative_sale,
            'total': _order_row_total(o, totals),
            'way_to_pay': o.way_to_pay,
            'way_to_pay_label': o.get_way_to_pay_display(),
            'destination_collected': destination_collected,
            'status': o.status,
            'status_label': o.get_status_display(),
            'status_transport': (
                o.encomienda.get_status_transport_display()
                if getattr(o, 'encomienda', None)
                else '—'
            ),
            'destiny_label': destiny_label,
            'user': o.user.username if o.user_id else '',
            'item_detail_order': item_detail_order,
            'item_route_destiny': item_route_destiny,
            'item_action_addressee': item_action_addressee,
            'item_action_sender': item_action_sender,
            'item_set_employee': item_set_employee,
            'type_commodity_destiny': type_commodity_destiny,
        }
        order_dict.append(order_item)

    return order_dict


def report_manifest_grid(request):
    if request.method == 'GET':
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        company_rotation_obj = user_obj.companyuser.company_rotation
        date_now = datetime.now().strftime("%Y-%m-%d")
        serials = get_serial_subsidiary_company(subsidiary_obj=subsidiary_obj,
                                                company_rotation_obj=company_rotation_obj)
        serial_commodity = serials.get('serial_commodity')
        programmings = get_programmings(False, subsidiary_obj=subsidiary_obj, company_obj=company_rotation_obj)
        # programmings = Programming.objects.filter(status__in=['P'], subsidiary=subsidiary_obj, departure_date=date_now).order_by('id')
        return render(request, 'comercial/report_manifest.html', {
            'date_now': date_now,
            'programmings': programmings,
            'serial': serial_commodity
        })

    elif request.method == 'POST':
        start_date = str(request.POST.get('start-date'))
        end_date = str(request.POST.get('end-date'))
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)

        if start_date == end_date:
            # op_set = OrderProgramming.objects.filter(manifest__subsidiary=subsidiary_obj, manifest__created_at__date=start_date, manifest__isnull=False).annotate(Sum('manifest_id')).first()
            manifest_set = Manifest.objects.filter(subsidiary=subsidiary_obj, created_at__date=start_date)
        else:
            manifest_set = Manifest.objects.filter(subsidiary=subsidiary_obj,
                                                   created_at__date__range=[start_date, end_date])
            # op_set = OrderProgramming.objects.filter(manifest__subsidiary=subsidiary_obj, manifest__created_at__date__range=[start_date, end_date], manifest__isnull=False).annotate(Sum('manifest_id')).first()

        has_rows = False
        if manifest_set:
            has_rows = True
        else:
            data = {'error': "No hay manifiestos registradas"}
            response = JsonResponse(data)
            response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
            return response

        tpl = loader.get_template('comercial/report_manifest_grid.html')
        context = ({
            'manifest_set': manifest_set,
            'has_rows': has_rows
        })
        return JsonResponse({
            'grid': tpl.render(context, request),
        }, status=HTTPStatus.OK)


def get_truck(request):
    if request.method == 'GET':
        pk = request.GET.get('pk', '')

        truck_set = Truck.objects.filter(id=pk)
        truck_serialized_data = serializers.serialize('json', truck_set)
        return JsonResponse({
            'success': True,
            'truck_serialized': truck_serialized_data,
        })
    return JsonResponse({'error': True, 'message': 'Error de peticion.'})


def cancel_commodity(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Error de peticion.'}, status=HTTPStatus.BAD_REQUEST)

    user_obj = request.user

    reason = str(request.POST.get('reason', '')).strip()
    if not reason:
        return JsonResponse({'error': 'Debe indicar el motivo de anulación.'},
                            status=HTTPStatus.BAD_REQUEST)

    try:
        order_obj = Order.objects.get(pk=int(request.POST.get('pk', 0)), type_order='E')
    except (Order.DoesNotExist, ValueError):
        return JsonResponse({'error': 'La encomienda no existe.'}, status=HTTPStatus.NOT_FOUND)

    if order_obj.status == 'A':
        return JsonResponse({'error': 'La encomienda ya está anulada.'},
                            status=HTTPStatus.BAD_REQUEST)

    message = 'Encomienda anulada correctamente.'

    # Boleta/factura emitida electrónicamente: primero se anula en SUNAT
    if order_obj.type_document in ('B', 'F') and OrderBill.objects.filter(order=order_obj.id).exists():
        r = annul_invoice(order_obj.id)
        if not r.get('success'):
            sunat_msg = (r.get('message') or '').strip()
            error_msg = sunat_msg or 'Error de anulación en SUNAT. Actualice o vuelva a intentarlo.'
            return JsonResponse(
                {'error': error_msg},
                status=HTTPStatus.INTERNAL_SERVER_ERROR)
        message = 'Encomienda anulada correctamente en SUNAT.'

    order_obj.status = 'A'
    order_obj.cancel_motive = reason
    order_obj.save()
    CashFlow.objects.filter(order=order_obj).delete()

    # Re-render de la grilla con los mismos filtros del reporte
    start_date = (request.POST.get('start-date') or '').strip()
    end_date = (request.POST.get('end-date') or '').strip()
    user_selected = request.POST.get('user')
    way_to_pay = request.POST.get('way_to_pay')
    destiny = request.POST.get('destiny')
    service_type = request.POST.get('service_type')

    subsidiary_obj = get_subsidiary_by_user(user_obj)
    order_set = filter_report_orders(
        subsidiary_obj, start_date, end_date,
        service_type=service_type,
        user_selected=user_selected,
        way_to_pay=way_to_pay,
        destiny=destiny,
    )
    order_dict = get_order_comodity_values(order_set=order_set)

    tpl = loader.get_template('comercial/report_services_grid.html')
    context = _report_grid_context(
        order_dict, start_date, end_date, user_selected, way_to_pay, destiny,
    )
    return JsonResponse({
        'message': message,
        'grid': tpl.render(context, request)
    }, status=HTTPStatus.OK)


def get_modal_change(request):
    if request.method == 'GET':
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        _subsidiary_origin = request.GET.get('_subsidiary_origin', '')
        _order_id = request.GET.get('_order_id', '')
        subsidiary_set = ''
        # if subsidiary_obj.id == 1:

        subsidiary_set = Subsidiary.objects.all().exclude(id=subsidiary_obj.id)

        tpl = loader.get_template('comercial/new_destiny_comodity.html')
        context = ({
            'subsidiary_set': subsidiary_set,
            'subsidiary_origin': _subsidiary_origin,
            'order_id': _order_id,
        })
        return JsonResponse({
            'grid': tpl.render(context, request),
        }, status=HTTPStatus.OK)


def change_destiny(request):
    if request.method == 'POST':
        order_id = request.POST.get('orden', '')
        new_destiny = int(request.POST.get('new_destiny', ''))
        new_subsidiary_destiny_obj = Subsidiary.objects.get(id=new_destiny)
        order_obj = Order.objects.get(id=int(order_id))
        commodity_obj = OrderCommodity.objects.filter(order=order_obj).first()
        if commodity_obj is None:
            commodity_obj = OrderCommodity(order=order_obj)
        commodity_obj.office_destination = new_subsidiary_destiny_obj
        commodity_obj.save()

        return JsonResponse({
            'message': 'Sucursal actualizada correctamente',
            'destiny': new_subsidiary_destiny_obj.name,
        }, status=HTTPStatus.OK)


def get_modal_way_pay(request):
    if request.method == 'GET':
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        way_to_pay = request.GET.get('way_to_pay', '')
        _order_id = request.GET.get('_order_id', '')
        tpl = loader.get_template('comercial/new_way_to_pay_modal.html')

        context = ({
            'choices_type_payments': Order._meta.get_field('way_to_pay').choices,
            'order_id': _order_id,
        })
        return JsonResponse({
            'grid': tpl.render(context, request),
        }, status=HTTPStatus.OK)


def change_way_to_pay(request):
    if request.method == 'POST':
        order_id = request.POST.get('orden', '')
        way_to_pay = str(request.POST.get('way_to_pay', ''))
        order_obj = Order.objects.get(id=int(order_id))
        order_obj.way_to_pay = way_to_pay
        order_obj.save()
        return JsonResponse({
            'message': 'Cambio actualizado correctamente',
            'way_to_pay': way_to_pay,
            'total': order_obj.total,
        }, status=HTTPStatus.OK)


def save_truck_exit(request):
    if request.method == 'GET':
        programming_id = request.GET.get('programming_id', '')
        truck_exit = request.GET.get('truck_exit', '')
        programming_obj = Programming.objects.get(id=int(programming_id))
        programming_obj.truck_exit = truck_exit
        programming_obj.save()

        return JsonResponse({
            'success': True,
        })
    return JsonResponse({'error': True, 'message': 'Error de peticion.'})


def check_bill(request):
    if request.method == 'GET':
        order_id = request.GET.get('order_id', '')
        try:
            order_bill = OrderBill.objects.get(order_id=order_id)
        except OrderBill.DoesNotExist:
            return JsonResponse({'success': False, 'message': 'Orden no encontrada.'}, status=HTTPStatus.NOT_FOUND)

        if not (order_bill.link_xml and order_bill.link_cdr):
            result = get_sale_by_id(order_bill.invoice_id)
            if not result.get('success'):
                return JsonResponse({'success': False, 'message': 'Orden sin comprobante electrónico'},
                                    status=HTTPStatus.OK)

            order_bill.link_xml = result.get('linkXml')
            order_bill.link_cdr = result.get('linkCdr')
            order_bill.save()

        return JsonResponse({
            'success': True,
            'linkXml': order_bill.link_xml,
            'linkCdr': order_bill.link_cdr,
        }, status=HTTPStatus.OK)
    return JsonResponse({'error': True, 'message': 'Error de peticion.'})


def get_all_programmings(request):
    if request.method == 'GET':
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        my_date = datetime.now()
        formatdate = my_date.strftime("%Y-%m-%d")
        
        # Obtener fecha de la URL si se proporciona
        date_param = request.GET.get('date', formatdate)
        
        # Convertir la fecha a objeto datetime
        try:
            search_date = datetime.strptime(date_param, "%Y-%m-%d").date()
        except ValueError:
            search_date = my_date.date()
        
        # Obtener todas las programaciones SOLO de trucks para la fecha especificada
        programmings = Programming.objects.filter(
            departure_date=search_date,
            truck__isnull=False
        ).select_related('truck', 'subsidiary')
        
        # Agrupar por placa
        trucks_programmings = {}
        for programming in programmings:
            license_plate = programming.truck.license_plate
            if license_plate not in trucks_programmings:
                trucks_programmings[license_plate] = {
                    'truck': programming.truck,
                    'programmings': []
                }
            trucks_programmings[license_plate]['programmings'].append(programming)

        return render(request, 'comercial/get_trucks_programmings.html', {
            'subsidiary_obj': subsidiary_obj,
            'user_obj': user_obj,
            'date_now': formatdate,
            'search_date': search_date,
            'trucks_programmings': trucks_programmings,
        })


def get_trucks_programming_grid(request):
    if request.method == 'GET':
        user_id = request.user.id
        user_obj = User.objects.get(id=user_id)
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        my_date = datetime.now()
        formatdate = my_date.strftime("%Y-%m-%d")
        
        # Obtener parámetros de la URL
        date_param = request.GET.get('date', formatdate)
        license_plate = request.GET.get('plate', '')
        
        # Convertir la fecha a objeto datetime
        try:
            search_date = datetime.strptime(date_param, "%Y-%m-%d").date()
        except ValueError:
            search_date = my_date.date()
        
        # Obtener programaciones para la placa y fecha específicas
        programmings = Programming.objects.filter(
            departure_date=search_date
        ).select_related('truck', 'subsidiary')

        if license_plate:
            programmings = programmings.filter(truck__license_plate=license_plate)

        vehicle_info = None
        if license_plate:
            truck = Truck.objects.filter(license_plate=license_plate).first()
            if truck:
                vehicle_info = {'truck': truck}

        return render(request, 'comercial/get_trucks_programming_grid.html', {
            'subsidiary_obj': subsidiary_obj,
            'user_obj': user_obj,
            'date_now': formatdate,
            'search_date': search_date,
            'license_plate': license_plate,
            'vehicle_info': vehicle_info,
            'programmings': programmings,
        })


# ----------------------- Remission guides assignment -----------------------

class GuideAssignmentView(TemplateView):
    """Asignación de órdenes de encomienda a una programación, sin guías de remisión."""
    template_name = 'comercial/guide_assignment.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_obj = self.request.user
        subsidiary_obj = get_subsidiary_by_user(user_obj)
        today = date.today()
        date_param = self.request.GET.get('date') or today.strftime('%Y-%m-%d')
        try:
            search_date = datetime.strptime(date_param, '%Y-%m-%d').date()
        except ValueError:
            search_date = today

        programmings = Programming.objects.filter(
            subsidiary=subsidiary_obj,
            departure_date=search_date,
            service_type__in=ASSIGNABLE_PROGRAMMING_TYPES,
            status__in=['P', 'R'],
        ).select_related(
            'truck',
            'truck__truck_model',
            'truck__truck_model__truck_brand',
            'subsidiary',
            'company',
            'route__destination',
            'cargo_manifest',
        ).prefetch_related(
            'assigned_orders__encomienda__office_destination',
            'assigned_orders__encomienda__delivery_destination',
        ).order_by('truck_exit', 'id')
        programmings = list(programmings)
        requested_id = self.request.GET.get('programming') or ''
        selected_programming_id = int(requested_id) if str(requested_id).isdigit() else None
        if selected_programming_id not in {item.id for item in programmings}:
            selected_programming_id = programmings[0].id if programmings else None
        for programming in programmings:
            cargo_orders = [
                order for order in programming.assigned_orders.all()
                if order.type_order == 'E' and order.status in ('S', 'T')
            ]
            programming.assigned_count = len(cargo_orders)
            programming.route_destination = route_final_destination(programming)
            programming.is_selected = programming.id == selected_programming_id
            programming.manifest_destinations_json = json.dumps(
                unique_destination_labels(cargo_orders),
            )

        subsidiary_destinations = []
        seen_destinations = set()
        for sub in Subsidiary.objects.filter(is_enabled=True).order_by('short_name', 'name'):
            label = (sub.name or sub.short_name or '').strip().upper()
            if label and label not in seen_destinations:
                seen_destinations.add(label)
                subsidiary_destinations.append(label)

        pending_orders = Order.objects.filter(
            subsidiary=subsidiary_obj,
            type_order='E',
            service_type='E',
            status='P',
            programming__isnull=True,
        ).select_related(
            'encomienda__office_destination',
            'client',
            'user',
            'orderbill',
        ).prefetch_related(
            'orderaction_set__client',
            'orderdetail_set',
        ).order_by('-id')[:200]

        assigned_orders = Order.objects.filter(
            type_order='E',
            status__in=['S', 'T'],
            programming__departure_date=search_date,
            programming__subsidiary=subsidiary_obj,
            programming__service_type__in=ASSIGNABLE_PROGRAMMING_TYPES,
        ).select_related(
            'orderbill', 'encomienda__office_destination',
            'programming', 'programming__truck', 'truck',
        ).order_by('-id')

        cargo_manifests = CargoManifest.objects.filter(
            programming__departure_date=search_date,
            programming__subsidiary=subsidiary_obj,
            programming__service_type__in=ASSIGNABLE_PROGRAMMING_TYPES,
        ).exclude(status='X').select_related(
            'programming', 'truck',
        )

        context.update({
            'search_date': search_date,
            'selected_programming_id': selected_programming_id,
            'programmings': programmings,
            'pending_orders': pending_orders,
            'assigned_orders': assigned_orders,
            'cargo_manifests': cargo_manifests,
            'subsidiary': subsidiary_obj,
            'manifest_subsidiary_destinations_json': json.dumps(subsidiary_destinations),
        })
        return context


def _order_service_label(order_obj):
    """Etiqueta legible de la orden de servicio: serie-correlativo o OS-id."""
    if (order_obj.order_serial or '').strip() and (order_obj.order_correlative or '').strip():
        return f'{order_obj.order_serial}-{order_obj.order_correlative}'
    return f'OS-{order_obj.id}'


def _recaudos_cashflows_for_subsidiary(subsidiary_obj, start_date, end_date):
    """Cobros realizados en esta sede por encomiendas emitidas en otras sedes."""
    return CashFlow.objects.filter(
        cash__subsidiary=subsidiary_obj,
        type='E',
        order__type_order='E',
        order__isnull=False,
        transaction_date__range=[start_date, end_date],
    ).exclude(
        order__subsidiary=subsidiary_obj,
    ).select_related(
        'order', 'order__subsidiary', 'order__user', 'order__company', 'order__orderbill',
        'order__encomienda__office_destination', 'order__encomienda__office_origin',
        'order__encomienda__delivery_destination', 'order__client', 'cash', 'user',
    ).prefetch_related(
        Prefetch('order__orderdetail_set', queryset=OrderDetail.objects.select_related('unit')),
        Prefetch('order__orderaction_set', queryset=OrderAction.objects.select_related('client', 'order_addressee')),
    ).order_by('transaction_date', 'id')


def _recaudo_rows(cashflow_qs):
    rows = []
    seen = set()
    for cf in cashflow_qs:
        order = cf.order
        if not order:
            continue
        # avoid duplicate order+cashflow weirdness; keep cashflow rows (a collection event)
        key = cf.id
        if key in seen:
            continue
        seen.add(key)

        sender = ''
        addressee = ''
        for oa in order.orderaction_set.all():
            if oa.type == 'R' and not sender:
                sender = (oa.client.names if oa.client_id else (oa.order_addressee.names if oa.order_addressee_id else '')) or ''
            elif oa.type == 'D' and not addressee:
                addressee = (oa.client.names if oa.client_id else (oa.order_addressee.names if oa.order_addressee_id else '')) or ''

        detail = ''
        detail_obj = next(iter(order.orderdetail_set.all()), None)
        if detail_obj:
            detail = (detail_obj.description or '').strip()

        origin_name = ''
        encomienda = getattr(order, 'encomienda', None)
        if encomienda and encomienda.office_origin_id:
            origin_name = encomienda.office_origin.name or encomienda.office_origin.short_name or ''
        elif order.subsidiary_id:
            origin_name = order.subsidiary.name or ''

        collector = _user_display_name(cf.user) if cf.user_id else _user_display_name(order.user)

        amount = _money_value(cf.total)
        doc_label = '-'
        if (order.serial or '').strip() and order.correlative_sale:
            doc_label = f"{order.serial}-{str(order.correlative_sale).zfill(6)}"
        elif order.correlative_sale:
            doc_label = str(order.correlative_sale).zfill(6)

        rows.append({
            'id': cf.id,
            'order_id': order.id,
            'date': cf.transaction_date,
            'order_service_number': _order_service_label(order),
            'serial': order.serial or '',
            'correlative_sale': order.correlative_sale or '',
            'document_label': doc_label,
            'sender': (sender or '-').upper(),
            'addressee': (addressee or '-').upper(),
            'detail': (detail or '-').upper(),
            'origin': (origin_name or '-').upper(),
            'collector': collector or '-',
            'payment_method': _payment_method_label_local(cf.payment_method),
            'total': amount,
            'total_display': f"{amount:.2f}",
            'status': order.status,
        })
    return rows


def _recaudos_total(rows):
    total = decimal.Decimal('0.00')
    for row in rows:
        if row.get('status') == 'A':
            continue
        total += _money_value(row.get('total'))
    return total.quantize(decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN)


def _report_payment_totals(order_dict):
    """Suma importes al contado (C) y pago destino (D); excluye anulados y canjes."""
    total_cash = decimal.Decimal('0.00')
    total_destination = decimal.Decimal('0.00')
    for row in order_dict:
        if row.get('status') == 'A' or row.get('type_commodity_destiny'):
            continue
        amount = decimal.Decimal(str(row.get('total') or 0))
        if row.get('way_to_pay') == 'C':
            total_cash += amount
        elif row.get('way_to_pay') == 'D':
            total_destination += amount
    return (
        total_cash.quantize(decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN),
        total_destination.quantize(decimal.Decimal('0.00'), rounding=decimal.ROUND_HALF_EVEN),
    )


def _report_grid_context(order_dict, start_date, end_date, user_selected, way_to_pay, destiny):
    total_cash, total_destination = _report_payment_totals(order_dict)
    return {
        'order_set': order_dict,
        'count': len(order_dict),
        'f1': start_date,
        'f2': end_date,
        't': report_filter_url_value(user_selected),
        'w': report_filter_url_value(way_to_pay),
        'd': report_filter_url_value(destiny),
        'total_cash': total_cash,
        'total_destination': total_destination,
        'total_general': total_cash + total_destination,
    }


def validate_order_for_carrier_guide(order_obj, programming_obj):
    """
    Validación rápida (sin llamadas externas) de los datos que 4FACT exige
    para la GRT. Es un espejo de send_guide_transportation_fact pero solo
    valida: no genera PDF ni envía nada. Devuelve una lista de errores
    (vacía si la orden pasa el filtro).
    """
    errors = []

    if not programming_obj:
        return ['No hay programación seleccionada.']
    if not programming_obj.departure_date:
        errors.append('La programación no tiene fecha de salida (inicio de traslado).')

    # Vehículo y conductor
    truck_obj = programming_obj.truck
    truck_plate = ((truck_obj.license_plate if truck_obj else '') or '').strip()
    if not truck_plate:
        errors.append('La programación no tiene vehículo con placa.')
    driver_name = (programming_obj.support_pilot or '').strip()
    if not driver_name:
        errors.append('La programación no tiene conductor asignado.')
    else:
        _, driver_license = _driver_from_employee_name(driver_name)
        driver_license = (driver_license or '').strip()
        driver_document = ''.join(ch for ch in driver_license if ch.isdigit())
        if not driver_license:
            errors.append(f'El conductor "{driver_name}" no tiene licencia registrada.')
        elif not driver_document:
            errors.append(f'La licencia del conductor "{driver_name}" no contiene el DNI.')

    # Empresa emisora (RUC)
    company_obj = order_obj.company or programming_obj.company
    if not company_obj or not (company_obj.ruc or '').strip():
        errors.append('No se encontró la empresa (RUC) asociada a la orden.')

    # Cliente (remitente que contrata el servicio)
    remitter_action = order_obj.orderaction_set.filter(type='R').select_related('client').last()
    client_obj = None
    if remitter_action and remitter_action.client_id:
        client_obj = remitter_action.client
    elif order_obj.client_id:
        client_obj = order_obj.client
    client_type_document, client_nro_document = _client_document_info(client_obj)
    client_names = (client_obj.names or '').strip() if client_obj else ''
    if not client_names:
        errors.append('Falta el nombre del cliente (remitente).')
    if not client_nro_document:
        errors.append('Falta el documento del cliente (remitente).')
    if client_type_document is None:
        errors.append('Falta el tipo de documento del cliente (remitente).')

    # Destinatario
    receiver_action = order_obj.orderaction_set.filter(type='D').select_related(
        'client', 'order_addressee',
    ).last()
    receiver_obj = None
    if receiver_action and receiver_action.client_id:
        receiver_obj = receiver_action.client
    elif order_obj.client_id:
        receiver_obj = order_obj.client
    receiver_type_document, receiver_nro_document = _client_document_info(receiver_obj)
    receiver_names = (receiver_obj.names or '').strip() if receiver_obj else ''
    if not receiver_names and receiver_action and receiver_action.order_addressee_id:
        receiver_names = (receiver_action.order_addressee.names or '').strip()
    if not receiver_names:
        errors.append('Falta el nombre del destinatario.')
    if not receiver_nro_document:
        errors.append('Falta el documento del destinatario.')
    if receiver_type_document is None:
        errors.append('Falta el tipo de documento del destinatario.')

    # Puntos de partida / llegada y ubigeos (mismos fallbacks que el envío real)
    origin_full, origin_address, origin_ubigeo = _route_point(order_obj, 'O')
    destiny_full, destiny_address, arrival_ubigeo = _route_point(order_obj, 'D')
    try:
        encomienda = order_obj.encomienda
    except ObjectDoesNotExist:
        encomienda = None
    if encomienda:
        if not origin_address and encomienda.office_origin_id:
            origin_sub = encomienda.office_origin
            origin_address = (origin_sub.address or '').strip()
            origin_full = origin_address
            if not origin_ubigeo:
                origin_ubigeo = (origin_sub.ubigeo or '').strip()
        if encomienda.is_reparto:
            destiny_address = encomienda.effective_destination_address()
            destiny_full = destiny_address
            arrival_ubigeo = encomienda.effective_arrival_ubigeo()
        elif not destiny_address and encomienda.office_destination_id:
            destiny_sub = encomienda.office_destination
            destiny_address = (destiny_sub.address or '').strip()
            destiny_full = destiny_address
            if not arrival_ubigeo:
                arrival_ubigeo = (destiny_sub.ubigeo or '').strip()
    if not origin_ubigeo:
        _, origin_ubigeo = _client_address_info(client_obj)
    if not arrival_ubigeo and not (encomienda and encomienda.is_reparto):
        _, arrival_ubigeo = _client_address_info(receiver_obj)

    if not (origin_full or origin_address):
        errors.append('Falta la dirección del punto de partida (ruta origen).')
    if not (destiny_full or destiny_address):
        errors.append('Falta la dirección del punto de llegada (ruta destino).')
    if not origin_ubigeo:
        errors.append('Falta el ubigeo del punto de partida (configúrelo en la sede de origen).')
    if not arrival_ubigeo:
        if encomienda and encomienda.type_guide == 'R':
            errors.append('Falta el ubigeo del punto de reparto (6 dígitos).')
        else:
            errors.append('Falta el ubigeo del punto de llegada (configúrelo en la sede de destino).')

    # Detalle: ítems, peso y bultos
    details = list(order_obj.orderdetail_set.all())
    if not details:
        errors.append('La orden no tiene detalles para la guía.')
    else:
        has_valid_item = any(
            (d.quantity or d.quantity_sold or decimal.Decimal(0)) > 0 for d in details
        )
        if not has_valid_item:
            errors.append('No hay ítems con cantidad válida para enviar.')
        total_weight = sum((d.weight or 0) for d in details)
        total_packages = sum((d.quantity or 0) for d in details)
        if total_weight <= 0:
            errors.append('El peso bruto total debe ser mayor a 0.')
        if total_packages <= 0:
            errors.append('La cantidad de bultos debe ser mayor a 0.')

    return errors


def assign_order_guide(request):
    """
    POST: asigna una o varias órdenes de servicio a una programación.
    Valida cada orden (filtro pre-4FACT) y solo emite la GRT de las que pasan.
    Las que fallan se devuelven como warnings.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'message': 'Método no permitido.'}, status=HTTPStatus.BAD_REQUEST)

    raw_ids = (request.POST.get('order_ids') or request.POST.get('order_id') or '').strip()
    order_ids = [int(part) for part in raw_ids.split(',') if part.strip().isdigit()]
    if not order_ids:
        return JsonResponse({'success': False, 'message': 'No se indicaron órdenes de servicio.'},
                            status=HTTPStatus.BAD_REQUEST)
    try:
        programming_id = int(request.POST.get('programming_id') or 0)
        programming_obj = Programming.objects.select_related(
            'truck', 'subsidiary', 'company',
        ).get(pk=programming_id)
    except Programming.DoesNotExist:
        return JsonResponse({'success': False, 'message': 'Programación no encontrada.'},
                            status=HTTPStatus.NOT_FOUND)

    subsidiary_obj = get_subsidiary_by_user(request.user)
    if subsidiary_obj and programming_obj.subsidiary_id != subsidiary_obj.id:
        return JsonResponse({
            'success': False,
            'message': f'La programación no pertenece a la sede activa ({subsidiary_obj.name}).',
        }, status=HTTPStatus.BAD_REQUEST)

    assigned = []
    warnings = []
    for order_id in order_ids:
        try:
            order_obj = Order.objects.select_related(
                'encomienda', 'orderbill', 'client', 'company', 'subsidiary',
            ).get(pk=order_id)
        except Order.DoesNotExist:
            warnings.append(f'OS #{order_id}: orden no encontrada.')
            continue

        label = _order_service_label(order_obj)
        if subsidiary_obj and order_obj.subsidiary_id != subsidiary_obj.id:
            warnings.append(f'{label}: no pertenece a la sede activa ({subsidiary_obj.name}).')
            continue
        if order_obj.status == 'A':
            warnings.append(f'{label}: la encomienda está anulada y no se puede asignar.')
            continue
        if not programming_obj.departure_date:
            warnings.append(f'{label}: la programación no tiene fecha de salida.')
            continue
        if not programming_obj.truck_id:
            warnings.append(f'{label}: la programación no tiene vehículo.')
            continue
        try:
            assign_order_to_programming(order_obj, programming_obj, request.user)
            assigned.append({
                'order_id': order_obj.id,
                'label': label,
            })
        except ValueError as exc:
            warnings.append(f'{label}: {exc}')
        except Exception as exc:
            warnings.append(f'{label}: {exc}')

    if assigned:
        if len(assigned) == 1:
            message = f'{assigned[0]["label"]} asignada a la programación.'
        else:
            message = f'{len(assigned)} órdenes asignadas a la programación.'
    else:
        message = 'Ninguna orden pudo asignarse. Revise las observaciones.'

    return JsonResponse({
        'success': bool(assigned),
        'message': message,
        'assigned': assigned,
        'warnings': warnings,
    }, status=HTTPStatus.OK)


def create_cargo_manifest(request):
    """POST: emite el manifiesto de carga con las órdenes asignadas. No genera guías."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'message': 'Método no permitido.'}, status=HTTPStatus.BAD_REQUEST)
    try:
        programming_id = int(request.POST.get('programming_id') or 0)
        programming_obj = Programming.objects.select_related(
            'truck', 'subsidiary', 'company', 'route__destination',
        ).get(
            pk=programming_id,
        )

        subsidiary_obj = get_subsidiary_by_user(request.user)
        if subsidiary_obj and programming_obj.subsidiary_id != subsidiary_obj.id:
            return JsonResponse({
                'success': False,
                'message': f'La programación no pertenece a la sede activa ({subsidiary_obj.name}).',
            }, status=HTTPStatus.BAD_REQUEST)

        destination_label = (request.POST.get('destination_label') or '').strip()
        if not destination_label:
            return JsonResponse({
                'success': False,
                'message': 'Seleccione el destino del manifiesto antes de emitir.',
            }, status=HTTPStatus.BAD_REQUEST)

        manifest = create_cargo_manifest_for_programming(
            programming_obj, request.user, destination_label=destination_label,
        )
        return JsonResponse({
            'success': True,
            'message': f'Manifiesto {manifest.document_number()} emitido.',
            'manifest_id': manifest.id,
            'document_number': manifest.document_number(),
            'guides_count': manifest.guides_count,
            'warnings': [],
        }, status=HTTPStatus.OK)
    except Programming.DoesNotExist:
        return JsonResponse({'success': False, 'message': 'Programación no encontrada.'}, status=HTTPStatus.NOT_FOUND)
    except ValueError as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=HTTPStatus.BAD_REQUEST)
    except Exception as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=HTTPStatus.BAD_REQUEST)


def create_carrier_guide(request):
    return JsonResponse({
        'success': False,
        'message': 'Este proyecto no emite guías de remisión transportista ni remitente.',
    }, status=HTTPStatus.BAD_REQUEST)


def unassign_order_guide(request):
    """POST: desasigna una orden (vuelve a pendientes)."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'message': 'Método no permitido.'}, status=HTTPStatus.BAD_REQUEST)
    try:
        order_id = int(request.POST.get('order_id') or request.POST.get('guide_id') or 0)
        order_obj = Order.objects.select_related('programming', 'subsidiary').get(pk=order_id)
        subsidiary_obj = get_subsidiary_by_user(request.user)
        order_subsidiary_id = order_obj.subsidiary_id or (
            order_obj.programming.subsidiary_id if order_obj.programming_id else None
        )
        if subsidiary_obj and order_subsidiary_id and order_subsidiary_id != subsidiary_obj.id:
            return JsonResponse({
                'success': False,
                'message': f'La orden no pertenece a la sede activa ({subsidiary_obj.name}).',
            }, status=HTTPStatus.BAD_REQUEST)
        unassign_order_from_programming(order_obj)
        return JsonResponse({
            'success': True,
            'message': 'Desasignado. La orden de servicio volvió a pendientes.',
        }, status=HTTPStatus.OK)
    except Order.DoesNotExist:
        return JsonResponse({'success': False, 'message': 'Orden no encontrada.'}, status=HTTPStatus.NOT_FOUND)
    except ValueError as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=HTTPStatus.BAD_REQUEST)
    except Exception as exc:
        return JsonResponse({'success': False, 'message': str(exc)}, status=HTTPStatus.BAD_REQUEST)

