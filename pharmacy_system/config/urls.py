from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path, reverse_lazy

from pharmacies import direct_sales, pharmacist, procurement_views, replenishment_views, supplier_receipt_views, transfer_views, views
from pharmacies.online_orders import online_order_api
from pharmacies.prices import price_detail, price_list
from pharmacies.redistribution import redistribution
from pharmacies.reservations import complete_pickup, prepare_pickup
from pharmacies.sales_report import sales_report
from pharmacies.staff_access import BranchStaffLoginForm, NetworkManagerLoginForm
from pharmacies.supplier_response import supplier_response_api


urlpatterns = [
    path("", views.medicine_search, name="medicine-search"),
    path("api/branches/", views.branch_directory, name="branch-directory"),
    path("api/online-orders/", online_order_api, name="online-order-api"),
    path("api/supplier/responses/", supplier_response_api, name="supplier-response-api"),
    path("reserve/<int:medicine_id>/<int:branch_id>/", views.reservation_create, name="reservation-create"),
    path("reservations/<str:ticket>/", views.reservation_detail, name="reservation-detail"),
    path("reservations/<str:ticket>/cancel/", views.reservation_cancel, name="reservation-cancel"),
    path("pharmacist/", pharmacist.pharmacist_desk, name="pharmacist-desk"),
    path(
        "pharmacist/login/", LoginView.as_view(
            authentication_form=pharmacist.PharmacistLoginForm,
            template_name="pharmacies/pharmacist_login.html",
            next_page=reverse_lazy("pharmacist-desk"),
        ), name="pharmacist-login",
    ),
    path("pharmacist/logout/", LogoutView.as_view(next_page=reverse_lazy("medicine-search")), name="pharmacist-logout"),
    path("pharmacist/sales/new/", direct_sales.direct_sale, name="direct-sale"),
    path("pharmacist/sales/confirm/", direct_sales.confirm_direct_sale, name="direct-sale-confirm"),
    path("pharmacist/sales/<str:number>/", direct_sales.direct_sale_receipt, name="direct-sale-receipt"),
    path(
        "pharmacist/sales/<str:number>/redeem/", direct_sales.retry_direct_sale_redemption, name="direct-sale-redeem",
    ),
    path(
        "pharmacist/reservations/<str:number>/prepare/", pharmacist.pharmacist_pickup_action,
        {"operation": prepare_pickup}, name="pharmacist-prepare",
    ),
    path(
        "pharmacist/reservations/<str:number>/issue/", pharmacist.pharmacist_pickup_action,
        {"operation": complete_pickup}, name="pharmacist-issue",
    ),
    path(
        "pharmacist/reservations/<str:number>/verify-prescription/",
        pharmacist.pharmacist_verify_prescription, name="pharmacist-verify-prescription",
    ),
    path("transfers/", transfer_views.transfer_list, name="transfer-list"),
    path(
        "transfers/login/", LoginView.as_view(
            authentication_form=BranchStaffLoginForm,
            template_name="pharmacies/pharmacist_login.html",
            next_page=reverse_lazy("transfer-list"),
            extra_context={"heading": "Вхід для працівника аптеки"},
        ), name="transfer-login",
    ),
    path("transfers/new/", transfer_views.transfer_create, name="transfer-create"),
    path("transfers/<str:number>/", transfer_views.transfer_detail, name="transfer-detail"),
    path("transfers/<str:number>/review/", transfer_views.transfer_review, name="transfer-review"),
    path("transfers/<str:number>/receive/", transfer_views.transfer_receive, name="transfer-receive"),
    path("replenishment/", replenishment_views.replenishment_list, name="replenishment-list"),
    path(
        "replenishment/login/", LoginView.as_view(
            authentication_form=replenishment_views.ReplenishmentLoginForm,
            template_name="pharmacies/pharmacist_login.html",
            next_page=reverse_lazy("replenishment-list"),
            extra_context={"heading": "Вхід для роботи із заявками"},
        ), name="replenishment-login",
    ),
    path("replenishment/new/", replenishment_views.replenishment_submit, name="replenishment-create"),
    path("replenishment/<str:number>/", replenishment_views.replenishment_detail, name="replenishment-detail"),
    path("replenishment/<str:number>/clarify/", replenishment_views.replenishment_submit, name="replenishment-clarify"),
    path("replenishment/<str:number>/return/", replenishment_views.replenishment_return, name="replenishment-return"),
    path("supplier-deliveries/", supplier_receipt_views.supplier_delivery_list, name="supplier-delivery-list"),
    path(
        "supplier-deliveries/login/", LoginView.as_view(
            authentication_form=supplier_receipt_views.SupplierDeliveryLoginForm,
            template_name="pharmacies/pharmacist_login.html",
            next_page=reverse_lazy("supplier-delivery-list"),
            extra_context={
                "heading": "Вхід для приймання поставок",
                "login_help": "Поставки приймає завідувач аптеки. Увійди під обліковим записом аптеки-отримувача.",
            },
        ), name="supplier-delivery-login",
    ),
    path(
        "supplier-deliveries/<str:number>/v/<int:version_number>/",
        supplier_receipt_views.supplier_delivery_detail, name="supplier-delivery-detail",
    ),
    path("procurement/", procurement_views.procurement_list, name="procurement-list"),
    path(
        "procurement/login/", LoginView.as_view(
            authentication_form=procurement_views.ProcurementLoginForm,
            template_name="pharmacies/pharmacist_login.html",
            next_page=reverse_lazy("procurement-list"),
            extra_context={"heading": "Вхід для роботи із закупівлями"},
        ), name="procurement-login",
    ),
    path("procurement/new/", procurement_views.procurement_draft, name="procurement-create"),
    path("procurement/<str:number>/revise/", procurement_views.procurement_draft, name="procurement-revise"),
    path("procurement/<str:number>/v/<int:version_number>/", procurement_views.procurement_detail, name="procurement-detail"),
    path("procurement/<str:number>/v/<int:version_number>/submit/", procurement_views.procurement_submit, name="procurement-submit"),
    path("procurement/<str:number>/v/<int:version_number>/review/", procurement_views.procurement_review, name="procurement-review"),
    path("procurement/<str:number>/v/<int:version_number>/dispatch/", procurement_views.procurement_dispatch, name="procurement-dispatch"),
    path("sales-report/", sales_report, name="sales-report"),
    path(
        "sales-report/login/", LoginView.as_view(
            authentication_form=NetworkManagerLoginForm,
            template_name="pharmacies/pharmacist_login.html",
            next_page=reverse_lazy("sales-report"),
            extra_context={"heading": "Вхід до зведених продажів"},
        ), name="sales-report-login",
    ),
    path("prices/", price_list, name="price-list"),
    path(
        "prices/login/", LoginView.as_view(
            authentication_form=NetworkManagerLoginForm,
            template_name="pharmacies/pharmacist_login.html",
            next_page=reverse_lazy("price-list"),
            extra_context={"heading": "Вхід до керування цінами"},
        ), name="price-login",
    ),
    path("prices/<int:medicine_id>/", price_detail, name="price-detail"),
    path("redistribution/", redistribution, name="redistribution"),
    path(
        "redistribution/login/", LoginView.as_view(
            authentication_form=NetworkManagerLoginForm,
            template_name="pharmacies/pharmacist_login.html",
            next_page=reverse_lazy("redistribution"),
            extra_context={"heading": "Вхід до рекомендацій з перерозподілу"},
        ), name="redistribution-login",
    ),
]
