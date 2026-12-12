import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .availability import available_by_medicine_and_branch
from .models import (
    BranchStock, ConsolidatedOrder, DemandAllocation, Employee, Medicine, ProcurementDecision,
    PurchaseOrderLine, ReplenishmentLine, ReplenishmentRequest, SupplierDispatch,
)


class ProcurementBlocked(Exception):
    pass


@dataclass(frozen=True)
class Demand:
    source: ReplenishmentLine
    available: int

    @property
    def quantity(self):
        return max(0, self.source.required_quantity - self.available)


def latest_version(order):
    return order.versions.select_related("decision", "dispatch").order_by("-version_number").first()


def can_review_version(order, version, current_version):
    return (
        version == current_version
        and version.submitted_at is not None
        and order.status == ConsolidatedOrder.Status.IN_REVIEW
        and getattr(version, "decision", None) is None
    )


def can_revise(order, version):
    if version is None or version.submitted_at is None:
        return False
    if order.status == ConsolidatedOrder.Status.RETURNED:
        decision = getattr(version, "decision", None)
        return bool(decision and decision.decision == ProcurementDecision.Decision.RETURNED)
    if order.status == ConsolidatedOrder.Status.REFUSED:
        dispatch = getattr(version, "dispatch", None)
        return bool(dispatch and dispatch.supplier_response == SupplierDispatch.Response.REFUSED)
    return False


def source_request_ids(version):
    return set(DemandAllocation.objects.filter(order_line__version=version).values_list("replenishment_line__request_id", flat=True))


def eligible_requests(previous_version=None):
    eligible = Q(status=ReplenishmentRequest.Status.SUBMITTED)
    if previous_version is not None:
        eligible |= Q(status=ReplenishmentRequest.Status.IN_PROCUREMENT, pk__in=source_request_ids(previous_version))
    return ReplenishmentRequest.objects.filter(eligible)


def calculate_demand(request_ids, previous_version=None):
    selected = set(request_ids)
    if not selected and previous_version is not None:
        return []
    requests = list(eligible_requests(previous_version).filter(pk__in=selected).values_list("pk", flat=True))
    if not selected or set(requests) != selected:
        raise ProcurementBlocked("Обери актуальні подані заявки й повтори розрахунок.")

    sources = list(
        ReplenishmentLine.objects.filter(request_id__in=requests)
        .select_related("request__branch", "medicine")
        .order_by("request__submitted_at", "request_id", "pk")
    )
    if {source.request_id for source in sources} != selected:
        raise ProcurementBlocked("Одна із заявок не містить позицій. Поверни її на уточнення перед розрахунком.")

    stocks = BranchStock.objects.filter(
        branch_id__in={source.request.branch_id for source in sources},
        batch__medicine_id__in={source.medicine_id for source in sources},
    )
    available = available_by_medicine_and_branch(stocks)
    result = []
    for source in sources:
        key = (source.medicine_id, source.request.branch_id)
        result.append(Demand(source=source, available=available[key]))
        available[key] = max(0, available[key] - source.required_quantity)
    return result


def calculation_fingerprint(demand):
    rows = [
        (entry.source.pk, entry.source.request.updated_at.isoformat(), entry.source.required_quantity,
         entry.available, str(entry.source.medicine.current_price))
        for entry in demand
    ]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def purchase_quantities(demand):
    quantities = defaultdict(int)
    for entry in demand:
        if entry.quantity:
            quantities[entry.source.medicine] += entry.quantity
    return quantities


def demand_snapshot(demand):
    return [
        {
            "source_id": entry.source.pk,
            "request_id": entry.source.request_id,
            "request_number": entry.source.request.request_number,
            "branch": entry.source.request.branch.name,
            "medicine_id": entry.source.medicine_id,
            "medicine": str(entry.source.medicine),
            "justification": entry.source.justification,
            "requested": entry.source.required_quantity,
            "available": entry.available,
            "calculated": entry.quantity,
        }
        for entry in demand
    ]


def _plan_lines(demand, edits):
    if edits is None:
        edits = [
            {"medicine": medicine, "quantity": quantity, "additional_branch": None}
            for medicine, quantity in purchase_quantities(demand).items()
        ]
    if not edits:
        raise ProcurementBlocked("Замовлення має містити хоча б одну позицію.")
    remaining = {item["medicine"].pk: item["quantity"] for item in edits}
    if len(remaining) != len(edits) or any(quantity < 1 for quantity in remaining.values()):
        raise ProcurementBlocked("Кожен препарат має бути вказано один раз із додатною кількістю.")
    included = []
    for entry in demand:
        medicine_id = entry.source.medicine_id
        quantity = min(entry.quantity, remaining.get(medicine_id, 0))
        if quantity:
            included.append((entry, quantity))
            remaining[medicine_id] -= quantity
    for item in edits:
        if remaining[item["medicine"].pk] and item["additional_branch"] is None:
            raise ProcurementBlocked(f"{item['medicine']}. Обери аптеку для додаткової кількості.")
    return edits, included, remaining


@transaction.atomic
def save_draft(*, number, request_ids, fingerprint, order=None, previous_version_id=None, edits=None):
    if order is None:
        existing = ConsolidatedOrder.objects.filter(order_number=number).first()
        if existing:
            return latest_version(existing)
        previous = None
        if edits is not None:
            raise ProcurementBlocked("Редагувати позиції можна під час доопрацювання замовлення.")
    else:
        order = ConsolidatedOrder.objects.get(pk=order.pk)
        previous = latest_version(order)
        if not can_revise(order, previous) or previous.pk != previous_version_id:
            raise ProcurementBlocked("Замовлення вже змінилося. Відкрий його поточну версію.")

    demand = calculate_demand(request_ids, previous)
    if calculation_fingerprint(demand) != fingerprint:
        raise ProcurementBlocked("Заявки, залишки або ціни змінилися. Перевір оновлений розрахунок перед збереженням.")
    if edits is None and not purchase_quantities(demand):
        raise ProcurementBlocked("За вибраними заявками запас покриває потребу.")
    items, included, additional = _plan_lines(demand, edits)
    medicines = Medicine.objects.in_bulk(additional)

    if order is None:
        order = ConsolidatedOrder.objects.create(order_number=number)
    else:
        order.status = ConsolidatedOrder.Status.DRAFT
        order.save(update_fields=["status"])
    version = order.versions.create(
        version_number=previous.version_number + 1 if previous else 1, demand_snapshot=demand_snapshot(demand),
    )
    lines = {
        item["medicine"].pk: PurchaseOrderLine.objects.create(
            version=version, medicine=item["medicine"], quantity=item["quantity"],
            planned_unit_price=medicines[item["medicine"].pk].current_price, additional_quantity=additional[item["medicine"].pk],
            additional_branch=item["additional_branch"] if additional[item["medicine"].pk] else None,
        )
        for item in items
    }
    DemandAllocation.objects.bulk_create([
        DemandAllocation(
            order_line=lines[entry.source.medicine_id], replenishment_line=entry.source,
            available_at_calculation=entry.available, included_quantity=quantity,
        ) for entry, quantity in included
    ])
    included_ids = {entry.source.request_id for entry, _ in included}
    requests = ReplenishmentRequest.objects.all()
    now = timezone.now()
    if previous is not None:
        requests.filter(pk__in=source_request_ids(previous) - included_ids, status=ReplenishmentRequest.Status.IN_PROCUREMENT).update(
            status=ReplenishmentRequest.Status.SUBMITTED, updated_at=now,
        )
    requests.filter(pk__in=included_ids, status=ReplenishmentRequest.Status.SUBMITTED).update(
        status=ReplenishmentRequest.Status.IN_PROCUREMENT, updated_at=now,
    )
    return version


@transaction.atomic
def submit_order_version(*, number, version_number):
    order = ConsolidatedOrder.objects.get(order_number=number)
    version = order.versions.get(version_number=version_number)
    if version.submitted_at is not None:
        return version
    if order.status != ConsolidatedOrder.Status.DRAFT or latest_version(order) != version or not version.lines.exists():
        raise ProcurementBlocked("Подати можна лише поточну чернетку з позиціями.")

    version.submitted_at = timezone.now()
    version.save(update_fields=["submitted_at"])
    order.status = ConsolidatedOrder.Status.IN_REVIEW
    order.save(update_fields=["status"])
    return version


@transaction.atomic
def review_order_version(*, number, version_number, reviewer, decision, comments=""):
    if not Employee.objects.filter(
        pk=reviewer.pk, role=Employee.Role.NETWORK_MANAGER, active=True, user__is_active=True,
    ).exists():
        raise PermissionDenied

    order = ConsolidatedOrder.objects.get(order_number=number)
    version = order.versions.select_related("decision").get(version_number=version_number)
    existing = getattr(version, "decision", None)
    if existing is not None:
        return existing
    if not can_review_version(order, version, latest_version(order)):
        raise ProcurementBlocked("Рішення можна записати для поточної версії зі станом «На погодженні».")

    statuses = {
        ProcurementDecision.Decision.APPROVED: ConsolidatedOrder.Status.APPROVED,
        ProcurementDecision.Decision.REJECTED: ConsolidatedOrder.Status.REJECTED,
        ProcurementDecision.Decision.RETURNED: ConsolidatedOrder.Status.RETURNED,
    }
    if decision not in statuses:
        raise ProcurementBlocked("Обери рішення щодо версії.")
    comments = comments.strip()
    if decision == ProcurementDecision.Decision.RETURNED and not comments:
        raise ProcurementBlocked("Вкажи зауваження для повернення на доопрацювання.")

    now = timezone.now()
    record = ProcurementDecision.objects.create(
        version=version, decided_by=reviewer, decision=decision, recorded_at=now, comments=comments,
    )
    order.status = statuses[record.decision]
    order.save(update_fields=["status"])
    if order.status == ConsolidatedOrder.Status.REJECTED:
        ReplenishmentRequest.objects.filter(
            pk__in=source_request_ids(version), status=ReplenishmentRequest.Status.IN_PROCUREMENT,
        ).update(status=ReplenishmentRequest.Status.REJECTED, updated_at=now)
    return record


@transaction.atomic
def request_clarification(number):
    submitted = ReplenishmentRequest.objects.get(request_number=number)
    if submitted.status == ReplenishmentRequest.Status.NEEDS_CLARIFICATION:
        return submitted
    if submitted.status != ReplenishmentRequest.Status.SUBMITTED:
        raise ProcurementBlocked("На уточнення можна повернути заявку зі станом «Подано».")
    submitted.status = ReplenishmentRequest.Status.NEEDS_CLARIFICATION
    submitted.save(update_fields=["status", "updated_at"])
    return submitted
