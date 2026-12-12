from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from .models import Employee, ReplenishmentLine, ReplenishmentRequest


class ReplenishmentBlocked(Exception):
    pass


@transaction.atomic
def submit_replenishment(*, employee, number, items, revision=None):
    if employee.role != Employee.Role.BRANCH_MANAGER or not employee.active or employee.branch_id is None:
        raise ReplenishmentBlocked("Заявку подає активний завідувач своєї аптеки.")
    if not items:
        raise ReplenishmentBlocked("Додай принаймні один препарат.")

    branch_requests = ReplenishmentRequest.objects.filter(branch_id=employee.branch_id)
    if revision is None:
        submitted, created = branch_requests.get_or_create(
            request_number=number, defaults={"branch_id": employee.branch_id, "submitted_by": employee},
        )
        if created:
            ReplenishmentLine.objects.bulk_create([ReplenishmentLine(request=submitted, **item) for item in items])
        return submitted

    submitted = branch_requests.get(request_number=number)
    if submitted.status != ReplenishmentRequest.Status.NEEDS_CLARIFICATION:
        return submitted
    if submitted.updated_at.isoformat() != revision:
        raise ReplenishmentBlocked("Заявка вже змінилася. Відкрий її знову перед повторним поданням.")

    try:
        submitted.lines.exclude(medicine_id__in=[item["medicine"].pk for item in items]).delete()
    except ProtectedError as error:
        raise ReplenishmentBlocked("Позиція пов’язана із закупівлею. Збережи її в заявці.") from error
    for item in items:
        submitted.lines.update_or_create(
            medicine=item["medicine"],
            defaults={"required_quantity": item["required_quantity"], "justification": item["justification"]},
        )
    submitted.submitted_by = employee
    submitted.submitted_at = timezone.now()
    submitted.status = ReplenishmentRequest.Status.SUBMITTED
    submitted.save(update_fields=["submitted_by", "submitted_at", "status", "updated_at"])
    return submitted
