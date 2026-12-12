import hmac
import json
import sqlite3
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .ehealth_gateway import SIGNATURE_HEADER, ehealth_signature


TEST_PRESCRIPTIONS = {
    "DEMO-RX-AMX-001": ("6428", "AMX-500", 2),
    "DEMO-RX-AMX-002": ("8642", "AMX-500", 2),
}


class PrescriptionConflict(Exception):
    pass


def _identifier(payload, name, max_length):
    value = payload.get(name)
    if not isinstance(value, str) or not 0 < len(value) <= max_length:
        raise ValueError("У запиті бракує коректного ідентифікатора.")
    return value


class EHealthSimulator(ThreadingHTTPServer):
    def __init__(self, address, database):
        self.database = database
        with closing(sqlite3.connect(self.database)) as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS verifications (
                    prescription_number TEXT NOT NULL,
                    reservation_number TEXT NOT NULL,
                    PRIMARY KEY (prescription_number, reservation_number)
                );
                CREATE TABLE IF NOT EXISTS redemptions (
                    prescription_number TEXT PRIMARY KEY,
                    reservation_number TEXT NOT NULL,
                    receipt_number TEXT NOT NULL UNIQUE
                );
            """)
        super().__init__(address, EHealthHandler)

    def verify(self, payload):
        number = _identifier(payload, "prescription_number", 40)
        reservation = _identifier(payload, "reservation_number", 32)
        fixture = TEST_PRESCRIPTIONS.get(number)
        if fixture is None:
            raise ValueError("Тестовий рецепт із цим номером не знайдено.")
        code, medicine, limit = fixture
        candidate = _identifier(payload, "redemption_code", 16)
        if not hmac.compare_digest(candidate.encode(), code.encode()):
            raise ValueError("Код погашення не збігається.")
        items = payload.get("items")
        if not (
            isinstance(items, dict) and items.keys() == {medicine}
            and type(items[medicine]) is int and 0 < items[medicine] <= limit
        ):
            raise ValueError("Рецепт не покриває рецептурні позиції або їх кількість.")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM redemptions WHERE prescription_number = ?", (number,)).fetchone():
                raise PrescriptionConflict("Рецепт уже погашено.")
            connection.execute("INSERT OR IGNORE INTO verifications VALUES (?, ?)", (number, reservation))
        return {"status": "verified", "prescription_number": number, "reservation_number": reservation}

    def redeem(self, payload):
        number = _identifier(payload, "prescription_number", 40)
        reservation = _identifier(payload, "reservation_number", 32)
        receipt = _identifier(payload, "receipt_number", 32)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            verified = connection.execute(
                "SELECT 1 FROM verifications WHERE prescription_number = ? AND reservation_number = ?",
                (number, reservation),
            ).fetchone()
            if not verified:
                raise PrescriptionConflict("Для цього бронювання рецепт не підтверджено.")
            connection.execute("INSERT OR IGNORE INTO redemptions VALUES (?, ?, ?)", (number, reservation, receipt))
            recorded = connection.execute(
                "SELECT reservation_number, receipt_number FROM redemptions WHERE prescription_number = ?", (number,),
            ).fetchone()
            if recorded != (reservation, receipt):
                raise PrescriptionConflict("Рецепт або чек уже пов’язано з іншим погашенням.")
        return {"status": "redeemed", "prescription_number": number, "receipt_number": receipt}


class EHealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/health/"):
            return self._json(HTTPStatus.OK, {"service": "demo-ehealth"})
        return self._json(HTTPStatus.NOT_FOUND, {"error": "Тестового маршруту не знайдено."})

    def do_POST(self):
        operation = {
            "/api/prescriptions/verify/": self.server.verify,
            "/api/prescriptions/redeem/": self.server.redeem,
        }.get(self.path)
        if operation is None:
            return self._json(HTTPStatus.NOT_FOUND, {"error": "Тестового маршруту не знайдено."})
        if self.headers.get_content_type() != "application/json":
            return self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Надішліть дані у форматі JSON."})
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 1_048_576:
                raise ValueError
            body = self.rfile.read(length)
            signature = self.headers.get(SIGNATURE_HEADER, "").encode()
            if not hmac.compare_digest(signature, ehealth_signature(body).encode()):
                return self._json(HTTPStatus.FORBIDDEN, {"error": "Некоректний підпис запиту."})
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "Некоректні дані запиту."})
        try:
            result = operation(payload)
        except PrescriptionConflict as error:
            return self._json(HTTPStatus.CONFLICT, {"error": str(error)})
        except ValueError as error:
            return self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(error)})
        return self._json(HTTPStatus.OK, result)

    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
