import uuid
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db.models import Sum
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import BranchStock, ConsolidatedOrder, Employee, Medicine, MedicineBatch, StockMovement, SupplierReceipt
from .procurement import calculate_demand, calculation_fingerprint, review_order_version, save_draft, submit_order_version
from .replenishment import submit_replenishment
from .supplier_dispatch import dispatch_order_version
from .supplier_response import record_supplier_response


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SupplierReceiptTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.center = Employee.objects.get(user__username="demo_center_manager")
        cls.sykhiv = Employee.objects.get(user__username="demo_sykhiv_manager")
        cls.buyer = Employee.objects.get(role=Employee.Role.PROCUREMENT_MANAGER)
        cls.paracetamol = Medicine.objects.get(code="PAR-500")
        cls.ibuprofen = Medicine.objects.get(code="IBU-200")
        cls.available_batch = MedicineBatch.objects.get(medicine=cls.paracetamol, batch_number="PAR-A")
        reviewer = Employee.objects.get(role=Employee.Role.NETWORK_MANAGER)
        center_request = submit_replenishment(employee=cls.center, number="REQ-DELIVERY-C", items=[
            {"medicine": cls.paracetamol, "required_quantity": 14, "justification": ""},
            {"medicine": cls.ibuprofen, "required_quantity": 12, "justification": ""},
        ])
        sykhiv_request = submit_replenishment(employee=cls.sykhiv, number="REQ-DELIVERY-S", items=[
            {"medicine": cls.paracetamol, "required_quantity": 9, "justification": ""},
        ])
        ids = [center_request.pk, sykhiv_request.pk]
        cls.number = "ORD-RECEIVE"
        cls.version = save_draft(number=cls.number, request_ids=ids, fingerprint=calculation_fingerprint(calculate_demand(ids)))
        submit_order_version(number=cls.number, version_number=1)
        review_order_version(number=cls.number, version_number=1, reviewer=reviewer, decision="approved")
        with patch("pharmacies.supplier_dispatch.send_waybill"):
            cls.dispatch = dispatch_order_version(number=cls.number, version_number=1, sender=cls.buyer)
        cls.detail = reverse("supplier-delivery-detail", args=[cls.number, 1])
        cls.paracetamol_line = cls.version.lines.get(medicine=cls.paracetamol)
        cls.ibuprofen_line = cls.version.lines.get(medicine=cls.ibuprofen)

    def _accept(self):
        record_supplier_response(
            dispatch_key=self.dispatch.dispatch_key, supplier_id=self.dispatch.supplier_id, response="accepted", reason="",
        )

    def _entry(self, quantity, batch, expiry, *, line=None):
        key = (line or self.paracetamol_line).pk
        return {f"quantity_{key}": quantity, f"batch_{key}": batch, f"expiry_{key}": expiry.isoformat()}

    def _stock(self, employee):
        return BranchStock.objects.filter(branch=employee.branch, batch__medicine=self.paracetamol).aggregate(
            total=Sum("physical_quantity"),
        )["total"]

    def test_partial_receipt_increases_only_the_receiving_branch_and_retries_safely(self):
        self._accept()
        self.client.force_login(self.center.user)
        form = self.client.get(self.detail)
        self.assertContains(form, "Фактичне надходження")
        self.assertEqual([line.planned for line in form.context["lines"] if line.order_line == self.paracetamol_line], [4])
        operation_id = form.context["form"].initial["operation_id"]
        original = self._stock(self.center), self._stock(self.sykhiv)
        payload = {
            "operation_id": operation_id,
            **self._entry(3, self.available_batch.batch_number, self.available_batch.expiry_date),
        }
        response = self.client.post(self.detail, payload, follow=True)
        self.assertContains(response, "Історія приймань")
        self.assertEqual(self._stock(self.center), original[0] + 3)
        self.assertEqual(self._stock(self.sykhiv), original[1])
        self.assertEqual(self.client.post(self.detail, payload).status_code, 302)
        self.assertEqual(SupplierReceipt.objects.count(), 1)
        movement = StockMovement.objects.get(operation_id=operation_id)
        self.assertEqual((movement.stock.branch, movement.quantity_change, movement.reason), (
            self.center.branch, 3, StockMovement.Reason.SUPPLIER_IN,
        ))

        expiry = timezone.localdate() + timedelta(days=150)
        last = {"operation_id": uuid.uuid4(), **self._entry(1, "PAR-DELIVERY", expiry)}
        self.assertEqual(self.client.post(self.detail, last).status_code, 302)
        self.assertTrue(BranchStock.objects.filter(branch=self.center.branch, batch__batch_number="PAR-DELIVERY", physical_quantity=1).exists())
        self.assertEqual(self._stock(self.center), original[0] + 4)
        self.assertEqual(self.client.post(self.detail, {**last, "operation_id": uuid.uuid4()}).status_code, 409)
        self.assertEqual(self._stock(self.center), original[0] + 4)

        self.client.force_login(self.buyer.user)
        self.assertContains(self.client.get(reverse("procurement-detail", args=[self.number, 1])), "PAR-DELIVERY")
        self.version.order.refresh_from_db()
        self.assertEqual(self.version.order.status, ConsolidatedOrder.Status.ACCEPTED)

    def test_requires_supplier_acceptance_and_respects_branch_scope(self):
        self.client.force_login(self.center.user)
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        self._accept()
        self.client.force_login(self.sykhiv.user)
        form = self.client.get(self.detail)
        self.assertEqual([(line.order_line, line.planned) for line in form.context["lines"]], [(self.paracetamol_line, 6)])
        key = self.ibuprofen_line.pk
        expiry = timezone.localdate() + timedelta(days=30)
        injected = {"operation_id": uuid.uuid4(), **self._entry(2, "IBU-DELIVERY", expiry, line=self.ibuprofen_line)}
        self.assertNotContains(form, f"quantity_{key}")
        self.assertEqual(self.client.post(self.detail, injected).status_code, 400)
        self.assertFalse(SupplierReceipt.objects.exists())
        self.client.force_login(self.buyer.user)
        self.assertEqual(self.client.post(self.detail, injected).status_code, 403)

    def test_delivery_navigation_offers_sign_in_for_the_receiving_role(self):
        self._accept()
        deliveries = reverse("supplier-delivery-list")
        login = reverse("supplier-delivery-login")
        self.assertRedirects(self.client.get(deliveries), f"{login}?next={deliveries}")

        self.client.force_login(self.buyer.user)
        response = self.client.get(deliveries, follow=True)
        self.assertRedirects(response, f"{login}?next={deliveries}")
        self.assertContains(response, "Поставки приймає завідувач аптеки.")
        self.assertRedirects(self.client.get(self.detail), f"{login}?next={self.detail}")
        wrong_role = self.client.post(login, {
            "username": self.buyer.user.username, "password": "apteka-demo-2026", "next": deliveries,
        })
        self.assertContains(wrong_role, "Скористайся активним обліковим записом завідувача аптеки.")

        correct_role = self.client.post(login, {
            "username": self.center.user.username, "password": "apteka-demo-2026", "next": deliveries,
        }, follow=True)
        self.assertRedirects(correct_role, deliveries)
        self.assertContains(correct_role, self.number)

    def test_conflicting_batch_rolls_back_whole_receipt(self):
        self._accept()
        self.client.force_login(self.center.user)
        physical = self._stock(self.center)
        expiry = self.available_batch.expiry_date
        operation = uuid.uuid4()
        payload = {
            "operation_id": operation,
            **self._entry(2, self.available_batch.batch_number, expiry + timedelta(days=1)),
            **self._entry(1, "IBU-ROLLBACK", expiry, line=self.ibuprofen_line),
        }
        self.assertContains(self.client.post(self.detail, payload), "вже записано інший строк придатності", status_code=409)
        self.assertEqual(self._stock(self.center), physical)
        self.assertFalse(MedicineBatch.objects.filter(batch_number="IBU-ROLLBACK").exists())
        self.assertFalse(SupplierReceipt.objects.filter(pk=operation).exists())
        self.assertFalse(StockMovement.objects.filter(operation_id=operation).exists())
