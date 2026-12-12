from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from .management.commands.seed_demo import DEMO_LOYALTY_CARD, DEMO_LOYALTY_START_POINTS
from .models import BranchStock, Employee, LoyaltyCard, Medicine, Reservation, SalesReceipt, StockMovement
from .reservations import complete_pickup, prepare_pickup, reserve_medicine


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class LoyaltyPickupTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.center = Employee.objects.get(user__username="demo_center_pharmacist")
        cls.medicine = Medicine.objects.get(code="PAR-500")
        cls.card = LoyaltyCard.objects.get(card_number=DEMO_LOYALTY_CARD)
        cls.number = "BR-TEST-LOYALTY"
        cls.reservation = reserve_medicine(
            number=cls.number, branch_id=cls.center.branch_id, medicine_id=cls.medicine.pk, quantity=3,
        )
        prepare_pickup(number=cls.number, branch_id=cls.center.branch_id)
        cls.stock_id = cls.reservation.lines.get().stock_id
        cls.issue = reverse("pharmacist-issue", args=[cls.number])

    def setUp(self):
        self.client.force_login(self.center.user)

    def test_issue_credits_test_card_once_and_shows_points_on_receipt(self):
        desk_url = reverse("pharmacist-desk")
        self.assertContains(self.client.get(desk_url, {"number": self.number}), "Номер картки лояльності")
        response = self.client.post(self.issue, {"loyalty_card_number": f" {self.card.card_number} "}, follow=True)
        receipt = SalesReceipt.objects.get(reservation=self.reservation)
        self.assertEqual((receipt.loyalty_card, receipt.total_amount, receipt.loyalty_points_earned), (
            self.card, Decimal("145.50"), 14,
        ))
        self.card.refresh_from_db()
        self.assertEqual(self.card.points_balance, DEMO_LOYALTY_START_POINTS + 14)
        self.assertContains(response, "Нараховано бонусів")
        self.assertContains(response, "34 бонусів")
        self.assertContains(response, receipt.receipt_number)

        other_card = LoyaltyCard.objects.create(card_number="DEMO-OTHER-CARD")
        for card in (self.card, other_card):
            repeated = self.client.post(self.issue, {"loyalty_card_number": card.card_number}, follow=True)
            self.assertContains(repeated, receipt.receipt_number)
        self.card.refresh_from_db()
        other_card.refresh_from_db()
        self.assertEqual((self.card.points_balance, other_card.points_balance), (34, 0))
        self.assertEqual(SalesReceipt.objects.count(), 1)
        self.assertEqual(StockMovement.objects.filter(reason=StockMovement.Reason.SALE).count(), 1)

    def test_unknown_card_can_be_corrected_or_left_blank_without_an_award(self):
        response = self.client.post(self.issue, {"loyalty_card_number": "UNKNOWN"})
        self.assertContains(response, "Картку лояльності з цим номером не знайдено", status_code=409)
        self.assertFalse(SalesReceipt.objects.exists())
        self.assertEqual(BranchStock.objects.get(pk=self.stock_id).reserved_quantity, 3)

        receipt_page = self.client.post(self.issue, {"loyalty_card_number": ""}, follow=True)
        self.assertNotContains(receipt_page, "Нараховано бонусів")
        receipt = SalesReceipt.objects.get(reservation=self.reservation)
        self.assertEqual((receipt.loyalty_card_id, receipt.loyalty_points_earned), (None, 0))
        self.card.refresh_from_db()
        self.assertEqual(self.card.points_balance, DEMO_LOYALTY_START_POINTS)

    def test_rolling_back_a_sale_also_rolls_back_credited_points(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                complete_pickup(number=self.number, branch_id=self.center.branch_id, loyalty_card_number=self.card.card_number)
                self.card.refresh_from_db()
                self.assertEqual(self.card.points_balance, 34)
                raise IntegrityError("Simulated failure before commit")

        self.card.refresh_from_db()
        self.reservation.refresh_from_db()
        stock = BranchStock.objects.get(pk=self.stock_id)
        self.assertEqual(self.card.points_balance, DEMO_LOYALTY_START_POINTS)
        self.assertEqual((stock.physical_quantity, stock.reserved_quantity), (6, 3))
        self.assertEqual(self.reservation.status, Reservation.Status.READY)
        self.assertFalse(SalesReceipt.objects.exists())
