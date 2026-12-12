from django.core.exceptions import PermissionDenied

from .models import Employee
from .staff_access import require_staff_employee


Role = Employee.Role
SECTIONS = (
    ("pharmacist-desk", "Робоче місце фармацевта", ("pharmacist-", "direct-sale"), (Role.PHARMACIST,)),
    ("transfer-list", "Переміщення", ("transfer-",), (Role.PHARMACIST, Role.BRANCH_MANAGER)),
    ("replenishment-list", "Поповнення запасів", ("replenishment-",), (Role.BRANCH_MANAGER, Role.PROCUREMENT_MANAGER)),
    ("supplier-delivery-list", "Поставки від постачальника", ("supplier-delivery-",), (Role.BRANCH_MANAGER,)),
    ("procurement-list", "Закупівлі", ("procurement-",), (Role.PROCUREMENT_MANAGER, Role.NETWORK_MANAGER)),
    ("sales-report", "Зведені продажі", ("sales-report",), (Role.NETWORK_MANAGER,)),
    ("price-list", "Ціни", ("price-",), (Role.NETWORK_MANAGER,)),
    ("redistribution", "Перерозподіл", ("redistribution",), (Role.NETWORK_MANAGER,)),
)


def staff_navigation(request):
    employee = None
    if request.user.is_authenticated:
        try:
            employee = require_staff_employee(request.user, *Role.values)
        except PermissionDenied:
            pass

    current = request.resolver_match.url_name if request.resolver_match else None
    current = current or ""
    links = [{
        "route": "medicine-search",
        "label": "Пошук ліків",
        "active": current == "medicine-search" or current.startswith("reservation-"),
    }]
    if employee:
        links.extend(
            {"route": route, "label": label, "active": current.startswith(prefixes)}
            for route, label, prefixes, roles in SECTIONS
            if employee.role in roles
        )
    else:
        links.append({"route": "pharmacist-login", "label": "Вхід для персоналу", "active": current.endswith("-login")})

    return {
        "staff_member": employee,
        "section_links": links,
        "show_staff_login_options": current == "pharmacist-login",
    }
