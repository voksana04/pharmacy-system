from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .management.commands.seed_demo import DEMO_PASSWORD
from .models import BranchStock, Employee, Medicine, ReplenishmentRequest, StockMovement
from .replenishment import submit_replenishment


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ReplenishmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.center = Employee.objects.get(user__username="demo_center_manager")
        cls.sykhiv = Employee.objects.get(user__username="demo_sykhiv_manager")
        cls.procurement = Employee.objects.get(user__username="demo_procurement_manager")
        cls.pharmacist = Employee.objects.get(user__username="demo_center_pharmacist")
        cls.paracetamol = Medicine.objects.get(code="PAR-500")
        cls.ibuprofen = Medicine.objects.get(code="IBU-200")

    def _post_data(self, rows, *, url=None, initial_forms=0):
        url = url or reverse("replenishment-create")
        ticket = self.client.get(url).context["submission"]["ticket"].value()
        data = {"ticket": ticket, "items-TOTAL_FORMS": len(rows), "items-INITIAL_FORMS": initial_forms}
        for index, (medicine, quantity, justification) in enumerate(rows):
            data.update({
                f"items-{index}-medicine": medicine.pk,
                f"items-{index}-required_quantity": quantity,
                f"items-{index}-justification": justification,
            })
        return data

    def test_branch_manager_submits_items_and_procurement_manager_sees_them(self):
        login_url = reverse("replenishment-login")
        index_url = reverse("replenishment-list")
        create_url = reverse("replenishment-create")
        credentials = {"username": self.center.user.username, "password": DEMO_PASSWORD}
        self.assertRedirects(self.client.post(login_url, credentials), index_url)
        original_stock = list(BranchStock.objects.order_by("pk").values_list("physical_quantity", "reserved_quantity", "blocked_quantity"))
        original_movements = StockMovement.objects.count()
        data = self._post_data([(self.paracetamol, 12, "Поповнення запасу"), (self.ibuprofen, 5, "")])
        response = self.client.post(create_url, {**data, "branch": self.sykhiv.branch_id}, follow=True)
        submitted = ReplenishmentRequest.objects.get()
        self.assertEqual(submitted.branch, self.center.branch)
        self.assertEqual(submitted.submitted_by, self.center)
        self.assertEqual(submitted.status, ReplenishmentRequest.Status.SUBMITTED)
        self.assertContains(response, submitted.request_number)
        self.assertContains(response, "Остання зміна")
        self.assertRedirects(self.client.post(create_url, data), reverse("replenishment-detail", args=[submitted.request_number]))
        self.assertEqual(ReplenishmentRequest.objects.count(), 1)
        self.assertEqual(dict(submitted.lines.values_list("medicine__code", "required_quantity")), {"PAR-500": 12, "IBU-200": 5})
        self.assertEqual(list(BranchStock.objects.order_by("pk").values_list("physical_quantity", "reserved_quantity", "blocked_quantity")), original_stock)
        self.assertEqual(StockMovement.objects.count(), original_movements)

        self.client.logout()
        self.assertRedirects(self.client.post(login_url, {"username": self.procurement.user.username, "password": DEMO_PASSWORD}), index_url)
        index = self.client.get(index_url)
        self.assertContains(index, submitted.request_number)
        self.assertContains(index, "Центральний офіс")
        self.assertNotContains(index, "Подати заявку на поповнення")
        detail = self.client.get(reverse("replenishment-detail", args=[submitted.request_number]))
        self.assertContains(detail, "Поповнення запасу")
        self.assertContains(detail, "<td>12</td>", html=True)

    def test_replenishment_access_respects_roles_and_branch_scope(self):
        first = submit_replenishment(employee=self.center, number="REQ-CENTER", items=[{
            "medicine": self.paracetamol, "required_quantity": 4, "justification": "",
        }])
        second = submit_replenishment(employee=self.sykhiv, number="REQ-SYKHIV", items=[{
            "medicine": self.ibuprofen, "required_quantity": 2, "justification": "",
        }])
        index_url = reverse("replenishment-list")
        detail_url = reverse("replenishment-detail", args=[first.request_number])
        create_url = reverse("replenishment-create")
        self.assertEqual(self.client.get(index_url).status_code, 302)
        self.client.force_login(self.sykhiv.user)
        index = self.client.get(index_url)
        self.assertNotContains(index, first.request_number)
        self.assertContains(index, second.request_number)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.assertEqual(self.client.get(reverse("replenishment-clarify", args=[first.request_number])).status_code, 404)
        self.client.force_login(self.procurement.user)
        index = self.client.get(index_url)
        self.assertContains(index, first.request_number)
        self.assertContains(index, second.request_number)
        self.assertEqual(self.client.post(create_url).status_code, 403)
        self.client.force_login(self.pharmacist.user)
        self.assertRedirects(self.client.get(index_url), reverse("replenishment-login"))
        self.assertEqual(self.client.get(detail_url).status_code, 403)

    def test_empty_duplicate_or_nonpositive_items_never_create_a_request(self):
        self.client.force_login(self.center.user)
        url = reverse("replenishment-create")
        empty = self.client.post(url, self._post_data([]))
        self.assertTrue(empty.context["lines"].non_form_errors())
        duplicate = self.client.post(url, self._post_data([(self.paracetamol, 1, ""), (self.paracetamol, 2, "")]))
        self.assertContains(duplicate, "Цей препарат уже є в заявці.")
        invalid = self.client.post(url, self._post_data([(self.paracetamol, 1, ""), (self.ibuprofen, 0, "")]))
        self.assertIn("required_quantity", invalid.context["lines"].forms[1].errors)
        self.assertFalse(ReplenishmentRequest.objects.exists())

    def test_branch_manager_can_resubmit_a_clarified_request_and_keep_its_number(self):
        submitted = submit_replenishment(employee=self.center, number="REQ-CLARIFY", items=[{
            "medicine": self.paracetamol, "required_quantity": 2, "justification": "",
        }])
        line_id = submitted.lines.get().pk
        ReplenishmentRequest.objects.filter(pk=submitted.pk).update(status=ReplenishmentRequest.Status.NEEDS_CLARIFICATION)
        self.client.force_login(self.center.user)
        url = reverse("replenishment-clarify", args=[submitted.request_number])
        changed_items = [(self.paracetamol, 6, "Уточнено"), (self.ibuprofen, 4, "")]
        outdated = self._post_data(changed_items, url=url, initial_forms=1)
        ReplenishmentRequest.objects.filter(pk=submitted.pk).update(updated_at=timezone.now())
        self.assertContains(self.client.post(url, outdated), "Заявка вже змінилася.")
        self.assertEqual(submitted.lines.get().required_quantity, 2)

        fresh = self._post_data(changed_items, url=url, initial_forms=1)
        response = self.client.post(url, fresh, follow=True)
        self.assertContains(response, submitted.request_number)
        submitted.refresh_from_db()
        self.assertEqual(submitted.status, ReplenishmentRequest.Status.SUBMITTED)
        self.assertEqual(submitted.lines.get(pk=line_id).required_quantity, 6)
        self.assertEqual(submitted.lines.get(medicine=self.ibuprofen).required_quantity, 4)
        self.assertEqual(ReplenishmentRequest.objects.count(), 1)
