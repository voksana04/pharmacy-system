from urllib.parse import urlencode

from django import forms
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from .models import ElectronicPrescription, Employee, Reservation
from .reservations import (
    complete_pickup, prescription_items, verified_prescription, verify_pickup_prescription,
)
from .sales import SaleBlocked
from .staff_access import BranchStaffLoginForm, require_branch_employee


class PharmacistLoginForm(BranchStaffLoginForm):
    roles = (Employee.Role.PHARMACIST,)
    role_error = "Скористайся активним обліковим записом фармацевта."


class PrescriptionForm(forms.Form):
    prescription_number = forms.CharField(label="Номер е-рецепта", max_length=40)
    redemption_code = forms.CharField(
        label="Код погашення", max_length=16, widget=forms.PasswordInput(attrs={"autocomplete": "off", "inputmode": "numeric"}),
    )


class PickupForm(forms.Form):
    loyalty_card_number = forms.CharField(
        label="Номер картки лояльності", max_length=32, required=False,
        help_text="Необов’язково. 1 бонус за кожні повні 10 грн у чеку.",
    )


def _desk(request, employee, number, *, error=None, prescription_form=None, pickup_form=None, response_status=200):
    context = {"employee": employee, "number": number, "error": error}
    reservations = employee.branch.reservations
    now = timezone.now()
    if number:
        reservation = reservations.select_related("prescription", "receipt__prescription", "receipt__loyalty_card").filter(
            reservation_number__iexact=number,
        ).first()
        if reservation:
            receipt = getattr(reservation, "receipt", None)
            line_source = receipt.lines if receipt else reservation.lines
            lines = list(line_source.select_related("stock__batch__medicine").order_by("pk"))
            status = reservation.status_at(now)
            ready = status == Reservation.Status.READY
            items = prescription_items(lines) if ready else {}
            prescription = receipt.prescription if receipt else verified_prescription(reservation, items)
            can_issue = ready and (not items or prescription is not None)
            if items and (not prescription or prescription_form is not None):
                prescription_form = prescription_form if prescription_form is not None else PrescriptionForm()
            if can_issue and pickup_form is None:
                pickup_form = PickupForm()
            context.update({
                "reservation": reservation,
                "receipt": receipt,
                "lines": lines,
                "status": status,
                "can_prepare": status == Reservation.Status.ACTIVE,
                "can_issue": can_issue,
                "pickup_form": pickup_form if can_issue else None,
                "prescription": prescription,
                "prescription_form": prescription_form if items else None,
                "redemption_pending": bool(
                    receipt and prescription and prescription.status == ElectronicPrescription.Status.VERIFIED
                ),
            })
    else:
        context["open_reservations"] = reservations.filter(
            status__in=Reservation.HOLDING_STATUSES, expires_at__gt=now,
        ).order_by("expires_at", "reservation_number")
    return render(request, "pharmacies/pharmacist_desk.html", context, status=409 if error else response_status)


@login_required(login_url="pharmacist-login")
@require_safe
@never_cache
def pharmacist_desk(request):
    employee = require_branch_employee(request.user, Employee.Role.PHARMACIST)
    return _desk(request, employee, request.GET.get("number", "").strip())


@login_required(login_url="pharmacist-login")
@require_POST
@never_cache
def pharmacist_pickup_action(request, number, operation):
    employee = require_branch_employee(request.user, Employee.Role.PHARMACIST)
    form = None
    extra = {}
    if operation is complete_pickup:
        form = PickupForm(request.POST)
        if not form.is_valid():
            if not employee.branch.reservations.filter(reservation_number=number).exists():
                raise Http404
            return _desk(request, employee, number, pickup_form=form, response_status=400)
        extra = form.cleaned_data
    try:
        operation(number=number, branch_id=employee.branch_id, **extra)
    except Reservation.DoesNotExist as error:
        raise Http404 from error
    except SaleBlocked as error:
        return _desk(request, employee, number, error=str(error), pickup_form=form)

    return redirect(f"{reverse('pharmacist-desk')}?{urlencode({'number': number})}")


@login_required(login_url="pharmacist-login")
@require_POST
@never_cache
def pharmacist_verify_prescription(request, number):
    employee = require_branch_employee(request.user, Employee.Role.PHARMACIST)
    if not employee.branch.reservations.filter(reservation_number=number).exists():
        raise Http404
    form = PrescriptionForm(request.POST)
    if not form.is_valid():
        return _desk(request, employee, number, prescription_form=form, response_status=400)
    try:
        verify_pickup_prescription(number=number, branch_id=employee.branch_id, **form.cleaned_data)
    except Reservation.DoesNotExist as error:
        raise Http404 from error
    except SaleBlocked as error:
        return _desk(request, employee, number, error=str(error), prescription_form=form)
    return redirect(f"{reverse('pharmacist-desk')}?{urlencode({'number': number})}")
