from django.conf import settings
from django.core.management.base import BaseCommand

from pharmacies.ehealth_simulator import EHealthSimulator


class Command(BaseCommand):
    help = "Запустити локальний тестовий шлюз eHealth."

    def add_arguments(self, parser):
        parser.add_argument("--port", type=int, default=settings.EHEALTH_SIMULATOR_PORT)
        parser.add_argument("--database", default=settings.EHEALTH_SIMULATOR_DB)

    def handle(self, *args, **options):
        with EHealthSimulator(("127.0.0.1", options["port"]), options["database"]) as server:
            self.stdout.write(f"Тестовий eHealth — http://127.0.0.1:{server.server_port}/")
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
