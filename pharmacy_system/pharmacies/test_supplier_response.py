import json
import sqlite3
import uuid
from contextlib import closing
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from .models import BranchStock, ConsolidatedOrder, Employee, Medicine, ReplenishmentRequest, SupplierDispatch
from .procurement import calculate_demand, calculation_fingerprint, can_revise, review_order_version, save_draft, submit_order_version
from .replenishment import submit_replenishment
from .supplier_dispatch import dispatch_order_version
from .supplier_gateway import SupplierDeliveryError, supplier_response_signature
from .supplier_simulator import SupplierSimulator


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SupplierResponseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.buyer = Employee.objects.get(role=Employee.Role.PROCUREMENT_MANAGER)
        cls.reviewer = Employee.objects.get(role=Employee.Role.NETWORK_MANAGER)
        cls.center = Employee.objects.get(user__username="demo_center_manager")
        paracetamol = Medicine.objects.get(code="PAR-500")
        cls.source = submit_replenishment(employee=cls.center, number="REQ-RESPONSE", items=[{
            "medicine": paracetamol, "required_quantity": 14, "justification": "",
        }])
        ids = [cls.source.pk]
        cls.version = save_draft(number="ORD-RESPONSE", request_ids=ids, fingerprint=calculation_fingerprint(calculate_demand(ids)))
        cls.order = cls.version.order
        submit_order_version(number=cls.order.order_number, version_number=1)
        review_order_version(number=cls.order.order_number, version_number=1, reviewer=cls.reviewer, decision="approved")
        with patch("pharmacies.supplier_dispatch.send_waybill"):
            cls.dispatch = dispatch_order_version(number=cls.order.order_number, version_number=1, sender=cls.buyer)

    def _respond(self, response="accepted", reason="", *, signature=None, **overrides):
        body = json.dumps({
            "dispatch_key": str(self.dispatch.dispatch_key), "supplier_id": self.dispatch.supplier_id,
            "response": response, "reason": reason, **overrides,
        }, ensure_ascii=False).encode("utf-8")
        return self.client.post(
            reverse("supplier-response-api"), body, content_type="application/json",
            headers={"X-Supplier-Signature": supplier_response_signature(body) if signature is None else signature},
        )

    def test_acceptance_updates_the_transmitted_order_and_its_source_requests(self):
        original_stock = list(BranchStock.objects.order_by("pk").values_list("physical_quantity", "reserved_quantity", "blocked_quantity"))
        accepted = self._respond()
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.json()["response"], "accepted")
        self.order.refresh_from_db()
        self.dispatch.refresh_from_db()
        self.source.refresh_from_db()
        self.assertEqual(self.order.status, ConsolidatedOrder.Status.ACCEPTED)
        self.assertEqual(self.source.status, ReplenishmentRequest.Status.ACCEPTED)
        self.assertEqual(self.dispatch.version, self.version)
        self.assertEqual(self.dispatch.dispatch_status, SupplierDispatch.Status.DELIVERED)
        self.assertIsNotNone(self.dispatch.responded_at)
        self.assertEqual(accepted.json(), self._respond().json())
        self.assertEqual(SupplierDispatch.objects.count(), 1)
        self.assertEqual(list(BranchStock.objects.order_by("pk").values_list("physical_quantity", "reserved_quantity", "blocked_quantity")), original_stock)

        self.client.force_login(self.buyer.user)
        detail = self.client.get(reverse("procurement-detail", args=[self.order.order_number, 1]))
        self.assertContains(detail, "Версія 1 · Прийнято постачальником")
        self.assertContains(detail, "Час відповіді")
        self.client.force_login(self.center.user)
        branch_view = self.client.get(reverse("replenishment-detail", args=[self.source.request_number]))
        self.assertContains(branch_view, "Результат закупівлі")
        self.assertContains(branch_view, self.order.order_number)

    def test_refusal_requires_reason_and_an_old_response_cannot_change_the_new_version(self):
        invalid = self._respond("refused", "   ")
        self.assertEqual(invalid.status_code, 400)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, ConsolidatedOrder.Status.SENT)

        refusal = self._respond("refused", "  Немає потрібної кількості.  ")
        self.assertEqual(refusal.status_code, 200)
        self.assertEqual(refusal.json()["reason"], "Немає потрібної кількості.")
        self.order.refresh_from_db()
        self.source.refresh_from_db()
        self.version.refresh_from_db()
        self.assertEqual(self.order.status, ConsolidatedOrder.Status.REFUSED)
        self.assertEqual(self.source.status, ReplenishmentRequest.Status.IN_PROCUREMENT)
        self.assertTrue(can_revise(self.order, self.version))

        self.client.force_login(self.buyer.user)
        detail = self.client.get(reverse("procurement-detail", args=[self.order.order_number, 1]))
        self.assertContains(detail, "Причина відмови")
        self.assertContains(detail, "Немає потрібної кількості.")
        self.assertContains(detail, "Доопрацювати замовлення")
        self.client.force_login(self.center.user)
        branch_view = self.client.get(reverse("replenishment-detail", args=[self.source.request_number]))
        self.assertContains(branch_view, "Відмовлено")

        demand = calculate_demand([self.source.pk], self.version)
        second = save_draft(
            order=self.order, number=self.order.order_number, request_ids=[self.source.pk],
            previous_version_id=self.version.pk, fingerprint=calculation_fingerprint(demand),
        )
        self.assertEqual(second.version_number, 2)
        self.assertEqual(self._respond("accepted").json(), refusal.json())
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, ConsolidatedOrder.Status.DRAFT)
        self.assertEqual(SupplierDispatch.objects.count(), 1)

    def test_rejects_unknown_keys_wrong_supplier_bad_signature_and_unconfirmed_delivery(self):
        self.assertEqual(self._respond(signature="wrong").status_code, 403)
        self.assertEqual(self._respond(dispatch_key=str(uuid.uuid4())).status_code, 404)
        self.assertEqual(self._respond(supplier_id="OTHER-SUPPLIER").status_code, 404)
        self.assertEqual(self._respond(response="undecided").status_code, 400)
        SupplierDispatch.objects.filter(pk=self.dispatch.pk).update(dispatch_status=SupplierDispatch.Status.SENT)
        self.assertEqual(self._respond().status_code, 409)
        self.dispatch.refresh_from_db()
        self.assertEqual(self.dispatch.supplier_response, "")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, ConsolidatedOrder.Status.SENT)


class SimulatorResponseTests(SimpleTestCase):
    def test_simulator_retries_the_same_response_after_missing_confirmation(self):
        key = str(uuid.uuid4())
        with TemporaryDirectory() as directory:
            database = Path(directory) / "simulator.sqlite3"
            with SupplierSimulator(("127.0.0.1", 0), database, response_url="http://127.0.0.1:8000/api/supplier/responses/") as simulator:
                simulator.receive_waybill(key, {"order_number": "ORD-TEST"})
                with patch("pharmacies.supplier_simulator.send_supplier_response", side_effect=SupplierDeliveryError):
                    with self.assertRaises(SupplierDeliveryError):
                        simulator.report_response(key, "refused", "Немає запасу.")
                self.assertFalse(simulator.incoming_orders()[0]["reported"])

                with patch("pharmacies.supplier_simulator.send_supplier_response", return_value={
                    "response": "refused", "reason": "Немає запасу.", "responded_at": "2026-12-11T10:00:00+00:00",
                }) as send:
                    simulator.report_response(key, "accepted", "")
                    simulator.report_response(key, "accepted", "")
                send.assert_called_once_with(
                    simulator.response_url, dispatch_key=key, response="refused", reason="Немає запасу.",
                )
                with closing(sqlite3.connect(database)) as connection:
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM supplier_responses").fetchone()[0], 1)
