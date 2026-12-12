import uuid

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone


class PharmacyBranch(models.Model):
    code = models.CharField(max_length=24, unique=True)
    name = models.CharField(max_length=150)
    address = models.CharField(max_length=240)

    def __str__(self):
        return self.name


class Employee(models.Model):
    class Role(models.TextChoices):
        PHARMACIST = "pharmacist", "Фармацевт"
        BRANCH_MANAGER = "branch_manager", "Завідувач аптеки"
        NETWORK_MANAGER = "network_manager", "Менеджер мережі"
        PROCUREMENT_MANAGER = "procurement_manager", "Менеджер із закупівель"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    branch = models.ForeignKey(PharmacyBranch, on_delete=models.PROTECT, blank=True, null=True)
    name = models.CharField(max_length=150)
    role = models.CharField(max_length=24, choices=Role.choices)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(role__in=["pharmacist", "branch_manager"], branch__isnull=False)
                    | Q(role__in=["network_manager", "procurement_manager"], branch__isnull=True)
                ),
                name="employee_branch_matches_role",
            )
        ]

    def __str__(self):
        return self.name


class Medicine(models.Model):
    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=150, db_index=True)
    dosage_form = models.CharField(max_length=80)
    strength = models.CharField(max_length=80)
    current_price = models.DecimalField(max_digits=10, decimal_places=2)
    prescription_required = models.BooleanField(default=False)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(current_price__gte=0), name="medicine_price_nonnegative")]

    def __str__(self):
        return f"{self.name} {self.strength}"


class MedicineBatch(models.Model):
    medicine = models.ForeignKey(Medicine, on_delete=models.PROTECT, related_name="batches")
    batch_number = models.CharField(max_length=32)
    expiry_date = models.DateField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["medicine", "batch_number"], name="unique_batch_per_medicine")
        ]

    def is_usable_on(self, day):
        return self.expiry_date >= day


class BranchStock(models.Model):
    branch = models.ForeignKey(PharmacyBranch, on_delete=models.PROTECT, related_name="stock_rows")
    batch = models.ForeignKey(MedicineBatch, on_delete=models.PROTECT, related_name="stock_rows")
    physical_quantity = models.PositiveIntegerField(default=0)
    reserved_quantity = models.PositiveIntegerField(default=0)
    blocked_quantity = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["branch", "batch"], name="unique_stock_per_branch_batch"),
            models.CheckConstraint(
                condition=Q(physical_quantity__gte=F("reserved_quantity") + F("blocked_quantity")),
                name="stock_holds_within_physical_quantity",
            ),
        ]

    def available_quantity(self, day=None, *, expired_reserved_quantity=0):
        if not self.batch.is_usable_on(day or timezone.localdate()):
            return 0
        active_reserved = max(0, self.reserved_quantity - expired_reserved_quantity)
        return self.physical_quantity - active_reserved - self.blocked_quantity


class StockMovement(models.Model):
    class Reason(models.TextChoices):
        OPENING = "opening", "Початковий залишок"
        SALE = "sale", "Продаж"
        TRANSFER_OUT = "transfer_out", "Передача до іншої філії"
        TRANSFER_IN = "transfer_in", "Надходження з іншої філії"
        SUPPLIER_IN = "supplier_in", "Надходження від постачальника"

    stock = models.ForeignKey(BranchStock, on_delete=models.PROTECT, related_name="movements")
    operation_id = models.UUIDField(default=uuid.uuid4, editable=False, db_index=True)
    recorded_at = models.DateTimeField(default=timezone.now)
    quantity_change = models.IntegerField()
    reason = models.CharField(max_length=16, choices=Reason.choices)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(reason__in=["opening", "transfer_in", "supplier_in"], quantity_change__gt=0)
                    | Q(reason__in=["sale", "transfer_out"], quantity_change__lt=0)
                ),
                name="stock_movement_sign_matches_reason",
            )
        ]


class StockTransfer(models.Model):
    class Status(models.TextChoices):
        REQUESTED = "requested", "Очікує рішення"
        APPROVED = "approved", "Погоджено"
        REJECTED = "rejected", "Відхилено"
        RECEIVED = "received", "Отримано"

    transfer_number = models.CharField(max_length=32, unique=True)
    source = models.ForeignKey(PharmacyBranch, on_delete=models.PROTECT, related_name="outgoing_transfers")
    destination = models.ForeignKey(PharmacyBranch, on_delete=models.PROTECT, related_name="incoming_transfers")
    created_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.REQUESTED)
    receipt_operation_id = models.UUIDField(null=True, unique=True, editable=False)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(source=F("destination")), name="transfer_between_different_branches")
        ]


class TransferLine(models.Model):
    transfer = models.ForeignKey(StockTransfer, on_delete=models.CASCADE, related_name="lines")
    medicine = models.ForeignKey(Medicine, on_delete=models.PROTECT)
    source_stock = models.ForeignKey(
        BranchStock, on_delete=models.PROTECT, related_name="transfer_lines_out", null=True, blank=True
    )
    destination_stock = models.ForeignKey(
        BranchStock, on_delete=models.PROTECT, related_name="transfer_lines_in", null=True, blank=True
    )
    requested_quantity = models.PositiveIntegerField()
    received_quantity = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(source_stock__isnull=True, destination_stock__isnull=True, received_quantity=0)
                    | Q(source_stock__isnull=False, destination_stock__isnull=False)
                ),
                name="transfer_line_stock_pair",
            ),
            models.CheckConstraint(
                condition=Q(requested_quantity__gt=0, received_quantity__lte=F("requested_quantity")),
                name="transfer_line_valid_quantities",
            ),
        ]

    def clean(self):
        if not (self.transfer_id and self.medicine_id and self.source_stock_id and self.destination_stock_id):
            return
        try:
            source, destination, transfer = self.source_stock, self.destination_stock, self.transfer
            source_medicine_id = source.batch.medicine_id
        except ObjectDoesNotExist:
            return  # Field validation reports missing references.
        if source.branch_id != transfer.source_id or destination.branch_id != transfer.destination_id:
            raise ValidationError("Запаси мають належати філіям, зазначеним у переміщенні.")
        if source.batch_id != destination.batch_id or source_medicine_id != self.medicine_id:
            raise ValidationError("Запаси мають належати одній партії вибраного препарату.")
