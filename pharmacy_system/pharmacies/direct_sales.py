import secrets
from decimal import Decimal

from django import forms
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .availability import allocate_available_stock, available_by_medicine_and_branch
from .models import BranchStock, ElectronicPrescription, Employee, Medicine, SalesReceipt
from .pharmacist import PickupForm, PrescriptionForm
from .reservations import expire_reservations
from .sales import SaleBlocked, SaleLine, authorize_prescription, record_sale, schedule_redemption
from .staff_access import require_branch_employee


SALE_TICKET_SALT = "pharmacies.direct-sale"


class SaleSelection(forms.Form):
    medicine = forms.ModelChoiceField(queryset=Medicine.objects.order_by("name", "strength", "code"), label="Препарат")
    quantity = forms.IntegerField(label="Кількість упаковок", min_value=1, max_value=2_147_483_647, initial=1)


class SaleConfirmation(PickupForm, PrescriptionForm):
    ticket = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, *args, employee, **kwargs):
        super().__init__(*args, **kwargs)
        self.employee = employee
        self.fields["prescription_number"].required = False
        self.fields["redemption_code"].required = False

    def clean_ticket(self):
        try:
            number, employee_id, branch_id, medicine_id, quantity, price = signing.loads(
                self.cleaned_data["ticket"], salt=SALE_TICKET_SALT,
            )
        except signing.BadSignature as error:
            raise forms.ValidationError("Розрахуй продаж повторно перед підтвердженням.") from error
        if (employee_id, branch_id) != (self.employee.pk, self.employee.branch_id):
            raise forms.ValidationError("Розрахуй продаж під своїм обліковим записом.")
        return number, medicine_id, quantity, Decimal(price)


@transaction.atomic
def complete_direct_sale(
    *, number, branch_id, medicine_id, quantity, quoted_price, loyalty_card_number="", prescription_number="",
    redemption_code="",
):
    existing = SalesReceipt.objects.filter(receipt_number=number).first()
    if existing:
        if existing.branch_id != branch_id or existing.reservation_id:
            raise SaleBlocked("Відкрий нову форму продажу для своєї аптеки.")
        schedule_redemption(existing)
        return existing
    if quantity < 1:
        raise SaleBlocked("Вкажи додатну кількість упаковок.")
    medicine = Medicine.objects.get(pk=medicine_id)
    if medicine.current_price != quoted_price:
        raise SaleBlocked("Ціна препарату змінилася. Звір нову суму перед підтвердженням.")

    now = timezone.now()
    expire_reservations(now=now, branch_id=branch_id)
    allocation, remaining = allocate_available_stock(
        branch_id=branch_id, medicine_id=medicine_id, quantity=quantity, day=timezone.localdate(now),
    )
    if remaining:
        raise SaleBlocked(f"У цій аптеці доступно {quantity - remaining} упак. Зміни кількість.")

    prescription = None
    if medicine.prescription_required:
        prescription = authorize_prescription(
            reference=number, items={medicine.code: quantity}, prescription_number=prescription_number,
            redemption_code=redemption_code, now=now,
        )
    return record_sale(
        number=number, branch_id=branch_id, sold_at=now, prescription=prescription,
        lines=[SaleLine(stock, count, medicine.current_price) for stock, count in allocation],
        loyalty_card_number=loyalty_card_number,
    )


def _sale_page(request, employee, selection, *, sale=None, confirmation=None, error=None, status=200):
    return render(request, "pharmacies/direct_sale.html", {
        "employee": employee, "selection": selection, "sale": sale, "confirmation": confirmation, "error": error,
    }, status=status)


def _review(request, employee, selection, *, number, medicine, quantity, confirmation=None, error=None, status=200):
    stocks = BranchStock.objects.filter(branch=employee.branch, batch__medicine=medicine)
    available = available_by_medicine_and_branch(stocks)[medicine.pk, employee.branch_id]
    if available < quantity:
        selection.add_error("quantity", f"У цій аптеці доступно {available} упак. Зміни кількість.")
        return _sale_page(request, employee, selection, status=409)
    if confirmation is None:
        ticket = signing.dumps(
            (number, employee.pk, employee.branch_id, medicine.pk, quantity, str(medicine.current_price)),
            salt=SALE_TICKET_SALT,
        )
        confirmation = SaleConfirmation(employee=employee, initial={
            "ticket": ticket, "loyalty_card_number": request.POST.get("loyalty_card_number", ""),
            "prescription_number": request.POST.get("prescription_number", ""),
        })
    sale = {"medicine": medicine, "quantity": quantity, "available": available, "total": medicine.current_price * quantity}
    return _sale_page(request, employee, selection, sale=sale, confirmation=confirmation, error=error, status=status)


@login_required(login_url="pharmacist-login")
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def direct_sale(request):
    employee = require_branch_employee(request.user, Employee.Role.PHARMACIST)
    selection = SaleSelection(request.POST if request.method == "POST" else None)
    if selection.is_valid():
        return _review(request, employee, selection, number=f"SALE-{secrets.token_hex(8).upper()}", **selection.cleaned_data)
    return _sale_page(request, employee, selection, status=400 if selection.is_bound else 200)


@login_required(login_url="pharmacist-login")
@require_POST
@never_cache
def confirm_direct_sale(request):
    employee = require_branch_employee(request.user, Employee.Role.PHARMACIST)
    confirmation = SaleConfirmation(request.POST, employee=employee)
    valid = confirmation.is_valid()
    ticket = confirmation.cleaned_data.get("ticket")
    if not ticket:
        return _sale_page(
            request, employee, SaleSelection(), error="Розрахуй продаж повторно перед підтвердженням.", status=400,
        )

    number, medicine_id, quantity, quoted_price = ticket
    selection = SaleSelection({"medicine": medicine_id, "quantity": quantity})
    if not selection.is_valid():
        raise Http404
    if not valid:
        return _review(request, employee, selection, number=number, **selection.cleaned_data, confirmation=confirmation, status=400)
    try:
        receipt = complete_direct_sale(
            number=number, branch_id=employee.branch_id, medicine_id=medicine_id, quantity=quantity, quoted_price=quoted_price,
            loyalty_card_number=confirmation.cleaned_data["loyalty_card_number"],
            prescription_number=confirmation.cleaned_data["prescription_number"],
            redemption_code=confirmation.cleaned_data["redemption_code"],
        )
    except Medicine.DoesNotExist as error:
        raise Http404 from error
    except SaleBlocked as error:
        selection.cleaned_data["medicine"].refresh_from_db()
        return _review(request, employee, selection, number=number, **selection.cleaned_data, error=str(error), status=409)
    return redirect("direct-sale-receipt", number=receipt.receipt_number)


def _direct_receipt(employee, number):
    return get_object_or_404(
        SalesReceipt.objects.select_related("branch", "loyalty_card", "prescription"),
        branch_id=employee.branch_id, reservation__isnull=True, receipt_number=number,
    )


@login_required(login_url="pharmacist-login")
@require_safe
@never_cache
def direct_sale_receipt(request, number):
    employee = require_branch_employee(request.user, Employee.Role.PHARMACIST)
    receipt = _direct_receipt(employee, number)
    prescription = receipt.prescription
    return render(request, "pharmacies/direct_sale_receipt.html", {
        "receipt": receipt, "lines": receipt.lines.select_related("stock__batch__medicine").order_by("pk"),
        "prescription": prescription,
        "redemption_pending": bool(prescription and prescription.status == ElectronicPrescription.Status.VERIFIED),
    })


@login_required(login_url="pharmacist-login")
@require_POST
@never_cache
def retry_direct_sale_redemption(request, number):
    employee = require_branch_employee(request.user, Employee.Role.PHARMACIST)
    receipt = _direct_receipt(employee, number)
    schedule_redemption(receipt)
    return redirect("direct-sale-receipt", number=receipt.receipt_number)
