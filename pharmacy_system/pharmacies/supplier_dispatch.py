from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from .models import ConsolidatedOrder, Employee, ProcurementDecision, SupplierDispatch
from .procurement import ProcurementBlocked, latest_version
from .supplier_gateway import DEMO_SUPPLIER_ID, SupplierDeliveryError, send_waybill


def can_dispatch_version(order, version, current_version):
    decision = getattr(version, "decision", None)
    dispatch = getattr(version, "dispatch", None)
    return (
        version == current_version
        and version.submitted_at is not None
        and order.status == ConsolidatedOrder.Status.APPROVED
        and decision is not None
        and decision.decision == ProcurementDecision.Decision.APPROVED
        and (dispatch is None or dispatch.dispatch_status != SupplierDispatch.Status.DELIVERED)
    )


def _waybill(order, version):
    lines = list(version.lines.select_related("medicine").order_by("pk"))
    if not lines:
        raise ProcurementBlocked("Погоджена версія має містити позиції замовлення.")
    return {
        "order_number": order.order_number,
        "version_number": version.version_number,
        "lines": [
            {"medicine_code": line.medicine.code, "name": str(line.medicine), "quantity": line.quantity,
             "unit_price": str(line.planned_unit_price)} for line in lines
        ],
        "total_amount": str(sum(line.planned_unit_price * line.quantity for line in lines)),
    }


@transaction.atomic
def _start_dispatch(*, number, version_number, sender):
    if not Employee.objects.filter(pk=sender.pk, role=Employee.Role.PROCUREMENT_MANAGER, active=True, user__is_active=True).exists():
        raise PermissionDenied
    order = ConsolidatedOrder.objects.get(order_number=number)
    version = order.versions.select_related("decision", "dispatch").get(version_number=version_number)
    dispatch = getattr(version, "dispatch", None)
    if dispatch and dispatch.dispatch_status == SupplierDispatch.Status.DELIVERED:
        return dispatch, False
    if not can_dispatch_version(order, version, latest_version(order)):
        raise ProcurementBlocked("Передати можна лише поточну погоджену версію замовлення.")

    if dispatch is None:
        dispatch = SupplierDispatch(version=version, supplier_id=DEMO_SUPPLIER_ID)
    if not dispatch.waybill:
        dispatch.waybill = _waybill(order, version)
    dispatch.sent_at = timezone.now()
    dispatch.dispatch_status = SupplierDispatch.Status.SENT
    dispatch.delivery_error = ""
    if dispatch.pk is None:
        dispatch.save()
    else:
        dispatch.save(update_fields=["waybill", "sent_at", "dispatch_status", "delivery_error", "updated_at"])
    return dispatch, True


@transaction.atomic
def _finish_dispatch(dispatch_id, attempt_at, error):
    dispatch = SupplierDispatch.objects.select_related("version__order").get(pk=dispatch_id)
    if dispatch.dispatch_status == SupplierDispatch.Status.DELIVERED:
        return dispatch
    if error:
        if dispatch.sent_at == attempt_at:
            dispatch.dispatch_status = SupplierDispatch.Status.FAILED
            dispatch.delivery_error = error
            dispatch.save(update_fields=["dispatch_status", "delivery_error", "updated_at"])
        return dispatch

    dispatch.dispatch_status = SupplierDispatch.Status.DELIVERED
    dispatch.delivered_at = timezone.now()
    dispatch.delivery_error = ""
    dispatch.save(update_fields=["dispatch_status", "delivered_at", "delivery_error", "updated_at"])
    order = dispatch.version.order
    if order.status == ConsolidatedOrder.Status.APPROVED and latest_version(order) == dispatch.version:
        order.status = ConsolidatedOrder.Status.SENT
        order.save(update_fields=["status"])
    return dispatch


def dispatch_order_version(*, number, version_number, sender):
    dispatch, should_send = _start_dispatch(number=number, version_number=version_number, sender=sender)
    if not should_send:
        return dispatch

    # Commit the key before calling the simulator, and keep the network call outside the transaction.
    error = ""
    try:
        send_waybill(dispatch)
    except SupplierDeliveryError as failure:
        error = str(failure)
    return _finish_dispatch(dispatch.pk, dispatch.sent_at, error)
