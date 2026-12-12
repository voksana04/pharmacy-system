from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    BranchStock,
    ConsolidatedOrder,
    DemandAllocation,
    Employee,
    Medicine,
    PharmacyBranch,
    ProcurementDecision,
    PurchaseOrderLine,
    PurchaseOrderVersion,
    ReceiptLine,
    ReplenishmentLine,
    ReplenishmentRequest,
    Reservation,
    ReservationLine,
    SalesReceipt,
    StockMovement,
    StockTransfer,
    SupplierDispatch,
)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PharmacyDatabaseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.center = PharmacyBranch.objects.get(code="LV-CENTER")
        cls.sykhiv = PharmacyBranch.objects.get(code="LV-SYKHIV")
        cls.reservation = Reservation.objects.get(reservation_number="DEMO-BRON-001")

    def test_demo_availability_distinguishes_branches_and_stock_holds(self):
        def paracetamol_stock(branch):
            return branch.stock_rows.select_related("batch").filter(batch__medicine__code="PAR-500")

        center_stock = paracetamol_stock(self.center)
        self.assertEqual(sum(row.physical_quantity for row in center_stock), 12)
        self.assertEqual(sum(row.available_quantity() for row in center_stock), 10)
        self.assertEqual(sum(row.available_quantity() for row in paracetamol_stock(self.sykhiv)), 3)

        held = self.reservation.lines.get().stock
        self.assertEqual((held.physical_quantity, held.reserved_quantity, held.available_quantity()), (8, 2, 6))
        transfer_line = StockTransfer.objects.get(transfer_number="DEMO-TRANSFER-001").lines.get()
        self.assertEqual(transfer_line.source_stock.blocked_quantity, 2)
        self.assertEqual(transfer_line.source_stock.available_quantity(), 3)
        self.assertEqual(transfer_line.destination_stock.available_quantity(), 1)

        response = self.client.get(reverse("branch-directory"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["code"] for row in response.json()["branches"]], ["LV-CENTER", "LV-SYKHIV"])

    def test_uc1_searches_by_full_and_partial_ukrainian_name(self):
        url = reverse("medicine-search")
        for query in ("парацетамол", "  ПАРАЦЕТ  "):
            with self.subTest(query=query):
                response = self.client.get(url, {"q": query})
                self.assertContains(response, "Парацетамол")
                self.assertContains(response, "48,50&nbsp;грн", count=2)
                result, = response.context["results"]
                self.assertEqual(result["branches"], [
                    {"branch": self.center, "quantity": 10},
                    {"branch": self.sykhiv, "quantity": 3},
                ])

    def test_uc1_displays_zero_stock_and_reports_no_matches(self):
        url = reverse("medicine-search")
        response = self.client.get(url, {"q": "амокс"})
        result, = response.context["results"]
        self.assertEqual([row["quantity"] for row in result["branches"]], [0, 4])
        self.assertContains(response, "Аптека «Центр»")
        self.assertContains(self.client.get(url, {"q": "без збігів"}), "препаратів не знайдено")

    def test_uc1_accounts_for_current_holds_and_ignores_expired_holds_without_writing(self):
        url = reverse("medicine-search")
        for query, expected in (("ібупрофен", [6, 0]), ("цетиризин", [3, 1])):
            with self.subTest(query=query):
                result, = self.client.get(url, {"q": query}).context["results"]
                self.assertEqual([row["quantity"] for row in result["branches"]], expected)

        Reservation.objects.filter(pk=self.reservation.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        result, = self.client.get(url, {"q": "ібупрофен"}).context["results"]
        self.assertEqual([row["quantity"] for row in result["branches"]], [8, 0])
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, Reservation.Status.READY)
        self.assertEqual(self.reservation.lines.get().stock.reserved_quantity, 2)

    def paracetamol_form(self, branch=None):
        medicine_id = Medicine.objects.get(code="PAR-500").pk
        url = reverse("reservation-create", args=[medicine_id, (branch or self.center).pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return url, response.context["form"]["ticket"].value()

    def search_quantities(self, query):
        response = self.client.get(reverse("medicine-search"), {"q": query})
        result, = response.context["results"]
        return [row["quantity"] for row in result["branches"]]

    def test_uc2_creates_one_booking_for_three_packs_and_displays_its_deadline(self):
        self.assertEqual(self.search_quantities("парацетамол"), [10, 3])
        url, ticket = self.paracetamol_form()
        payload = {"ticket": ticket, "quantity": 3}
        before = timezone.now()
        response = self.client.post(url, payload, follow=True)
        reservation = Reservation.objects.exclude(pk=self.reservation.pk).get()
        self.assertEqual(reservation.branch, self.center)
        self.assertEqual(reservation.status, Reservation.Status.ACTIVE)
        self.assertGreaterEqual(reservation.expires_at, before + timedelta(hours=24))
        self.assertLessEqual(reservation.expires_at, timezone.now() + timedelta(hours=24))
        self.assertContains(response, reservation.reservation_number)
        self.assertContains(response, timezone.localtime(reservation.expires_at).strftime("%d.%m.%Y, %H:%M"))
        line = reservation.lines.select_related("stock__batch").get()
        self.assertEqual((line.quantity, line.quoted_unit_price, line.stock.batch.batch_number), (3, Decimal("48.50"), "PAR-A"))
        self.assertEqual((line.stock.physical_quantity, line.stock.reserved_quantity), (6, 3))
        self.assertEqual(self.search_quantities("парацетамол"), [7, 3])

        duplicate = self.client.post(url, payload)
        self.assertRedirects(duplicate, response.redirect_chain[-1][0])
        self.assertEqual(Reservation.objects.count(), 2)
        self.assertEqual(self.search_quantities("парацетамол"), [7, 3])

    def test_uc2_checks_the_current_stock_and_allocates_across_usable_batches(self):
        url, first_ticket = self.paracetamol_form()
        _, second_ticket = self.paracetamol_form()
        negative = self.client.post(url, {"ticket": first_ticket, "quantity": 0})
        self.assertTrue(negative.context["form"].errors.get("quantity"))

        first = self.client.post(url, {"ticket": first_ticket, "quantity": 7})
        self.assertEqual(first.status_code, 302)
        booked_lines = ReservationLine.objects.filter(reservation__branch=self.center, stock__batch__medicine__code="PAR-500")
        self.assertEqual(dict(booked_lines.values_list("stock__batch__batch_number", "quantity")), {"PAR-A": 6, "PAR-B": 1})

        shortage = self.client.post(url, {"ticket": second_ticket, "quantity": 4})
        self.assertContains(shortage, "У цій аптеці доступно 3 упак.")
        self.assertEqual(Reservation.objects.count(), 2)
        self.assertEqual(self.search_quantities("парацетамол"), [3, 3])

    def test_uc2_cancellation_releases_stock_once(self):
        url, ticket = self.paracetamol_form()
        self.client.post(url, {"ticket": ticket, "quantity": 3})
        cancel_url = reverse("reservation-cancel", args=[ticket])
        self.assertEqual(self.client.get(cancel_url).status_code, 405)
        for _ in range(2):
            response = self.client.post(cancel_url, follow=True)
            self.assertContains(response, "Скасоване")
        reservation = Reservation.objects.exclude(pk=self.reservation.pk).get()
        self.assertEqual(reservation.status, Reservation.Status.CANCELLED)
        self.assertEqual(self.search_quantities("парацетамол"), [10, 3])

    def test_uc2_can_rebook_units_held_by_an_expired_reservation(self):
        url, ticket = self.paracetamol_form()
        created = self.client.post(url, {"ticket": ticket, "quantity": 3})
        expired = Reservation.objects.exclude(pk=self.reservation.pk).get()
        expired.expires_at = timezone.now() - timedelta(seconds=1)
        expired.save(update_fields=["expires_at"])
        self.assertContains(self.client.get(created.url), "Прострочене")

        _, next_ticket = self.paracetamol_form()
        rebooked = self.client.post(url, {"ticket": next_ticket, "quantity": 10})
        self.assertEqual(rebooked.status_code, 302)
        expired.refresh_from_db()
        self.assertEqual(expired.status, Reservation.Status.EXPIRED)
        self.assertEqual(self.search_quantities("парацетамол"), [0, 3])

    def test_uc2_ticket_is_bound_to_the_selected_branch(self):
        _, center_ticket = self.paracetamol_form()
        sykhiv_url, _ = self.paracetamol_form(self.sykhiv)
        response = self.client.post(sykhiv_url, {"ticket": center_ticket, "quantity": 2})
        self.assertContains(response, "Аптека або препарат змінилися.")
        self.assertEqual(Reservation.objects.count(), 1)

    def test_seed_is_repeatable_and_preserves_existing_rows(self):
        Medicine.objects.filter(code="IBU-200").update(current_price=Decimal("82.00"))
        call_command("seed_demo", stdout=StringIO())
        self.assertEqual(PharmacyBranch.objects.count(), 2)
        self.assertEqual(BranchStock.objects.count(), 9)
        self.assertEqual(StockMovement.objects.count(), 8)
        self.assertEqual(Employee.objects.count(), 6)
        self.assertEqual(ReservationLine.objects.count(), 1)
        self.assertEqual(StockTransfer.objects.get().lines.count(), 1)
        self.assertEqual(Medicine.objects.get(code="IBU-200").current_price, Decimal("82.00"))
        self.assertEqual(self.reservation.lines.get().quoted_unit_price, Decimal("79.90"))

    def test_sqlite_rejects_excess_holds_negative_stock_and_duplicate_rows(self):
        stock = self.reservation.lines.get().stock
        with self.assertRaises(IntegrityError), transaction.atomic():
            BranchStock.objects.filter(pk=stock.pk).update(blocked_quantity=7)
        with self.assertRaises(IntegrityError), transaction.atomic():
            BranchStock.objects.filter(pk=stock.pk).update(physical_quantity=-1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            BranchStock.objects.create(branch=stock.branch, batch=stock.batch)

    def test_reservation_line_validation_checks_branch(self):
        other_stock = self.sykhiv.stock_rows.get(batch__batch_number="PAR-A")
        with self.assertRaisesMessage(ValidationError, "Запас має належати філії бронювання."):
            ReservationLine(
                reservation=self.reservation, stock=other_stock, quantity=1, quoted_unit_price=Decimal("48.50")
            ).full_clean()

    def test_receipt_keeps_price_and_database_prevents_a_second_receipt_for_reservation(self):
        stock = self.reservation.lines.get().stock
        receipt = SalesReceipt.objects.create(
            receipt_number="CHECK-001", branch=self.center, reservation=self.reservation, total_amount=Decimal("159.80")
        )
        line = receipt.lines.create(stock=stock, quantity=2, unit_price=Decimal("79.90"))
        Medicine.objects.filter(pk=stock.batch.medicine_id).update(current_price=Decimal("99.00"))
        self.assertEqual(ReceiptLine.objects.get(pk=line.pk).line_total(), Decimal("159.80"))
        with self.assertRaises(IntegrityError), transaction.atomic():
            SalesReceipt.objects.create(
                receipt_number="CHECK-002", branch=self.center, reservation=self.reservation, total_amount=Decimal("159.80")
            )

    def test_procurement_sources_and_approval_are_linked_to_the_exact_version(self):
        medicine = Medicine.objects.get(code="PAR-500")
        request = ReplenishmentRequest.objects.create(
            request_number="REQ-001", branch=self.center, submitted_by=self.center.employee_set.get(role=Employee.Role.BRANCH_MANAGER)
        )
        request_line = request.lines.create(medicine=medicine, required_quantity=18)
        order = ConsolidatedOrder.objects.create(order_number="ORDER-001")
        first = order.versions.create(version_number=1, submitted_at=timezone.now())
        second = order.versions.create(version_number=2)
        order_line = first.lines.create(medicine=medicine, quantity=8, planned_unit_price=Decimal("45.00"))
        allocation = DemandAllocation(
            order_line=order_line, replenishment_line=request_line, available_at_calculation=10, included_quantity=8
        )
        allocation.full_clean()
        allocation.save()
        self.assertEqual(order_line.allocations.get().replenishment_line.request.branch, self.center)

        wrong_line = ReplenishmentLine.objects.create(
            request=request, medicine=Medicine.objects.get(code="IBU-200"), required_quantity=5
        )
        with self.assertRaisesMessage(ValidationError, "Позиції закупівлі й заявки мають стосуватися одного препарату."):
            DemandAllocation(
                order_line=PurchaseOrderLine.objects.get(pk=order_line.pk),
                replenishment_line=wrong_line,
                available_at_calculation=0,
                included_quantity=5,
            ).full_clean()

        ProcurementDecision.objects.create(
            version=first,
            decided_by=Employee.objects.get(role=Employee.Role.NETWORK_MANAGER),
            decision=ProcurementDecision.Decision.APPROVED,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            PurchaseOrderVersion.objects.create(order=order, version_number=1)
        SupplierDispatch(version=first, supplier_id="DEMO-SUPPLIER").full_clean()
        with self.assertRaisesMessage(ValidationError, "Передавати можна лише погоджену версію закупівлі."):
            SupplierDispatch(version=second, supplier_id="DEMO-SUPPLIER").full_clean()
