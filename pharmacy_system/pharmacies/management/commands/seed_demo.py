from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from pharmacies.models import (
    BranchStock,
    Employee,
    LoyaltyCard,
    Medicine,
    MedicineBatch,
    PharmacyBranch,
    Reservation,
    ReservationLine,
    StockMovement,
    StockTransfer,
    TransferLine,
)


CENTER = "LV-CENTER"
SYKHIV = "LV-SYKHIV"
DEMO_PASSWORD = "apteka-demo-2026"
DEMO_LOYALTY_CARD = "DEMO-LOYALTY-001"
DEMO_LOYALTY_START_POINTS = 20

BRANCHES = [
    (CENTER, "Аптека «Центр»", "Львів, вул. Навчальна, 10 (умовна адреса)"),
    (SYKHIV, "Аптека «Сихів»", "Львів, вул. Тестова, 25 (умовна адреса)"),
]
MEDICINES = [
    ("PAR-500", "Парацетамол", "таблетки", "500 мг", "48.50", False),
    ("IBU-200", "Ібупрофен", "таблетки", "200 мг", "79.90", False),
    ("CET-10", "Цетиризин", "таблетки", "10 мг", "93.00", False),
    ("AMX-500", "Амоксицилін", "капсули", "500 мг", "155.50", True),
]
BATCHES = [
    ("PAR-500", "PAR-A", 60),
    ("PAR-500", "PAR-B", 300),
    ("PAR-500", "PAR-OLD", -7),
    ("IBU-200", "IBU-A", 180),
    ("CET-10", "CET-A", 240),
    ("AMX-500", "AMX-A", 270),
]
STOCK = [
    (CENTER, "PAR-A", 6),
    (CENTER, "PAR-B", 4),
    (CENTER, "PAR-OLD", 2),
    (CENTER, "IBU-A", 8),
    (CENTER, "CET-A", 5),
    (SYKHIV, "PAR-A", 3),
    (SYKHIV, "IBU-A", 0),
    (SYKHIV, "CET-A", 1),
    (SYKHIV, "AMX-A", 4),
]
STAFF = [
    ("demo_center_pharmacist", "Фармацевт Центру", Employee.Role.PHARMACIST, CENTER),
    ("demo_sykhiv_pharmacist", "Фармацевт Сихова", Employee.Role.PHARMACIST, SYKHIV),
    ("demo_center_manager", "Завідувач Центру", Employee.Role.BRANCH_MANAGER, CENTER),
    ("demo_sykhiv_manager", "Завідувач Сихова", Employee.Role.BRANCH_MANAGER, SYKHIV),
    ("demo_network_manager", "Менеджер мережі", Employee.Role.NETWORK_MANAGER, None),
    ("demo_procurement_manager", "Менеджер із закупівель", Employee.Role.PROCUREMENT_MANAGER, None),
]


class Command(BaseCommand):
    help = "Додати навчальні дані двох львівських аптек. Наявні записи зберігаються."
    requires_migrations_checks = True

    @transaction.atomic
    def handle(self, *args, **options):
        branches = {}
        for code, name, address in BRANCHES:
            branches[code], _ = PharmacyBranch.objects.get_or_create(
                code=code, defaults={"name": name, "address": address}
            )

        medicines = {}
        for code, name, dosage_form, strength, price, prescription_required in MEDICINES:
            medicines[code], _ = Medicine.objects.get_or_create(
                code=code,
                defaults={
                    "name": name,
                    "dosage_form": dosage_form,
                    "strength": strength,
                    "current_price": Decimal(price),
                    "prescription_required": prescription_required,
                },
            )

        today = timezone.localdate()
        batches = {}
        for medicine_code, batch_number, days_to_expiry in BATCHES:
            batches[batch_number], _ = MedicineBatch.objects.get_or_create(
                medicine=medicines[medicine_code],
                batch_number=batch_number,
                defaults={"expiry_date": today + timedelta(days=days_to_expiry)},
            )

        stock_rows = self.seed_stock(branches, batches)
        self.seed_staff(branches)
        self.seed_reservation(stock_rows[CENTER, "IBU-A"])
        self.seed_transfer(stock_rows[CENTER, "CET-A"], stock_rows[SYKHIV, "CET-A"])
        LoyaltyCard.objects.get_or_create(
            card_number=DEMO_LOYALTY_CARD, defaults={"points_balance": DEMO_LOYALTY_START_POINTS},
        )

        self.stdout.write(self.style.SUCCESS("Навчальні дані для філій LV-CENTER та LV-SYKHIV готові."))

    def seed_stock(self, branches, batches):
        stock_rows = {}
        for branch_code, batch_number, quantity in STOCK:
            stock, created = BranchStock.objects.get_or_create(
                branch=branches[branch_code],
                batch=batches[batch_number],
                defaults={"physical_quantity": quantity},
            )
            stock_rows[branch_code, batch_number] = stock
            if created and quantity:
                StockMovement.objects.create(
                    stock=stock, quantity_change=quantity, reason=StockMovement.Reason.OPENING
                )
        return stock_rows

    def seed_staff(self, branches):
        user_model = get_user_model()
        for username, name, role, branch_code in STAFF:
            user, created = user_model.objects.get_or_create(username=username)
            if created:
                user.set_password(DEMO_PASSWORD)
                user.save(update_fields=["password"])
            Employee.objects.get_or_create(
                user=user, defaults={"name": name, "role": role, "branch": branches.get(branch_code)}
            )

    def seed_reservation(self, stock):
        reservation, created = Reservation.objects.get_or_create(
            reservation_number="DEMO-BRON-001",
            defaults={
                "branch": stock.branch,
                "status": Reservation.Status.READY,
                "expires_at": timezone.now() + timedelta(days=1),
            },
        )
        if created:
            quantity = 2
            if stock.available_quantity() < quantity:
                raise CommandError("Для тестового бронювання бракує придатного ібупрофену в аптеці «Центр».")
            ReservationLine.objects.create(
                reservation=reservation,
                stock=stock,
                quantity=quantity,
                quoted_unit_price=stock.batch.medicine.current_price,
            )
            stock.reserved_quantity += quantity
            stock.save(update_fields=["reserved_quantity"])

    def seed_transfer(self, source, destination):
        transfer, created = StockTransfer.objects.get_or_create(
            transfer_number="DEMO-TRANSFER-001",
            defaults={
                "source": source.branch,
                "destination": destination.branch,
                "status": StockTransfer.Status.APPROVED,
            },
        )
        if created:
            quantity = 2
            if source.available_quantity() < quantity:
                raise CommandError("Для тестового переміщення бракує придатного цетиризину в аптеці «Центр».")
            TransferLine.objects.create(
                transfer=transfer,
                medicine=source.batch.medicine,
                source_stock=source,
                destination_stock=destination,
                requested_quantity=quantity,
            )
            source.blocked_quantity += quantity
            source.save(update_fields=["blocked_quantity"])
