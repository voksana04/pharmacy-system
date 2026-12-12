import secrets

from django import forms
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .models import Employee, Medicine, ReplenishmentRequest, SupplierDispatch
from .procurement import ProcurementBlocked, request_clarification
from .replenishment import ReplenishmentBlocked, submit_replenishment
from .staff_access import StaffLoginForm, require_branch_employee, require_staff_employee


REPLENISHMENT_ROLES = (Employee.Role.BRANCH_MANAGER, Employee.Role.PROCUREMENT_MANAGER)
SUBMISSION_SALT = "pharmacies.replenishment"


class ReplenishmentLoginForm(StaffLoginForm):
    roles = REPLENISHMENT_ROLES
    role_error = "Скористайся обліковим записом завідувача аптеки або менеджера із закупівель."


class SubmissionForm(forms.Form):
    ticket = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, *args, employee, request_number, **kwargs):
        super().__init__(*args, **kwargs)
        self.employee = employee
        self.request_number = request_number

    def clean_ticket(self):
        try:
            number, employee_id, branch_id, revision = signing.loads(self.cleaned_data["ticket"], salt=SUBMISSION_SALT)
        except signing.BadSignature as error:
            raise forms.ValidationError("Відкрий форму заявки знову й повтори подання.") from error
        if (
            (employee_id, branch_id) != (self.employee.pk, self.employee.branch_id)
            or (self.request_number is None and revision is not None)
            or (self.request_number is not None and (number != self.request_number or revision is None))
        ):
            raise forms.ValidationError("Відкрий форму заявки для своєї аптеки.")
        return number, revision


class RequestLineForm(forms.Form):
    medicine = forms.ModelChoiceField(queryset=Medicine.objects.order_by("name", "strength"), label="Препарат")
    required_quantity = forms.IntegerField(label="Потрібна кількість упаковок", min_value=1, max_value=2_147_483_647)
    justification = forms.CharField(label="Обґрунтування (необов’язково)", required=False)


class BaseRequestLineFormSet(forms.BaseFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        medicines = set()
        for form in self.forms:
            medicine = form.cleaned_data.get("medicine")
            if medicine is None or form.cleaned_data.get("DELETE"):
                continue
            if medicine.pk in medicines:
                form.add_error("medicine", "Цей препарат уже є в заявці.")
            medicines.add(medicine.pk)

    def requested_items(self):
        return [
            {name: form.cleaned_data[name] for name in ("medicine", "required_quantity", "justification")}
            for form in self.forms if form.cleaned_data and not form.cleaned_data.get("DELETE")
        ]


RequestLineFormSet = forms.formset_factory(
    RequestLineForm, formset=BaseRequestLineFormSet, extra=0, min_num=1, validate_min=True, can_delete=True,
)


def _visible_requests(employee):
    requests = ReplenishmentRequest.objects.select_related("branch", "submitted_by")
    if employee.role == Employee.Role.BRANCH_MANAGER:
        requests = requests.filter(branch_id=employee.branch_id)
    return requests


@login_required(login_url="replenishment-login")
@require_safe
@never_cache
def replenishment_list(request):
    try:
        employee = require_staff_employee(request.user, *REPLENISHMENT_ROLES)
    except PermissionDenied:
        return redirect("replenishment-login")
    return render(request, "pharmacies/replenishment_list.html", {
        "employee": employee,
        "can_submit": employee.role == Employee.Role.BRANCH_MANAGER,
        "replenishment_requests": _visible_requests(employee).order_by("-updated_at", "-pk"),
    })


@login_required(login_url="replenishment-login")
@require_safe
@never_cache
def replenishment_detail(request, number):
    employee = require_staff_employee(request.user, *REPLENISHMENT_ROLES)
    submitted = get_object_or_404(_visible_requests(employee), request_number=number)
    return render(request, "pharmacies/replenishment_detail.html", {
        "submitted": submitted,
        "lines": submitted.lines.select_related("medicine").order_by("pk"),
        "supplier_results": SupplierDispatch.objects.filter(
            version__lines__allocations__replenishment_line__request=submitted,
            supplier_response__in=SupplierDispatch.Response.values,
        ).select_related("version__order").distinct().order_by("-responded_at", "-pk"),
        "can_clarify": employee.role == Employee.Role.BRANCH_MANAGER
        and submitted.status == ReplenishmentRequest.Status.NEEDS_CLARIFICATION,
        "can_return": employee.role == Employee.Role.PROCUREMENT_MANAGER
        and submitted.status == ReplenishmentRequest.Status.SUBMITTED,
    })


@login_required(login_url="replenishment-login")
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def replenishment_submit(request, number=None):
    employee = require_branch_employee(request.user, Employee.Role.BRANCH_MANAGER)
    existing = None
    initial = []
    if number is not None:
        existing = get_object_or_404(_visible_requests(employee), request_number=number)
        if existing.status != ReplenishmentRequest.Status.NEEDS_CLARIFICATION:
            return redirect("replenishment-detail", number=number)
        initial = list(existing.lines.order_by("pk").values("medicine", "required_quantity", "justification"))

    if request.method == "POST":
        submission = SubmissionForm(request.POST, employee=employee, request_number=number)
        lines = RequestLineFormSet(request.POST, prefix="items", initial=initial)
        valid_submission = submission.is_valid()
        if lines.is_valid() and valid_submission:
            request_number, revision = submission.cleaned_data["ticket"]
            try:
                submitted = submit_replenishment(
                    employee=employee, number=request_number, items=lines.requested_items(), revision=revision,
                )
            except ReplenishmentRequest.DoesNotExist as error:
                raise Http404 from error
            except ReplenishmentBlocked as error:
                submission.add_error(None, str(error))
            else:
                return redirect("replenishment-detail", number=submitted.request_number)
    else:
        request_number = number or f"REQ-{secrets.token_hex(8).upper()}"
        revision = existing.updated_at.isoformat() if existing else None
        ticket = signing.dumps((request_number, employee.pk, employee.branch_id, revision), salt=SUBMISSION_SALT)
        submission = SubmissionForm(employee=employee, request_number=number, initial={"ticket": ticket})
        lines = RequestLineFormSet(prefix="items", initial=initial)

    return render(request, "pharmacies/replenishment_form.html", {
        "employee": employee, "submission": submission, "lines": lines, "existing": existing,
    })


@login_required(login_url="replenishment-login")
@require_POST
@never_cache
def replenishment_return(request, number):
    require_staff_employee(request.user, Employee.Role.PROCUREMENT_MANAGER)
    try:
        request_clarification(number)
    except ReplenishmentRequest.DoesNotExist as error:
        raise Http404 from error
    except ProcurementBlocked as error:
        return HttpResponse(str(error), status=409)
    return redirect("replenishment-detail", number=number)
