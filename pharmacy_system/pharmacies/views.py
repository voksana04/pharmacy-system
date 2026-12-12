import secrets

from django import forms
from django.core import signing
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .availability import available_by_medicine_and_branch
from .models import BranchStock, Medicine, PharmacyBranch, Reservation
from .reservations import InsufficientStock, cancel_reservation, reserve_medicine
from .search import find_medicines


RESERVATION_TICKET_SALT = "pharmacies.reservation"


class ReservationForm(forms.Form):
    quantity = forms.IntegerField(label="Кількість упаковок", min_value=1, initial=1)
    ticket = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, *args, selection, **kwargs):
        super().__init__(*args, **kwargs)
        self.selection = selection

    def clean_ticket(self):
        ticket = self.cleaned_data["ticket"]
        try:
            number, medicine_id, branch_id = signing.loads(ticket, salt=RESERVATION_TICKET_SALT)
        except signing.BadSignature as error:
            raise forms.ValidationError("Відкрий форму бронювання з результатів пошуку й спробуй знову.") from error
        if (medicine_id, branch_id) != self.selection:
            raise forms.ValidationError("Аптека або препарат змінилися. Відкрий форму з результатів пошуку.")
        self.reservation_number = number
        return ticket


@require_safe
def medicine_search(request):
    query = request.GET.get("q", "").strip()
    results = find_medicines(query) if query else []
    return render(request, "pharmacies/search.html", {"query": query, "results": results})


def branch_directory(request):
    branches = list(PharmacyBranch.objects.order_by("code").values("code", "name", "address"))
    return JsonResponse({"branches": branches}, json_dumps_params={"ensure_ascii": False})


@require_http_methods(["GET", "HEAD", "POST"])
def reservation_create(request, medicine_id, branch_id):
    medicine = get_object_or_404(Medicine, pk=medicine_id)
    branch = get_object_or_404(PharmacyBranch, pk=branch_id)
    selection = (medicine_id, branch_id)
    if request.method == "POST":
        form = ReservationForm(request.POST, selection=selection)
        if form.is_valid():
            try:
                reserve_medicine(
                    number=form.reservation_number, medicine_id=medicine_id, branch_id=branch_id,
                    quantity=form.cleaned_data["quantity"],
                )
            except InsufficientStock as error:
                form.add_error("quantity", str(error))
            else:
                return redirect("reservation-detail", ticket=form.cleaned_data["ticket"])
    else:
        number = f"BR-{secrets.token_hex(8).upper()}"
        ticket = signing.dumps((number, *selection), salt=RESERVATION_TICKET_SALT)
        form = ReservationForm(initial={"ticket": ticket}, selection=selection)

    stocks = BranchStock.objects.filter(branch=branch, batch__medicine=medicine)
    available = available_by_medicine_and_branch(stocks)[medicine_id, branch_id]
    return render(request, "pharmacies/reservation_form.html", {
        "form": form, "medicine": medicine, "branch": branch, "available": available,
    })


def _reservation_for_ticket(ticket):
    try:
        number, _, branch_id = signing.loads(ticket, salt=RESERVATION_TICKET_SALT)
    except signing.BadSignature as error:
        raise Http404 from error
    return get_object_or_404(Reservation.objects.select_related("branch"), reservation_number=number, branch_id=branch_id)


@require_safe
def reservation_detail(request, ticket):
    reservation = _reservation_for_ticket(ticket)
    status = reservation.status_at(timezone.now())
    lines = list(reservation.lines.select_related("stock__batch__medicine").order_by("pk"))
    first_line = lines[0] if lines else None
    return render(request, "pharmacies/reservation_detail.html", {
        "reservation": reservation,
        "ticket": ticket,
        "status": status,
        "can_cancel": status in Reservation.HOLDING_STATUSES,
        "medicine": first_line.stock.batch.medicine if first_line else None,
        "quantity": sum(line.quantity for line in lines),
    })


@require_POST
def reservation_cancel(request, ticket):
    reservation = _reservation_for_ticket(ticket)
    cancel_reservation(reservation.pk)
    return redirect("reservation-detail", ticket=ticket)
