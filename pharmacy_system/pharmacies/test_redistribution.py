from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import BranchStock, Employee, Medicine, PharmacyBranch, Reservation, StockTransfer
from .reservations import reserve_medicine
from .transfers import approve_transfer, request_transfer


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class RedistributionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.manager = Employee.objects.get(role=Employee.Role.NETWORK_MANAGER)
        cls.medicine = Medicine.objects.get(code="PAR-500")
        cls.center = PharmacyBranch.objects.get(code="LV-CENTER")
        cls.sykhiv = PharmacyBranch.objects.get(code="LV-SYKHIV")
        cls.url = reverse("redistribution")

    def setUp(self):
        self.client.force_login(self.manager.user)

    def _calculate(self, minimum):
        return self.client.get(self.url, {"medicine": self.medicine.pk, "minimum": minimum})

    def test_paracetamol_fills_deficit_without_using_expired_stock_or_creating_a_transfer(self):
        before = list(BranchStock.objects.order_by("pk").values())
        transfer_count = StockTransfer.objects.count()
        response = self._calculate(5)
        self.assertContains(response, "Можливі переміщення")
        self.assertEqual(
            [(row.branch, row.available, row.deficit, row.surplus) for row in response.context["balances"]],
            [(self.center, 10, 0, 5), (self.sykhiv, 3, 2, 0)],
        )
        suggestion, = response.context["recommendations"]
        self.assertEqual((suggestion.source, suggestion.destination, suggestion.quantity), (self.center, self.sykhiv, 2))
        self.assertEqual(list(BranchStock.objects.order_by("pk").values()), before)
        self.assertEqual(StockTransfer.objects.count(), transfer_count)

    def test_accounts_for_active_reservations_and_stock_already_approved_for_transfer(self):
        hold = reserve_medicine(
            number="BR-REDISTRIBUTION", medicine_id=self.medicine.pk, branch_id=self.center.pk, quantity=2,
        )
        transfer = request_transfer(
            number="TR-REDISTRIBUTION", source_id=self.center.pk, destination_id=self.sykhiv.pk,
            medicine_id=self.medicine.pk, quantity=1,
        )
        approve_transfer(number=transfer.transfer_number, source_id=self.center.pk)

        response = self._calculate(5)
        center, sykhiv = response.context["balances"]
        self.assertEqual((center.available, center.surplus), (7, 2))
        self.assertEqual((sykhiv.available, sykhiv.incoming, sykhiv.deficit), (3, 1, 1))
        self.assertEqual([row.quantity for row in response.context["recommendations"]], [1])

        Reservation.objects.filter(pk=hold.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        center, _ = self._calculate(5).context["balances"]
        self.assertEqual((center.available, center.surplus), (9, 4))
        hold.refresh_from_db()
        self.assertEqual(hold.status, Reservation.Status.ACTIVE)

    def test_caps_proposal_at_the_donors_surplus_and_handles_no_surplus(self):
        partial = self._calculate(8)
        self.assertEqual([row.deficit for row in partial.context["balances"]], [0, 5])
        self.assertEqual([row.quantity for row in partial.context["recommendations"]], [2])

        unavailable = self._calculate(11)
        self.assertContains(unavailable, "варіантів перерозподілу немає")
        self.assertEqual(unavailable.context["recommendations"], [])

    def test_restricts_access_and_validates_inputs(self):
        invalid = self._calculate(0)
        self.assertTrue(invalid.context["form"]["minimum"].errors)
        self.assertEqual(invalid.context["recommendations"], [])
        self.client.logout()
        login = reverse("redistribution-login")
        self.assertRedirects(self.client.get(self.url), f"{login}?next={self.url}")
        self.client.force_login(Employee.objects.get(user__username="demo_center_pharmacist").user)
        self.assertRedirects(self._calculate(5), login)
        self.assertEqual(self.client.post(self.url).status_code, 405)
