import hmac
import json
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import ProxyHandler, Request, build_opener

from django.conf import settings


SIGNATURE_HEADER = "X-EHealth-Signature"


class EHealthError(Exception):
    pass


def ehealth_signature(body):
    return hmac.digest(settings.EHEALTH_KEY.encode("utf-8"), body, "sha256").hex()


def _request_ehealth(endpoint, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(
        urljoin(settings.EHEALTH_URL, endpoint), data=body, method="POST",
        headers={"Content-Type": "application/json", SIGNATURE_HEADER: ehealth_signature(body)},
    )
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=2) as response:
            result = json.load(response)
    except HTTPError as error:
        with error:
            if error.code in (409, 422):
                try:
                    payload_error = json.load(error)
                except ValueError:
                    payload_error = {}
                if isinstance(payload_error, dict) and isinstance(payload_error.get("error"), str):
                    raise EHealthError(payload_error["error"]) from error
        raise EHealthError("Тестовий eHealth відхилив запит.") from error
    except (OSError, HTTPException, ValueError) as error:
        raise EHealthError("Тестовий eHealth недоступний. Спробуйте повторити запит.") from error
    if not isinstance(result, dict):
        raise EHealthError("Тестовий eHealth повернув некоректну відповідь.")
    return result


def verify_prescription(*, prescription_number, redemption_code, reservation_number, items):
    result = _request_ehealth("api/prescriptions/verify/", {
        "prescription_number": prescription_number, "redemption_code": redemption_code,
        "reservation_number": reservation_number, "items": items,
    })
    if (
        result.get("status") != "verified" or result.get("prescription_number") != prescription_number
        or result.get("reservation_number") != reservation_number
    ):
        raise EHealthError("Тестовий eHealth не підтвердив рецепт для цього бронювання.")


def redeem_prescription(*, prescription_number, reservation_number, receipt_number):
    result = _request_ehealth("api/prescriptions/redeem/", {
        "prescription_number": prescription_number, "reservation_number": reservation_number, "receipt_number": receipt_number,
    })
    if (
        result.get("status") != "redeemed" or result.get("prescription_number") != prescription_number
        or result.get("receipt_number") != receipt_number
    ):
        raise EHealthError("Тестовий eHealth не підтвердив погашення за цим чеком.")
