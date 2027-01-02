from django.contrib.auth import views as auth_views
from django.urls import path

from . import views


urlpatterns = [
    path("", views.home, name="home"),
    path("accounts/login/", views.SuevaLoginView.as_view(), name="login"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("accounts/profile/", views.staff_profile, name="staff_profile"),
    path(
        "accounts/password/",
        views.staff_password_change,
        name="staff_password_change",
    ),
    path("staff/overview/", views.staff_overview, name="staff_overview"),
    path("staff/stats.json", views.staff_shared_stats, name="staff_shared_stats"),
    path("staff/available-stock/", views.shared_stock_list, name="shared_stock_list"),
    path("staff/sales-history/", views.staff_sale_history, name="staff_sale_history"),
    path("sales/shops/<int:shop_id>/<str:mode>/", views.sales_mode, name="shop_sales_mode"),
    path(
        "sales/shops/<int:shop_id>/<str:mode>/checkout/",
        views.sale_create,
        name="shop_sale_create",
    ),
    path("sales/", views.sales_home, name="sales_home"),
    path("sales/<str:mode>/", views.sales_mode, name="sales_mode"),
    path("sales/<str:mode>/checkout/", views.sale_create, name="sale_create"),
    path(
        "sales/wholesale/drafts/<int:sale_id>/complete/",
        views.draft_complete,
        name="draft_complete",
    ),
    path("sales/receipt/<int:sale_id>/", views.sale_receipt, name="sale_receipt"),
    path(
        "sales/receipt/<int:sale_id>/download/",
        views.sale_receipt_pdf,
        name="sale_receipt_pdf",
    ),
    path("admin-portal/", views.management, name="management"),
    path("admin-portal/shops/", views.shop_list, name="shops"),
    path("admin-portal/shops/new/", views.shop_create, name="shop_create"),
    path("admin-portal/shops/<int:shop_id>/edit/", views.shop_edit, name="shop_edit"),
    path(
        "admin-portal/shops/<int:shop_id>/deactivate/",
        views.shop_deactivate,
        name="shop_deactivate",
    ),
    path("admin-portal/shops/<int:shop_id>/delete/", views.shop_delete, name="shop_delete"),
    path("admin-portal/stats.json", views.management_stats, name="management_stats"),
    path(
        "admin-portal/alerts/<str:alert_type>/",
        views.inventory_alert,
        name="inventory_alert",
    ),
    path(
        "admin-portal/shops/<int:shop_id>/alerts/<str:alert_type>/",
        views.inventory_alert,
        name="shop_inventory_alert",
    ),
    path(
        "admin-portal/shops/<int:shop_id>/stock/",
        views.inventory_alert,
        {"alert_type": "available-stock"},
        name="shop_available_stock",
    ),
    path(
        "admin-portal/expired-batches/<int:batch_id>/action/",
        views.expired_batch_action,
        name="expired_batch_action",
    ),
    path("admin-portal/products/", views.product_list, name="products"),
    path(
        "admin-portal/products/<int:product_id>/delete/",
        views.product_delete,
        name="product_delete",
    ),
    path("admin-portal/products/new/", views.product_create, name="product_create"),
    path(
        "admin-portal/products/<int:product_id>/edit/",
        views.product_edit,
        name="product_edit",
    ),
    path(
        "admin-portal/shop-products/<int:product_id>/prices/",
        views.product_pricing_edit,
        name="product_pricing_edit",
    ),
    path("admin-portal/stock-in/", views.stock_in, name="stock_in"),
    path("admin-portal/stock/", views.owner_stock_list, name="owner_stock_list"),
    path(
        "admin-portal/stock/<int:batch_id>/edit/",
        views.stock_batch_edit,
        name="stock_batch_edit",
    ),
    path(
        "admin-portal/stock/<int:batch_id>/delete/",
        views.stock_batch_delete,
        name="stock_batch_delete",
    ),
    path("admin-portal/staff/", views.staff_list, name="staff"),
    path("admin-portal/staff/new/", views.staff_create, name="staff_create"),
    path(
        "admin-portal/staff/<int:user_id>/edit/",
        views.staff_edit,
        name="staff_edit",
    ),
    path(
        "admin-portal/staff/<int:user_id>/password/",
        views.staff_password_reset,
        name="staff_password_reset",
    ),
    path(
        "admin-portal/staff/<int:user_id>/delete/",
        views.staff_delete,
        name="staff_delete",
    ),
    path(
        "admin-portal/staff/<int:user_id>/role/",
        views.staff_role_update,
        name="staff_role_update",
    ),
    path("admin-portal/sales/", views.sales_report, name="sales_report"),
    path(
        "admin-portal/sales/<int:sale_id>/undo/",
        views.sale_undo,
        name="sale_undo",
    ),
    path(
        "admin-portal/sales-history/print/",
        views.owner_print_sales_history,
        name="owner_print_sales_history",
    ),
    path("admin-portal/audit/", views.audit_log, name="audit_log"),
]
