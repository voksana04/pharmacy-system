from dataclasses import dataclass

from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from .models import (
    BranchStock, ConsolidatedOrder, DemandAllocation, Employee, MedicineBatch,
    PurchaseOrderLine, StockMovement, SupplierDispatch, SupplierReceipt, SupplierReceiptLine,
)


class ReceiptBlocked(Exception):
    pass


@dataclass(frozen=True)
class DeliveryLine:
    order_line: PurchaseOrderLine
    planned: int
    received: int

    @property
    def remaining(self):
        return self.planned - self.received


def branch_deliveries(branch_id):
    return SupplierDispatch.objects.filter(
        Q(
            version__lines__allocations__replenishment_line__request__branch_id=branch_id,
            version__lines__allocations__included_quantity__gt=0,
        ) | Q(version__lines__additional_branch_id=branch_id),
        dispatch_status=SupplierDispatch.Status.DELIVERED,
        supplier_response=SupplierDispatch.Response.ACCEPTED,
        version__order__status=ConsolidatedOrder.Status.ACCEPTED,
    ).select_related("version__order").distinct()


def delivery_lines(dispatch, branch_id):
    allocations = DemandAllocation.objects.filter(
        order_line__version_id=dispatch.version_id,
        replenishment_line__request__branch_id=branch_id,
        included_quantity__gt=0,
    ).values("order_line_id").annotate(planned=Sum("included_quantity"))
    planned = {row["order_line_id"]: row["planned"] for row in allocations}
    for line_id, quantity in PurchaseOrderLine.objects.filter(
        version_id=dispatch.version_id, additional_branch_id=branch_id,
    ).values_list("pk", "additional_quantity"):
        planned[line_id] = planned.get(line_id, 0) + quantity
    recorded_lines = SupplierReceiptLine.objects.filter(
        receipt__dispatch=dispatch, receipt__branch_id=branch_id,
    ).values("order_line_id").annotate(received=Sum("received_quantity"))
    received = {row["order_line_id"]: row["received"] for row in recorded_lines}
    order_lines = PurchaseOrderLine.objects.filter(pk__in=planned).select_related("medicine").order_by("medicine__name", "pk")
    return [DeliveryLine(line, planned[line.pk], received.get(line.pk, 0)) for line in order_lines]


def receipt_history(receipts):
    return receipts.select_related("branch", "received_by").prefetch_related(
        "lines__order_line__medicine", "lines__stock__batch",
    ).order_by("-received_at")


@transaction.atomic
def receive_delivery(*, dispatch_id, employee, operation_id, items):
    if not Employee.objects.filter(
        pk=employee.pk, role=Employee.Role.BRANCH_MANAGER, branch_id=employee.branch_id,
        active=True, user__is_active=True,
    ).exists():
        raise ReceiptBlocked("Приймання підтверджує завідувач аптеки.")
    dispatch = branch_deliveries(employee.branch_id).get(pk=dispatch_id)
    existing = SupplierReceipt.objects.filter(pk=operation_id).first()
    if existing:
        if (existing.dispatch_id, existing.branch_id) != (dispatch.pk, employee.branch_id):
            raise ReceiptBlocked("Відкрийте форму цієї поставки та повторіть приймання.")
        return existing

    lines = {line.order_line.pk: line for line in delivery_lines(dispatch, employee.branch_id)}
    if not items or items.keys() - lines.keys():
        raise ReceiptBlocked("Вкажіть фактичну кількість для позицій цієї аптеки.")
    now = timezone.now()
    for line_id, item in items.items():
        line = lines[line_id]
        if not 0 < item["quantity"] <= line.remaining:
            raise ReceiptBlocked(f"{line.order_line.medicine}: залишилось прийняти {line.remaining} упак.")
        if item["expiry"] < timezone.localdate(now):
            raise ReceiptBlocked(f"{line.order_line.medicine}: строк придатності партії минув.")

    receipt = SupplierReceipt.objects.create(
        operation_id=operation_id, dispatch=dispatch, branch_id=employee.branch_id, received_by=employee, received_at=now,
    )
    for line_id, item in items.items():
        order_line = lines[line_id].order_line
        batch, _ = MedicineBatch.objects.get_or_create(
            medicine=order_line.medicine, batch_number=item["batch"], defaults={"expiry_date": item["expiry"]},
        )
        if batch.expiry_date != item["expiry"]:
            raise ReceiptBlocked(f"{order_line.medicine}: для партії {batch.batch_number} вже записано інший строк придатності.")
        stock, _ = BranchStock.objects.get_or_create(branch_id=receipt.branch_id, batch=batch)
        BranchStock.objects.filter(pk=stock.pk).update(physical_quantity=F("physical_quantity") + item["quantity"])
        SupplierReceiptLine.objects.create(receipt=receipt, stock=stock, order_line=order_line, received_quantity=item["quantity"])
        StockMovement.objects.create(
            stock=stock, operation_id=receipt.pk, recorded_at=now, quantity_change=item["quantity"],
            reason=StockMovement.Reason.SUPPLIER_IN,
        )
    return receipt
