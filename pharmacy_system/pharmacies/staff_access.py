from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import PermissionDenied, ValidationError

from .models import Employee


def _active_staff(*roles):
    return Employee.objects.filter(role__in=roles, active=True, user__is_active=True)


def require_staff_employee(user, *roles):
    employee = _active_staff(*roles).select_related("branch").filter(user=user).first()
    if employee is None:
        raise PermissionDenied
    return employee


def require_branch_employee(user, *roles):
    employee = require_staff_employee(user, *roles)
    if employee.branch_id is None:
        raise PermissionDenied
    return employee


class StaffLoginForm(AuthenticationForm):
    roles = ()
    requires_branch = False
    role_error = "Скористайся активним обліковим записом відповідної ролі."

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        employees = _active_staff(*self.roles).filter(user=user)
        if self.requires_branch:
            employees = employees.filter(branch__isnull=False)
        if not employees.exists():
            raise ValidationError(self.role_error)


class BranchStaffLoginForm(StaffLoginForm):
    roles = (Employee.Role.PHARMACIST, Employee.Role.BRANCH_MANAGER)
    requires_branch = True
    role_error = "Скористайся активним обліковим записом працівника аптеки."


class NetworkManagerLoginForm(StaffLoginForm):
    roles = (Employee.Role.NETWORK_MANAGER,)
    role_error = "Скористайся обліковим записом менеджера мережі."
