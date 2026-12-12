import secrets
from collections import defaultdict
from urllib.parse import urljoin

from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db.models import Prefetch
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .models import ConsolidatedOrder, Employee, Medicine, PharmacyBranch, ProcurementDecision, PurchaseOrderVersion
from .procurement import (
    ProcurementBlocked, calculate_demand, calculation_fingerprint, can_review_version, can_revise,
    eligible_requests, latest_version, purchase_quantities, review_order_version, save_draft, source_request_ids,
    submit_order_version,
)
from .staff_access import StaffLoginForm, require_staff_employee
from .supplier_receipts import receipt_history
from .supplier_dispatch import can_dispatch_version, dispatch_order_version


PROCUREMENT_ROLES = (Employee.Role.PROCUREMENT_MANAGER, Employee.Role.NETWORK_MANAGER)
PREVIEW_SALT = "pharmacies.procurement-preview"


class ProcurementLoginForm(StaffLoginForm):
    roles = PROCUREMENT_ROLES
    role_error = "Скористайся обліковим записом менеджера із закупівель або менеджера мережі."


class RequestChoices(forms.ModelMultipleChoiceField):
    def label_from_instance(self, request):
        return f"{request.request_number} · {request.branch.name}"


class OrderSelection(forms.Form):
    requests = RequestChoices(queryset=None, widget=forms.CheckboxSelectMultiple, label="Заявки філій")

    def __init__(self, *args, previous=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["requests"].queryset = eligible_requests(previous).select_related("branch").order_by("submitted_at", "pk")
        self.fields["requests"].required = previous is None


class RevisionLineForm(forms.Form):
    medicine = forms.ModelChoiceField(queryset=Medicine.objects.order_by("name", "strength", "code"), label="Препарат")
    quantity = forms.IntegerField(label="Кількість упаковок", min_value=1, max_value=2_147_483_647)
    additional_branch = forms.ModelChoiceField(
        queryset=PharmacyBranch.objects.order_by("code"), label="Аптека для додаткових упаковок", required=False,
    )


RevisionLines = forms.formset_factory(
    RevisionLineForm, extra=0, min_num=1, validate_min=True, can_delete=True,
)


def _revision_initial(previous, quantities):
    initial = {
        medicine.pk: {"medicine": medicine.pk, "quantity": quantity}
        for medicine, quantity in quantities.items()
    }
    if previous.demand_snapshot is not None:
        calculated = defaultdict(int)
        for row in previous.demand_snapshot:
            calculated[row["medicine_id"]] += row["calculated"]
        for line in previous.lines.all():
            old_quantity = calculated.pop(line.medicine_id, 0)
            if line.quantity != old_quantity:
                initial[line.medicine_id] = {
                    "medicine": line.medicine_id, "quantity": line.quantity,
                    "additional_branch": line.additional_branch_id,
                }
        for medicine_id, quantity in calculated.items():
            if quantity:
                initial.pop(medicine_id, None)
    return list(initial.values())


class OrderReviewForm(forms.Form):
    decision = forms.ChoiceField(
        label="Рішення",
        choices=[
            (ProcurementDecision.Decision.APPROVED, "Погодити"),
            (ProcurementDecision.Decision.REJECTED, "Відхилити"),
            (ProcurementDecision.Decision.RETURNED, "Повернути на доопрацювання"),
        ],
        widget=forms.RadioSelect,
    )
    comments = forms.CharField(
        label="Зауваження", required=False, widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Для повернення на доопрацювання вкажи, що потрібно виправити.",
    )


def _visible_versions(employee):
    versions = PurchaseOrderVersion.objects.select_related("decision__decided_by", "dispatch").order_by("-version_number")
    if employee.role == Employee.Role.NETWORK_MANAGER:
        versions = versions.filter(submitted_at__isnull=False)
    return versions


def _version_status(version, order, *, current):
    if current:
        return order.get_status_display()
    dispatch = getattr(version, "dispatch", None)
    if dispatch and dispatch.supplier_response:
        return dispatch.get_supplier_response_display()
    decision = getattr(version, "decision", None)
    if decision and decision.decision == ProcurementDecision.Decision.RETURNED:
        return ConsolidatedOrder.Status.RETURNED.label
    return decision.get_decision_display() if decision else "Подано на розгляд"


@login_required(login_url="procurement-login")
@require_safe
@never_cache
def procurement_list(request):
    try:
        employee = require_staff_employee(request.user, *PROCUREMENT_ROLES)
    except PermissionDenied:
        return redirect("procurement-login")
    orders = ConsolidatedOrder.objects.prefetch_related(
        Prefetch("versions", queryset=_visible_versions(employee), to_attr="visible_versions"),
    ).order_by("-created_at", "-pk")
    can_create = employee.role == Employee.Role.PROCUREMENT_MANAGER
    rows = []
    for order in orders:
        if order.visible_versions:
            version = order.visible_versions[0]
            rows.append({"order": order, "version": version, "status": _version_status(
                version, order, current=can_create or order.status != ConsolidatedOrder.Status.DRAFT,
            )})
    return render(request, "pharmacies/procurement_list.html", {
        "employee": employee, "rows": rows, "can_create": can_create,
    })


def _preview_page(
    request, employee, order, previous, selection, *, demand=None, request_ids=(), number=None, error=None, revision=None,
):
    quantities = purchase_quantities(demand or [])
    estimate = [{"medicine": medicine, "quantity": quantity} for medicine, quantity in quantities.items()]
    ticket = None
    if estimate or (previous is not None and demand is not None):
        ticket = signing.dumps((
            number or f"ORD-{secrets.token_hex(8).upper()}", employee.pk, order.pk if order else None,
            previous.pk if previous else None, list(request_ids), calculation_fingerprint(demand),
        ), salt=PREVIEW_SALT)
        if previous is not None and revision is None:
            revision = RevisionLines(prefix="items", initial=_revision_initial(previous, quantities))
    return render(request, "pharmacies/procurement_form.html", {
        "order": order, "previous": previous, "selection": selection, "demand": demand, "estimate": estimate,
        "ticket": ticket, "error": error, "has_requests": selection.fields["requests"].queryset.exists(),
        "revision": revision if ticket else None,
        "revision_demand": {medicine.pk: quantity for medicine, quantity in quantities.items()},
    }, status=409 if error else 200)


def _save_preview(request, employee, order, previous):
    try:
        number, employee_id, order_id, previous_id, request_ids, fingerprint = signing.loads(
            request.POST.get("ticket", ""), salt=PREVIEW_SALT,
        )
    except signing.BadSignature:
        return HttpResponseBadRequest("Онови розрахунок перед збереженням чернетки.")
    if employee_id != employee.pk or order_id != (order.pk if order else None):
        return HttpResponseBadRequest("Відкрий розрахунок для цього замовлення під своїм обліковим записом.")
    revision = None
    edits = None
    if previous is not None and any(key.startswith("items-") for key in request.POST):
        revision = RevisionLines(request.POST, prefix="items")
        if not revision.is_valid():
            selection = OrderSelection(previous=previous, initial={"requests": request_ids})
            try:
                demand = calculate_demand(request_ids, previous)
            except ProcurementBlocked as error:
                return _preview_page(request, employee, order, previous, selection, error=str(error))
            return _preview_page(
                request, employee, order, previous, selection, demand=demand, request_ids=request_ids,
                number=number, revision=revision, error="Перевір позиції замовлення.",
            )
        edits = [item for item in revision.cleaned_data if item and not item.get("DELETE")]
    try:
        version = save_draft(
            number=number, request_ids=request_ids, fingerprint=fingerprint, order=order, previous_version_id=previous_id,
            edits=edits,
        )
    except ProcurementBlocked as error:
        selection = OrderSelection(previous=previous, initial={"requests": request_ids})
        try:
            updated_demand = calculate_demand(request_ids, previous)
        except ProcurementBlocked:
            updated_demand = None
        return _preview_page(
            request, employee, order, previous, selection, demand=updated_demand,
            request_ids=request_ids, number=number, error=str(error), revision=revision,
        )
    return redirect("procurement-detail", number=version.order.order_number, version_number=version.version_number)


@login_required(login_url="procurement-login")
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def procurement_draft(request, number=None):
    employee = require_staff_employee(request.user, Employee.Role.PROCUREMENT_MANAGER)
    order = get_object_or_404(ConsolidatedOrder, order_number=number) if number is not None else None
    previous = latest_version(order) if order else None
    if order and not can_revise(order, previous):
        if previous is None:
            raise Http404
        return redirect("procurement-detail", number=number, version_number=previous.version_number)

    if request.method == "POST":
        if request.POST.get("action") == "save":
            return _save_preview(request, employee, order, previous)
        selection = OrderSelection(request.POST, previous=previous)
        if selection.is_valid():
            request_ids = [item.pk for item in selection.cleaned_data["requests"]]
            try:
                demand = calculate_demand(request_ids, previous)
            except ProcurementBlocked as error:
                return _preview_page(request, employee, order, previous, selection, error=str(error))
            return _preview_page(request, employee, order, previous, selection, demand=demand, request_ids=request_ids)
    else:
        request_ids = []
        if previous is not None:
            request_ids = source_request_ids(previous) | {row["request_id"] for row in previous.demand_snapshot or []}
        selection = OrderSelection(previous=previous, initial={"requests": request_ids})

    return _preview_page(request, employee, order, previous, selection)


def _load_version(employee, number, version_number):
    versions = _visible_versions(employee).filter(order__order_number=number)
    version = get_object_or_404(versions.select_related("order"), version_number=version_number)
    return version, versions


def _render_version(
    request, employee, version, versions, *, review_form=None, review_error=None, dispatch_error=None, response_status=200,
):
    order = version.order
    latest = latest_version(order)
    lines = list(version.lines.select_related("medicine", "additional_branch").prefetch_related(
        "allocations__replenishment_line__request__branch",
    ).order_by("medicine__name", "pk"))
    allocations = []
    if version.demand_snapshot is not None:
        included = {entry.replenishment_line_id: entry.included_quantity for line in lines for entry in line.allocations.all()}
        allocations = [{**row, "included": included.get(row["source_id"], 0)} for row in version.demand_snapshot]
    else:
        for line in lines:
            for entry in line.allocations.all():
                source = entry.replenishment_line
                allocations.append({
                    "request_number": source.request.request_number, "branch": source.request.branch.name,
                    "medicine": str(line.medicine), "justification": source.justification,
                    "requested": entry.available_at_calculation + entry.included_quantity,
                    "available": entry.available_at_calculation, "calculated": entry.included_quantity,
                    "included": entry.included_quantity,
                })
    can_manage = employee.role == Employee.Role.PROCUREMENT_MANAGER
    current = version.pk == latest.pk
    dispatch = getattr(version, "dispatch", None)
    can_review = employee.role == Employee.Role.NETWORK_MANAGER and can_review_version(order, version, latest)
    if can_review and review_form is None:
        review_form = OrderReviewForm()
    return render(request, "pharmacies/procurement_detail.html", {
        "order": order, "version": version, "lines": lines, "allocations": allocations, "history": versions,
        "status": _version_status(version, order, current=current),
        "estimated_total": sum(line.planned_unit_price * line.quantity for line in lines),
        "can_manage": can_manage,
        "can_submit": can_manage and current and order.status == ConsolidatedOrder.Status.DRAFT,
        "can_revise": can_manage and current and can_revise(order, latest),
        "dispatch": dispatch,
        "receipts": receipt_history(dispatch.receipts.all()) if dispatch else (),
        "simulator_url": urljoin(settings.SUPPLIER_SIMULATOR_URL, "/"),
        "can_dispatch": can_manage and can_dispatch_version(order, version, latest),
        "dispatch_error": dispatch_error,
        "review_form": review_form if can_review else None,
        "review_error": review_error if not can_review else None,
    }, status=response_status)


@login_required(login_url="procurement-login")
@require_safe
@never_cache
def procurement_detail(request, number, version_number):
    employee = require_staff_employee(request.user, *PROCUREMENT_ROLES)
    version, versions = _load_version(employee, number, version_number)
    return _render_version(request, employee, version, versions)


@login_required(login_url="procurement-login")
@require_POST
@never_cache
def procurement_submit(request, number, version_number):
    require_staff_employee(request.user, Employee.Role.PROCUREMENT_MANAGER)
    try:
        submit_order_version(number=number, version_number=version_number)
    except (ConsolidatedOrder.DoesNotExist, PurchaseOrderVersion.DoesNotExist) as error:
        raise Http404 from error
    except ProcurementBlocked as error:
        return HttpResponse(str(error), status=409)
    return redirect("procurement-detail", number=number, version_number=version_number)


@login_required(login_url="procurement-login")
@require_POST
@never_cache
def procurement_review(request, number, version_number):
    employee = require_staff_employee(request.user, Employee.Role.NETWORK_MANAGER)
    version, versions = _load_version(employee, number, version_number)
    if getattr(version, "decision", None) is not None:
        return redirect("procurement-detail", number=number, version_number=version_number)

    form = OrderReviewForm(request.POST)
    if not form.is_valid():
        return _render_version(request, employee, version, versions, review_form=form, response_status=400)
    try:
        review_order_version(number=number, version_number=version_number, reviewer=employee, **form.cleaned_data)
    except (ConsolidatedOrder.DoesNotExist, PurchaseOrderVersion.DoesNotExist) as error:
        raise Http404 from error
    except ProcurementBlocked as error:
        form.add_error(None, str(error))
        version, versions = _load_version(employee, number, version_number)
        return _render_version(
            request, employee, version, versions, review_form=form, review_error=str(error), response_status=409,
        )
    return redirect("procurement-detail", number=number, version_number=version_number)


@login_required(login_url="procurement-login")
@require_POST
@never_cache
def procurement_dispatch(request, number, version_number):
    employee = require_staff_employee(request.user, Employee.Role.PROCUREMENT_MANAGER)
    try:
        dispatch_order_version(number=number, version_number=version_number, sender=employee)
    except (ConsolidatedOrder.DoesNotExist, PurchaseOrderVersion.DoesNotExist) as error:
        raise Http404 from error
    except ProcurementBlocked as error:
        version, versions = _load_version(employee, number, version_number)
        return _render_version(request, employee, version, versions, dispatch_error=str(error), response_status=409)
    return redirect("procurement-detail", number=number, version_number=version_number)
