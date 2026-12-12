import uuid

from django import forms
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from .models import Employee, SupplierDispatch
from .staff_access import StaffLoginForm, require_branch_employee
from .supplier_receipts import ReceiptBlocked, branch_deliveries, delivery_lines, receipt_history, receive_delivery


class SupplierDeliveryLoginForm(StaffLoginForm):
    roles = (Employee.Role.BRANCH_MANAGER,)
    requires_branch = True
    role_error = "Скористайся активним обліковим записом завідувача аптеки."


class DeliveryForm(forms.Form):
    operation_id = forms.UUIDField(widget=forms.HiddenInput)

    def __init__(self, *args, lines, **kwargs):
        super().__init__(*args, **kwargs)
        self.lines = lines
        for line in lines:
            key = line.order_line.pk
            self.fields[f"quantity_{key}"] = forms.IntegerField(
                label="Фактична кількість, упак.", required=False, min_value=0, max_value=2_147_483_647,
            )
            self.fields[f"batch_{key}"] = forms.CharField(label="Номер партії", required=False, max_length=32)
            self.fields[f"expiry_{key}"] = forms.DateField(
                label="Строк придатності", required=False, input_formats=["%Y-%m-%d"],
                widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            )

    def entry_rows(self):
        for line in self.lines:
            key = line.order_line.pk
            yield {
                "line": line, "quantity": self[f"quantity_{key}"], "batch": self[f"batch_{key}"],
                "expiry": self[f"expiry_{key}"],
            }

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        items = {}
        for line in self.lines:
            key = line.order_line.pk
            quantity, batch, expiry = (cleaned[f"{field}_{key}"] for field in ("quantity", "batch", "expiry"))
            if quantity:
                if not batch:
                    self.add_error(f"batch_{key}", "Вкажіть номер партії.")
                if not expiry:
                    self.add_error(f"expiry_{key}", "Вкажіть строк придатності.")
                items[key] = {"quantity": quantity, "batch": batch, "expiry": expiry}
            elif batch or expiry:
                self.add_error(f"quantity_{key}", "Вкажіть фактичну кількість для цієї партії.")
        if not items and not self.errors:
            raise forms.ValidationError("Вкажіть фактичну кількість принаймні для однієї позиції.")
        cleaned["items"] = items
        return cleaned


@login_required(login_url="supplier-delivery-login")
@require_safe
@never_cache
def supplier_delivery_list(request):
    try:
        employee = require_branch_employee(request.user, Employee.Role.BRANCH_MANAGER)
    except PermissionDenied:
        return redirect_to_login(request.path, reverse("supplier-delivery-login"))
    return render(request, "pharmacies/supplier_delivery_list.html", {
        "employee": employee,
        "deliveries": branch_deliveries(employee.branch_id).order_by("-responded_at", "-pk"),
    })


@login_required(login_url="supplier-delivery-login")
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def supplier_delivery_detail(request, number, version_number):
    try:
        employee = require_branch_employee(request.user, Employee.Role.BRANCH_MANAGER)
    except PermissionDenied:
        if request.method == "POST":
            raise
        return redirect_to_login(request.path, reverse("supplier-delivery-login"))
    dispatch = get_object_or_404(
        branch_deliveries(employee.branch_id), version__order__order_number=number, version__version_number=version_number,
    )
    lines = delivery_lines(dispatch, employee.branch_id)
    is_post = request.method == "POST"
    form = DeliveryForm(request.POST if is_post else None, lines=lines, initial={"operation_id": uuid.uuid4()})
    status = 200
    if is_post:
        status = 400
        if form.is_valid():
            try:
                receipt = receive_delivery(
                    dispatch_id=dispatch.pk, employee=employee, operation_id=form.cleaned_data["operation_id"],
                    items=form.cleaned_data["items"],
                )
            except SupplierDispatch.DoesNotExist as error:
                raise Http404 from error
            except ReceiptBlocked as error:
                form.add_error(None, str(error))
                lines = delivery_lines(dispatch, employee.branch_id)
                form.lines = lines
                status = 409
            else:
                return redirect(f"{request.path}#receipt-{receipt.pk}")
    return render(request, "pharmacies/supplier_delivery_detail.html", {
        "employee": employee, "dispatch": dispatch, "lines": lines, "form": form,
        "has_pending": any(line.remaining > 0 for line in lines),
        "receipts": receipt_history(dispatch.receipts.filter(branch_id=employee.branch_id)),
    }, status=status)
