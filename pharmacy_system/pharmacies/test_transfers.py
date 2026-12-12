from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse

from .management.commands.seed_demo import DEMO_PASSWORD
from .models import BranchStock, Employee, Medicine, StockMovement, StockTransfer
from .reservations import reserve_medicine
from .transfers import approve_transfer, receive_transfer, request_transfer


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class TransferWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.pharmacist = Employee.objects.get(user__username="demo_sykhiv_pharmacist")
        cls.sender = Employee.objects.get(user__username="demo_center_manager")
        cls.receiver = Employee.objects.get(user__username="demo_sykhiv_manager")
        cls.medicine = Medicine.objects.get(code="PAR-500")

    def _new_transfer(self, quantity=3):
        return request_transfer(
            number="TR-WORKFLOW", source_id=self.sender.branch_id, destination_id=self.receiver.branch_id,
            medicine_id=self.medicine.pk, quantity=quantity,
        )

    def _stock(self, branch_id):
        stocks = list(BranchStock.objects.filter(branch_id=branch_id, batch__medicine=self.medicine).select_related("batch"))
        return (
            sum(stock.physical_quantity for stock in stocks),
            sum(stock.blocked_quantity for stock in stocks),
            sum(stock.available_quantity() for stock in stocks),
        )

    def _received_fields(self, transfer):
        fields = {}
        for line in transfer.lines.select_related("source_stock__batch"):
            fields[f"batch_{line.pk}"] = line.source_stock.batch.batch_number
            fields[f"quantity_{line.pk}"] = line.requested_quantity
        return fields

    def test_uc6_uc7_uc8_block_then_move_three_packs_and_record_both_movements(self):
        login = self.client.post(reverse("transfer-login"), {"username": self.pharmacist.user.username, "password": DEMO_PASSWORD})
        self.assertRedirects(login, reverse("transfer-list"))
        create_url = reverse("transfer-create")
        ticket = self.client.get(create_url).context["form"]["ticket"].value()
        payload = {"ticket": ticket, "source": self.sender.branch_id, "medicine": self.medicine.pk, "quantity": 3}
        first = self.client.post(create_url, payload, follow=True)
        self.assertContains(first, "Очікує рішення")
        transfer = StockTransfer.objects.get(transfer_number__startswith="TR-")
        self.assertRedirects(self.client.post(create_url, payload), reverse("transfer-detail", args=[transfer.transfer_number]))
        self.assertEqual(StockTransfer.objects.filter(transfer_number__startswith="TR-").count(), 1)
        self.assertIsNone(transfer.lines.get().source_stock_id)
        self.assertEqual(self._stock(self.sender.branch_id), (12, 0, 10))
        self.assertEqual(self._stock(self.receiver.branch_id), (3, 0, 3))

        self.client.force_login(self.sender.user)
        review_url = reverse("transfer-review", args=[transfer.transfer_number])
        for _ in range(2):
            approved = self.client.post(review_url, {"decision": "approve"}, follow=True)
            self.assertContains(approved, "Погоджено")
        self.assertEqual(self._stock(self.sender.branch_id), (12, 3, 7))
        self.assertEqual(self._stock(self.receiver.branch_id), (3, 0, 3))
        line = transfer.lines.select_related("source_stock__batch").get()
        self.assertEqual(line.source_stock.batch.batch_number, "PAR-A")
        self.assertFalse(StockMovement.objects.filter(reason=StockMovement.Reason.TRANSFER_OUT).exists())

        self.client.force_login(self.receiver.user)
        receive_url = reverse("transfer-receive", args=[transfer.transfer_number])
        actual = self._received_fields(transfer)
        for _ in range(2):
            received = self.client.post(receive_url, actual, follow=True)
            self.assertContains(received, "Рух запасу")
        transfer.refresh_from_db()
        self.assertEqual(transfer.status, StockTransfer.Status.RECEIVED)
        self.assertEqual(transfer.lines.get().received_quantity, 3)
        self.assertEqual(self._stock(self.sender.branch_id), (9, 0, 7))
        self.assertEqual(self._stock(self.receiver.branch_id), (6, 0, 6))
        movements = StockMovement.objects.filter(operation_id=transfer.receipt_operation_id)
        self.assertEqual(set(movements.values_list("stock__branch_id", "reason", "quantity_change")), {
            (self.sender.branch_id, StockMovement.Reason.TRANSFER_OUT, -3),
            (self.receiver.branch_id, StockMovement.Reason.TRANSFER_IN, 3),
        })
        self.assertEqual(movements.count(), 2)

    def test_only_source_manager_can_review_and_only_destination_manager_can_receive(self):
        transfer = self._new_transfer()
        review_url = reverse("transfer-review", args=[transfer.transfer_number])
        receive_url = reverse("transfer-receive", args=[transfer.transfer_number])
        self.assertEqual(self.client.get(reverse("transfer-list")).status_code, 302)
        self.client.force_login(self.pharmacist.user)
        self.assertEqual(self.client.post(review_url, {"decision": "approve"}).status_code, 403)
        self.assertEqual(self.client.post(receive_url).status_code, 403)
        self.client.force_login(self.receiver.user)
        self.assertEqual(self.client.post(review_url, {"decision": "approve"}).status_code, 404)
        self.assertEqual(self.client.post(receive_url).status_code, 409)
        self.assertEqual(self.client.get(reverse("transfer-create")).status_code, 403)
        self.client.force_login(self.sender.user)
        self.assertEqual(self.client.post(receive_url).status_code, 404)

    def test_approval_respects_customer_reservations_and_can_reject_without_blocking(self):
        transfer = self._new_transfer(quantity=9)
        reserve_medicine(number="BR-TEST-TRANSFER", branch_id=self.sender.branch_id, medicine_id=self.medicine.pk, quantity=2)
        self.client.force_login(self.sender.user)
        review_url = reverse("transfer-review", args=[transfer.transfer_number])
        insufficient = self.client.post(review_url, {"decision": "approve"})
        self.assertContains(insufficient, "Доступно 8 упак. із 9 запитаних.", status_code=409)
        transfer.refresh_from_db()
        self.assertEqual(transfer.status, StockTransfer.Status.REQUESTED)
        self.assertEqual(self._stock(self.sender.branch_id), (12, 0, 8))
        rejected = self.client.post(review_url, {"decision": "reject"}, follow=True)
        self.assertContains(rejected, "Відхилено")
        self.assertEqual(self._stock(self.sender.branch_id), (12, 0, 8))

    def test_receipt_with_wrong_batch_or_quantity_keeps_the_entire_transfer_open(self):
        transfer = self._new_transfer(quantity=8)
        approve_transfer(number=transfer.transfer_number, source_id=self.sender.branch_id)
        actual = self._received_fields(transfer)
        lines = list(transfer.lines.select_related("source_stock__batch").order_by("pk"))
        self.assertEqual([(line.source_stock.batch.batch_number, line.requested_quantity) for line in lines], [("PAR-A", 6), ("PAR-B", 2)])
        self.client.force_login(self.receiver.user)
        url = reverse("transfer-receive", args=[transfer.transfer_number])
        for change in ({f"batch_{lines[1].pk}": "PAR-OTHER"}, {f"quantity_{lines[1].pk}": 1}):
            with self.subTest(change=change):
                mismatch = self.client.post(url, {**actual, **change})
                self.assertContains(mismatch, "Звір серію та кількість", status_code=409)
                transfer.refresh_from_db()
                self.assertEqual(transfer.status, StockTransfer.Status.APPROVED)
                self.assertEqual(self._stock(self.sender.branch_id), (12, 8, 2))
                self.assertEqual(self._stock(self.receiver.branch_id), (3, 0, 3))
                self.assertFalse(StockMovement.objects.filter(reason=StockMovement.Reason.TRANSFER_OUT).exists())

        received = self.client.post(url, actual, follow=True)
        self.assertContains(received, "Рух запасу")
        self.assertEqual(self._stock(self.sender.branch_id), (4, 0, 2))
        self.assertEqual(self._stock(self.receiver.branch_id), (11, 0, 11))

    def test_existing_approved_transfer_can_be_received_after_the_schema_update(self):
        transfer = StockTransfer.objects.get(transfer_number="DEMO-TRANSFER-001")
        line = transfer.lines.select_related("source_stock__batch").get()
        self.assertIsNone(transfer.receipt_operation_id)
        receive_transfer(number=transfer.transfer_number, destination_id=self.receiver.branch_id, actual={line.pk: ("CET-A", 2)})
        transfer.refresh_from_db()
        self.assertEqual(transfer.status, StockTransfer.Status.RECEIVED)
        self.assertEqual(StockMovement.objects.filter(operation_id=transfer.receipt_operation_id).count(), 2)

    def test_receipt_rolls_back_both_branches_if_journal_write_fails(self):
        transfer = self._new_transfer()
        approve_transfer(number=transfer.transfer_number, source_id=self.sender.branch_id)
        line = transfer.lines.get()
        with patch("pharmacies.transfers.StockMovement.objects.bulk_create", side_effect=IntegrityError):
            with self.assertRaises(IntegrityError):
                receive_transfer(number=transfer.transfer_number, destination_id=self.receiver.branch_id, actual={line.pk: ("PAR-A", 3)})
        transfer.refresh_from_db()
        self.assertEqual(transfer.status, StockTransfer.Status.APPROVED)
        self.assertEqual(transfer.lines.get().received_quantity, 0)
        self.assertEqual(self._stock(self.sender.branch_id), (12, 3, 7))
        self.assertEqual(self._stock(self.receiver.branch_id), (3, 0, 3))
