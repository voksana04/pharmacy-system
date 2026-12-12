from decimal import Decimal

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import BigIntegerField, Count, F, FilteredRelation, Q, Sum
from django.db.models.functions import Cast, Round
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .models import Employee, PharmacyBranch
from .staff_access import require_staff_employee


class SalesReportForm(forms.Form):
    date_from = forms.DateField(
        label="Від", input_formats=["%Y-%m-%d"], widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    date_to = forms.DateField(
        label="До (включно)", input_formats=["%Y-%m-%d"], widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    branches = forms.ModelMultipleChoiceField(
        label="Аптеки", queryset=PharmacyBranch.objects.order_by("code"), widget=forms.CheckboxSelectMultiple,
        required=False, help_text="Якщо залишити вибір порожнім, звіт охопить усі аптеки.",
    )

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("date_from"), cleaned.get("date_to")
        if start and end and end < start:
            self.add_error("date_to", "Кінцева дата має бути не раніше за початкову.")
        return cleaned


def branch_sales(start, end, selected_branches):
    branches = selected_branches if selected_branches.exists() else PharmacyBranch.objects.order_by("code")
    # SQLite stores decimal amounts as numeric values. Sum integer kopiykas to preserve cents.
    receipt_kopiykas = Cast(Round(F("period_receipts__total_amount") * 100), BigIntegerField())
    return branches.annotate(
        period_receipts=FilteredRelation("receipts", condition=Q(receipts__sold_at__date__range=(start, end))),
        sale_count=Count("period_receipts"),
        revenue_kopiykas=Sum(receipt_kopiykas, default=0),
    )


@login_required(login_url="sales-report-login")
@require_safe
@never_cache
def sales_report(request):
    try:
        employee = require_staff_employee(request.user, Employee.Role.NETWORK_MANAGER)
    except PermissionDenied:
        return redirect("sales-report-login")

    today = timezone.localdate()
    defaults = {"date_from": today.replace(day=1).isoformat(), "date_to": today.isoformat()}
    form = SalesReportForm(request.GET or defaults)
    rows = []
    total_count = 0
    total_revenue = Decimal("0.00")
    if form.is_valid():
        for branch in branch_sales(form.cleaned_data["date_from"], form.cleaned_data["date_to"], form.cleaned_data["branches"]):
            revenue = Decimal(branch.revenue_kopiykas).scaleb(-2)
            rows.append({"branch": branch, "count": branch.sale_count, "revenue": revenue})
            total_count += branch.sale_count
            total_revenue += revenue
    return render(request, "pharmacies/sales_report.html", {
        "employee": employee, "form": form, "rows": rows, "total_count": total_count, "total_revenue": total_revenue,
    })
