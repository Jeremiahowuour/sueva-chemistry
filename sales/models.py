from datetime import date
from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q, Sum
from django.utils import timezone


class Shop(models.Model):
    name = models.CharField(max_length=120, unique=True)
    address = models.CharField(max_length=240, blank=True)
    phone = models.CharField(max_length=32, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


def default_shop():
    shop = Shop.objects.filter(name="Main Chemist", is_active=True).first()
    if shop is None:
        shop = Shop.objects.filter(is_active=True).order_by("name", "pk").first()
    if shop is None:
        shop, _ = Shop.objects.get_or_create(
            name="Main Chemist",
            defaults={"is_active": True},
        )
    return shop.pk


class UserProfile(models.Model):
    class Role(models.TextChoices):
        OWNER = "owner", "Owner / Director"
        MANAGER = "manager", "Manager"
        RETAIL_CASHIER = "retail_cashier", "Retail Cashier"
        WHOLESALE_CLERK = "wholesale_clerk", "Wholesale Clerk"
        DUAL_SALES = "dual_sales", "Shop Attendant (Dual)"
        DOCTOR = "doctor", "Doctor"
        LAB_TECH = "lab_tech", "Lab Technician"
        WARD_NURSE = "ward_nurse", "Ward Nurse"
        CHIEF_PHARMACIST = "chief_pharmacist", "Chief Pharmacist"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="profile"
    )
    role = models.CharField(
        max_length=24, choices=Role.choices, default=Role.RETAIL_CASHIER
    )
    shops = models.ManyToManyField(Shop, blank=True, related_name="staff_profiles")

    @property
    def can_manage(self):
        return self.role in {self.Role.OWNER, self.Role.MANAGER}

    @property
    def is_owner(self):
        return self.role == self.Role.OWNER

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        role_groups = self.user.groups.filter(name__startswith="sueva:")
        group = role_group(self.role)
        if group is not None:
            self.user.groups.remove(*role_groups.exclude(pk=group.pk))
            self.user.groups.add(group)
        else:
            self.user.groups.remove(*role_groups)

    def __str__(self):
        return f"{self.user.get_username()} — {self.get_role_display()}"


class Medicine(models.Model):
    sku = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=160)
    generic_name = models.CharField(max_length=160, blank=True)
    base_unit = models.CharField(max_length=32, default="tablet")
    pack_unit = models.CharField(max_length=32, default="box")
    units_per_pack = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1)]
    )
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(units_per_pack__gte=1),
                name="medicine_pack_units_positive",
            )
        ]

    def __str__(self):
        return f"{self.name} ({self.sku})"


class Product(models.Model):
    medicine = models.ForeignKey(
        Medicine,
        on_delete=models.CASCADE,
        related_name="shop_products",
    )
    shop = models.ForeignKey(
        Shop,
        on_delete=models.PROTECT,
        related_name="products",
        default=default_shop,
    )
    sku = models.CharField(max_length=32)
    name = models.CharField(max_length=160)
    generic_name = models.CharField(max_length=160, blank=True)
    base_unit = models.CharField(max_length=32, default="tablet")
    pack_unit = models.CharField(max_length=32, default="box")
    units_per_pack = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1)]
    )
    buying_price = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0)]
    )
    retail_selling_price = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0)]
    )
    wholesale_selling_price = models.DecimalField(
        max_digits=12,
        decimal_places=6,
        validators=[MinValueValidator(0)],
        verbose_name="Wholesale selling price per unit",
    )
    minimum_wholesale_qty = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1)]
    )
    retail_safety_reserve = models.PositiveIntegerField(default=0)
    reorder_level = models.PositiveIntegerField(default=20)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["shop", "sku"],
                name="unique_shop_product_sku",
            ),
            models.CheckConstraint(
                condition=Q(units_per_pack__gte=1), name="product_pack_units_positive"
            ),
            models.CheckConstraint(
                condition=Q(minimum_wholesale_qty__gte=1),
                name="product_wholesale_minimum_positive",
            ),
        ]
        permissions = [
            ("view_cost_prices", "Can view buying prices and cost data"),
        ]

    @property
    def stock_units(self):
        total = self.batches.filter(
            shop=self.shop,
            status=StockBatch.Status.ACTIVE,
            expiry_date__gt=timezone.localdate(),
        ).aggregate(
            total=Sum("quantity_remaining")
        )["total"]
        return total or 0

    @property
    def stock_packs(self):
        return self.stock_units // self.units_per_pack

    @property
    def retail_price(self):
        return self.retail_selling_price

    @property
    def wholesale_price(self):
        return self.wholesale_selling_price

    @property
    def low_stock_threshold(self):
        return self.reorder_level

    @property
    def pricing_issues(self):
        issues = []
        for batch in self.batches.filter(
            status=StockBatch.Status.ACTIVE,
            quantity_remaining__gt=0,
            expiry_date__gt=timezone.localdate(),
        ).order_by("expiry_date", "id"):
            if batch.buying_price_per_base_unit > self.retail_selling_price:
                issues.append(
                    f"Batch {batch.batch_code or batch.pk}: cost "
                    f"{batch.buying_price_per_base_unit} exceeds retail "
                    f"{self.retail_selling_price}"
                )
            if batch.buying_price_per_base_unit > self.wholesale_selling_price:
                issues.append(
                    f"Batch {batch.batch_code or batch.pk}: cost "
                    f"{batch.buying_price_per_base_unit} exceeds wholesale "
                    f"{self.wholesale_selling_price}"
                )
        return list(dict.fromkeys(issues))

    def __str__(self):
        return f"{self.medicine.name} — {self.shop.name}"

    def save(self, *args, **kwargs):
        if not self.medicine_id:
            self.medicine, _ = Medicine.objects.get_or_create(
                sku=self.sku,
                defaults={
                    "name": self.name,
                    "generic_name": self.generic_name,
                    "base_unit": self.base_unit,
                    "pack_unit": self.pack_unit,
                    "units_per_pack": self.units_per_pack,
                },
            )
        super().save(*args, **kwargs)


def ensure_shop_products(shop, medicines=None):
    medicines = medicines if medicines is not None else Medicine.objects.all()
    for medicine in medicines:
        template = medicine.shop_products.order_by("shop_id", "pk").first()
        defaults = {
            "sku": medicine.sku,
            "name": medicine.name,
            "generic_name": medicine.generic_name,
            "base_unit": medicine.base_unit,
            "pack_unit": medicine.pack_unit,
            "units_per_pack": medicine.units_per_pack,
            "buying_price": template.buying_price if template else Decimal("0.00"),
            "retail_selling_price": (
                template.retail_selling_price if template else Decimal("0.00")
            ),
            "wholesale_selling_price": (
                template.wholesale_selling_price if template else Decimal("0.00")
            ),
            "minimum_wholesale_qty": (
                template.minimum_wholesale_qty if template else 1
            ),
            "retail_safety_reserve": (
                template.retail_safety_reserve if template else 0
            ),
            "reorder_level": template.reorder_level if template else 20,
            "active": medicine.active,
        }
        Product.objects.get_or_create(
            medicine=medicine,
            shop=shop,
            defaults=defaults,
        )


def default_stock_location():
    location, _ = StockLocation.objects.get_or_create(
        name="Main Chemist",
        defaults={"is_department": False, "active": True},
    )
    return location.pk


class StockBatch(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        QUARANTINED = "quarantined", "Quarantined"
        DISPOSED = "disposed", "Disposed"

    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="batches")
    shop = models.ForeignKey(
        Shop,
        on_delete=models.PROTECT,
        related_name="stock_batches",
        default=default_shop,
    )
    location = models.ForeignKey(
        "StockLocation",
        on_delete=models.PROTECT,
        related_name="batches",
        default=default_stock_location,
    )
    batch_code = models.CharField(max_length=64)
    quantity_received = models.PositiveIntegerField()
    quantity_remaining = models.PositiveIntegerField()
    expiry_date = models.DateField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    buying_price_per_base_unit = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(0)],
    )
    received_at = models.DateTimeField(auto_now_add=True)
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="stock_batches"
    )

    class Meta:
        ordering = ["expiry_date", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["shop", "product", "batch_code"],
                name="unique_shop_product_batch_code",
            )
        ]

        permissions = [
            ("manage_inventory", "Can manage inventory batches"),
            ("view_inventory_alerts", "Can view inventory alerts"),
        ]


class StockLocation(models.Model):
    name = models.CharField(max_length=120, unique=True, default="Main Chemist")
    is_department = models.BooleanField(default=False)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


def role_group(role):
    from django.contrib.auth.models import Group

    return Group.objects.filter(name=f"sueva:{role}").first()


class CustomerOrPatient(models.Model):
    class Kind(models.TextChoices):
        CUSTOMER = "customer", "Customer / Clinic"
        PATIENT = "patient", "Patient"

    name = models.CharField(max_length=160)
    phone = models.CharField(max_length=32, blank=True)
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.CUSTOMER)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Sale(models.Model):
    REVERSED_STATUS = "reversed"

    class Mode(models.TextChoices):
        RETAIL = "retail", "Retail"
        WHOLESALE = "wholesale", "Wholesale"

    class Status(models.TextChoices):
        COMPLETED = "completed", "Completed"
        DRAFT = "draft", "Draft / On hold"

    class PaymentMode(models.TextChoices):
        CASH = "cash", "Cash"
        MPESA = "mpesa", "M-Pesa"
        CREDIT = "credit", "Credit"

    mode = models.CharField(max_length=12, choices=Mode.choices)
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.COMPLETED
    )
    payment_mode = models.CharField(
        max_length=12, choices=PaymentMode.choices, default=PaymentMode.CASH
    )
    customer_name = models.CharField(max_length=160, blank=True)
    customer_phone = models.CharField(max_length=32, blank=True)
    shop = models.ForeignKey(
        Shop,
        on_delete=models.PROTECT,
        related_name="sales",
        default=default_shop,
    )
    customer_or_patient = models.ForeignKey(
        CustomerOrPatient,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sales",
    )
    sold_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="sales"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        permissions = [
            ("view_financial_metrics", "Can view financial profit metrics"),
        ]

    @property
    def total(self):
        return self.items.aggregate(total=Sum("revenue"))["total"] or Decimal("0.00")

    @property
    def profit(self):
        revenue = self.items.aggregate(total=Sum("revenue"))["total"] or Decimal("0.00")
        cost = self.items.aggregate(total=Sum("cost"))["total"] or Decimal("0.00")
        return max(Decimal("0.00"), revenue - cost)


class SaleItem(models.Model):
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="sale_items")
    product_name = models.CharField(max_length=160)
    quantity = models.PositiveIntegerField()
    quantity_base_units = models.PositiveIntegerField()
    sales_unit = models.CharField(max_length=32)
    unit_price = models.DecimalField(max_digits=12, decimal_places=6)
    buying_price_per_base_unit = models.DecimalField(max_digits=10, decimal_places=2)
    revenue = models.DecimalField(max_digits=12, decimal_places=2)
    cost = models.DecimalField(max_digits=12, decimal_places=2)


class SaleBatchAllocation(models.Model):
    sale_item = models.ForeignKey(
        SaleItem, on_delete=models.CASCADE, related_name="batch_allocations"
    )
    batch = models.ForeignKey(
        StockBatch, on_delete=models.PROTECT, related_name="sale_allocations"
    )
    quantity_base_units = models.PositiveIntegerField()
    buying_price_per_base_unit = models.DecimalField(max_digits=10, decimal_places=2)

    @property
    def cost(self):
        return self.quantity_base_units * self.buying_price_per_base_unit


class AuditLog(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="audit_events"
    )
    action = models.CharField(max_length=32)
    details = models.CharField(max_length=240)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class FinancialReportingSettings(models.Model):
    id = models.PositiveSmallIntegerField(
        primary_key=True, default=1, editable=False
    )
    start_date = models.DateField(default=date(2026, 12, 26))
    updated_at = models.DateTimeField(auto_now=True)
