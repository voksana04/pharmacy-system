import json
import secrets
import sqlite3
import uuid
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from django.template.loader import render_to_string

from .supplier_gateway import DEMO_SUPPLIER_ID, SupplierDeliveryError, send_supplier_response


class SupplierSimulator(ThreadingHTTPServer):
    def __init__(self, address, database, *, response_url=None):
        self.database = database
        self.response_url = response_url
        self.form_token = secrets.token_urlsafe(24)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("CREATE TABLE IF NOT EXISTS deliveries (dispatch_key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS supplier_responses (
                    dispatch_key TEXT PRIMARY KEY REFERENCES deliveries(dispatch_key),
                    response TEXT NOT NULL, reason TEXT NOT NULL, reported_at TEXT
                )
            """)
        super().__init__(address, SupplierHandler)

    def receive_waybill(self, key, waybill):
        stored = json.dumps(waybill, ensure_ascii=False, sort_keys=True)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "INSERT INTO deliveries (dispatch_key, payload) VALUES (?, ?) ON CONFLICT(dispatch_key) DO NOTHING",
                (key, stored),
            )
            original = connection.execute("SELECT payload FROM deliveries WHERE dispatch_key = ?", (key,)).fetchone()[0]
        return original == stored

    def incoming_orders(self):
        with closing(sqlite3.connect(self.database)) as connection:
            rows = connection.execute("""
                SELECT d.dispatch_key, d.payload, r.response, r.reason, r.reported_at
                FROM deliveries d LEFT JOIN supplier_responses r USING (dispatch_key)
                ORDER BY d.rowid DESC
            """).fetchall()
        return [
            {"key": key, "waybill": json.loads(payload), "response": response, "reason": reason, "reported": reported}
            for key, payload, response, reason, reported in rows
        ]

    def report_response(self, key, response, reason):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            if connection.execute("SELECT 1 FROM deliveries WHERE dispatch_key = ?", (key,)).fetchone() is None:
                raise ValueError("Накладну за цим ключем не знайдено.")
            stored = connection.execute(
                "SELECT response, reason, reported_at FROM supplier_responses WHERE dispatch_key = ?", (key,),
            ).fetchone()
            if stored is None:
                if response not in ("accepted", "refused"):
                    raise ValueError("Обери прийняття або відмову.")
                if response == "refused" and not reason:
                    raise ValueError("Для відмови вкажи причину.")
                connection.execute(
                    "INSERT INTO supplier_responses (dispatch_key, response, reason) VALUES (?, ?, ?) ON CONFLICT(dispatch_key) DO NOTHING",
                    (key, response, reason),
                )
                stored = connection.execute(
                    "SELECT response, reason, reported_at FROM supplier_responses WHERE dispatch_key = ?", (key,),
                ).fetchone()

        saved_response, saved_reason, reported_at = stored
        if reported_at:
            return
        if not self.response_url:
            raise SupplierDeliveryError("Адресу для відповідей аптечної системи не задано.")
        recorded = send_supplier_response(self.response_url, dispatch_key=key, response=saved_response, reason=saved_reason)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "UPDATE supplier_responses SET response = ?, reason = ?, reported_at = ? WHERE dispatch_key = ? AND reported_at IS NULL",
                (recorded["response"], recorded["reason"], recorded["responded_at"], key),
            )


class SupplierHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            return self._orders_page()
        if self.path == "/health/":
            return self._json(HTTPStatus.OK, {"simulator": DEMO_SUPPLIER_ID})
        self._json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})

    def do_POST(self):
        if self.path == "/responses/":
            return self._submit_response()
        if self.path != "/api/dispatches/":
            return self._json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})
        if self.headers.get_content_type() != "application/json":
            return self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Send application/json"})

        try:
            key, waybill = self._read_waybill()
        except (KeyError, TypeError, ValueError) as error:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
        if not self.server.receive_waybill(key, waybill):
            return self._json(HTTPStatus.CONFLICT, {"error": "Dispatch key already identifies a different waybill"})
        self._json(HTTPStatus.OK, {"dispatch_key": key, "received": True})

    def _read_body(self):
        length = int(self.headers["Content-Length"])
        if not 0 < length <= 1_048_576:
            raise ValueError("Invalid request size")
        return self.rfile.read(length)

    def _read_waybill(self):
        payload = json.loads(self._read_body())
        if not isinstance(payload["dispatch_key"], str):
            raise ValueError("Invalid dispatch key")
        key = str(uuid.UUID(payload["dispatch_key"]))
        waybill = payload["waybill"]
        if payload["supplier_id"] != DEMO_SUPPLIER_ID:
            raise ValueError("Unknown supplier")
        if not (
            isinstance(waybill["order_number"], str) and waybill["order_number"]
            and type(waybill["version_number"]) is int and waybill["version_number"] > 0
            and isinstance(waybill["lines"], list) and waybill["lines"]
        ):
            raise ValueError("Invalid waybill")
        for line in waybill["lines"]:
            if not (isinstance(line["medicine_code"], str) and type(line["quantity"]) is int and line["quantity"] > 0):
                raise ValueError("Invalid waybill position")
        return key, waybill

    def _submit_response(self):
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            return self._orders_page(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Відкрий форму замовлення в симуляторі.")
        try:
            fields = parse_qs(self._read_body().decode("utf-8"), keep_blank_values=True, max_num_fields=4)
            token, = fields["form_token"]
            if not secrets.compare_digest(token.encode(), self.server.form_token.encode()):
                return self._orders_page(HTTPStatus.FORBIDDEN, "Онови сторінку перед збереженням відповіді.")
            key = str(uuid.UUID(fields["dispatch_key"][0]))
            response = fields.get("response", [""])[0]
            reason = fields.get("reason", [""])[0].strip()
            self.server.report_response(key, response, reason)
        except (KeyError, TypeError, ValueError) as error:
            return self._orders_page(HTTPStatus.BAD_REQUEST, str(error))
        except SupplierDeliveryError as error:
            return self._orders_page(HTTPStatus.BAD_GATEWAY, str(error))
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", f"/#delivery-{key}")
        self.end_headers()

    def _orders_page(self, status=HTTPStatus.OK, error=None):
        html = render_to_string("pharmacies/supplier_simulator.html", {
            "orders": self.server.incoming_orders(), "form_token": self.server.form_token, "error": error,
        })
        self._send(status, html.encode("utf-8"), "text/html; charset=utf-8")

    def _json(self, status, payload):
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _send(self, status, data, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
