import json
from io import StringIO

from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .models import BranchStock, Employee, Reservation
from .online_orders import ORDER_SIGNATURE_HEADER, order_signature
from .reservations import prepare_pickup


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class OnlineOrderTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.center = Employee.objects.get(user__username="demo_center_pharmacist")
        cls.sykhiv = Employee.objects.get(user__username="demo_sykhiv_pharmacist")
        cls.endpoint = reverse("online-order-api")

    def _order(self, **overrides):
        return {
            "external_order_number": "WEB-TEST-PAR",
            "branch_code": "LV-CENTER",
            "items": [{"medicine_code": "PAR-500", "quantity": 3}],
            **overrides,
        }

    def _post(self, payload, *, signature=None):
        body = json.dumps(payload).encode("utf-8")
        return Client(enforce_csrf_checks=True).post(
            self.endpoint, body, content_type="application/json",
            headers={ORDER_SIGNATURE_HEADER: order_signature(body) if signature is None else signature},
        )

    def test_signed_order_reserves_three_packages_only_at_selected_pharmacy(self):
        payload = self._order()
        created = self._post(payload)
        self.assertEqual(created.status_code, 201)
        result = created.json()
        reservation = Reservation.objects.get(external_order_number="WEB-TEST-PAR")
        self.assertEqual(result["reservation_number"], reservation.reservation_number)
        self.assertEqual((reservation.branch, result["status"]), (self.center.branch, "active"))
        self.assertEqual(reservation.lines.get().quantity, 3)
        self.assertEqual(self._post(payload).json(), result)
        self.assertEqual(self._post(payload).status_code, 200)
        self.assertEqual(Reservation.objects.filter(external_order_number="WEB-TEST-PAR").count(), 1)
        search = self.client.get(reverse("medicine-search"), {"q": "парацетамол"})
        self.assertEqual([row["quantity"] for row in search.context["results"][0]["branches"]], [7, 3])

        self.client.force_login(self.center.user)
        desk_url = reverse("pharmacist-desk")
        self.assertContains(self.client.get(desk_url, {"number": reservation.reservation_number}), "WEB-TEST-PAR")
        prepare_pickup(number=reservation.reservation_number, branch_id=self.center.branch_id)
        self.assertEqual(self._post(payload).json()["status"], "ready")
        self.client.force_login(self.sykhiv.user)
        self.assertNotContains(self.client.get(desk_url, {"number": reservation.reservation_number}), "WEB-TEST-PAR")

    def test_insufficient_stock_for_one_item_rejects_whole_order_and_can_be_retried(self):
        stock = list(BranchStock.objects.order_by("pk").values())
        too_many = self._order(items=[
            {"medicine_code": "PAR-500", "quantity": 2}, {"medicine_code": "IBU-200", "quantity": 99},
        ])
        shortage = self._post(too_many)
        self.assertEqual(shortage.status_code, 409)
        self.assertEqual((shortage.json()["medicine_code"], shortage.json()["available"]), ("IBU-200", 6))
        self.assertFalse(Reservation.objects.filter(external_order_number="WEB-TEST-PAR").exists())
        self.assertEqual(list(BranchStock.objects.order_by("pk").values()), stock)

        corrected = self._order(items=[
            {"medicine_code": "PAR-500", "quantity": 2}, {"medicine_code": "IBU-200", "quantity": 1},
        ])
        self.assertEqual(self._post(corrected).status_code, 201)
        reservation = Reservation.objects.get(external_order_number="WEB-TEST-PAR")
        self.assertEqual(dict(reservation.lines.values_list("stock__batch__medicine__code", "quantity")), {
            "PAR-500": 2, "IBU-200": 1,
        })

    def test_repeated_lines_are_combined_and_same_number_cannot_replace_order_details(self):
        accepted = self._post(self._order(items=[
            {"medicine_code": "PAR-500", "quantity": 5}, {"medicine_code": "PAR-500", "quantity": 2},
        ]))
        self.assertEqual(accepted.status_code, 201)
        normalized = self._order(items=[{"medicine_code": "PAR-500", "quantity": 7}])
        self.assertEqual(self._post(normalized).json(), accepted.json())
        self.assertEqual(self._post(self._order()).status_code, 409)
        self.assertEqual(self._post({**normalized, "branch_code": "LV-SYKHIV"}).status_code, 409)
        reservation = Reservation.objects.get(external_order_number="WEB-TEST-PAR")
        self.assertEqual(sorted(reservation.lines.values_list("quantity", flat=True)), [1, 6])

    def test_rejects_unauthenticated_or_invalid_orders(self):
        self.assertEqual(self._post(self._order(), signature="").status_code, 403)
        self.assertEqual(self.client.get(self.endpoint).status_code, 405)
        for invalid in (
            self._order(external_order_number=" "),
            self._order(branch_code="UNKNOWN"),
            self._order(items=[{"medicine_code": "UNKNOWN", "quantity": 1}]),
            self._order(items=[{"medicine_code": "PAR-500", "quantity": True}]),
            self._order(items=[{"medicine_code": "PAR-500", "quantity": 0}]),
            self._order(items=[]),
        ):
            with self.subTest(payload=invalid):
                self.assertEqual(self._post(invalid).status_code, 400)
        self.assertFalse(Reservation.objects.filter(external_order_number__isnull=False).exists())
