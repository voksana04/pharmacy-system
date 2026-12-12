from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .management.commands.seed_demo import DEMO_PASSWORD
from .models import ConsolidatedOrder, Employee, Medicine, ProcurementDecision, ReplenishmentRequest
from .procurement import calculate_demand, calculation_fingerprint, review_order_version, save_draft, submit_order_version
from .replenishment import submit_replenishment


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ProcurementReviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.reviewer = Employee.objects.get(role=Employee.Role.NETWORK_MANAGER)
        cls.buyer = Employee.objects.get(role=Employee.Role.PROCUREMENT_MANAGER)
        cls.center = Employee.objects.get(user__username="demo_center_manager")
        cls.medicine = Medicine.objects.get(code="PAR-500")
        cls.request = submit_replenishment(employee=cls.center, number="REQ-REVIEW", items=[{
            "medicine": cls.medicine, "required_quantity": 14, "justification": "Поповнити запас філії",
        }])
        ids = [cls.request.pk]
        demand = calculate_demand(ids)
        cls.version = save_draft(number="ORD-REVIEW", request_ids=ids, fingerprint=calculation_fingerprint(demand))
        cls.order = cls.version.order
        cls.version = submit_order_version(number=cls.order.order_number, version_number=1)

    def _url(self, action, version_number=1):
        return reverse(f"procurement-{action}", args=[self.order.order_number, version_number])

    def test_approval_records_the_version_author_and_time_once(self):
        login = self.client.post(reverse("procurement-login"), {
            "username": self.reviewer.user.username, "password": DEMO_PASSWORD,
        })
        self.assertRedirects(login, reverse("procurement-list"))
        self.assertContains(self.client.get(self._url("detail")), "Рішення щодо версії 1")
        before = timezone.now()
        response = self.client.post(self._url("review"), {"decision": "approved", "comments": "  Розрахунок звірено.  "}, follow=True)
        self.assertContains(response, "Версія 1 · Погоджено")
        self.assertContains(response, "Розрахунок звірено.")
        self.assertContains(response, self.reviewer.name)
        self.assertNotContains(response, "Зберегти рішення")
        record = ProcurementDecision.objects.get(version=self.version)
        self.assertEqual(record.decision, ProcurementDecision.Decision.APPROVED)
        self.assertEqual(record.decided_by, self.reviewer)
        self.assertEqual(record.comments, "Розрахунок звірено.")
        self.assertGreaterEqual(record.recorded_at, before)
        self.version.refresh_from_db()
        self.assertEqual(self.version.order.status, ConsolidatedOrder.Status.APPROVED)
        self.request.refresh_from_db()
        self.assertEqual(self.request.status, ReplenishmentRequest.Status.IN_PROCUREMENT)

        repeated = self.client.post(self._url("review"), {"decision": "rejected", "comments": "Інша відповідь"}, follow=True)
        self.assertContains(repeated, "Версія 1 · Погоджено")
        self.assertEqual(ProcurementDecision.objects.count(), 1)
        self.assertEqual(ProcurementDecision.objects.get().recorded_at, record.recorded_at)

    def test_rejection_marks_only_the_source_requests_of_that_version(self):
        other_request = submit_replenishment(employee=self.center, number="REQ-OTHER", items=[{
            "medicine": self.medicine, "required_quantity": 20, "justification": "",
        }])
        ids = [other_request.pk]
        save_draft(number="ORD-OTHER", request_ids=ids, fingerprint=calculation_fingerprint(calculate_demand(ids)))
        self.client.force_login(self.reviewer.user)
        response = self.client.post(self._url("review"), {"decision": "rejected", "comments": ""}, follow=True)
        self.assertContains(response, "Версія 1 · Відхилено")
        self.order.refresh_from_db()
        self.request.refresh_from_db()
        other_request.refresh_from_db()
        self.assertEqual(self.order.status, ConsolidatedOrder.Status.REJECTED)
        self.assertEqual(self.request.status, ReplenishmentRequest.Status.REJECTED)
        self.assertEqual(other_request.status, ReplenishmentRequest.Status.IN_PROCUREMENT)

    def test_return_requires_a_comment_and_next_version_gets_its_own_decision(self):
        self.client.force_login(self.reviewer.user)
        blank = self.client.post(self._url("review"), {"decision": "returned", "comments": "  \n"})
        self.assertContains(blank, "Вкажи зауваження для повернення на доопрацювання.", status_code=409)
        self.assertFalse(ProcurementDecision.objects.exists())
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, ConsolidatedOrder.Status.IN_REVIEW)

        returned = self.client.post(self._url("review"), {"decision": "returned", "comments": "Звірити залишки філії."}, follow=True)
        self.assertContains(returned, "Версія 1 · На доопрацюванні")
        first_decision = ProcurementDecision.objects.get(version=self.version)
        self.client.force_login(self.buyer.user)
        buyer_view = self.client.get(self._url("detail"))
        self.assertContains(buyer_view, "Доопрацювати замовлення")
        self.assertContains(buyer_view, "Звірити залишки філії.")

        revise_url = reverse("procurement-revise", args=[self.order.order_number])
        preview = self.client.post(revise_url, {"action": "preview", "requests": [self.request.pk]})
        saved = self.client.post(revise_url, {"action": "save", "ticket": preview.context["ticket"]}, follow=True)
        self.assertContains(saved, "Версія 2 · Чернетка")
        second = self.order.versions.get(version_number=2)
        self.assertFalse(ProcurementDecision.objects.filter(version=second).exists())
        self.client.post(self._url("submit", 2))

        self.client.force_login(self.reviewer.user)
        self.assertContains(self.client.post(self._url("review"), {"decision": "rejected"}, follow=True), "Версія 1 · На доопрацюванні")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, ConsolidatedOrder.Status.IN_REVIEW)
        approved = self.client.post(self._url("review", 2), {"decision": "approved"}, follow=True)
        self.assertContains(approved, "Версія 2 · Погоджено")
        self.assertContains(approved, "Звірити залишки філії.")
        first_decision.refresh_from_db()
        self.assertEqual(first_decision.decision, ProcurementDecision.Decision.RETURNED)
        self.assertEqual(ProcurementDecision.objects.get(version=second).decision, ProcurementDecision.Decision.APPROVED)

    def test_review_requires_network_role_and_current_submitted_version(self):
        self.assertEqual(self.client.post(self._url("review"), {"decision": "approved"}).status_code, 302)
        self.client.force_login(self.buyer.user)
        self.assertEqual(self.client.post(self._url("review"), {"decision": "approved"}).status_code, 403)
        self.client.force_login(self.reviewer.user)
        self.assertEqual(self.client.get(self._url("review")).status_code, 405)
        self.order.versions.create(version_number=2)
        self.assertEqual(self.client.post(self._url("review", 2), {"decision": "approved"}).status_code, 404)
        stale = self.client.post(self._url("review"), {"decision": "approved"})
        self.assertContains(stale, "Рішення можна записати для поточної версії", status_code=409)
        self.assertFalse(ProcurementDecision.objects.exists())

    def test_decision_rolls_back_if_updating_the_order_fails(self):
        with patch("pharmacies.procurement.ConsolidatedOrder.save", side_effect=IntegrityError):
            with self.assertRaises(IntegrityError):
                review_order_version(
                    number=self.order.order_number, version_number=1, reviewer=self.reviewer, decision="approved",
                )
        self.assertFalse(ProcurementDecision.objects.exists())
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, ConsolidatedOrder.Status.IN_REVIEW)
