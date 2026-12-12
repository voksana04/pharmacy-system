import secrets
from collections import defaultdict
from datetime import datetime, time, timedelta

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from .availability import allocate_available_stock
from .models import BranchStock, ElectronicPrescription, Medicine, Reservation, ReservationLine
from .sales import SaleBlocked, SaleLine, authorize_prescription, record_sale, schedule_redemption


RESERVATION_DURATION = timedelta(hours=24)


class InsufficientStock(Exception):
    def __init__(self, available, *, medicine_code=None):
        self.available = available
        self.medicine_code = medicine_code
        super().__init__(f"У цій аптеці доступно {available} упак. Зміни кількість або обери іншу аптеку.")


class PickupBlocked(SaleBlocked):
    pass


@transaction.atomic
def reserve_medicine(*, number, medicine_id, branch_id, quantity):
    if quantity < 1:
        raise ValueError("Reservation quantity must be positive.")

    # The same submitted form always returns the reservation it created.
    existing = Reservation.objects.filter(reservation_number=number).first()
    if existing is not None:
        return existing

    return reserve_items(number=number, branch_id=branch_id, quantities={medicine_id: quantity})


@transaction.atomic
def reserve_items(*, number, branch_id, quantities, external_order_number=None):
    if not quantities or any(quantity < 1 for quantity in quantities.values()):
        raise ValueError("Reservation quantities must be positive.")

    now = timezone.now()
    expire_reservations(now=now, branch_id=branch_id)
    day = timezone.localdate(now)
    medicines = Medicine.objects.in_bulk(quantities)
    allocation = []
    for medicine_id, quantity in quantities.items():
        stocks, remaining = allocate_available_stock(
            branch_id=branch_id, medicine_id=medicine_id, quantity=quantity, day=day,
        )
        if remaining:
            medicine = medicines.get(medicine_id)
            raise InsufficientStock(quantity - remaining, medicine_code=medicine.code if medicine else None)
        allocation.extend(stocks)

    first_expiry = min(stock.batch.expiry_date for stock, _ in allocation)
    expires_at = now + RESERVATION_DURATION
    if first_expiry < timezone.localdate(expires_at):
        expires_at = datetime.combine(first_expiry + timedelta(days=1), time.min, timezone.get_current_timezone())
    reservation = Reservation.objects.create(
        reservation_number=number,
        branch_id=branch_id,
        expires_at=expires_at,
        external_order_number=external_order_number,
    )
    for stock, take in allocation:
        ReservationLine.objects.create(
            reservation=reservation, stock=stock, quantity=take,
            quoted_unit_price=medicines[stock.batch.medicine_id].current_price,
        )
        stock.reserved_quantity += take
        stock.save(update_fields=["reserved_quantity"])
    return reservation


def _close_reservation(reservation, status):
    for line in reservation.lines.all():
        BranchStock.objects.filter(pk=line.stock_id).update(reserved_quantity=F("reserved_quantity") - line.quantity)
    reservation.status = status
    reservation.save(update_fields=["status"])


@transaction.atomic
def expire_reservations(*, now=None, branch_id=None):
    due = Reservation.objects.filter(
        status__in=Reservation.HOLDING_STATUSES, expires_at__lte=now or timezone.now(),
    )
    if branch_id is not None:
        due = due.filter(branch_id=branch_id)
    reservations = list(due.prefetch_related("lines"))
    for reservation in reservations:
        _close_reservation(reservation, Reservation.Status.EXPIRED)
    return len(reservations)


@transaction.atomic
def cancel_reservation(reservation_id):
    reservation = Reservation.objects.get(pk=reservation_id)
    if reservation.status in Reservation.HOLDING_STATUSES:
        status = reservation.status_at(timezone.now())
        if status in Reservation.HOLDING_STATUSES:
            status = Reservation.Status.CANCELLED
        _close_reservation(reservation, status)


def _pickup_status(reservation, now):
    status = reservation.status_at(now)
    if status == Reservation.Status.EXPIRED and reservation.status in Reservation.HOLDING_STATUSES:
        _close_reservation(reservation, status)
    return status


def _checked_pickup_lines(reservation, now):
    lines = list(reservation.lines.select_related("stock__batch__medicine").order_by("pk"))
    if not lines:
        raise PickupBlocked("У бронюванні немає позицій. Звір записи перед видачею.")

    holds_by_stock = dict(
        ReservationLine.objects.filter(
            stock_id__in=[line.stock_id for line in lines], reservation__status__in=Reservation.HOLDING_STATUSES,
        ).values("stock_id").annotate(held=Sum("quantity")).values_list("stock_id", "held")
    )
    day = timezone.localdate(now)
    invalid = []
    for line in lines:
        stock = line.stock
        if (
            stock.branch_id != reservation.branch_id
            or not stock.batch.is_usable_on(day)
            or stock.reserved_quantity < holds_by_stock[line.stock_id]
        ):
            invalid.append(f"{stock.batch.medicine}, партія {stock.batch.batch_number}")
    if invalid:
        raise PickupBlocked("Потрібно звірити придатність партій або кількість у резерві. " + " · ".join(invalid))
    return lines


def prescription_items(lines):
    items = defaultdict(int)
    for line in lines:
        medicine = line.stock.batch.medicine
        if medicine.prescription_required:
            items[medicine.code] += line.quantity
    return dict(items)


def verified_prescription(reservation, items):
    prescription = reservation.prescription
    if (
        items and prescription and prescription.status == ElectronicPrescription.Status.VERIFIED
        and prescription.authorized_items == items
    ):
        return prescription
    return None


@transaction.atomic
def verify_pickup_prescription(*, number, branch_id, prescription_number, redemption_code):
    reservation = Reservation.objects.get(reservation_number=number, branch_id=branch_id)
    now = timezone.now()
    if reservation.status_at(now) != Reservation.Status.READY:
        raise PickupBlocked("Перевірка е-рецепта доступна для чинного бронювання, готового до видачі.")
    items = prescription_items(_checked_pickup_lines(reservation, now))
    if not items:
        raise PickupBlocked("Для цього бронювання е-рецепт не потрібен.")

    reservation.prescription = authorize_prescription(
        reference=number, items=items, prescription_number=prescription_number,
        redemption_code=redemption_code, now=now, reservation=reservation,
    )
    reservation.save(update_fields=["prescription"])


@transaction.atomic
def prepare_pickup(*, number, branch_id):
    reservation = Reservation.objects.get(reservation_number=number, branch_id=branch_id)
    now = timezone.now()
    if _pickup_status(reservation, now) == Reservation.Status.ACTIVE:
        _checked_pickup_lines(reservation, now)
        reservation.status = Reservation.Status.READY
        reservation.save(update_fields=["status"])


@transaction.atomic
def complete_pickup(*, number, branch_id, loyalty_card_number=""):
    reservation = Reservation.objects.select_related("prescription").get(reservation_number=number, branch_id=branch_id)
    now = timezone.now()
    status = _pickup_status(reservation, now)
    if status == Reservation.Status.COMPLETED:
        receipt = reservation.receipt
        schedule_redemption(receipt)
        return receipt
    if status == Reservation.Status.ACTIVE:
        raise PickupBlocked("Спочатку познач бронювання як готове до видачі.")
    if status != Reservation.Status.READY:
        return None

    lines = _checked_pickup_lines(reservation, now)
    items = prescription_items(lines)
    prescription = verified_prescription(reservation, items)
    if items and prescription is None:
        raise PickupBlocked("Підтвердь е-рецепт через тестовий eHealth перед видачею.")
    return record_sale(
        number=f"SALE-{secrets.token_hex(8).upper()}", branch_id=branch_id,
        lines=[SaleLine(line.stock, line.quantity, line.quoted_unit_price) for line in lines],
        sold_at=now, reservation=reservation, prescription=prescription, loyalty_card_number=loyalty_card_number,
    )
