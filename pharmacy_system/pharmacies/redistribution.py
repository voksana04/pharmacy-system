from collections import deque
from dataclasses import dataclass

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .availability import available_by_medicine_and_branch
from .models import BranchStock, Employee, Medicine, PharmacyBranch, StockTransfer, TransferLine
from .staff_access import require_staff_employee


class RedistributionForm(forms.Form):
    medicine = forms.ModelChoiceField(
        queryset=Medicine.objects.order_by("name", "strength", "code"), label="Препарат",
    )
    minimum = forms.IntegerField(label="Мінімальний запас на аптеку, упак.", min_value=1, initial=5)


@dataclass(frozen=True)
class BranchBalance:
    branch: PharmacyBranch
    available: int
    incoming: int
    minimum: int

    @property
    def deficit(self):
        return max(0, self.minimum - self.available - self.incoming)

    @property
    def surplus(self):
        return max(0, self.available - self.minimum)


@dataclass(frozen=True)
class TransferRecommendation:
    source: PharmacyBranch
    destination: PharmacyBranch
    quantity: int


@transaction.atomic
def branch_balances(medicine, minimum):
    now = timezone.now()
    stocks = BranchStock.objects.filter(batch__medicine=medicine)
    available = available_by_medicine_and_branch(stocks, now=now)
    incoming = dict(TransferLine.objects.filter(
        medicine=medicine, transfer__status=StockTransfer.Status.APPROVED,
        source_stock__batch__expiry_date__gte=timezone.localdate(now),
    ).values("transfer__destination_id").annotate(
        incoming_quantity=Sum("requested_quantity"),
    ).values_list("transfer__destination_id", "incoming_quantity"))

    return [
        BranchBalance(branch, available[medicine.pk, branch.pk], incoming.get(branch.pk, 0), minimum)
        for branch in PharmacyBranch.objects.order_by("code")
    ]


def recommend_transfers(balances):
    recipients = deque(
        (row.branch, row.deficit) for row in sorted(balances, key=lambda row: -row.deficit) if row.deficit
    )
    recommendations = []
    for source in sorted(balances, key=lambda row: -row.surplus):
        surplus = source.surplus
        while surplus and recipients:
            destination, deficit = recipients.popleft()
            quantity = min(surplus, deficit)
            recommendations.append(TransferRecommendation(source.branch, destination, quantity))
            surplus -= quantity
            if quantity < deficit:
                recipients.appendleft((destination, deficit - quantity))
    return recommendations


@login_required(login_url="redistribution-login")
@require_safe
@never_cache
def redistribution(request):
    try:
        employee = require_staff_employee(request.user, Employee.Role.NETWORK_MANAGER)
    except PermissionDenied:
        return redirect("redistribution-login")
    form = RedistributionForm(request.GET or None)
    medicine = None
    balances, recommendations = [], []
    if form.is_valid():
        medicine = form.cleaned_data["medicine"]
        balances = branch_balances(medicine, form.cleaned_data["minimum"])
        recommendations = recommend_transfers(balances)
    return render(request, "pharmacies/redistribution.html", {
        "employee": employee, "form": form, "medicine": medicine,
        "balances": balances, "recommendations": recommendations,
    })
