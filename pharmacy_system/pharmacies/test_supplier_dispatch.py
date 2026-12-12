import json
import sqlite3
from contextlib import closing, contextmanager
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import ConsolidatedOrder, Employee, Medicine, ReplenishmentRequest, SupplierDispatch
from .procurement import calculate_demand, calculation_fingerprint, review_order_version, save_draft, submit_order_version
from .replenishment import submit_replenishment
from .supplier_gateway import SupplierDeliveryError, send_waybill
from .supplier_simulator import SupplierSimulator


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SupplierDispatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.buyer = Employee.objects.get(role=Employee.Role.PROCUREMENT_MANAGER)
        cls.reviewer = Employee.objects.get(role=Employee.Role.NETWORK_MANAGER)
        branch_manager = Employee.objects.get(user__username="demo_center_manager")
        cls.medicine = Medicine.objects.get(code="PAR-500")
        cls.source_request = submit_replenishment(employee=branch_manager, number="REQ-DISPATCH", items=[{
            "medicine": cls.medicine, "required_quantity": 14, "justification": "",
        }])
        ids = [cls.source_request.pk]
        cls.version = save_draft(number="ORD-DISPATCH", request_ids=ids, fingerprint=calculation_fingerprint(calculate_demand(ids)))
        cls.order = cls.version.order
        submit_order_version(number=cls.order.order_number, version_number=1)

    def _approve(self):
        review_order_version(number=self.order.order_number, version_number=1, reviewer=self.reviewer, decision="approved")

    def _url(self, action="dispatch", version=1):
        return reverse(f"procurement-{action}", args=[self.order.order_number, version])

    @contextmanager
    def _simulator(self):
        with TemporaryDirectory() as temporary:
            database = Path(temporary) / "supplier.sqlite3"
            with SupplierSimulator(("127.0.0.1", 0), database) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with override_settings(SUPPLIER_SIMULATOR_URL=f"http://127.0.0.1:{server.server_port}/api/dispatches/"):
                        yield database
                finally:
                    server.shutdown()
                    thread.join()

    def test_sends_approved_waybill_over_http_and_displays_acknowledgment(self):
        self._approve()
        self.client.force_login(self.buyer.user)
        self.assertContains(self.client.get(self._url("detail")), "Надіслати тестовому постачальнику")
        Medicine.objects.filter(pk=self.medicine.pk).update(current_price=Decimal("99.00"))
        with self._simulator() as database:
            delivered = self.client.post(self._url(), follow=True)
            self.assertContains(delivered, "Версія 1 · Передано")
            self.assertContains(delivered, "Отримання підтверджено")
            record = SupplierDispatch.objects.get(version=self.version)
            self.assertContains(delivered, str(record.dispatch_key))
            self.assertNotContains(delivered, "Повторити передавання")
            self.assertEqual(record.dispatch_status, SupplierDispatch.Status.DELIVERED)
            self.assertIsNotNone(record.delivered_at)
            self.assertGreaterEqual(record.updated_at, record.delivered_at)
            self.assertEqual(record.supplier_response, "")
            self.assertIsNone(record.responded_at)
            self.assertEqual(record.waybill["lines"][0]["unit_price"], "48.50")
            self.assertEqual(record.waybill["lines"][0]["quantity"], 4)
            self.assertEqual(record.waybill["version_number"], 1)
            with closing(sqlite3.connect(database)) as connection:
                rows = connection.execute("SELECT dispatch_key, payload FROM deliveries").fetchall()
            self.assertEqual(rows[0][0], str(record.dispatch_key))
            self.assertEqual(json.loads(rows[0][1]), record.waybill)
            self.assertEqual(len(rows), 1)

        self.source_request.refresh_from_db()
        self.assertEqual(self.source_request.status, ReplenishmentRequest.Status.IN_PROCUREMENT)
        with patch("pharmacies.supplier_dispatch.send_waybill") as network:
            self.assertRedirects(self.client.post(self._url()), self._url("detail"))
        network.assert_not_called()
        self.assertEqual(SupplierDispatch.objects.get().dispatch_key, record.dispatch_key)

    def test_retry_after_lost_ack_reuses_key_and_saved_waybill_without_duplicates(self):
        self._approve()
        self.client.force_login(self.buyer.user)

        def receive_without_returning_ack(record):
            send_waybill(record)
            raise SupplierDeliveryError("Підтвердження від симулятора не надійшло.")

        with self._simulator() as database:
            with patch("pharmacies.supplier_dispatch.send_waybill", side_effect=receive_without_returning_ack):
                failed = self.client.post(self._url(), follow=True)
            self.assertContains(failed, "Помилка передачі")
            self.assertContains(failed, "Повторити передавання")
            original = SupplierDispatch.objects.get()
            self.order.refresh_from_db()
            self.assertEqual(self.order.status, ConsolidatedOrder.Status.APPROVED)
            self.assertIsNone(original.delivered_at)
            self.assertGreaterEqual(original.updated_at, original.sent_at)

            Medicine.objects.filter(pk=self.medicine.pk).update(name="Тестова зміна назви в каталозі")
            retried = self.client.post(self._url(), follow=True)
            self.assertContains(retried, "Отримання підтверджено")
            final = SupplierDispatch.objects.get()
            self.assertEqual((final.pk, final.dispatch_key, final.waybill), (original.pk, original.dispatch_key, original.waybill))
            self.assertEqual(final.delivery_error, "")
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 1)

    def test_cannot_send_as_network_manager_or_send_an_unapproved_or_historical_version(self):
        self.client.force_login(self.reviewer.user)
        self.assertEqual(self.client.post(self._url()).status_code, 403)
        self.client.force_login(self.buyer.user)
        with patch("pharmacies.supplier_dispatch.send_waybill") as network:
            self.assertContains(self.client.post(self._url()), "Передати можна лише поточну погоджену версію", status_code=409)
            self._approve()
            self.order.versions.create(version_number=2)
            self.assertContains(self.client.post(self._url()), "Передати можна лише поточну погоджену версію", status_code=409)
            self.assertEqual(self.client.post(self._url(version=2)).status_code, 409)
        network.assert_not_called()
        self.assertFalse(SupplierDispatch.objects.exists())

    def test_different_acknowledgment_key_is_not_a_delivery(self):
        self._approve()
        self.client.force_login(self.buyer.user)
        wrong_reply = BytesIO(b'{"dispatch_key": "other", "received": true}')
        with patch("pharmacies.supplier_gateway.build_opener") as opener:
            opener.return_value.open.return_value = wrong_reply
            response = self.client.post(self._url(), follow=True)
        self.assertContains(response, "Симулятор не підтвердив отримання за ключем передачі.")
        self.assertEqual(SupplierDispatch.objects.get().dispatch_status, SupplierDispatch.Status.FAILED)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, ConsolidatedOrder.Status.APPROVED)
