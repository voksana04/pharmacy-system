from django.conf import settings
from django.core.management.base import BaseCommand

from pharmacies.supplier_simulator import SupplierSimulator


class Command(BaseCommand):
    help = "Запустити локальний API тестового постачальника."

    def add_arguments(self, parser):
        parser.add_argument("--port", type=int, default=settings.SUPPLIER_SIMULATOR_PORT)
        parser.add_argument("--database", default=settings.SUPPLIER_SIMULATOR_DB)
        parser.add_argument("--response-url", default=settings.SUPPLIER_RESPONSE_URL)

    def handle(self, *args, **options):
        with SupplierSimulator(("127.0.0.1", options["port"]), options["database"], response_url=options["response_url"]) as server:
            self.stdout.write(f"Симулятор постачальника — http://127.0.0.1:{server.server_port}/")
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
