import hmac
import json

from django import forms
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import ConsolidatedOrder, ReplenishmentRequest, SupplierDispatch
from .procurement import ProcurementBlocked, latest_version, source_request_ids
from .supplier_gateway import SUPPLIER_SIGNATURE_HEADER, supplier_response_signature


class SupplierResponseForm(forms.Form):
    dispatch_key = forms.UUIDField()
    supplier_id = forms.CharField(max_length=64)
    response = forms.ChoiceField(choices=SupplierDispatch.Response.choices)
    reason = forms.CharField(required=False)


@transaction.atomic
def record_supplier_response(*, dispatch_key, supplier_id, response, reason):
    dispatch = SupplierDispatch.objects.select_related("version__order").get(dispatch_key=dispatch_key, supplier_id=supplier_id)
    if dispatch.supplier_response:
        return dispatch

    order = dispatch.version.order
    if (
        dispatch.dispatch_status != SupplierDispatch.Status.DELIVERED
        or order.status != ConsolidatedOrder.Status.SENT
        or latest_version(order) != dispatch.version
    ):
        raise ProcurementBlocked("Відповідь очікується для поточної переданої версії замовлення.")
    reason = reason.strip()
    if response == SupplierDispatch.Response.REFUSED and not reason:
        raise ValueError("Для відмови вкажи причину.")
    statuses = {
        SupplierDispatch.Response.ACCEPTED: ConsolidatedOrder.Status.ACCEPTED,
        SupplierDispatch.Response.REFUSED: ConsolidatedOrder.Status.REFUSED,
    }
    if response not in statuses:
        raise ValueError("Обери прийняття або відмову.")

    now = timezone.now()
    dispatch.supplier_response = response
    dispatch.response_note = reason
    dispatch.responded_at = now
    dispatch.save(update_fields=["supplier_response", "response_note", "responded_at", "updated_at"])
    order.status = statuses[response]
    order.save(update_fields=["status"])
    if response == SupplierDispatch.Response.ACCEPTED:
        ReplenishmentRequest.objects.filter(
            pk__in=source_request_ids(dispatch.version), status=ReplenishmentRequest.Status.IN_PROCUREMENT,
        ).update(status=ReplenishmentRequest.Status.ACCEPTED, updated_at=now)
    return dispatch


@csrf_exempt
@require_POST
def supplier_response_api(request):
    signature = request.headers.get(SUPPLIER_SIGNATURE_HEADER, "").encode()
    if not hmac.compare_digest(signature, supplier_response_signature(request.body).encode("ascii")):
        return JsonResponse({"error": "Некоректний підпис постачальника."}, status=403)
    if request.content_type != "application/json":
        return JsonResponse({"error": "Очікується відповідь у форматі JSON."}, status=415)
    try:
        payload = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Некоректні дані відповіді."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": "Некоректні дані відповіді."}, status=400)
    form = SupplierResponseForm(payload)
    if not form.is_valid():
        return JsonResponse({"error": "Некоректні дані відповіді.", "fields": form.errors.get_json_data()}, status=400)

    try:
        dispatch = record_supplier_response(**form.cleaned_data)
    except SupplierDispatch.DoesNotExist:
        return JsonResponse({"error": "Передавання за цим ключем не знайдено."}, status=404)
    except ProcurementBlocked as error:
        return JsonResponse({"error": str(error)}, status=409)
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    return JsonResponse({
        "dispatch_key": str(dispatch.dispatch_key),
        "response": dispatch.supplier_response,
        "reason": dispatch.response_note,
        "responded_at": dispatch.responded_at.isoformat(),
    })
