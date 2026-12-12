import hmac
import json
import secrets

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import Medicine, PharmacyBranch, Reservation
from .reservations import InsufficientStock, reserve_items


ORDER_SIGNATURE_HEADER = "X-Online-Order-Signature"
MAX_QUANTITY = 2_147_483_647


class InvalidOrder(ValueError):
    pass


class OrderConflict(ValueError):
    pass


def order_signature(body):
    return hmac.digest(settings.ONLINE_ORDER_KEY.encode("utf-8"), body, "sha256").hex()


def _text(value, limit, message):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit or "\x00" in value:
        raise InvalidOrder(message)
    return value.strip()


def _parse_order(payload):
    if not isinstance(payload, dict):
        raise InvalidOrder("Надішліть об’єкт замовлення.")
    number = _text(payload.get("external_order_number"), 100, "Вкажіть зовнішній номер замовлення до 100 символів.")
    branch_code = _text(payload.get("branch_code"), 24, "Вкажіть код аптеки.")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise InvalidOrder("Додайте хоча б одну позицію замовлення.")
    quantities = {}
    for item in items:
        if not isinstance(item, dict):
            raise InvalidOrder("Кожна позиція має містити код препарату й кількість.")
        code = _text(item.get("medicine_code"), 32, "Вкажіть код препарату в кожній позиції.")
        quantity = item.get("quantity")
        if type(quantity) is not int or not 0 < quantity <= MAX_QUANTITY:
            raise InvalidOrder(f"{code}: кількість має бути додатним цілим числом.")
        quantities[code] = quantities.get(code, 0) + quantity
        if quantities[code] > MAX_QUANTITY:
            raise InvalidOrder(f"{code}: сума кількостей перевищує допустиме значення.")
    return number, branch_code, quantities


@transaction.atomic
def register_online_order(number, branch_code, quantities):
    branch = PharmacyBranch.objects.filter(code=branch_code).first()
    if branch is None:
        raise InvalidOrder(f"Аптеку з кодом {branch_code} не знайдено.")
    medicines = Medicine.objects.in_bulk(quantities, field_name="code")
    missing = quantities.keys() - medicines.keys()
    if missing:
        raise InvalidOrder(f"Невідомі коди препаратів: {', '.join(sorted(missing))}.")

    existing = Reservation.objects.filter(external_order_number=number).select_related("branch").first()
    if existing:
        recorded = dict(existing.lines.values("stock__batch__medicine__code").annotate(
            quantity=Sum("quantity"),
        ).values_list("stock__batch__medicine__code", "quantity"))
        if existing.branch_id != branch.pk or quantities != recorded:
            raise OrderConflict("За цим зовнішнім номером уже зареєстровано замовлення з іншими даними.")
        return existing, False

    reservation = reserve_items(
        number=f"BR-{secrets.token_hex(8).upper()}", branch_id=branch.pk, external_order_number=number,
        quantities={medicines[code].pk: quantity for code, quantity in quantities.items()},
    )
    return reservation, True


@csrf_exempt
@require_POST
@never_cache
def online_order_api(request):
    if request.content_type != "application/json":
        return JsonResponse({"error": "Очікується замовлення у форматі JSON."}, status=415)
    body = request.body
    signature = request.headers.get(ORDER_SIGNATURE_HEADER, "").encode()
    if not hmac.compare_digest(signature, order_signature(body).encode("ascii")):
        return JsonResponse({"error": "Некоректний підпис тестової платформи."}, status=403)
    try:
        payload = json.loads(body)
    except ValueError:
        return JsonResponse({"error": "Некоректний JSON."}, status=400)

    try:
        reservation, created = register_online_order(*_parse_order(payload))
    except InvalidOrder as error:
        return JsonResponse({"error": str(error)}, status=400)
    except OrderConflict as error:
        return JsonResponse({"error": str(error)}, status=409)
    except InsufficientStock as error:
        return JsonResponse({
            "error": f"{error.medicine_code}: недостатньо упаковок у вибраній аптеці.",
            "medicine_code": error.medicine_code, "available": error.available,
        }, status=409)

    status = reservation.status_at(timezone.now())
    return JsonResponse({
        "external_order_number": reservation.external_order_number,
        "reservation_number": reservation.reservation_number,
        "branch_code": reservation.branch.code,
        "branch_name": reservation.branch.name,
        "expires_at": reservation.expires_at.isoformat(),
        "status": status.value,
        "status_label": status.label,
    }, status=201 if created else 200)
