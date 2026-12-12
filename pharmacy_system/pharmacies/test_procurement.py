from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from .management.commands.seed_demo import DEMO_PASSWORD
from .models import (
    BranchStock, ConsolidatedOrder, Employee, Medicine, ProcurementDecision, ReplenishmentRequest, StockMovement,
)
from .procurement import calculate_demand
from .replenishment import submit_replenishment
from .reservations import reserve_medicine
from .supplier_dispatch import dispatch_order_version
from .supplier_receipts import branch_deliveries, delivery_lines
from .supplier_response import record_supplier_response


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ProcurementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.buyer = Employee.objects.get(role=Employee.Role.PROCUREMENT_MANAGER)
        cls.reviewer = Employee.objects.get(role=Employee.Role.NETWORK_MANAGER)
        cls.center = Employee.objects.get(user__username="demo_center_manager")
        cls.sykhiv = Employee.objects.get(user__username="demo_sykhiv_manager")
        cls.paracetamol = Medicine.objects.get(code="PAR-500")
        cls.center_request = submit_replenishment(employee=cls.center, number="REQ-CENTER", items=[{
            "medicine": cls.paracetamol, "required_quantity": 14, "justification": "Поповнення запасу",
        }])
        cls.sykhiv_request = submit_replenishment(employee=cls.sykhiv, number="REQ-SYKHIV", items=[{
            "medicine": cls.paracetamol, "required_quantity": 9, "justification": "",
        }])

    def _preview(self, url=None, requests=None):
        url = url or reverse("procurement-create")
        requests = requests or [self.center_request, self.sykhiv_request]
        return self.client.post(url, {"action": "preview", "requests": [item.pk for item in requests]})

    def _draft(self):
        preview = self._preview()
        self.assertEqual(preview.status_code, 200)
        self.client.post(reverse("procurement-create"), {"action": "save", "ticket": preview.context["ticket"]})
        return ConsolidatedOrder.objects.get()

    def test_consolidates_two_branches_and_submits_same_version_to_network_manager(self):
        self.assertRedirects(self.client.post(reverse("procurement-login"), {
            "username": self.buyer.user.username, "password": DEMO_PASSWORD,
        }), reverse("procurement-list"))
        opening_stock = list(BranchStock.objects.order_by("pk").values_list("physical_quantity", "reserved_quantity", "blocked_quantity"))
        opening_movements = StockMovement.objects.count()
        preview = self._preview()
        self.assertEqual([(row.available, row.quantity) for row in preview.context["demand"]], [(10, 4), (3, 6)])
        create_url = reverse("procurement-create")
        other_preview = self._preview()
        payload = {"action": "save", "ticket": preview.context["ticket"]}
        created = self.client.post(create_url, payload, follow=True)
        self.assertContains(created, "Версія 1 · Чернетка")
        order = ConsolidatedOrder.objects.get()
        version = order.versions.get()
        line = version.lines.get()
        self.assertEqual((line.quantity, line.planned_unit_price), (10, Decimal("48.50")))
        self.assertEqual(set(line.allocations.values_list("replenishment_line__request__request_number", "available_at_calculation", "included_quantity")), {
            ("REQ-CENTER", 10, 4), ("REQ-SYKHIV", 3, 6),
        })
        self.assertEqual(ReplenishmentRequest.objects.filter(status=ReplenishmentRequest.Status.IN_PROCUREMENT).count(), 2)
        detail_url = reverse("procurement-detail", args=[order.order_number, 1])
        self.assertRedirects(self.client.post(create_url, payload), detail_url)
        self.assertContains(self.client.post(create_url, {"action": "save", "ticket": other_preview.context["ticket"]}),
                            "Обери актуальні подані заявки", status_code=409)

        self.client.force_login(self.reviewer.user)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        submit_url = reverse("procurement-submit", args=[order.order_number, 1])
        self.assertEqual(self.client.post(submit_url).status_code, 403)
        self.client.force_login(self.buyer.user)
        submitted = self.client.post(submit_url, follow=True)
        self.assertContains(submitted, "Версія 1 · На погодженні")
        version.refresh_from_db()
        submitted_at = version.submitted_at
        self.assertIsNotNone(submitted_at)
        self.assertRedirects(self.client.post(submit_url), detail_url)
        version.refresh_from_db()
        self.assertEqual(version.submitted_at, submitted_at)

        self.client.force_login(self.reviewer.user)
        self.assertContains(self.client.get(reverse("procurement-list")), order.order_number)
        detail = self.client.get(detail_url)
        self.assertContains(detail, "REQ-CENTER")
        self.assertContains(detail, "REQ-SYKHIV")
        self.assertContains(detail, "485,00&nbsp;грн")
        self.assertNotContains(detail, "Подати на погодження")
        self.assertEqual(list(BranchStock.objects.order_by("pk").values_list("physical_quantity", "reserved_quantity", "blocked_quantity")), opening_stock)
        self.assertEqual(StockMovement.objects.count(), opening_movements)

    def test_available_stock_is_used_once_and_excludes_reserves_and_transfer_holds(self):
        cetirizine = Medicine.objects.get(code="CET-10")
        extra = submit_replenishment(employee=self.center, number="REQ-CENTER-EXTRA", items=[
            {"medicine": self.paracetamol, "required_quantity": 4, "justification": ""},
            {"medicine": cetirizine, "required_quantity": 5, "justification": ""},
        ])
        reserve_medicine(number="BR-PROCUREMENT-TEST", medicine_id=self.paracetamol.pk, branch_id=self.center.branch_id, quantity=2)
        demand = calculate_demand([self.center_request.pk, self.sykhiv_request.pk, extra.pk])
        self.assertEqual([(row.source.medicine.code, row.available, row.quantity) for row in demand], [
            ("PAR-500", 8, 6), ("PAR-500", 3, 6), ("PAR-500", 0, 4), ("CET-10", 3, 2),
        ])

    def test_no_draft_when_stock_covers_everything(self):
        covered = submit_replenishment(employee=self.center, number="REQ-COVERED", items=[{
            "medicine": self.paracetamol, "required_quantity": 6, "justification": "",
        }])
        self.client.force_login(self.buyer.user)
        preview = self._preview(requests=[covered])
        self.assertContains(preview, "Доступних запасів достатньо для вибраних заявок.")
        self.assertIsNone(preview.context["ticket"])
        self.assertFalse(ConsolidatedOrder.objects.exists())
        covered.refresh_from_db()
        self.assertEqual(covered.status, ReplenishmentRequest.Status.SUBMITTED)

    def test_changed_stock_requires_confirming_an_updated_calculation(self):
        self.client.force_login(self.buyer.user)
        preview = self._preview()
        reserve_medicine(number="BR-CHANGE-PREVIEW", medicine_id=self.paracetamol.pk, branch_id=self.center.branch_id, quantity=2)
        create_url = reverse("procurement-create")
        changed = self.client.post(create_url, {"action": "save", "ticket": preview.context["ticket"]})
        self.assertContains(changed, "залишки або ціни змінилися", status_code=409)
        self.assertFalse(ConsolidatedOrder.objects.exists())
        self.assertEqual(changed.context["estimate"][0]["quantity"], 12)
        saved = self.client.post(create_url, {"action": "save", "ticket": changed.context["ticket"]}, follow=True)
        self.assertContains(saved, "Версія 1 · Чернетка")
        self.assertEqual(ConsolidatedOrder.objects.get().versions.get().lines.get().quantity, 12)

    def test_incomplete_request_is_returned_to_the_branch_for_clarification(self):
        incomplete = ReplenishmentRequest.objects.create(request_number="REQ-INCOMPLETE", branch=self.center.branch, submitted_by=self.center)
        return_url = reverse("replenishment-return", args=[incomplete.request_number])
        self.client.force_login(self.center.user)
        self.assertEqual(self.client.post(return_url).status_code, 403)
        self.client.force_login(self.buyer.user)
        preview = self._preview(requests=[incomplete])
        self.assertContains(preview, "Одна із заявок не містить позицій", status_code=409)
        self.assertContains(self.client.post(return_url, follow=True), "Потрібне уточнення")
        incomplete.refresh_from_db()
        self.assertEqual(incomplete.status, ReplenishmentRequest.Status.NEEDS_CLARIFICATION)
        self.assertFalse(ConsolidatedOrder.objects.exists())

    def test_a_returned_order_gets_a_new_version_and_preserves_the_previous_decision(self):
        self.client.force_login(self.buyer.user)
        order = self._draft()
        self.client.post(reverse("procurement-submit", args=[order.order_number, 1]))
        first = order.versions.get()
        decision = ProcurementDecision.objects.create(
            version=first, decided_by=self.reviewer, decision=ProcurementDecision.Decision.RETURNED,
            comments="Звірити залишки повторно.",
        )
        order.status = ConsolidatedOrder.Status.RETURNED
        order.save(update_fields=["status"])
        reserve_medicine(number="BR-REVISION", medicine_id=self.paracetamol.pk, branch_id=self.center.branch_id, quantity=2)
        revise_url = reverse("procurement-revise", args=[order.order_number])
        preview = self._preview(url=revise_url)
        updated = self.client.post(revise_url, {"action": "save", "ticket": preview.context["ticket"]}, follow=True)
        self.assertContains(updated, "Версія 2 · Чернетка")
        self.assertContains(updated, "Звірити залишки повторно.")
        self.assertEqual(ConsolidatedOrder.objects.count(), 1)
        self.assertEqual(first.lines.get().quantity, 10)
        self.assertEqual(first.decision.pk, decision.pk)
        second = order.versions.get(version_number=2)
        self.assertEqual(second.lines.get().quantity, 12)
        self.assertIsNone(second.submitted_at)

        self.client.force_login(self.reviewer.user)
        self.assertEqual(self.client.get(reverse("procurement-detail", args=[order.order_number, 2])).status_code, 404)
        self.assertContains(self.client.get(reverse("procurement-list")), "На доопрацюванні")
        self.client.force_login(self.buyer.user)
        self.assertContains(self.client.post(reverse("procurement-submit", args=[order.order_number, 2]), follow=True),
                            "Версія 2 · На погодженні")

    def test_revision_edits_quantities_and_composition_with_original_calculation_and_delivery(self):
        ibuprofen = Medicine.objects.get(code="IBU-200")
        amoxicillin = Medicine.objects.get(code="AMX-500")
        removed_request = submit_replenishment(employee=self.center, number="REQ-REMOVE", items=[{
            "medicine": ibuprofen, "required_quantity": 10, "justification": "Потреба на момент розрахунку",
        }])
        requests = [self.center_request, self.sykhiv_request, removed_request]
        self.client.force_login(self.buyer.user)
        preview = self._preview(requests=requests)
        self.client.post(reverse("procurement-create"), {"action": "save", "ticket": preview.context["ticket"]})
        order = ConsolidatedOrder.objects.get()
        self.client.post(reverse("procurement-submit", args=[order.order_number, 1]))
        first = order.versions.get()
        self.client.force_login(self.reviewer.user)
        self.client.post(reverse("procurement-review", args=[order.order_number, 1]), {
            "decision": "returned", "comments": "Скоригувати кількість і склад позицій.",
        })
        self.client.force_login(self.buyer.user)
        revise = reverse("procurement-revise", args=[order.order_number])
        preview = self._preview(url=revise, requests=requests)
        self.assertContains(preview, "Позиції нової версії")
        self.assertEqual(preview.context["revision_demand"], {self.paracetamol.pk: 10, ibuprofen.pk: 4})
        self.assertContains(preview, "Пошук ліків")
        self.assertContains(preview, "До списку закупівель")
        self.assertContains(preview, reverse("procurement-detail", args=[order.order_number, 1]))
        data = {
            "action": "save", "ticket": preview.context["ticket"], "items-TOTAL_FORMS": 3, "items-INITIAL_FORMS": 2,
            "items-0-medicine": self.paracetamol.pk, "items-0-quantity": 7,
            "items-1-medicine": ibuprofen.pk, "items-1-quantity": 4, "items-1-DELETE": "on",
            "items-2-medicine": amoxicillin.pk, "items-2-quantity": 3,
        }
        invalid = self.client.post(revise, data)
        self.assertContains(invalid, "Обери аптеку для додаткової кількості", status_code=409)
        self.assertEqual(order.versions.count(), 1)
        data["items-2-additional_branch"] = self.sykhiv.branch_id
        saved = self.client.post(revise, data, follow=True)
        self.assertContains(saved, "Версія 2 · Чернетка")
        self.assertContains(saved, "Вихідний розрахунок за заявками")
        self.assertContains(saved, "Скоригувати кількість і склад позицій.")
        first.refresh_from_db()
        second = order.versions.get(version_number=2)
        self.assertEqual(dict(first.lines.values_list("medicine__code", "quantity")), {"PAR-500": 10, "IBU-200": 4})
        self.assertEqual(dict(second.lines.values_list("medicine__code", "quantity")), {"PAR-500": 7, "AMX-500": 3})
        self.assertEqual(first.demand_snapshot, second.demand_snapshot)
        self.assertEqual(sum(row["calculated"] for row in second.demand_snapshot if row["medicine_id"] == self.paracetamol.pk), 10)
        self.assertEqual(
            dict(second.lines.get(medicine=self.paracetamol).allocations.values_list(
                "replenishment_line__request__branch_id", "included_quantity",
            )),
            {self.center.branch_id: 4, self.sykhiv.branch_id: 3},
        )
        removed_request.refresh_from_db()
        self.assertEqual(removed_request.status, ReplenishmentRequest.Status.SUBMITTED)
        self.assertEqual(self.client.post(revise, data).url, reverse("procurement-detail", args=[order.order_number, 2]))
        self.assertEqual(order.versions.count(), 2)
        self.client.post(reverse("procurement-submit", args=[order.order_number, 2]))
        self.client.force_login(self.reviewer.user)
        self.client.post(reverse("procurement-review", args=[order.order_number, 2]), {"decision": "approved"})
        with patch("pharmacies.supplier_dispatch.send_waybill"):
            dispatch = dispatch_order_version(number=order.order_number, version_number=2, sender=self.buyer)
        dispatch = record_supplier_response(
            dispatch_key=dispatch.dispatch_key, supplier_id=dispatch.supplier_id, response="accepted", reason="",
        )
        self.assertTrue(branch_deliveries(self.sykhiv.branch_id).filter(pk=dispatch.pk).exists())
        self.assertEqual(
            {line.order_line.medicine.code: line.planned for line in delivery_lines(dispatch, self.sykhiv.branch_id)},
            {"PAR-500": 3, "AMX-500": 3},
        )
