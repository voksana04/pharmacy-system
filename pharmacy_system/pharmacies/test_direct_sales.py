import sqlite3
from contextlib import closing
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from .ehealth_simulator import EHealthSimulator
from .management.commands.seed_demo import DEMO_LOYALTY_CARD
from .models import BranchStock, Employee, LoyaltyCard, Medicine, Reservation, SalesReceipt, StockMovement
from .reservations import reserve_medicine
from .transfers import approve_transfer, request_transfer


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class DirectSalesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.center = Employee.objects.get(user__username="demo_center_pharmacist")
        cls.sykhiv = Employee.objects.get(user__username="demo_sykhiv_pharmacist")
        cls.medicine = Medicine.objects.get(code="PAR-500")
        cls.new_sale = reverse("direct-sale")
        cls.confirm = reverse("direct-sale-confirm")

    def setUp(self):
        self.client.force_login(self.center.user)

    def _preview(self, quantity=3, medicine=None):
        return self.client.post(self.new_sale, {"medicine": (medicine or self.medicine).pk, "quantity": quantity})

    def _ticket(self, quantity=3, medicine=None):
        preview = self._preview(quantity, medicine)
        self.assertContains(preview, "Оформити чек")
        return preview.context["confirmation"].initial["ticket"]

    def test_direct_sale_spends_only_free_stock_and_credits_loyalty_once(self):
        reserve_medicine(
            number="BR-KEEP-PAR", medicine_id=self.medicine.pk, branch_id=self.center.branch_id, quantity=2,
        )
        transfer = request_transfer(
            number="TR-KEEP-PAR", source_id=self.center.branch_id, destination_id=self.sykhiv.branch_id,
            medicine_id=self.medicine.pk, quantity=2,
        )
        approve_transfer(number=transfer.transfer_number, source_id=self.center.branch_id)
        baseline = Reservation.objects.count()
        preview = self._preview()
        self.assertContains(preview, "Доступно 6 упак.")
        self.assertContains(preview, "145,50&nbsp;грн")
        self.assertFalse(SalesReceipt.objects.exists())
        payload = {"ticket": preview.context["confirmation"].initial["ticket"], "loyalty_card_number": DEMO_LOYALTY_CARD}
        result = self.client.post(self.confirm, payload, follow=True)
        receipt = SalesReceipt.objects.get()
        self.assertContains(result, receipt.receipt_number)
        self.assertContains(result, "145,50&nbsp;грн")
        self.assertEqual((receipt.branch_id, receipt.reservation_id, receipt.total_amount, receipt.loyalty_points_earned), (
            self.center.branch_id, None, Decimal("145.50"), 14,
        ))
        self.assertEqual(Reservation.objects.count(), baseline)
        self.assertEqual(
            list(receipt.lines.order_by("stock__batch__batch_number").values_list("stock__batch__batch_number", "quantity")),
            [("PAR-A", 2), ("PAR-B", 1)],
        )
        batches = list(BranchStock.objects.filter(
            branch=self.center.branch, batch__medicine=self.medicine,
        ).order_by("batch__batch_number").values_list("physical_quantity", "reserved_quantity", "blocked_quantity"))
        self.assertEqual(batches, [(4, 2, 2), (3, 0, 0), (2, 0, 0)])
        self.assertEqual(BranchStock.objects.get(branch=self.sykhiv.branch, batch__batch_number="PAR-A").physical_quantity, 3)
        self.assertEqual(self.client.post(self.confirm, payload).url, reverse("direct-sale-receipt", args=[receipt.receipt_number]))
        self.assertEqual(SalesReceipt.objects.count(), 1)
        self.assertEqual(StockMovement.objects.filter(reason=StockMovement.Reason.SALE).count(), 2)
        self.assertEqual(LoyaltyCard.objects.get(card_number=DEMO_LOYALTY_CARD).points_balance, 34)

    def test_confirmation_checks_availability_again_and_preserves_a_new_hold(self):
        ticket = self._ticket(9)
        held = reserve_medicine(
            number="BR-BETWEEN-SALE", medicine_id=self.medicine.pk, branch_id=self.center.branch_id, quantity=2,
        )
        response = self.client.post(self.confirm, {"ticket": ticket})
        self.assertContains(response, "У цій аптеці доступно 8 упак.", status_code=409)
        self.assertFalse(SalesReceipt.objects.exists())
        self.assertEqual(BranchStock.objects.get(pk=held.lines.get().stock_id).reserved_quantity, 2)

    def test_price_change_requires_reconfirmation_and_receipt_is_branch_scoped(self):
        ticket = self._ticket(2)
        Medicine.objects.filter(pk=self.medicine.pk).update(current_price=Decimal("62.50"))
        changed = self.client.post(self.confirm, {"ticket": ticket})
        self.assertContains(changed, "Ціна препарату змінилася", status_code=409)
        self.assertContains(changed, "125,00&nbsp;грн", status_code=409)
        self.assertFalse(SalesReceipt.objects.exists())

        new_ticket = changed.context["confirmation"].initial["ticket"]
        response = self.client.post(self.confirm, {"ticket": new_ticket})
        receipt = SalesReceipt.objects.get()
        self.assertEqual(receipt.total_amount, Decimal("125.00"))
        self.client.force_login(self.sykhiv.user)
        self.assertEqual(self.client.get(response.url).status_code, 404)
        self.assertEqual(self.client.post(self.confirm, {"ticket": new_ticket}).status_code, 400)

    def test_prescription_is_required_and_redeemed_by_the_direct_receipt(self):
        self.client.force_login(self.sykhiv.user)
        ticket = self._ticket(1, Medicine.objects.get(code="AMX-500"))
        self.assertContains(self.client.post(self.confirm, {"ticket": ticket}), "Вкажи номер е-рецепта", status_code=409)
        self.assertFalse(SalesReceipt.objects.exists())

        directory = self.enterContext(TemporaryDirectory())
        database = Path(directory) / "ehealth.sqlite3"
        simulator = self.enterContext(EHealthSimulator(("127.0.0.1", 0), database))
        thread = Thread(target=simulator.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(simulator.shutdown)
        self.enterContext(override_settings(EHEALTH_URL=f"http://127.0.0.1:{simulator.server_port}/"))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.confirm, {
                "ticket": ticket, "prescription_number": "DEMO-RX-AMX-001", "redemption_code": "6428",
            })
        self.assertContains(self.client.get(response.url), "Погашено у тестовому eHealth.")
        receipt = SalesReceipt.objects.get(reservation__isnull=True)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT receipt_number FROM redemptions").fetchall(), [(receipt.receipt_number,)])
