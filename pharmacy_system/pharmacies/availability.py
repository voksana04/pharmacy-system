from collections import defaultdict

from django.db.models import Q, Sum
from django.utils import timezone

from .models import BranchStock, Reservation


def allocate_available_stock(*, branch_id, medicine_id, quantity, day):
    stocks = (
        BranchStock.objects.filter(branch_id=branch_id, batch__medicine_id=medicine_id, batch__expiry_date__gte=day)
        .select_related("batch")
        .order_by("batch__expiry_date", "batch_id")
    )
    allocation = []
    remaining = quantity
    for stock in stocks:
        take = min(remaining, stock.available_quantity(day))
        if take:
            allocation.append((stock, take))
            remaining -= take
            if remaining == 0:
                break
    return allocation, remaining


def available_by_medicine_and_branch(stocks, *, now=None):
    now = now or timezone.now()
    day = timezone.localdate(now)
    # A timed-out reservation can still be included in the stored counter.
    stocks = stocks.select_related("batch").annotate(
        expired_reserved=Sum(
            "reservation_lines__quantity",
            filter=Q(
                reservation_lines__reservation__status__in=Reservation.HOLDING_STATUSES,
                reservation_lines__reservation__expires_at__lte=now,
            ),
            default=0,
        )
    )
    availability = defaultdict(int)
    for stock in stocks:
        availability[stock.batch.medicine_id, stock.branch_id] += stock.available_quantity(
            day, expired_reserved_quantity=stock.expired_reserved
        )
    return availability
