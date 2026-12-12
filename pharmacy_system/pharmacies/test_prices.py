from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Employee, Medicine, Reservation, SalesReceipt
from .reservations import complete_pickup, prepare_pickup, reserve_medicine


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class MedicinePriceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.manager = Employee.objects.get(role=Employee.Role.NETWORK_MANAGER)
        cls.pharmacist = Employee.objects.get(user__username="demo_center_pharmacist")
        cls.medicine = Medicine.objects.get(code="PAR-500")
        cls.detail = reverse("price-detail", args=[cls.medicine.pk])
        cls.old_number = "BR-BEFORE-PRICE"
        old = reserve_medicine(
            number=cls.old_number, branch_id=cls.pharmacist.branch_id, medicine_id=cls.medicine.pk, quantity=2,
        )
        prepare_pickup(number=old.reservation_number, branch_id=old.branch_id)
        cls.old_receipt = complete_pickup(number=old.reservation_number, branch_id=old.branch_id)

    def _save_price(self, price, previous="48.50", *, follow=False):
        return self.client.post(self.detail, {"price": price, "previous_price": previous}, follow=follow)

    def test_new_sale_uses_catalog_price_and_completed_sale_retains_its_price(self):
        self.client.force_login(self.manager.user)
        self.assertContains(self.client.get(reverse("price-list")), "Парацетамол 500 мг")
        self.assertContains(self.client.get(self.detail), "48,50&nbsp;грн")
        self.assertContains(self._save_price("62,50", follow=True), "Ціну оновлено в каталозі.")
        self.assertContains(self.client.get(reverse("medicine-search"), {"q": "парацетамол"}), "62,50&nbsp;грн", count=2)

        self.client.logout()
        reservation_url = reverse("reservation-create", args=[self.medicine.pk, self.pharmacist.branch_id])
        ticket = self.client.get(reservation_url).context["form"].initial["ticket"]
        booked = self.client.post(reservation_url, {"ticket": ticket, "quantity": 2}, follow=True)
        number = booked.context["reservation"].reservation_number
        reservation = Reservation.objects.get(reservation_number=number)
        self.assertEqual(reservation.lines.get().quoted_unit_price, Decimal("62.50"))

        self.client.force_login(self.pharmacist.user)
        self.assertEqual(self.client.post(reverse("pharmacist-prepare", args=[number])).status_code, 302)
        issued = self.client.post(reverse("pharmacist-issue", args=[number]), follow=True)
        self.assertContains(issued, "125,00&nbsp;грн")
        new_receipt = SalesReceipt.objects.get(reservation=reservation)
        self.assertEqual((new_receipt.total_amount, new_receipt.lines.get().unit_price), (Decimal("125.00"), Decimal("62.50")))
        old_receipt_view = self.client.get(reverse("pharmacist-desk"), {"number": self.old_number})
        self.assertContains(old_receipt_view, "97,00&nbsp;грн")
        self.old_receipt.refresh_from_db()
        self.assertEqual(
            (self.old_receipt.total_amount, self.old_receipt.lines.get().unit_price), (Decimal("97.00"), Decimal("48.50")),
        )

    def test_requires_network_role_and_valid_price(self):
        self.assertEqual(self._save_price("62.50").status_code, 302)
        self.client.force_login(self.pharmacist.user)
        self.assertEqual(self._save_price("62.50").status_code, 403)
        self.client.force_login(self.manager.user)
        for invalid in ("-1", "48,501", "100000000.00", "NaN", ""):
            with self.subTest(price=invalid):
                response = self._save_price(invalid)
                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.context["form"]["price"].errors)
        self.medicine.refresh_from_db()
        self.assertEqual(self.medicine.current_price, Decimal("48.50"))

    def test_stale_form_cannot_overwrite_a_newer_price(self):
        self.client.force_login(self.manager.user)
        self.assertContains(self._save_price("62", follow=True), "Ціну оновлено в каталозі.")
        self.assertEqual(self._save_price("62").status_code, 302)
        stale = self._save_price("64")
        self.assertContains(stale, "Ціну вже оновлено", status_code=409)
        self.assertContains(stale, "62,00&nbsp;грн", status_code=409)
        self.medicine.refresh_from_db()
        self.assertEqual(self.medicine.current_price, Decimal("62.00"))
        self.assertEqual(self._save_price("64", previous="62.00").status_code, 302)
