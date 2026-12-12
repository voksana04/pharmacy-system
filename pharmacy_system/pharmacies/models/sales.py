from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from .inventory import BranchStock, PharmacyBranch


class Reservation(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Активне"
        READY = "ready", "Готове до видачі"
        CANCELLED = "cancelled", "Скасоване"
        EXPIRED = "expired", "Прострочене"
        COMPLETED = "completed", "Видане"

    HOLDING_STATUSES = (Status.ACTIVE, Status.READY)

    reservation_number = models.CharField(max_length=32, unique=True)
    branch = models.ForeignKey(PharmacyBranch, on_delete=models.PROTECT, related_name="reservations")
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    external_order_number = models.CharField(max_length=100, unique=True, blank=True, null=True)
    prescription = models.OneToOneField(
        "ElectronicPrescription", on_delete=models.PROTECT, related_name="reservation", blank=True, null=True,
    )

    class Meta:
        indexes = [models.Index(fields=["branch", "status", "expires_at"], name="reservation_branch_status_idx")]

    def status_at(self, now):
        if self.status in self.HOLDING_STATUSES and self.expires_at <= now:
            return self.Status.EXPIRED
        return self.Status(self.status)


class ReservationLine(models.Model):
    reservation = models.ForeignKey(Reservation, on_delete=models.CASCADE, related_name="lines")
    stock = models.ForeignKey(BranchStock, on_delete=models.PROTECT, related_name="reservation_lines")
    quantity = models.PositiveIntegerField()
    quoted_unit_price = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["reservation", "stock"], name="unique_line_per_reservation_stock"),
            models.CheckConstraint(
                condition=Q(quantity__gt=0, quoted_unit_price__gte=0), name="reservation_line_quantity_and_price"
            ),
        ]

    def clean(self):
        if self.reservation_id and self.stock_id and not Reservation.objects.filter(
            pk=self.reservation_id, branch__stock_rows=self.stock_id
        ).exists():
            raise ValidationError({"stock": "Запас має належати філії бронювання."})


class ElectronicPrescription(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Очікує перевірки"
        VERIFIED = "verified", "Перевірено"
        REDEEMED = "redeemed", "Погашено"
        REJECTED = "rejected", "Відхилено"

    prescription_number = models.CharField(max_length=40, unique=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    authorized_items = models.JSONField(default=dict, blank=True)


class LoyaltyCard(models.Model):
    card_number = models.CharField(max_length=32, unique=True)
    points_balance = models.PositiveIntegerField(default=0)


class SalesReceipt(models.Model):
    receipt_number = models.CharField(max_length=32, unique=True)
    branch = models.ForeignKey(PharmacyBranch, on_delete=models.PROTECT, related_name="receipts")
    reservation = models.OneToOneField(
        Reservation, on_delete=models.PROTECT, related_name="receipt", blank=True, null=True
    )
    prescription = models.OneToOneField(ElectronicPrescription, on_delete=models.PROTECT, blank=True, null=True)
    loyalty_card = models.ForeignKey(LoyaltyCard, on_delete=models.PROTECT, blank=True, null=True)
    loyalty_points_earned = models.PositiveIntegerField(default=0)
    sold_at = models.DateTimeField(default=timezone.now)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        indexes = [models.Index(fields=["branch", "sold_at"], name="sale_branch_sold_at_idx")]
        constraints = [
            models.CheckConstraint(condition=Q(total_amount__gte=0), name="sale_total_nonnegative"),
            models.CheckConstraint(
                condition=Q(loyalty_points_earned=0) | Q(loyalty_card__isnull=False),
                name="sale_loyalty_points_require_card",
            ),
        ]

    def clean(self):
        if self.reservation_id and self.branch_id and Reservation.objects.filter(pk=self.reservation_id).exclude(
            branch_id=self.branch_id
        ).exists():
            raise ValidationError({"reservation": "Чек і бронювання мають належати одній філії."})


class ReceiptLine(models.Model):
    receipt = models.ForeignKey(SalesReceipt, on_delete=models.CASCADE, related_name="lines")
    stock = models.ForeignKey(BranchStock, on_delete=models.PROTECT, related_name="receipt_lines")
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["receipt", "stock"], name="unique_line_per_receipt_stock"),
            models.CheckConstraint(condition=Q(quantity__gt=0, unit_price__gte=0), name="receipt_line_quantity_and_price"),
        ]

    def clean(self):
        if self.receipt_id and self.stock_id and not SalesReceipt.objects.filter(
            pk=self.receipt_id, branch__stock_rows=self.stock_id
        ).exists():
            raise ValidationError({"stock": "Запас має належати філії продажу."})

    def line_total(self):
        return self.unit_price * self.quantity
