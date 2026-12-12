from django.core.management.base import BaseCommand

from pharmacies.reservations import expire_reservations


class Command(BaseCommand):
    help = "Закрити прострочені бронювання й вивільнити їхній запас."

    def handle(self, *args, **options):
        count = expire_reservations()
        self.stdout.write(f"Закрито прострочених бронювань — {count}.")
