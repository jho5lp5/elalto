import base64
import json
import re
import zlib
from datetime import date, datetime, time
from decimal import Decimal

from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase
from django.utils import timezone

from apps.accounting.models import Cash, CashFlow
from apps.comercial.guide_assignment import (
    assign_order_to_programming,
    create_cargo_manifest_for_programming,
)
from apps.comercial.models import (
    CarrierRemissionGuide,
    Driver,
    PassengerTicket,
    Programming,
    ProgrammingSeat,
    Route,
    SeatLayout,
    SenderRemissionGuide,
    Truck,
)
from apps.comercial.passenger_views import build_layout_cells
from apps.sales.models import Client as Buyer
from apps.sales.models import Order
from apps.users.models import Company, CompanyUser, Subsidiary, SubsidiarySerial, UserProfile


class ElAltoFlowTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(
            business_name='Transportes El Alto S.A.C.',
            short_name='ELALTO',
            ruc='20111111111',
        )
        self.origin = Subsidiary.objects.create(name='Lima', short_name='LIM', ubigeo='150101')
        self.destination = Subsidiary.objects.create(name='Huancayo', short_name='HYO', ubigeo='120101')
        self.user = User.objects.create_user('ventanilla', password='secret123')
        CompanyUser.objects.create(user=self.user, company_rotation=self.company)
        UserProfile.objects.create(user=self.user, subsidiary=self.origin)
        self.layout = SeatLayout.objects.create(name='Bus estándar', floors=1, rows=4)
        build_layout_cells(self.layout, seats_per_side=2)
        self.truck = Truck.objects.create(
            license_plate='ALT-101',
            drive_type='B',
            seat_layout=self.layout,
        )
        self.programming = Programming.objects.create(
            departure_date=date.today(),
            service_type='V',
            status='P',
            truck=self.truck,
            subsidiary=self.origin,
            company=self.company,
            support_pilot='Juan Chofer',
            price=Decimal('35.00'),
        )
        self.cash = Cash.objects.create(name='Caja Lima', subsidiary=self.origin)
        CashFlow.objects.create(
            cash=self.cash, transaction_date=date.today(), description='APERTURA', type='A', user=self.user,
        )
        self.client = Client()
        self.client.login(username='ventanilla', password='secret123')

    def _sell_first_seat(self):
        self.client.get(f'/comercial/pasajes/{self.programming.id}/')
        seat = ProgrammingSeat.objects.filter(programming=self.programming, status='L').first()
        return seat, self.client.post(
            '/comercial/pasajes/vender/',
            data=json.dumps({
                'seat_id': seat.id,
                'passenger_name': 'Maria Quispe',
                'document_type': '1',
                'document_number': '45678912',
                'origin_id': self.origin.id,
                'destination_name': self.destination.name,
                'price': '35.00',
                'payment_method': 'E',
                'billing': 'T',
            }),
            content_type='application/json',
        )

    def _set_exit(self, hour, minute):
        self.programming.truck_exit = timezone.make_aware(
            datetime.combine(self.programming.departure_date, time(hour, minute)),
        )
        self.programming.save(update_fields=['truck_exit'])

    def test_sale_requires_open_cash(self):
        CashFlow.objects.create(
            cash=self.cash, transaction_date=date.today(), description='CIERRE', type='C', user=self.user,
        )
        seat, sale = self._sell_first_seat()
        self.assertEqual(sale.status_code, 400)
        self.assertIn('caja', sale.json()['message'].lower())
        seat.refresh_from_db()
        self.assertEqual(seat.status, 'L')
        self.assertFalse(PassengerTicket.objects.exists())
        board = self.client.get(f'/comercial/pasajes/{self.programming.id}/')
        self.assertContains(board, 'data-cash-open="0"')

    def test_sale_enters_cash(self):
        _seat, sale = self._sell_first_seat()
        self.assertEqual(sale.status_code, 200, sale.content)
        self.assertEqual(CashFlow.objects.get(cash=self.cash, type='E').total, Decimal('35.00'))

    def test_saved_exit_time_is_not_overwritten(self):
        self._set_exit(8, 0)
        url = f'/comercial/pasajes/{self.programming.id}/hora/'
        self.client.get(f'/comercial/pasajes/{self.programming.id}/')
        auto = self.client.post(
            url, data=json.dumps({'exit_time': '11:50', 'manual': '0'}), content_type='application/json',
        )
        self.assertEqual(auto.json()['exit_time'], '08:00')
        self._sell_first_seat()
        self.client.post(f'/comercial/pasajes/{self.programming.id}/cerrar/')
        self.programming.refresh_from_db()
        self.assertEqual(self.programming.status, 'E')
        self.assertEqual(self.programming.get_exit_time_display(), '08:00')

    def test_manual_exit_time_is_saved(self):
        self._set_exit(8, 0)
        self.client.post(
            f'/comercial/pasajes/{self.programming.id}/hora/',
            data=json.dumps({'exit_time': '09:15', 'manual': '1'}), content_type='application/json',
        )
        self.programming.refresh_from_db()
        self.assertEqual(self.programming.get_exit_time_display(), '09:15')

    def test_close_records_exit_time_when_missing(self):
        self._sell_first_seat()
        closed = self.client.post(f'/comercial/pasajes/{self.programming.id}/cerrar/')
        self.programming.refresh_from_db()
        self.assertIsNotNone(self.programming.truck_exit)
        self.assertEqual(closed.json()['exit_time'], self.programming.get_exit_time_display())

    def test_created_exit_time_is_kept_on_close_and_pdf(self):
        driver = Driver.objects.create(
            names='Juan', paternal_last_name='Chofer', license_number='Q12345678',
        )
        created = self.client.post('/comercial/new_programming/', {
            'truck': self.truck.id,
            'pilot': driver.id,
            'origin': self.origin.id,
            'departure_date': '2030-01-15',
            'arrival_date': '2030-01-15',
            'service_type': 'V',
            'status': 'P',
            'truck_exit': '08:30',
            'price': '35.00',
            'serial': 'PV01',
            'correlative': '1',
        })
        self.assertEqual(created.status_code, 200, created.content)
        self.assertTrue(created.json().get('success'), created.content)
        programming = Programming.objects.filter(service_type='V').exclude(pk=self.programming.pk).latest('id')
        self.assertEqual(programming.get_exit_time_display(), '08:30')
        self.assertTrue(programming.exit_time_manual)

        self.programming = programming
        _seat, sale = self._sell_first_seat()
        self.assertEqual(sale.status_code, 200, sale.content)
        text = _pdf_text(self.client.get(sale.json()['print_url']).content)
        self.assertIn('SALIDA: 08:30', text)

        closed = self.client.post(f'/comercial/pasajes/{programming.id}/cerrar/')
        self.assertEqual(closed.status_code, 200, closed.content)
        programming.refresh_from_db()
        self.assertEqual(programming.status, 'E')
        self.assertEqual(programming.get_exit_time_display(), '08:30')
        self.assertEqual(closed.json()['exit_time'], '08:30')
        reprint = _pdf_text(self.client.get(sale.json()['print_url']).content)
        self.assertIn('SALIDA: 08:30', reprint)

    def test_ticket_shows_travel_date(self):
        self.programming.departure_date = date(2030, 1, 15)
        self._set_exit(8, 0)
        self.programming.save()
        _seat, sale = self._sell_first_seat()
        text = _pdf_text(self.client.get(sale.json()['print_url']).content)
        self.assertIn('FECHA DE VIAJE: 15/01/2030', text)
        self.assertIn('SALIDA: 08:00', text)

    def test_new_guide_redirects_without_session(self):
        response = Client().get('/comercial/new_guide/?service_type=E')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])

    def test_sell_reserve_and_cancel_ticket(self):
        board = self.client.get(f'/comercial/pasajes/{self.programming.id}/')
        self.assertEqual(board.status_code, 200)
        self.assertContains(board, 'ALT-101')
        seat = ProgrammingSeat.objects.filter(programming=self.programming, status='L').first()
        self.assertIsNotNone(seat)

        bare = self.client.post(
            '/comercial/pasajes/reservar/',
            data=json.dumps({'seat_id': seat.id}),
            content_type='application/json',
        )
        self.assertEqual(bare.status_code, 200, bare.content)
        seat.refresh_from_db()
        self.assertEqual(seat.status, 'R')
        self.client.post(
            '/comercial/pasajes/liberar/',
            data=json.dumps({'seat_id': seat.id}),
            content_type='application/json',
        )

        reserve = self.client.post(
            '/comercial/pasajes/reservar/',
            data=json.dumps({'seat_id': seat.id, 'name': 'Maria Quispe'}),
            content_type='application/json',
        )
        self.assertEqual(reserve.status_code, 200)
        seat.refresh_from_db()
        self.assertEqual(seat.status, 'R')

        release = self.client.post(
            '/comercial/pasajes/liberar/',
            data=json.dumps({'seat_id': seat.id}),
            content_type='application/json',
        )
        self.assertEqual(release.status_code, 200)

        sale = self.client.post(
            '/comercial/pasajes/vender/',
            data=json.dumps({
                'seat_id': seat.id,
                'passenger_name': 'Maria Quispe',
                'document_type': '1',
                'document_number': '45678912',
                'phone': '999888777',
                'origin_id': self.origin.id,
                'destination_name': self.destination.name,
                'price': '35.00',
                'payment_method': 'E',
                'billing': 'B',
            }),
            content_type='application/json',
        )
        self.assertEqual(sale.status_code, 200, sale.content)
        payload = sale.json()
        self.assertTrue(payload['success'])
        seat.refresh_from_db()
        self.assertEqual(seat.status, 'V')
        ticket = PassengerTicket.objects.get(pk=payload['ticket_id'])
        self.assertEqual(ticket.status, 'E')
        self.assertEqual(ticket.order.type_order, 'P')
        self.assertEqual(ticket.order.programming_id, self.programming.id)
        self.assertFalse(CarrierRemissionGuide.objects.exists())
        self.assertFalse(SenderRemissionGuide.objects.exists())

        printed = self.client.get(payload['print_url'])
        self.assertEqual(printed.status_code, 200)
        self.assertEqual(printed['Content-Type'], 'application/pdf')
        text = _pdf_text(printed.content)
        self.assertIn('MARIA QUISPE', text)
        self.assertIn('SER TRANSPORTE RUTA LIMA - HUANCAYO', text)
        self.assertIn('OP. EXONERADA', text)
        self.assertIn('I.G.V. (18.00)', text)
        self.assertIn('BOLETA DE VENTA ELECTRÓNICA', text)
        self.assertIn('https://www.tuf4ct.com/cpe', text)
        self.assertIn('PROVEEDOR Autorizado por la SUNAT', text)
        self.assertIn('PASAJERO: SR(A): MARIA QUISPE 45678912', text)
        self.assertIn('ORIGEN:', text)
        self.assertIn('DESTINO:', text)
        self.assertIn('HORA:', text)
        self.assertIn('FORMA PAGO:', text)
        self.assertIn('EFECTIVO', text)
        self.assertIn('ATENDIDO POR:', text)
        self.assertIn('VENTANILLA', text)
        self.assertNotIn('FECHA DE VENC', text)
        self.assertNotIn('MONEDA:', text)
        self.assertIn('ASIENTO:', text)
        self.assertIn('ALT-101', text)
        self.assertIn('¡GRACIAS POR SU COMPRA!', text)
        self.assertIn('TERMINOS Y CONDICIONES', text)
        self.assertNotIn('CONSERVE ESTE DOCUMENTO', text)
        self.assertNotIn('CONSTANCIA DE LA ENCOMIENDA', text)

        second = self.client.post(
            '/comercial/pasajes/vender/',
            data=json.dumps({
                'seat_id': seat.id,
                'passenger_name': 'Otro Pasajero',
                'document_type': '1',
                'document_number': '12345678',
                'origin_id': self.origin.id,
                'destination_name': self.destination.name,
                'price': '35.00',
                'payment_method': 'E',
                'billing': 'B',
            }),
            content_type='application/json',
        )
        self.assertEqual(second.status_code, 400)

        cancel = self.client.post(
            '/comercial/pasajes/anular/',
            data=json.dumps({'ticket_id': ticket.id}),
            content_type='application/json',
        )
        self.assertEqual(cancel.status_code, 200)
        seat.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(seat.status, 'L')
        self.assertEqual(ticket.status, 'A')

    def test_factura_uses_billing_client_and_keeps_passenger(self):
        self.client.get(f'/comercial/pasajes/{self.programming.id}/')
        seat = ProgrammingSeat.objects.filter(programming=self.programming, status='L').first()
        self.assertIsNotNone(seat)
        sale = self.client.post(
            '/comercial/pasajes/vender/',
            data=json.dumps({
                'seat_id': seat.id,
                'passenger_name': 'Maria Quispe',
                'document_type': '1',
                'document_number': '45678912',
                'billing': 'F',
                'billing_document': '20123456789',
                'business_name': 'Empresa Prueba S.A.C.',
                'address': 'Av. Siempre Viva 123',
                'origin_id': self.origin.id,
                'destination_name': self.destination.name,
                'price': '35.00',
                'payment_method': 'E',
            }),
            content_type='application/json',
        )
        self.assertEqual(sale.status_code, 200, sale.content)
        ticket = PassengerTicket.objects.get(pk=sale.json()['ticket_id'])
        self.assertEqual(ticket.passenger_name, 'MARIA QUISPE')
        self.assertEqual(ticket.document_number, '45678912')
        self.assertEqual(ticket.order.type_document, 'F')
        self.assertEqual(ticket.order.client.names, 'EMPRESA PRUEBA S.A.C.')
        billing_type = ticket.order.client.clienttype_set.first()
        self.assertEqual(billing_type.document_number, '20123456789')
        printed = self.client.get(sale.json()['print_url'])
        text = _pdf_text(printed.content)
        self.assertIn('FACTURA ELECTRÓNICA', text)
        self.assertIn('EMPRESA PRUEBA S.A.C.', text)
        self.assertIn('SER TRANSPORTE RUTA LIMA - HUANCAYO', text)
        self.assertIn('OP. EXONERADA', text)

    def test_factura_requires_billing_ruc(self):
        self.client.get(f'/comercial/pasajes/{self.programming.id}/')
        seat = ProgrammingSeat.objects.filter(programming=self.programming, status='L').first()
        sale = self.client.post(
            '/comercial/pasajes/vender/',
            data=json.dumps({
                'seat_id': seat.id,
                'passenger_name': 'Maria Quispe',
                'document_type': '1',
                'document_number': '45678912',
                'billing': 'F',
                'origin_id': self.origin.id,
                'destination_name': self.destination.name,
                'price': '35.00',
                'payment_method': 'E',
            }),
            content_type='application/json',
        )
        self.assertEqual(sale.status_code, 400)
        self.assertFalse(PassengerTicket.objects.filter(seat=seat).exists())

    def test_close_requires_at_least_one_sold_seat(self):
        url = f'/comercial/pasajes/{self.programming.id}/cerrar/'
        response = self.client.post(url)
        self.assertEqual(response.status_code, 400)
        payload = response.json()
        self.assertFalse(payload['success'])
        self.assertIn('al menos un asiento', payload['message'])
        self.programming.refresh_from_db()
        self.assertEqual(self.programming.status, 'P')

    def test_close_after_selling_a_seat(self):
        self.client.get(f'/comercial/pasajes/{self.programming.id}/')
        seat = ProgrammingSeat.objects.filter(programming=self.programming, status='L').first()
        self.assertIsNotNone(seat)
        sale = self.client.post(
            '/comercial/pasajes/vender/',
            data=json.dumps({
                'seat_id': seat.id,
                'passenger_name': 'Maria Quispe',
                'document_type': '1',
                'document_number': '45678912',
                'origin_id': self.origin.id,
                'destination_name': self.destination.name,
                'price': '35.00',
                'payment_method': 'E',
                'billing': 'B',
            }),
            content_type='application/json',
        )
        self.assertEqual(sale.status_code, 200, sale.content)

        url = f'/comercial/pasajes/{self.programming.id}/cerrar/'
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.programming.refresh_from_db()
        self.assertEqual(self.programming.status, 'E')

        again = self.client.post(url)
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.json()['success'])

    def test_cargo_assignment_does_not_create_guides(self):
        cargo = Programming.objects.create(
            departure_date=date.today(),
            service_type='E',
            status='P',
            truck=self.truck,
            subsidiary=self.origin,
            company=self.company,
        )
        order = Order.objects.create(
            type_order='E',
            service_type='E',
            user=self.user,
            subsidiary=self.origin,
            company=self.company,
            status='P',
            total=Decimal('20.00'),
        )
        assign_order_to_programming(order, cargo, self.user)
        order.refresh_from_db()
        self.assertEqual(order.status, 'S')
        self.assertEqual(order.programming_id, cargo.id)

        passenger_order = Order.objects.create(
            type_order='E',
            service_type='E',
            user=self.user,
            subsidiary=self.origin,
            company=self.company,
            status='P',
            total=Decimal('12.00'),
        )
        assign_order_to_programming(passenger_order, self.programming, self.user)
        passenger_order.refresh_from_db()
        self.assertEqual(passenger_order.status, 'S')
        self.assertEqual(passenger_order.programming_id, self.programming.id)
        route = Route.objects.create(
            origin=self.origin,
            destination=self.destination,
            name='Lima - Huancayo',
        )
        self.programming.route = route
        self.programming.save(update_fields=['route'])
        manifest = create_cargo_manifest_for_programming(
            self.programming, self.user, destination_label='HUANCAYO',
        )
        self.assertEqual(manifest.guides_count, 1)
        self.assertEqual(manifest.destination_label, 'HUANCAYO')
        passenger_order.refresh_from_db()
        self.assertEqual(passenger_order.status, 'T')
        self.assertFalse(CarrierRemissionGuide.objects.filter(order=order).exists())
        self.assertFalse(SenderRemissionGuide.objects.filter(order=order).exists())
        self.client.login(username='ventanilla', password='secret123')
        pages = [
            '/comercial/guide_assignment/',
            '/comercial/pasajes/',
            '/comercial/croquis/',
            f'/comercial/pasajes/manifiesto/{self.programming.id}/',
            f'/comercial/pasajes/manifiesto/{self.programming.id}/pdf/',
        ]
        for url in pages:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
        assignment = self.client.get(f'/comercial/guide_assignment/?programming={cargo.id}')
        shown = {item.id for item in assignment.context['programmings']}
        self.assertIn(cargo.id, shown)
        self.assertIn(self.programming.id, shown)
        selected = [item for item in assignment.context['programmings'] if item.is_selected]
        self.assertEqual([item.id for item in selected], [cargo.id])
        self.assertContains(assignment, 'data-route-destination="HUANCAYO"')
        printed = self.client.get(f'/comercial/print_cargo_manifest/{manifest.id}/')
        self.assertEqual(printed.status_code, 200)
        self.assertEqual(printed['Content-Type'], 'application/pdf')
        pdf_text = _pdf_text(printed.content)
        self.assertIn('MANIFIESTO DE CARGA', pdf_text)
        self.assertIn('HUANCAYO', pdf_text)
        self.assertNotIn('GUIA DE REMISION', pdf_text.upper())
        self.assertNotIn('GUÍA DE REMISIÓN', pdf_text.upper())
        assigned_ids = {item.id for item in assignment.context['assigned_orders']}
        self.assertIn(order.id, assigned_ids)
        self.assertIn(passenger_order.id, assigned_ids)

    def test_fact_dry_run_passenger_and_commodity(self):
        from unittest.mock import patch

        from apps.sales.api_FACT import (
            FACT_DRY_RUN,
            _fact_token,
            annul_passenger_fact,
            send_bill_passenger_fact,
            send_receipt_commodity_fact,
            send_receipt_passenger_fact,
        )
        from apps.sales.models import Client as Buyer
        from apps.sales.models import ClientType
        from apps.users.models import DocumentType

        self.assertTrue(FACT_DRY_RUN)
        self.company.fact_token = 'token-de-prueba'
        self.company.save(update_fields=['fact_token'])
        self.assertEqual(_fact_token(self.company), 'token-de-prueba')

        document_type = DocumentType.objects.create(id='1', name='DNI', sunat_code='1')
        buyer = Buyer.objects.create(names='CARGA PRUEBA')
        ClientType.objects.create(client=buyer, document_type=document_type, document_number='12345678')
        cargo = Order.objects.create(
            type_order='E',
            service_type='E',
            user=self.user,
            subsidiary=self.origin,
            company=self.company,
            client=buyer,
            status='P',
            total=Decimal('20.00'),
            serial='B001',
            correlative_sale='15',
        )
        self.client.get(f'/comercial/pasajes/{self.programming.id}/')
        seat = ProgrammingSeat.objects.filter(programming=self.programming, status='L').first()
        sale = self.client.post(
            '/comercial/pasajes/vender/',
            data=json.dumps({
                'seat_id': seat.id,
                'passenger_name': 'Maria Quispe',
                'document_type': '1',
                'document_number': '45678912',
                'origin_id': self.origin.id,
                'destination_name': self.destination.name,
                'price': '35.00',
                'payment_method': 'E',
                'billing': 'B',
            }),
            content_type='application/json',
        )
        self.assertEqual(sale.status_code, 200, sale.content)
        ticket = PassengerTicket.objects.get(pk=sale.json()['ticket_id'])
        with patch('apps.sales.api_FACT.requests.post') as posted:
            receipt = send_receipt_passenger_fact(None, ticket.order_id)
            bill = send_bill_passenger_fact(None, ticket.order_id)
            voided = annul_passenger_fact(ticket.order_id)
            commodity = send_receipt_commodity_fact(None, cargo.id)
            posted.assert_not_called()
        for result in (receipt, bill, voided, commodity):
            self.assertTrue(result.get('success'), result)
            self.assertTrue(result.get('dry_run'), result)

    def test_ticket_print_uses_bill_layout(self):
        from unittest.mock import patch

        self.client.get(f'/comercial/pasajes/{self.programming.id}/')
        seat = ProgrammingSeat.objects.filter(programming=self.programming, status='L').first()
        sale = self.client.post(
            '/comercial/pasajes/vender/',
            data=json.dumps({
                'seat_id': seat.id,
                'passenger_name': 'Maria Quispe',
                'document_type': '1',
                'document_number': '45678912',
                'origin_id': self.origin.id,
                'destination_name': self.destination.name,
                'price': '23.00',
                'payment_method': 'E',
                'billing': 'T',
            }),
            content_type='application/json',
        )
        self.assertEqual(sale.status_code, 200, sale.content)
        with patch('apps.comercial.pdf_service_guides._qr_block') as qr_mock:
            printed = self.client.get(sale.json()['print_url'])
            qr_mock.assert_not_called()
        text = _pdf_text(printed.content)
        self.assertIn('TICKET', text)
        self.assertIn('SER TRANSPORTE RUTA LIMA - HUANCAYO', text)
        self.assertIn('23.00', text)
        self.assertIn('OP. EXONERADA', text)
        self.assertIn('0.00', text)
        self.assertNotIn('Representación impresa', text)
        self.assertNotIn('https://www.tuf4ct.com/cpe', text)
        self.assertNotIn('SUNAT', text)
        self.assertIn('ASIENTO:', text)
        self.assertIn('ALT-101', text)
        self.assertIn('¡GRACIAS POR SU COMPRA!', text)
        self.assertIn('TERMINOS Y CONDICIONES', text)
        self.assertNotIn('CONSERVE ESTE DOCUMENTO', text)
        self.assertNotIn('CONSTANCIA DE LA ENCOMIENDA', text)

    def test_bill_order_commodity_uses_passenger_contact_layout(self):
        Subsidiary.objects.create(
            name='Arequipa',
            short_name='AQP',
            public_contacts='Pasajes: 928125969',
        )
        Subsidiary.objects.create(
            name='Camaná',
            short_name='CAM',
            public_contacts=(
                'Pasajes: 901437239\n'
                'Encomiendas: 935059374\n'
                'Pedregal, pasajes y encomiendas: 910258178'
            ),
        )
        Subsidiary.objects.create(
            name='Pedregal',
            short_name='PED',
            public_contacts='Pasajes y encomiendas: 928153698',
        )
        order = Order.objects.create(
            type_order='E',
            service_type='E',
            type_document='B',
            serial='B001',
            correlative_sale='000123',
            user=self.user,
            subsidiary=self.origin,
            company=self.company,
            total=Decimal('25.00'),
        )
        printed = self.client.get(f'/comercial/print_bill_order_commodity/{order.id}/')
        self.assertEqual(printed.status_code, 200)
        self.assertEqual(printed['Content-Type'], 'application/pdf')
        text = _pdf_text(printed.content)
        self.assertIn('AREQUIPA Pasajes: 928 125 969', text)
        self.assertIn('CAMANÁ Pasajes y encomiendas: 901 437 239 / 935 059 374', text)
        self.assertIn('PEDREGAL Pasajes y encomiendas: 910 258 178 / 928 153 698', text)
        self.assertNotIn('935059374', text)
        self.assertNotIn('Pedregal, pasajes y encomiendas', text)

    def test_company_allow_reparto_permission_controls_visibility_and_reports(self):
        from django.utils import timezone
        from apps.sales.models import OrderCommodity

        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.client.login(username='ventanilla', password='secret123')

        today = timezone.localdate().strftime('%Y-%m-%d')
        office_order = Order.objects.create(
            type_order='E',
            service_type='E',
            user=self.user,
            subsidiary=self.origin,
            company=self.company,
            total=Decimal('15.00'),
        )
        OrderCommodity.objects.create(
            order=office_order,
            office_origin=self.origin,
            office_destination=self.destination,
            type_guide='O',
        )
        reparto_order = Order.objects.create(
            type_order='E',
            service_type='E',
            user=self.user,
            subsidiary=self.origin,
            company=self.company,
            total=Decimal('30.00'),
        )
        OrderCommodity.objects.create(
            order=reparto_order,
            office_origin=self.origin,
            type_guide='R',
            address_delivery='AV. EJERCITO 100',
            ubigeo_delivery='040101',
        )

        # Por defecto allow_reparto=False: empresa lista muestra botón Permisos y Sin reparto
        companies_page = self.client.get('/users/companies/')
        self.assertEqual(companies_page.status_code, 200)
        self.assertContains(companies_page, 'btn-company-permissions')
        self.assertContains(companies_page, 'Sin reparto')

        # Modal de permisos carga con el campo Encomiendas de reparto
        perm_modal = self.client.get(f'/users/companies/{self.company.id}/permissions/form/')
        self.assertEqual(perm_modal.status_code, 200)
        self.assertIn('Encomiendas de reparto', perm_modal.json()['grid'])

        # Con permiso desactivado:
        dash = self.client.get('/')
        self.assertEqual(dash.status_code, 200)
        self.assertNotContains(dash, '/comercial/reparto_report/')
        self.assertNotContains(dash, '/sales/delivery-destinations/')

        guide = self.client.get('/comercial/new_guide/')
        self.assertEqual(guide.status_code, 200)
        self.assertContains(guide, '<option value="O">OFICINA</option>', html=False)
        self.assertNotContains(guide, '<option value="R">REPARTO</option>', html=False)
        self.assertNotContains(guide, 'Destino de reparto')

        blocked_order = self.client.get('/comercial/create_order/', {
            'orders': json.dumps({
                'Serial': 'T001',
                'Correlative': '1',
                'Client_Sender': 'JUAN',
                'Client_Sender_phone': '999888777',
                'Client_Sender_nro_document': '12345678',
                'Subsidiary_origin': str(self.origin.id),
                'Subsidiary_destiny': '0',
                'Way_to_pay': 'D',
                'Type': 'T',
                'Type_Guide': 'R',
                'Delivery_Destination': '1',
                'Address_Delivery': 'CALLE 1',
                'Arrival_Time': '10:00',
                'User': self.user.id,
            }),
        })
        self.assertEqual(blocked_order.status_code, 403)

        self.assertEqual(self.client.get('/comercial/reparto_report/').status_code, 403)

        total_get_off = self.client.get('/comercial/total_commodity_report/')
        self.assertEqual(total_get_off.status_code, 200)
        self.assertNotContains(total_get_off, 'id="total-type-guide"')

        total_post_off = self.client.post('/comercial/total_commodity_report/', {
            'start-date': today,
            'end-date': today,
            'origin-subsidiary': str(self.origin.id),
        })
        self.assertEqual(total_post_off.status_code, 200)
        grid_off = total_post_off.json()['grid']
        self.assertIn('Encomiendas de oficina', grid_off)
        self.assertNotIn('Encomiendas de reparto', grid_off)

        # Activar permiso desde /users/companies/<id>/permissions/save/
        save_on = self.client.post(
            f'/users/companies/{self.company.id}/permissions/save/',
            {'allow_reparto': 'on'},
        )
        self.assertEqual(save_on.status_code, 200)
        self.company.refresh_from_db()
        self.assertTrue(self.company.allow_reparto)

        dash_on = self.client.get('/')
        self.assertContains(dash_on, '/comercial/reparto_report/')
        self.assertContains(dash_on, '/sales/delivery-destinations/')

        guide_on = self.client.get('/comercial/new_guide/')
        self.assertContains(guide_on, '<option value="R">REPARTO</option>', html=False)
        self.assertContains(guide_on, 'Destino de reparto')

        self.assertEqual(self.client.get('/comercial/reparto_report/').status_code, 200)

        total_get_on = self.client.get('/comercial/total_commodity_report/')
        self.assertContains(total_get_on, 'id="total-type-guide"')

        total_post_on = self.client.post('/comercial/total_commodity_report/', {
            'start-date': today,
            'end-date': today,
            'origin-subsidiary': str(self.origin.id),
        })
        self.assertEqual(total_post_on.status_code, 200)
        grid_on = total_post_on.json()['grid']
        self.assertIn('Encomiendas de oficina', grid_on)
        self.assertIn('Encomiendas de reparto', grid_on)

    def test_cutover_keeps_masters_and_resets_correlatives(self):
        SubsidiarySerial.objects.create(
            subsidiary=self.origin,
            company=self.company,
            service_type='V',
            document_type='B',
            serial='BB01',
            correlative=10,
        )
        Buyer.objects.create(names='CLIENTE PRUEBA')
        self._sell_first_seat()
        self.assertTrue(PassengerTicket.objects.exists())
        self.assertTrue(Order.objects.exists())
        self.assertTrue(CashFlow.objects.filter(type='E').exists())

        with patch(
            'apps.comercial.management.commands.corte_produccion_2027.timezone.localdate',
            return_value=date(2026, 12, 31),
        ):
            with self.assertRaises(CommandError):
                call_command('corte_produccion_2027', confirmar=True, sin_respaldo=True)
        self.assertTrue(PassengerTicket.objects.exists())

        call_command('corte_produccion_2027', ahora=True, confirmar=True, sin_respaldo=True)

        self.assertEqual(User.objects.filter(username='ventanilla').count(), 1)
        self.assertEqual(Company.objects.count(), 1)
        self.assertEqual(Subsidiary.objects.count(), 2)
        self.assertEqual(Truck.objects.count(), 1)
        self.assertEqual(SeatLayout.objects.count(), 1)
        self.assertEqual(Cash.objects.count(), 1)
        self.assertEqual(Programming.objects.count(), 0)
        self.assertEqual(PassengerTicket.objects.count(), 0)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(CashFlow.objects.count(), 0)
        self.assertEqual(Buyer.objects.count(), 0)
        self.assertEqual(SubsidiarySerial.objects.get(serial='BB01').correlative, 0)
        self.assertEqual(SubsidiarySerial.objects.get(serial='BB01').serial, 'BB01')

    def test_cutover_points_graphql_to_production_facturador(self):
        from apps.comercial.management.commands.corte_produccion_2027 import Command

        source = (
            '# GRAPHQL_URL = "https://ng.tuf4ctur4.net.pe/graphql"\n'
            'GRAPHQL_URL = "http://192.168.1.80:9050/graphql"\n'
            'FACT_DRY_RUN = True\n'
        )
        updated = Command()._point_to_production_facturador(source)
        self.assertIn('GRAPHQL_URL = "https://ng.tuf4ctur4.net.pe/graphql"', updated)
        self.assertIn('# GRAPHQL_URL = "http://192.168.1.80:9050/graphql"', updated)
        self.assertNotIn('\nGRAPHQL_URL = "http://192.168.1.80:9050/graphql"', updated)


def _pdf_unescape(value):
    def repl(match):
        token = match.group(0)
        if token in ('\\(', '\\)', '\\\\'):
            return {'\\(': '(', '\\)': ')', '\\\\': '\\'}[token]
        if token.startswith('\\') and token[1:].isdigit():
            return chr(int(token[1:], 8))
        return token[1:]

    return re.sub(r'\\[0-7]{1,3}|\\.', repl, value)


def _pdf_text(content):
    parts = []
    for match in re.finditer(rb'stream\r?\n(.*?)endstream', content, re.S):
        raw = match.group(1).strip(b'\r\n')
        if raw.endswith(b'~>'):
            try:
                raw = base64.a85decode(raw, adobe=True)
            except (ValueError, Exception):
                continue
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
        if len(raw) > 200000 or b'BT' not in raw:
            continue
        text = raw.decode('latin-1', errors='ignore')
        literals = re.findall(r'\((?:\\[0-7]{1,3}|\\.|[^)])*\)', text)
        parts.append(' '.join(_pdf_unescape(item[1:-1]) for item in literals))
    return '\n'.join(parts)
