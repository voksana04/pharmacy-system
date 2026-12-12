from django.conf import settings
from django.core.management.base import BaseCommand

from pharmacies.online_platform import OnlinePlatformSimulator


class Command(BaseCommand):
    help = "Запустити локальний симулятор платформи онлайн-замовлень."

    def add_arguments(self, parser):
        parser.add_argument("--port", type=int, default=settings.ONLINE_PLATFORM_PORT)
        parser.add_argument("--order-url", default=settings.ONLINE_ORDER_API_URL)

    def handle(self, *args, **options):
        with OnlinePlatformSimulator(("127.0.0.1", options["port"]), order_url=options["order_url"]) as server:
            self.stdout.write(f"Тестова платформа онлайн-замовлень — http://127.0.0.1:{server.server_port}/")
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
