import secrets

from django import forms
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db.models import Q
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .availability import available_by_medicine_and_branch
from .models import BranchStock, Employee, Medicine, PharmacyBranch, StockMovement, StockTransfer
from .staff_access import require_branch_employee
from .transfers import TransferBlocked, approve_transfer, receive_transfer, reject_transfer, request_transfer


REQUEST_SALT = "pharmacies.transfer-request"
TRANSFER_ROLES = (Employee.Role.PHARMACIST, Employee.Role.BRANCH_MANAGER)


class TransferRequestForm(forms.Form):
    source = forms.ModelChoiceField(queryset=PharmacyBranch.objects.none(), label="Аптека-відправник")
    medicine = forms.ModelChoiceField(queryset=Medicine.objects.order_by("name", "strength"), label="Препарат")
    quantity = forms.IntegerField(label="Кількість упаковок", min_value=1)
    ticket = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, *args, employee, **kwargs):
        super().__init__(*args, **kwargs)
        self.employee = employee
        self.fields["source"].queryset = PharmacyBranch.objects.exclude(pk=employee.branch_id).order_by("name")

    def clean_ticket(self):
        try:
            number, employee_id, destination_id = signing.loads(self.cleaned_data["ticket"], salt=REQUEST_SALT)
        except signing.BadSignature as error:
            raise forms.ValidationError("Відкрий нову форму запиту й спробуй знову.") from error
        if (employee_id, destination_id) != (self.employee.pk, self.employee.branch_id):
            raise forms.ValidationError("Відкрий нову форму запиту для своєї філії.")
        self.transfer_number = number
        return self.cleaned_data["ticket"]


class TransferReceiptForm(forms.Form):
    def __init__(self, *args, lines, **kwargs):
        super().__init__(*args, **kwargs)
        self.lines = lines
        for line in lines:
            batch_number = line.source_stock.batch.batch_number
            self.fields[f"batch_{line.pk}"] = forms.CharField(label=f"Фактична партія для {batch_number}", max_length=32)
            self.fields[f"quantity_{line.pk}"] = forms.IntegerField(label=f"Отримано упаковок для {batch_number}", min_value=0)

    def entries(self):
        return [(line, self[f"batch_{line.pk}"], self[f"quantity_{line.pk}"]) for line in self.lines]

    def actual(self):
        return {
            line.pk: (self.cleaned_data[f"batch_{line.pk}"], self.cleaned_data[f"quantity_{line.pk}"])
            for line in self.lines
        }


def _branch_transfers(employee):
    return StockTransfer.objects.select_related("source", "destination").filter(
        Q(source_id=employee.branch_id) | Q(destination_id=employee.branch_id),
    )


def _transfer_lines(transfer):
    return list(transfer.lines.select_related("medicine", "source_stock__batch").order_by("pk"))


def _detail(request, employee, transfer, *, receipt_form=None, error=None, status=200):
    lines = _transfer_lines(transfer)
    awaiting_review = transfer.status == StockTransfer.Status.REQUESTED
    can_receive = (
        employee.role == Employee.Role.BRANCH_MANAGER and employee.branch_id == transfer.destination_id
        and transfer.status == StockTransfer.Status.APPROVED
    )
    if awaiting_review:
        stocks = BranchStock.objects.filter(branch_id=transfer.source_id, batch__medicine_id__in=[line.medicine_id for line in lines])
        availability = available_by_medicine_and_branch(stocks)
    else:
        availability = {}
    if can_receive and receipt_form is None and lines and all(line.source_stock_id for line in lines):
        receipt_form = TransferReceiptForm(lines=lines)

    movements = StockMovement.objects.none()
    if transfer.receipt_operation_id:
        movements = StockMovement.objects.filter(operation_id=transfer.receipt_operation_id).select_related(
            "stock__branch", "stock__batch",
        ).order_by("pk")
    return render(request, "pharmacies/transfer_detail.html", {
        "employee": employee, "transfer": transfer, "receipt_form": receipt_form, "error": error,
        "rows": [{"line": line, "available": availability.get((line.medicine_id, transfer.source_id), 0)} for line in lines],
        "awaiting_review": awaiting_review,
        "can_review": awaiting_review and employee.role == Employee.Role.BRANCH_MANAGER and employee.branch_id == transfer.source_id,
        "movements": movements,
    }, status=status)


@login_required(login_url="transfer-login")
@require_safe
@never_cache
def transfer_list(request):
    employee = require_branch_employee(request.user, *TRANSFER_ROLES)
    return render(request, "pharmacies/transfer_list.html", {
        "employee": employee,
        "can_request": employee.role == Employee.Role.PHARMACIST,
        "transfers": _branch_transfers(employee).order_by("-created_at", "-pk"),
    })


@login_required(login_url="transfer-login")
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def transfer_create(request):
    employee = require_branch_employee(request.user, Employee.Role.PHARMACIST)
    if request.method == "POST":
        form = TransferRequestForm(request.POST, employee=employee)
        if form.is_valid():
            transfer = request_transfer(
                number=form.transfer_number, source_id=form.cleaned_data["source"].pk, destination_id=employee.branch_id,
                medicine_id=form.cleaned_data["medicine"].pk, quantity=form.cleaned_data["quantity"],
            )
            return redirect("transfer-detail", number=transfer.transfer_number)
    else:
        number = f"TR-{secrets.token_hex(8).upper()}"
        ticket = signing.dumps((number, employee.pk, employee.branch_id), salt=REQUEST_SALT)
        form = TransferRequestForm(employee=employee, initial={"ticket": ticket})
    return render(request, "pharmacies/transfer_form.html", {"employee": employee, "form": form})


@login_required(login_url="transfer-login")
@require_safe
@never_cache
def transfer_detail(request, number):
    employee = require_branch_employee(request.user, *TRANSFER_ROLES)
    transfer = get_object_or_404(_branch_transfers(employee), transfer_number=number)
    return _detail(request, employee, transfer)


@login_required(login_url="transfer-login")
@require_POST
@never_cache
def transfer_review(request, number):
    employee = require_branch_employee(request.user, Employee.Role.BRANCH_MANAGER)
    operation = {"approve": approve_transfer, "reject": reject_transfer}.get(request.POST.get("decision"))
    if operation is None:
        return HttpResponseBadRequest("Обери рішення щодо запиту.")
    try:
        operation(number=number, source_id=employee.branch_id)
    except StockTransfer.DoesNotExist as error:
        raise Http404 from error
    except TransferBlocked as error:
        transfer = get_object_or_404(_branch_transfers(employee), transfer_number=number)
        return _detail(request, employee, transfer, error=str(error), status=409)
    return redirect("transfer-detail", number=number)


@login_required(login_url="transfer-login")
@require_POST
@never_cache
def transfer_receive(request, number):
    employee = require_branch_employee(request.user, Employee.Role.BRANCH_MANAGER)
    transfer = get_object_or_404(_branch_transfers(employee), transfer_number=number, destination_id=employee.branch_id)
    if transfer.status == StockTransfer.Status.RECEIVED:
        return redirect("transfer-detail", number=number)
    if transfer.status != StockTransfer.Status.APPROVED:
        return _detail(request, employee, transfer, error="Потрібно погодити переміщення перед отриманням.", status=409)
    lines = _transfer_lines(transfer)
    if not lines or any(line.source_stock_id is None for line in lines):
        return _detail(request, employee, transfer, error="Звір погоджені партії перед отриманням.", status=409)

    form = TransferReceiptForm(request.POST, lines=lines)
    if not form.is_valid():
        return _detail(request, employee, transfer, receipt_form=form)
    try:
        receive_transfer(number=number, destination_id=employee.branch_id, actual=form.actual())
    except TransferBlocked as error:
        return _detail(request, employee, transfer, receipt_form=form, error=str(error), status=409)
    return redirect("transfer-detail", number=number)
