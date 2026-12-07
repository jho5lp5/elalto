"""Helpers: orden de servicio → programación. No emite guías de remisión."""
import decimal
from datetime import date

from django.db import transaction
from django.db.models import Sum

from apps.users.models import Employee
from apps.users.subsidiary_serial_helpers import get_serial_record
from .models import (
    CargoManifest,
    CarrierRemissionGuide,
    Driver,
    Programming,
)

# Pasajeros (V) y encomiendas (E) aceptan asignación de carga.
ASSIGNABLE_PROGRAMMING_TYPES = ('E', 'V')


def _order_totals(order_obj):
    agg = order_obj.orderdetail_set.aggregate(
        weight=Sum('weight'),
        packages=Sum('quantity'),
    )
    weight = agg['weight'] or decimal.Decimal('0')
    packages = agg['packages'] or decimal.Decimal('0')
    return weight, packages


def _next_guide_serial(subsidiary, company, service_type):
    """Return (serial, correlative_str) and increment the serial record."""
    record = get_serial_record(subsidiary, company, service_type=service_type, document_type='G')
    if not record and service_type == 'A':
        record = get_serial_record(subsidiary, company, service_type=service_type, document_type='T')
    if not record:
        record = get_serial_record(subsidiary, company, service_type=service_type, document_type='T')
    if not record:
        prefixes = {'T': 'TR', 'R': 'GR', 'A': 'MC'}
        return prefixes.get(service_type, 'DOC'), '000001'
    record.correlative = (record.correlative or 0) + 1
    record.save(update_fields=['correlative'])
    prefixes = {'T': 'TR', 'R': 'GR', 'A': 'MC'}
    serial = (record.serial or '').strip() or prefixes.get(service_type, 'DOC')
    return serial, str(record.correlative).zfill(6)


def _employee_license_by_name(full_name):
    """Busca licencia primero en Driver, luego en Employee (compatibilidad)."""
    if not full_name:
        return ''
    name = str(full_name).strip()
    name_upper = name.upper()
    for driver in Driver.objects.filter(is_active=True):
        if driver.full_name.upper() == name_upper:
            return driver.license_number or ''
    token = name.split()[0] if name else ''
    if token:
        driver = Driver.objects.filter(names__icontains=token, is_active=True).first()
        if driver:
            return driver.license_number or ''
    first = name.split(',')[0].strip()
    employee = Employee.objects.filter(names__icontains=first.split()[0], is_enabled=True).first()
    if not employee:
        employee = Employee.objects.filter(names__icontains=first[:20], is_enabled=True).first()
    return (employee.n_license or '') if employee else ''


def related_document_for_order(order_obj):
    """Documento relacionado (factura/boleta) o vacío si es solo orden de servicio."""
    if not order_obj:
        return ''
    order_bill = getattr(order_obj, 'orderbill', None)
    if order_bill is None and hasattr(order_obj, 'orderbill_set'):
        order_bill = order_obj.orderbill_set.first()
    if order_bill:
        bill_type = str(getattr(order_bill, 'type', '') or '')
        serial = (order_bill.serial or order_obj.serial or '').strip()
        number = str(
            getattr(order_bill, 'n_receipt', None) or order_obj.correlative_sale or ''
        ).zfill(6)
        if bill_type in ('1', 'F', '01'):
            return f'FACTURA ELECTRÓNICA: {serial}-{number}'
        if bill_type in ('2', '3', 'B', '03'):
            return f'BOLETA ELECTRÓNICA: {serial}-{number}'
        return f'DOCUMENTO: {serial}-{number}'
    if order_obj.type_document == 'F':
        return f'FACTURA ELECTRÓNICA: {order_obj.serial or ""}-{order_obj.correlative_sale or ""}'
    if order_obj.type_document == 'B':
        return f'BOLETA ELECTRÓNICA: {order_obj.serial or ""}-{order_obj.correlative_sale or ""}'
    return ''


def compact_destination_label(encomienda_obj):
    """Nombre corto de destino (sede o destino de reparto) para el manifiesto."""
    if not encomienda_obj:
        return ''
    if encomienda_obj.is_reparto:
        dest_name = ''
        if encomienda_obj.delivery_destination_id:
            dest_name = (encomienda_obj.delivery_destination.name or '').strip()
        if not dest_name:
            dest_name = (encomienda_obj.address_delivery or '').strip()
        return dest_name.upper() if dest_name else 'REPARTO'
    office = getattr(encomienda_obj, 'office_destination', None)
    if office:
        return ((office.name or office.short_name) or '').strip().upper()
    return ''


def unique_destination_labels(orders):
    """Destinos únicos y compactos de las órdenes asignadas."""
    labels = []
    seen = set()
    for order in orders:
        if order is None:
            continue
        if hasattr(order, 'order') and not hasattr(order, 'encomienda'):
            order = order.order
        label = compact_destination_label(getattr(order, 'encomienda', None))
        if not label or label in seen:
            continue
        seen.add(label)
        labels.append(label)
    return labels


def _destination_label_for_orders(orders):
    labels = unique_destination_labels(orders)
    if len(labels) == 1:
        return labels[0]
    return ''


def route_final_destination(programming_obj):
    """Nombre del destino final de la ruta de la programación."""
    if not programming_obj or not programming_obj.route_id:
        return ''
    route = programming_obj.route
    destination = getattr(route, 'destination', None) if route else None
    if destination is None:
        return ''
    return (destination.name or destination.short_name or '').strip().upper()


def assigned_orders_for(programming_obj):
    from apps.sales.models import Order
    return Order.objects.filter(
        programming=programming_obj,
        type_order='E',
        status__in=['S', 'T'],
    ).select_related(
        'encomienda', 'encomienda__office_destination', 'encomienda__delivery_destination',
        'orderbill', 'truck',
    )


@transaction.atomic
def assign_order_to_programming(order_obj, programming_obj, user):
    """Vincula la orden de servicio a la programación. No genera guías."""
    if not programming_obj:
        raise ValueError('Debe existir una programación para asignar la orden.')
    if programming_obj.service_type not in ASSIGNABLE_PROGRAMMING_TYPES:
        raise ValueError('La programación no admite asignación de encomiendas.')
    if order_obj.status == 'A':
        raise ValueError('No se puede asignar una encomienda anulada.')
    if order_obj.type_order != 'E':
        raise ValueError('Solo se asignan órdenes de encomienda.')
    if order_obj.status == 'T':
        raise ValueError(
            'La orden ya está en un manifiesto de carga. No se puede reasignar.'
        )
    if order_obj.status == 'S' and order_obj.programming_id == programming_obj.id:
        return order_obj

    order_obj.programming = programming_obj
    order_obj.truck = programming_obj.truck
    order_obj.transfer_date = programming_obj.departure_date
    order_obj.status = 'S'
    order_obj.save(update_fields=['programming', 'truck', 'transfer_date', 'status', 'update_at'])
    return order_obj


@transaction.atomic
def create_cargo_manifest_for_programming(programming_obj, user, destination_label=None):
    """Emite el manifiesto con las órdenes ya asignadas a la programación."""
    orders = list(assigned_orders_for(programming_obj))
    if not orders:
        raise ValueError('No hay órdenes asignadas a esta programación.')

    weight = decimal.Decimal('0')
    packages = decimal.Decimal('0')
    amount = decimal.Decimal('0')
    for order in orders:
        order_weight, order_packages = _order_totals(order)
        weight += order_weight
        packages += order_packages
        amount += order.total or 0

    destination = (destination_label or '').strip().upper()
    if not destination:
        destination = route_final_destination(programming_obj)
    if not destination:
        destination = _destination_label_for_orders(orders)
    if not destination:
        raise ValueError('Debe indicar el destino del manifiesto de carga.')

    driver_name = programming_obj.support_pilot or ''
    co_pilot_name = programming_obj.support_copilot or ''
    manifest = getattr(programming_obj, 'cargo_manifest', None)
    if manifest and manifest.status != 'X':
        manifest.total_weight = weight
        manifest.quantity_packages = packages
        manifest.guides_count = len(orders)
        manifest.total_amount = amount
        manifest.destination_label = destination
        manifest.driver_name = driver_name
        manifest.driver_license = _employee_license_by_name(driver_name) or manifest.driver_license
        manifest.co_pilot_name = co_pilot_name
        manifest.co_pilot_license = _employee_license_by_name(co_pilot_name) or manifest.co_pilot_license
        manifest.truck = programming_obj.truck
        manifest.emit_date = manifest.emit_date or date.today()
        manifest.status = 'I'
        manifest.save()
    else:
        serial, correlative = _next_guide_serial(
            programming_obj.subsidiary,
            programming_obj.company,
            'A',
        )
        manifest = CargoManifest.objects.create(
            programming=programming_obj,
            serial=serial,
            correlative=correlative,
            status='I',
            emit_date=date.today(),
            total_weight=weight,
            quantity_packages=packages,
            guides_count=len(orders),
            total_amount=amount,
            destination_label=destination,
            driver_name=driver_name,
            driver_license=_employee_license_by_name(driver_name),
            co_pilot_name=co_pilot_name,
            co_pilot_license=_employee_license_by_name(co_pilot_name),
            truck=programming_obj.truck,
            subsidiary=programming_obj.subsidiary,
            company=programming_obj.company,
            user=user,
        )

    for order in orders:
        if order.status == 'S':
            order.status = 'T'
            order.save(update_fields=['status', 'update_at'])

    if programming_obj.status == 'P':
        programming_obj.status = 'R'
        programming_obj.save(update_fields=['status'])
    return manifest


@transaction.atomic
def unassign_order_from_programming(order_obj):
    """Quita la orden de la programación. No permite desasignar si ya está en manifiesto."""
    if order_obj.status == 'T':
        raise ValueError('No se puede desasignar: la orden ya está en un manifiesto de carga.')
    if order_obj.status != 'S':
        raise ValueError('La orden no está asignada a una programación.')
    order_obj.programming = None
    order_obj.truck = None
    order_obj.status = 'P'
    order_obj.save(update_fields=['programming', 'truck', 'status', 'update_at'])
    return order_obj


def unassign_carrier_guide(guide_obj):
    """Compatibilidad: este proyecto no usa guías transportista."""
    order = getattr(guide_obj, 'order', None)
    if order is not None:
        return unassign_order_from_programming(order)
    raise ValueError('Este proyecto no emite guías transportista.')


def unassign_sender_guide(guide_obj):
    raise ValueError('Este proyecto no emite guías de remisión remitente.')


def create_carrier_guide_for_programming(programming_obj, user):
    raise ValueError('Este proyecto no emite guías transportista.')
