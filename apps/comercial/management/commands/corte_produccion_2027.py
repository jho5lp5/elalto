"""Limpia la data de prueba y deja el sistema listo para producción 2027."""
import os
import re
import subprocess
from datetime import date
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.core.management.color import no_style
from django.db import connection, transaction
from django.utils import timezone

from apps.accounting.models import Cash, CashFlow
from apps.comercial.models import (
    CargoManifest,
    CarrierRemissionGuide,
    Driver,
    PassengerTicket,
    Programming,
    ProgrammingDriverCharge,
    ProgrammingSeat,
    Route,
    SeatLayout,
    SenderRemissionGuide,
    Truck,
)
from apps.sales.models import (
    Client,
    ClientAddress,
    ClientType,
    Manifest,
    Order,
    OrderAction,
    OrderAddressee,
    OrderBill,
    OrderCommodity,
    OrderCreditNote,
    OrderDetail,
    OrderTracking,
)
from apps.users.models import Company, Subsidiary, SubsidiarySerial

CUTOVER_DATE = date(2027, 1, 1)
FACT_FILE = Path(settings.BASE_DIR) / 'apps' / 'sales' / 'api_FACT.py'
FACT_PROD_URL = 'https://ng.tuf4ctur4.net.pe/graphql'
FACT_LOCAL_URL = 'http://192.168.1.80:9050/graphql'
KEEP_MODELS = (
    Company,
    Subsidiary,
    SubsidiarySerial,
    Truck,
    Driver,
    Route,
    SeatLayout,
    Cash,
)


class Command(BaseCommand):
    help = (
        'Borra la data operativa de prueba, reinicia correlativos y, '
        'si se indica, activa el envío real al facturador.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--confirmar',
            action='store_true',
            help='Ejecuta el borrado. Sin esta marca solo muestra el plan.',
        )
        parser.add_argument(
            '--activar-produccion',
            action='store_true',
            help='Cambia FACT_DRY_RUN a False y apunta GRAPHQL_URL al facturador de producción.',
        )
        parser.add_argument(
            '--ahora',
            action='store_true',
            help='Permite ejecutar antes del 1 de enero de 2027. Solo para pruebas.',
        )
        parser.add_argument(
            '--sin-respaldo',
            action='store_true',
            help='Omite el pg_dump previo. No usar en el corte real.',
        )

    def handle(self, *args, **options):
        today = timezone.localdate()
        plan = self._plan()
        self.stdout.write('Se conservan usuarios, empresas, sedes, series, unidades, conductores, rutas, croquis y cajas.')
        for label, count in plan['borrar']:
            self.stdout.write(f'  Borrar {label}: {count}')
        self.stdout.write(f'  Series a reiniciar: {plan["series"]}')

        if not options['confirmar']:
            self.stdout.write(self.style.WARNING('Simulación: no se borró nada. Pase --confirmar para ejecutar.'))
            return

        if today < CUTOVER_DATE and not options['ahora']:
            raise CommandError(
                'El corte está programado para el 1 de enero de 2027. '
                'Use --ahora solo en pruebas.'
            )

        if not options['sin_respaldo']:
            backup_path = self._backup()
            self.stdout.write(self.style.SUCCESS(f'Respaldo creado: {backup_path}'))

        kept_before = {model.__name__: model.objects.count() for model in KEEP_MODELS}
        users_before = apps.get_model('auth', 'User').objects.count()

        with transaction.atomic():
            deleted = self._wipe()
            SubsidiarySerial.objects.update(correlative=0)
            self._reset_sequences()

        kept_after = {model.__name__: model.objects.count() for model in KEEP_MODELS}
        users_after = apps.get_model('auth', 'User').objects.count()
        if kept_before != kept_after or users_before != users_after:
            raise CommandError(
                f'El corte alteró datos maestros. Antes={kept_before} usuarios={users_before}; '
                f'después={kept_after} usuarios={users_after}'
            )

        for label, count in deleted:
            self.stdout.write(f'  Eliminado {label}: {count}')

        leftover = self._operational_counts()
        if any(count for _label, count in leftover):
            raise CommandError(f'Quedó data operativa: {leftover}')

        if options['activar_produccion']:
            self._enable_production()
            self.stdout.write(self.style.SUCCESS(
                f'Producción activa: FACT_DRY_RUN = False y GRAPHQL_URL = {FACT_PROD_URL}'
            ))

        self.stdout.write(self.style.SUCCESS('Corte de producción 2027 completado. Correlativos en cero.'))

    def _plan(self):
        return {
            'borrar': self._operational_counts(),
            'series': SubsidiarySerial.objects.count(),
        }

    def _operational_counts(self):
        return [
            ('gastos de conductor', ProgrammingDriverCharge.objects.count()),
            ('pasajes', PassengerTicket.objects.count()),
            ('asientos de programación', ProgrammingSeat.objects.count()),
            ('guías remitente', SenderRemissionGuide.objects.count()),
            ('guías transportista', CarrierRemissionGuide.objects.count()),
            ('manifiestos de carga', CargoManifest.objects.count()),
            ('notas de crédito', OrderCreditNote.objects.count()),
            ('movimientos de caja', CashFlow.objects.count()),
            ('comprobantes', OrderBill.objects.count()),
            ('detalles de orden', OrderDetail.objects.count()),
            ('seguimientos', OrderTracking.objects.count()),
            ('encomiendas', OrderCommodity.objects.count()),
            ('acciones de orden', OrderAction.objects.count()),
            ('destinatarios', OrderAddressee.objects.count()),
            ('órdenes', Order.objects.count()),
            ('manifiestos', Manifest.objects.count()),
            ('programaciones', Programming.objects.count()),
            ('direcciones de cliente', ClientAddress.objects.count()),
            ('documentos de cliente', ClientType.objects.count()),
            ('clientes', Client.objects.count()),
        ]

    def _wipe(self):
        deleted = []
        for label, model in (
            ('gastos de conductor', ProgrammingDriverCharge),
            ('pasajes', PassengerTicket),
            ('asientos de programación', ProgrammingSeat),
            ('guías remitente', SenderRemissionGuide),
            ('guías transportista', CarrierRemissionGuide),
            ('manifiestos de carga', CargoManifest),
            ('notas de crédito', OrderCreditNote),
            ('movimientos de caja', CashFlow),
            ('comprobantes', OrderBill),
            ('detalles de orden', OrderDetail),
            ('seguimientos', OrderTracking),
            ('encomiendas', OrderCommodity),
            ('acciones de orden', OrderAction),
            ('órdenes', Order),
            ('destinatarios', OrderAddressee),
            ('manifiestos', Manifest),
            ('programaciones', Programming),
            ('direcciones de cliente', ClientAddress),
            ('documentos de cliente', ClientType),
            ('clientes', Client),
        ):
            count, _detail = model.objects.all().delete()
            deleted.append((label, count))
        return deleted

    def _reset_sequences(self):
        models = [
            ProgrammingDriverCharge,
            PassengerTicket,
            ProgrammingSeat,
            SenderRemissionGuide,
            CarrierRemissionGuide,
            CargoManifest,
            OrderCreditNote,
            CashFlow,
            OrderBill,
            OrderDetail,
            OrderTracking,
            OrderCommodity,
            OrderAction,
            Order,
            OrderAddressee,
            Manifest,
            Programming,
            ClientAddress,
            ClientType,
            Client,
        ]
        sql_list = connection.ops.sequence_reset_sql(no_style(), models)
        with connection.cursor() as cursor:
            for sql in sql_list:
                cursor.execute(sql)

    def _backup(self):
        backup_dir = Path(settings.BASE_DIR) / 'backups'
        backup_dir.mkdir(exist_ok=True)
        stamp = timezone.localtime().strftime('%Y%m%d_%H%M%S')
        backup_path = backup_dir / f'elalto_antes_corte_{stamp}.dump'
        db = settings.DATABASES['default']
        env = os.environ.copy()
        if db.get('PASSWORD'):
            env['PGPASSWORD'] = db['PASSWORD']
        command = [
            'pg_dump',
            '-h', db.get('HOST') or '127.0.0.1',
            '-p', str(db.get('PORT') or '5432'),
            '-U', db.get('USER') or 'postgres',
            '-d', db['NAME'],
            '-F', 'c',
            '-f', str(backup_path),
        ]
        try:
            subprocess.run(command, check=True, env=env, capture_output=True, text=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = getattr(exc, 'stderr', '') or str(exc)
            raise CommandError(f'No se pudo crear el respaldo con pg_dump: {detail}') from exc
        if not backup_path.exists() or backup_path.stat().st_size == 0:
            raise CommandError('El respaldo quedó vacío; se canceló el corte.')
        return backup_path

    def _enable_production(self):
        text = FACT_FILE.read_text(encoding='utf-8')
        text = self._point_to_production_facturador(text)
        if not re.search(r'^FACT_DRY_RUN = False\s*$', text, re.M):
            text, replaced = re.subn(
                r'^FACT_DRY_RUN = True\s*$',
                'FACT_DRY_RUN = False',
                text,
                count=1,
                flags=re.M,
            )
            if replaced != 1:
                raise CommandError('No se encontró FACT_DRY_RUN = True en api_FACT.py.')
        FACT_FILE.write_text(text, encoding='utf-8')

    def _point_to_production_facturador(self, text):
        prod_line = f'GRAPHQL_URL = "{FACT_PROD_URL}"'
        local_line = f'GRAPHQL_URL = "{FACT_LOCAL_URL}"'
        if re.search(rf'^{re.escape(prod_line)}\s*$', text, re.M):
            return text
        if not re.search(rf'^{re.escape(local_line)}\s*$', text, re.M):
            raise CommandError('No se encontró GRAPHQL_URL local en api_FACT.py.')
        text = re.sub(
            rf'^# {re.escape(prod_line)}\s*$',
            prod_line,
            text,
            count=1,
            flags=re.M,
        )
        text = re.sub(
            rf'^{re.escape(local_line)}\s*$',
            f'# {local_line}',
            text,
            count=1,
            flags=re.M,
        )
        if not re.search(rf'^{re.escape(prod_line)}\s*$', text, re.M):
            raise CommandError('No se pudo apuntar GRAPHQL_URL al facturador de producción.')
        return text
