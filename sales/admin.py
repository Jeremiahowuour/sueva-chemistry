from django.contrib import admin

from .models import (
    AuditLog,
    CustomerOrPatient,
    Product,
    Sale,
    SaleBatchAllocation,
    SaleItem,
    StockBatch,
    StockLocation,
    UserProfile,
)


class OwnerAdminSite(admin.AdminSite):
    site_header = "Sueva Owner Administration"
    site_title = "Sueva Owner Administration"

    def has_permission(self, request):
        try:
            is_owner = request.user.profile.role == "owner"
        except AttributeError:
            is_owner = False
        return request.user.is_active and is_owner


owner_admin_site = OwnerAdminSite(name="sueva_owner_admin")


class StockBatchInline(admin.TabularInline):
    model = StockBatch
    extra = 0


@admin.register(Product, site=owner_admin_site)
class ProductAdmin(admin.ModelAdmin):
    list_display = (
        "sku",
        "name",
        "retail_selling_price",
        "wholesale_selling_price",
        "active",
    )
    search_fields = ("sku", "name", "generic_name")
    list_filter = ("active",)
    inlines = [StockBatchInline]


class SaleItemInline(admin.TabularInline):
    model = SaleItem
    extra = 0
    readonly_fields = ("product_name", "quantity_base_units", "revenue", "cost")


@admin.register(Sale, site=owner_admin_site)
class SaleAdmin(admin.ModelAdmin):
    list_display = ("id", "mode", "customer_name", "sold_by", "created_at")
    list_filter = ("mode", "created_at")
    inlines = [SaleItemInline]


owner_admin_site.register(UserProfile)
owner_admin_site.register(AuditLog)
owner_admin_site.register(StockLocation)
owner_admin_site.register(CustomerOrPatient)
owner_admin_site.register(SaleBatchAllocation)
