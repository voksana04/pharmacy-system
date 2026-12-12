from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import BranchStock, Employee, Medicine, PharmacyBranch, ReceiptLine, SalesReceipt


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SalesReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.manager = Employee.objects.get(role=Employee.Role.NETWORK_MANAGER)
        cls.buyer = Employee.objects.get(role=Employee.Role.PROCUREMENT_MANAGER)
        cls.center = PharmacyBranch.objects.get(code="LV-CENTER")
        cls.sykhiv = PharmacyBranch.objects.get(code="LV-SYKHIV")
        cls.url = reverse("sales-report")
        cls.day = date(2026, 3, 29)
        cls.period = {"date_from": cls.day.isoformat(), "date_to": cls.day.isoformat()}
        start = timezone.make_aware(datetime.combine(cls.day, time.min))
        next_day = timezone.make_aware(datetime.combine(cls.day + timedelta(days=1), time.min))
        for number, branch, sold_at, amounts in (
            ("SALE-BEFORE", cls.center, start - timedelta(microseconds=1), ("99.00",)),
            ("SALE-C-001", cls.center, start, ("48.50", "48.50")),
            ("SALE-C-002", cls.center, start + timedelta(hours=12), ("48.51",)),
            ("SALE-S-001", cls.sykhiv, next_day - timedelta(microseconds=1), ("58.25",)),
            ("SALE-AFTER", cls.sykhiv, next_day, ("99.00",)),
        ):
            amounts = [Decimal(amount) for amount in amounts]
            receipt = SalesReceipt.objects.create(
                receipt_number=number, branch=branch, sold_at=sold_at, total_amount=sum(amounts),
            )
            stock_rows = BranchStock.objects.filter(branch=branch, batch__medicine__code="PAR-500").order_by("pk")
            for stock, amount in zip(stock_rows[:len(amounts)], amounts, strict=True):
                ReceiptLine.objects.create(receipt=receipt, stock=stock, quantity=1, unit_price=amount)
        Medicine.objects.filter(code="PAR-500").update(current_price=Decimal("112.00"))

    def setUp(self):
        self.client.force_login(self.manager.user)

    def test_counts_receipts_once_and_sums_recorded_totals_for_local_calendar_dates(self):
        response = self.client.get(self.url, self.period)
        self.assertContains(response, "Продажі за аптеками")
        self.assertEqual(
            [(row["branch"].code, row["count"], row["revenue"]) for row in response.context["rows"]],
            [("LV-CENTER", 2, Decimal("145.51")), ("LV-SYKHIV", 1, Decimal("58.25"))],
        )
        self.assertEqual(response.context["total_count"], 3)
        self.assertEqual(response.context["total_revenue"], Decimal("203.76"))

    def test_branch_filter_and_empty_period(self):
        selected = self.client.get(self.url, {**self.period, "branches": [self.sykhiv.pk]})
        self.assertEqual([(row["branch"], row["count"]) for row in selected.context["rows"]], [(self.sykhiv, 1)])
        self.assertEqual(selected.context["total_revenue"], Decimal("58.25"))

        empty = self.client.get(self.url, {"date_from": "2026-04-01", "date_to": "2026-04-30"})
        self.assertContains(empty, "За вибраний період продажів немає.")
        self.assertEqual([row["count"] for row in empty.context["rows"]], [0, 0])
        self.assertEqual(empty.context["total_revenue"], Decimal("0.00"))

    def test_invalid_dates_and_unknown_branch_show_form_errors(self):
        bad_dates = self.client.get(self.url, {"date_from": "2026-04-01", "date_to": "2026-03-29"})
        self.assertContains(bad_dates, "Кінцева дата має бути не раніше за початкову.")
        self.assertNotContains(bad_dates, "Продажі за аптеками")
        bad_branch = self.client.get(self.url, {**self.period, "branches": [10_000]})
        self.assertTrue(bad_branch.context["form"]["branches"].errors)
        self.assertEqual(bad_branch.context["rows"], [])

    def test_report_is_reserved_for_network_manager(self):
        self.client.logout()
        login = reverse("sales-report-login")
        self.assertRedirects(self.client.get(self.url), f"{login}?next={self.url}")
        self.client.force_login(self.buyer.user)
        self.assertRedirects(self.client.get(self.url, self.period), login)
        response = self.client.post(login, {"username": self.buyer.user.username, "password": "apteka-demo-2026"})
        self.assertContains(response, "Скористайся обліковим записом менеджера мережі.")
