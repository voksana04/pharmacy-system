from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from .models import Employee, Medicine
from .staff_access import require_staff_employee


class MedicinePriceForm(forms.Form):
    price = Medicine._meta.get_field("current_price").formfield(
        label="Нова ціна за упаковку, грн", min_value=0, localize=True,
        widget=forms.TextInput(attrs={"inputmode": "decimal"}), help_text="До двох знаків після коми.",
    )
    previous_price = Medicine._meta.get_field("current_price").formfield(widget=forms.HiddenInput)


@login_required(login_url="price-login")
@require_safe
@never_cache
def price_list(request):
    try:
        employee = require_staff_employee(request.user, Employee.Role.NETWORK_MANAGER)
    except PermissionDenied:
        return redirect("price-login")
    return render(request, "pharmacies/price_list.html", {
        "employee": employee, "medicines": Medicine.objects.order_by("name", "strength", "code"),
    })


@login_required(login_url="price-login")
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def price_detail(request, medicine_id):
    require_staff_employee(request.user, Employee.Role.NETWORK_MANAGER)
    medicine = get_object_or_404(Medicine, pk=medicine_id)
    status = 200
    conflict = False
    if request.method == "POST":
        form = MedicinePriceForm(request.POST)
        if form.is_valid():
            price = form.cleaned_data["price"]
            updated = Medicine.objects.filter(
                pk=medicine.pk, current_price=form.cleaned_data["previous_price"],
            ).update(current_price=price)
            if not updated:
                medicine.refresh_from_db(fields=["current_price"])
            if updated or medicine.current_price == price:
                request.session["price_update"] = [medicine.pk, f"{price:.2f}"]
                return redirect("price-detail", medicine_id=medicine.pk)
            conflict = True
            status = 409
            form = MedicinePriceForm(initial={"previous_price": medicine.current_price, "price": price})
        else:
            status = 400
    else:
        form = MedicinePriceForm(initial={"previous_price": medicine.current_price})

    saved = False
    if request.method == "GET":
        update = request.session.get("price_update")
        if update and update[0] == medicine.pk:
            request.session.pop("price_update")
            saved = str(medicine.current_price) == update[1]

    return render(request, "pharmacies/price_detail.html", {
        "medicine": medicine, "form": form, "saved": saved, "conflict": conflict,
    }, status=status)
