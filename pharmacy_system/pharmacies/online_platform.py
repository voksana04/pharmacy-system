import json
import secrets
from http import HTTPStatus
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urljoin
from urllib.request import ProxyHandler, Request, build_opener

from django import forms
from django.template.loader import render_to_string
from django.utils.dateparse import parse_datetime

from .management.commands.seed_demo import BRANCHES, CENTER
from .online_orders import ORDER_SIGNATURE_HEADER, order_signature


class PlatformOrderForm(forms.Form):
    external_order_number = forms.CharField(label="Зовнішній номер замовлення", max_length=100)
    branch_code = forms.ChoiceField(label="Аптека", choices=[(code, label) for code, label, _ in BRANCHES])
    items = forms.CharField(
        label="Позиції замовлення", widget=forms.Textarea(attrs={"rows": 3}),
        help_text="По одному препарату на рядок у форматі код,кількість. Наприклад, PAR-500,3.",
    )

    def clean_items(self):
        items = []
        for line in self.cleaned_data["items"].splitlines():
            if not line.strip():
                continue
            code, separator, quantity = line.partition(",")
            try:
                units = int(quantity)
            except ValueError as error:
                raise forms.ValidationError("Вкажіть код і цілу кількість через кому в кожному рядку.") from error
            if not separator or not code.strip():
                raise forms.ValidationError("Вкажіть код препарату перед комою.")
            items.append({"medicine_code": code.strip(), "quantity": units})
        return items


def send_online_order(url, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=body, headers={
        "Content-Type": "application/json", ORDER_SIGNATURE_HEADER: order_signature(body),
    }, method="POST")
    try:
        response = build_opener(ProxyHandler({})).open(request, timeout=3)
    except HTTPError as error:
        response = error
    with response:
        data = json.load(response)
        if not isinstance(data, dict):
            raise ValueError("Expected an order response object.")
        if response.status in (HTTPStatus.OK, HTTPStatus.CREATED):
            if (
                data.get("external_order_number") != payload["external_order_number"]
                or data.get("branch_code") != payload["branch_code"]
                or not all(isinstance(data.get(field), str) and data[field] for field in (
                    "reservation_number", "branch_name", "status_label", "expires_at",
                ))
                or parse_datetime(data["expires_at"]) is None
            ):
                raise ValueError("Order acknowledgment does not match the request.")
        elif not isinstance(data.get("error"), str):
            raise ValueError("Expected an order error message.")
        return response.status, data


class OnlinePlatformSimulator(ThreadingHTTPServer):
    def __init__(self, address, *, order_url):
        self.order_url = order_url
        self.form_token = secrets.token_urlsafe(24)
        super().__init__(address, OnlinePlatformHandler)


class OnlinePlatformHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/":
            return self.send_error(HTTPStatus.NOT_FOUND)
        form = PlatformOrderForm(initial={
            "external_order_number": f"WEB-{secrets.token_hex(6).upper()}", "branch_code": CENTER, "items": "PAR-500,3",
        })
        self._page(form)

    def do_POST(self):
        if self.path != "/":
            return self.send_error(HTTPStatus.NOT_FOUND)
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            return self.send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 1_048_576:
                raise ValueError
            fields = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True, max_num_fields=4)
            token, = fields.pop("form_token")
            form = PlatformOrderForm({key: values[0] for key, values in fields.items()})
        except (KeyError, TypeError, ValueError):
            return self.send_error(HTTPStatus.BAD_REQUEST)
        if not secrets.compare_digest(token.encode(), self.server.form_token.encode()):
            return self.send_error(HTTPStatus.FORBIDDEN)
        if not form.is_valid():
            return self._page(form, HTTPStatus.BAD_REQUEST)
        try:
            status, result = send_online_order(self.server.order_url, form.cleaned_data)
        except (OSError, HTTPException, ValueError):
            return self._page(form, HTTPStatus.BAD_GATEWAY, result={
                "error": "Аптечна система не підтвердила приймання. Спробуйте повторити з тим самим номером.",
            })
        self._page(form, status, result=result)

    def _page(self, form, status=HTTPStatus.OK, result=None):
        result = result or {}
        reservation_url = None
        if "reservation_number" in result:
            reservation_url = urljoin(self.server.order_url, "/pharmacist/") + "?" + urlencode({
                "number": result["reservation_number"],
            })
        html = render_to_string("pharmacies/online_platform.html", {
            "form": form, "form_token": self.server.form_token, "result": result,
            "created": status == HTTPStatus.CREATED, "expires_at": parse_datetime(result["expires_at"]) if "expires_at" in result else None,
            "reservation_url": reservation_url,
            "stylesheet": urljoin(self.server.order_url, "/static/pharmacies/search.css"),
        }).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(html)
