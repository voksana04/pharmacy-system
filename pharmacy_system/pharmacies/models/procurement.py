import uuid

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from .inventory import BranchStock, Employee, Medicine, PharmacyBranch


class ReplenishmentRequest(models.Model):
    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Подано"
        NEEDS_CLARIFICATION = "needs_clarification", "Потрібне уточнення"
        IN_PROCUREMENT = "in_procurement", "У закупівлі"
        ACCEPTED = "accepted", "Прийнято постачальником"
        REJECTED = "rejected", "Відхилено"

    request_number = models.CharField(max_length=32, unique=True)
    branch = models.ForeignKey(PharmacyBranch, on_delete=models.PROTECT, related_name="replenishment_requests")
    submitted_by = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="replenishment_requests")
    submitted_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.SUBMITTED)

    def clean(self):
        if self.submitted_by_id and self.branch_id and not Employee.objects.filter(
            pk=self.submitted_by_id, branch_id=self.branch_id, role=Employee.Role.BRANCH_MANAGER
        ).exists():
            raise ValidationError({"submitted_by": "Заявку подає завідувач відповідної аптеки."})


class ReplenishmentLine(models.Model):
    request = models.ForeignKey(ReplenishmentRequest, on_delete=models.CASCADE, related_name="lines")
    medicine = models.ForeignKey(Medicine, on_delete=models.PROTECT)
    required_quantity = models.PositiveIntegerField()
    justification = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["request", "medicine"], name="unique_medicine_per_request"),
            models.CheckConstraint(condition=Q(required_quantity__gt=0), name="replenishment_quantity_positive"),
        ]


class ConsolidatedOrder(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Чернетка"
        IN_REVIEW = "in_review", "На погодженні"
        APPROVED = "approved", "Погоджено"
        RETURNED = "returned", "На доопрацюванні"
        REJECTED = "rejected", "Відхилено"
        SENT = "sent", "Передано"
        ACCEPTED = "accepted", "Прийнято постачальником"
        REFUSED = "refused", "Відмова постачальника"

    order_number = models.CharField(max_length=32, unique=True)
    created_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)


class PurchaseOrderVersion(models.Model):
    order = models.ForeignKey(ConsolidatedOrder, on_delete=models.CASCADE, related_name="versions")
    version_number = models.PositiveIntegerField()
    created_at = models.DateTimeField(default=timezone.now)
    submitted_at = models.DateTimeField(blank=True, null=True)
    demand_snapshot = models.JSONField(blank=True, null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "version_number"], name="unique_purchase_order_version"),
            models.CheckConstraint(condition=Q(version_number__gt=0), name="purchase_version_number_positive"),
        ]


class PurchaseOrderLine(models.Model):
    version = models.ForeignKey(PurchaseOrderVersion, on_delete=models.CASCADE, related_name="lines")
    medicine = models.ForeignKey(Medicine, on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField()
    planned_unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    additional_branch = models.ForeignKey(PharmacyBranch, on_delete=models.PROTECT, blank=True, null=True)
    additional_quantity = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["version", "medicine"], name="unique_medicine_per_order_version"),
            models.CheckConstraint(
                condition=Q(quantity__gt=0, planned_unit_price__gte=0), name="purchase_line_quantity_and_price"
            ),
            models.CheckConstraint(
                condition=Q(additional_quantity=0, additional_branch__isnull=True) | Q(
                    additional_quantity__gt=0, additional_quantity__lte=models.F("quantity"),
                    additional_branch__isnull=False,
                ),
                name="purchase_additional_quantity_has_branch",
            ),
        ]


class DemandAllocation(models.Model):
    order_line = models.ForeignKey(PurchaseOrderLine, on_delete=models.CASCADE, related_name="allocations")
    replenishment_line = models.ForeignKey(ReplenishmentLine, on_delete=models.PROTECT, related_name="allocations")
    available_at_calculation = models.PositiveIntegerField()
    included_quantity = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order_line", "replenishment_line"], name="unique_demand_source_per_line")
        ]

    def clean(self):
        if self.order_line_id and self.replenishment_line_id and not PurchaseOrderLine.objects.filter(
            pk=self.order_line_id, medicine__replenishmentline=self.replenishment_line_id
        ).exists():
            raise ValidationError({"replenishment_line": "Позиції закупівлі й заявки мають стосуватися одного препарату."})


class ProcurementDecision(models.Model):
    class Decision(models.TextChoices):
        APPROVED = "approved", "Погоджено"
        RETURNED = "returned", "На доопрацювання"
        REJECTED = "rejected", "Відхилено"

    version = models.OneToOneField(PurchaseOrderVersion, on_delete=models.PROTECT, related_name="decision")
    decided_by = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="procurement_decisions")
    decision = models.CharField(max_length=16, choices=Decision.choices)
    recorded_at = models.DateTimeField(default=timezone.now)
    comments = models.TextField(blank=True)

    def clean(self):
        if self.decided_by_id and not Employee.objects.filter(
            pk=self.decided_by_id, role=Employee.Role.NETWORK_MANAGER
        ).exists():
            raise ValidationError({"decided_by": "Рішення ухвалює менеджер мережі."})
        if self.version_id and PurchaseOrderVersion.objects.filter(pk=self.version_id, submitted_at__isnull=True).exists():
            raise ValidationError({"version": "Розглядати можна подану версію закупівлі."})


class SupplierDispatch(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Очікує надсилання"
        SENT = "sent", "Надіслано"
        DELIVERED = "delivered", "Отримання підтверджено"
        FAILED = "failed", "Помилка передачі"

    class Response(models.TextChoices):
        ACCEPTED = "accepted", "Прийнято"
        REFUSED = "refused", "Відмовлено"

    version = models.OneToOneField(PurchaseOrderVersion, on_delete=models.PROTECT, related_name="dispatch")
    dispatch_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    supplier_id = models.CharField(max_length=64)
    waybill = models.JSONField(default=dict, blank=True)
    sent_at = models.DateTimeField(blank=True, null=True)
    dispatch_status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    delivered_at = models.DateTimeField(blank=True, null=True)
    delivery_error = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)
    supplier_response = models.CharField(max_length=16, choices=Response.choices, blank=True, default="")
    response_note = models.TextField(blank=True)
    responded_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(supplier_response="", responded_at__isnull=True)
                    | Q(dispatch_status="delivered", supplier_response__in=["accepted", "refused"], responded_at__isnull=False)
                ),
                name="supplier_response_requires_delivery",
            ),
            models.CheckConstraint(
                condition=~Q(supplier_response="refused", response_note=""), name="supplier_refusal_requires_reason"
            ),
        ]

    def clean(self):
        if self.version_id and not ProcurementDecision.objects.filter(
            version_id=self.version_id, decision=ProcurementDecision.Decision.APPROVED
        ).exists():
            raise ValidationError({"version": "Передавати можна лише погоджену версію закупівлі."})


class SupplierReceipt(models.Model):
    operation_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    dispatch = models.ForeignKey(SupplierDispatch, on_delete=models.PROTECT, related_name="receipts")
    branch = models.ForeignKey(PharmacyBranch, on_delete=models.PROTECT, related_name="supplier_receipts")
    received_by = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="supplier_receipts")
    received_at = models.DateTimeField(default=timezone.now)


class SupplierReceiptLine(models.Model):
    receipt = models.ForeignKey(SupplierReceipt, on_delete=models.PROTECT, related_name="lines")
    order_line = models.ForeignKey(PurchaseOrderLine, on_delete=models.PROTECT, related_name="receipt_lines")
    stock = models.ForeignKey(BranchStock, on_delete=models.PROTECT, related_name="supplier_receipt_lines")
    received_quantity = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["receipt", "order_line"], name="unique_order_line_per_supplier_receipt"),
            models.CheckConstraint(condition=Q(received_quantity__gt=0), name="supplier_receipt_quantity_positive"),
        ]
