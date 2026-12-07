import base64
import json
import re
import zlib
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from apps.comercial.guide_assignment import (
    assign_order_to_programming,
    create_cargo_manifest_for_programming,
)
from apps.comercial.models import (
    CarrierRemissionGuide,
    PassengerTicket,
    Programming,
    ProgrammingSeat,
    Route,
    SeatLayout,
    SenderRemissionGuide,
    Truck,
)
from apps.comercial.passenger_views import build_layout_cells
from apps.sales.models import Order
from apps.users.models import Company, CompanyUser, Subsidiary, UserProfile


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
        self.client = Client()
        self.client.login(username='ventanilla', password='secret123')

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
        self.assertIn('Gracias por viajar con nosotros', text)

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
        printed = self.client.get(sale.json()['print_url'])
        text = _pdf_text(printed.content)
        self.assertIn('TICKET', text)
        self.assertIn('SER TRANSPORTE RUTA LIMA - HUANCAYO', text)
        self.assertIn('23.00', text)
        self.assertIn('OP. EXONERADA', text)
        self.assertIn('0.00', text)
        self.assertIn('Representación impresa del TICKET', text)
        self.assertIn('https://www.tuf4ct.com/cpe', text)
        self.assertIn('ASIENTO:', text)
        self.assertIn('ALT-101', text)
        self.assertIn('Gracias por viajar con nosotros', text)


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
