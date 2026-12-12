import uuid
from collections import defaultdict

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from .availability import allocate_available_stock
from .models import BranchStock, StockMovement, StockTransfer, TransferLine
from .reservations import expire_reservations


class TransferBlocked(Exception):
    pass


@transaction.atomic
def request_transfer(*, number, source_id, destination_id, medicine_id, quantity):
    if source_id == destination_id or quantity < 1:
        raise ValueError("Transfers require different branches and a positive quantity.")

    transfer, created = StockTransfer.objects.get_or_create(
        transfer_number=number, defaults={"source_id": source_id, "destination_id": destination_id},
    )
    if created:
        transfer.lines.create(medicine_id=medicine_id, requested_quantity=quantity)
    return transfer


@transaction.atomic
def approve_transfer(*, number, source_id):
    transfer = StockTransfer.objects.get(transfer_number=number, source_id=source_id)
    if transfer.status in {StockTransfer.Status.APPROVED, StockTransfer.Status.RECEIVED}:
        return transfer
    if transfer.status != StockTransfer.Status.REQUESTED:
        raise TransferBlocked("Погодити можна запит, що очікує рішення.")

    lines = list(transfer.lines.select_related("medicine"))
    if not lines or any(line.source_stock_id or line.destination_stock_id for line in lines):
        raise TransferBlocked("Звір позиції запиту перед погодженням.")
    requested = defaultdict(int)
    for line in lines:
        requested[line.medicine] += line.requested_quantity

    now = timezone.now()
    expire_reservations(now=now, branch_id=source_id)
    day = timezone.localdate(now)
    allocation = []
    for medicine, quantity in requested.items():
        stocks, remaining = allocate_available_stock(branch_id=source_id, medicine_id=medicine.pk, quantity=quantity, day=day)
        if remaining:
            raise TransferBlocked(f"{medicine}. Доступно {quantity - remaining} упак. із {quantity} запитаних.")
        allocation.extend(stocks)

    transfer.lines.all().delete()
    for source, quantity in allocation:
        destination, _ = BranchStock.objects.get_or_create(branch_id=transfer.destination_id, batch_id=source.batch_id)
        transfer.lines.create(
            medicine_id=source.batch.medicine_id, source_stock=source, destination_stock=destination,
            requested_quantity=quantity,
        )
        source.blocked_quantity += quantity
        source.save(update_fields=["blocked_quantity"])

    transfer.status = StockTransfer.Status.APPROVED
    transfer.save(update_fields=["status"])
    return transfer


@transaction.atomic
def reject_transfer(*, number, source_id):
    transfer = StockTransfer.objects.get(transfer_number=number, source_id=source_id)
    if transfer.status == StockTransfer.Status.REJECTED:
        return transfer
    if transfer.status != StockTransfer.Status.REQUESTED:
        raise TransferBlocked("Відхилити можна запит, що очікує рішення.")
    transfer.status = StockTransfer.Status.REJECTED
    transfer.save(update_fields=["status"])
    return transfer


@transaction.atomic
def receive_transfer(*, number, destination_id, actual):
    transfer = StockTransfer.objects.get(transfer_number=number, destination_id=destination_id)
    if transfer.status == StockTransfer.Status.RECEIVED:
        return transfer
    if transfer.status != StockTransfer.Status.APPROVED:
        raise TransferBlocked("Підтвердити отримання можна після погодження переміщення.")

    lines = list(transfer.lines.select_related("source_stock__batch", "destination_stock"))
    if not lines or set(actual) != {line.pk for line in lines}:
        raise TransferBlocked("Звір фактичні партії та кількості з погодженими позиціями.")

    blocked_by_stock = dict(
        TransferLine.objects.filter(
            source_stock_id__in=[line.source_stock_id for line in lines], transfer__status=StockTransfer.Status.APPROVED,
        ).values("source_stock_id").annotate(blocked=Sum("requested_quantity")).values_list("source_stock_id", "blocked")
    )
    for line in lines:
        source, destination = line.source_stock, line.destination_stock
        if (
            source is None or destination is None or source.branch_id != transfer.source_id
            or destination.branch_id != transfer.destination_id or source.batch_id != destination.batch_id
            or source.batch.medicine_id != line.medicine_id or source.blocked_quantity < blocked_by_stock[source.pk]
        ):
            raise TransferBlocked("Звір облік заблокованих партій перед підтвердженням отримання.")
        if actual[line.pk] != (source.batch.batch_number, line.requested_quantity):
            raise TransferBlocked(f"Партія {source.batch.batch_number}. Звір серію та кількість {line.requested_quantity} упак.")

    operation_id = uuid.uuid4()
    now = timezone.now()
    movements = []
    for line in lines:
        quantity = line.requested_quantity
        BranchStock.objects.filter(pk=line.source_stock_id).update(
            physical_quantity=F("physical_quantity") - quantity, blocked_quantity=F("blocked_quantity") - quantity,
        )
        BranchStock.objects.filter(pk=line.destination_stock_id).update(physical_quantity=F("physical_quantity") + quantity)
        line.received_quantity = quantity
        line.save(update_fields=["received_quantity"])
        movements.extend([
            StockMovement(stock_id=line.source_stock_id, operation_id=operation_id, recorded_at=now,
                          reason=StockMovement.Reason.TRANSFER_OUT, quantity_change=-quantity),
            StockMovement(stock_id=line.destination_stock_id, operation_id=operation_id, recorded_at=now,
                          reason=StockMovement.Reason.TRANSFER_IN, quantity_change=quantity),
        ])
    StockMovement.objects.bulk_create(movements)
    transfer.status = StockTransfer.Status.RECEIVED
    transfer.receipt_operation_id = operation_id
    transfer.save(update_fields=["status", "receipt_operation_id"])
    return transfer
