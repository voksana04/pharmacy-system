import hmac
import json
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from django.conf import settings


DEMO_SUPPLIER_ID = "DEMO-SUPPLIER"
SUPPLIER_SIGNATURE_HEADER = "X-Supplier-Signature"


class SupplierDeliveryError(Exception):
    pass


def _post_json(url, body, headers=None):
    request_headers = {"Content-Type": "application/json", "Accept": "application/json", **(headers or {})}
    request = Request(url, data=body, headers=request_headers, method="POST")
    opener = build_opener(ProxyHandler({}))
    with opener.open(request, timeout=3) as response:
        return json.load(response)


def supplier_response_signature(body):
    return hmac.digest(settings.SUPPLIER_RESPONSE_KEY.encode("utf-8"), body, "sha256").hex()


def send_waybill(dispatch):
    dispatch_key = str(dispatch.dispatch_key)
    payload = {"dispatch_key": dispatch_key, "supplier_id": dispatch.supplier_id, "waybill": dispatch.waybill}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        acknowledgment = _post_json(settings.SUPPLIER_SIMULATOR_URL, body)
    except HTTPError as error:
        error.close()
        raise SupplierDeliveryError(f"Симулятор повернув HTTP {error.code}. Повтори передавання після перевірки.") from error
    except (OSError, HTTPException) as error:
        raise SupplierDeliveryError("Підтвердження від симулятора не надійшло. Перевір його запуск і повтори передавання.") from error
    except ValueError as error:
        raise SupplierDeliveryError("Симулятор повернув некоректне підтвердження. Повтори передавання після перевірки.") from error

    if not isinstance(acknowledgment, dict) or acknowledgment.get("dispatch_key") != dispatch_key or acknowledgment.get("received") is not True:
        raise SupplierDeliveryError("Симулятор не підтвердив отримання за ключем передачі.")


def send_supplier_response(url, *, dispatch_key, response, reason):
    body = json.dumps({
        "dispatch_key": dispatch_key, "supplier_id": DEMO_SUPPLIER_ID, "response": response, "reason": reason,
    }, ensure_ascii=False).encode("utf-8")
    try:
        recorded = _post_json(url, body, {SUPPLIER_SIGNATURE_HEADER: supplier_response_signature(body)})
    except HTTPError as error:
        error.close()
        raise SupplierDeliveryError(f"Аптечна система повернула HTTP {error.code}. Відповідь можна передати повторно.") from error
    except (OSError, HTTPException, ValueError) as error:
        raise SupplierDeliveryError("Аптечна система не підтвердила запис відповіді. Спробуй передати її повторно.") from error
    if not (
        isinstance(recorded, dict) and recorded.get("dispatch_key") == dispatch_key
        and recorded.get("response") in ("accepted", "refused") and isinstance(recorded.get("reason"), str)
        and isinstance(recorded.get("responded_at"), str)
    ):
        raise SupplierDeliveryError("Аптечна система повернула некоректне підтвердження відповіді.")
    return recorded
