import uuid
from dataclasses import dataclass
from decimal import Decimal
from functools import partial

from django.db import transaction
from django.db.models import F

from .ehealth_gateway import EHealthError, redeem_prescription, verify_prescription
from .models import BranchStock, ElectronicPrescription, LoyaltyCard, ReceiptLine, Reservation, SalesReceipt, StockMovement


LOYALTY_HRYVNIAS_PER_POINT = Decimal("10.00")


class SaleBlocked(Exception):
    pass


@dataclass(frozen=True)
class SaleLine:
    stock: BranchStock
    quantity: int
    unit_price: Decimal


def authorize_prescription(*, reference, items, prescription_number, redemption_code, now, reservation=None):
    if not prescription_number or not redemption_code:
        raise SaleBlocked("Вкажи номер е-рецепта та код погашення перед оформленням продажу.")
    prescription = ElectronicPrescription.objects.filter(prescription_number=prescription_number).first()
    owner = getattr(prescription, "reservation", None)
    if prescription and (
        prescription.status == ElectronicPrescription.Status.REDEEMED
        or SalesReceipt.objects.filter(prescription=prescription).exists()
    ):
        raise SaleBlocked("Рецепт уже використано для оформленого продажу.")
    if owner and owner != reservation and owner.status_at(now) in Reservation.HOLDING_STATUSES:
        raise SaleBlocked("Рецепт уже підтверджено для іншого чинного бронювання.")

    try:
        # The simulator's reservation_number field also accepts a direct-sale reference.
        verify_prescription(
            prescription_number=prescription_number, redemption_code=redemption_code,
            reservation_number=reference, items=items,
        )
    except EHealthError as error:
        raise SaleBlocked(str(error)) from error
    if owner and owner != reservation:
        owner.prescription = None
        owner.save(update_fields=["prescription"])
    prescription, _ = ElectronicPrescription.objects.update_or_create(
        prescription_number=prescription_number,
        defaults={"status": ElectronicPrescription.Status.VERIFIED, "authorized_items": items},
    )
    return prescription


def _redeem_after_sale(receipt_id):
    receipt = SalesReceipt.objects.select_related("prescription", "reservation").get(pk=receipt_id)
    prescription = receipt.prescription
    if prescription.status != ElectronicPrescription.Status.VERIFIED:
        return
    reference = receipt.reservation.reservation_number if receipt.reservation_id else receipt.receipt_number
    try:
        redeem_prescription(
            prescription_number=prescription.prescription_number, reservation_number=reference,
            receipt_number=receipt.receipt_number,
        )
    except EHealthError:
        # A committed receipt with a verified prescription can be retried at the desk.
        return
    ElectronicPrescription.objects.filter(pk=prescription.pk, status=ElectronicPrescription.Status.VERIFIED).update(
        status=ElectronicPrescription.Status.REDEEMED,
    )


def schedule_redemption(receipt):
    if receipt.prescription_id:
        transaction.on_commit(partial(_redeem_after_sale, receipt.pk), robust=True)


def record_sale(*, number, branch_id, lines, sold_at, loyalty_card_number, reservation=None, prescription=None):
    """Persist a checked sale inside the transaction that allocated its stock."""
    card = None
    if loyalty_card_number:
        card = LoyaltyCard.objects.filter(card_number=loyalty_card_number).first()
        if card is None:
            raise SaleBlocked("Картку лояльності з цим номером не знайдено. Звір номер або очисти поле.")
    total = sum(line.quantity * line.unit_price for line in lines)
    points = int(total // LOYALTY_HRYVNIAS_PER_POINT) if card else 0
    receipt = SalesReceipt.objects.create(
        receipt_number=number, branch_id=branch_id, reservation=reservation, prescription=prescription,
        loyalty_card=card, loyalty_points_earned=points, sold_at=sold_at, total_amount=total,
    )
    operation_id = uuid.uuid4()
    for line in lines:
        stock = line.stock
        ReceiptLine.objects.create(receipt=receipt, stock=stock, quantity=line.quantity, unit_price=line.unit_price)
        quantities = {"physical_quantity": F("physical_quantity") - line.quantity}
        if reservation:
            quantities["reserved_quantity"] = F("reserved_quantity") - line.quantity
        BranchStock.objects.filter(pk=stock.pk).update(**quantities)
        StockMovement.objects.create(
            stock=stock, operation_id=operation_id, recorded_at=sold_at,
            quantity_change=-line.quantity, reason=StockMovement.Reason.SALE,
        )

    if reservation:
        reservation.status = Reservation.Status.COMPLETED
        reservation.save(update_fields=["status"])
    if points:
        LoyaltyCard.objects.filter(pk=card.pk).update(points_balance=F("points_balance") + points)
    schedule_redemption(receipt)
    return receipt
