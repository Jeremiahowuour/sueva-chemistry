from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import (
    AuditLog,
    FinancialReportingSettings,
    Product,
    Sale,
    SaleBatchAllocation,
    SaleItem,
    Shop,
    StockBatch,
    default_shop,
)


def _batches_for_fefo(product, *, shop, lock=False):
    batches = StockBatch.objects.filter(
        product=product,
        shop=shop,
        status=StockBatch.Status.ACTIVE,
        expiry_date__gt=timezone.localdate(),
        quantity_remaining__gt=0,
    ).order_by("expiry_date", "id")
    return batches.select_for_update() if lock else batches


def _available_units(product, *, shop):
    return _batches_for_fefo(product, shop=shop).aggregate(total=Sum("quantity_remaining"))[
        "total"
    ] or 0


def _consume_batches(*, sale_item, product, shop, quantity_base):
    remaining = quantity_base
    total_cost = Decimal("0.00")
    allocated_units = 0
    weighted_cost = Decimal("0.00")
    for batch in _batches_for_fefo(product, shop=shop, lock=True):
        allocated = min(remaining, batch.quantity_remaining)
        if not allocated:
            continue
        StockBatch.objects.filter(pk=batch.pk).update(
            quantity_remaining=F("quantity_remaining") - allocated
        )
        SaleBatchAllocation.objects.create(
            sale_item=sale_item,
            batch=batch,
            quantity_base_units=allocated,
            buying_price_per_base_unit=batch.buying_price_per_base_unit,
        )
        batch_cost = Decimal(allocated) * batch.buying_price_per_base_unit
        total_cost += batch_cost
        weighted_cost += batch_cost
        allocated_units += allocated
        remaining -= allocated
        if not remaining:
            break
    if remaining:
        raise ValidationError("Stock changed during checkout. Refresh and try again.")
    return total_cost, (weighted_cost / allocated_units if allocated_units else Decimal("0"))


def _validate_lines(mode, lines):
    if not lines:
        raise ValidationError("Add at least one product to the sale.")
    normalized = []
    for product_id, quantity in lines:
        if not isinstance(quantity, int) or quantity < 1:
            raise ValidationError("Quantities must be at least one.")
        normalized.append((product_id, quantity))
    if mode == Sale.Mode.WHOLESALE and not any(
        quantity > 0 for _, quantity in normalized
    ):
        raise ValidationError("Add at least one product to the order.")
    return normalized


@transaction.atomic
def create_sale(
    *,
    actor,
    mode,
    customer_name,
    customer_phone,
    lines,
    payment_mode=Sale.PaymentMode.CASH,
    status=Sale.Status.COMPLETED,
    shop=None,
):
    shop = shop or Shop.objects.get(pk=default_shop())
    if not shop.is_active:
        raise ValidationError("This shop is inactive and cannot accept sales.")
    if mode not in Sale.Mode.values:
        raise ValidationError("Select a valid sales mode.")
    if status not in Sale.Status.values:
        raise ValidationError("Select a valid order status.")
    if mode == Sale.Mode.WHOLESALE and (
        not customer_name.strip() or not customer_phone.strip()
    ):
        raise ValidationError("Wholesale orders require a buyer name and phone number.")
    allowed_payments = (
        {Sale.PaymentMode.CASH, Sale.PaymentMode.MPESA}
        if mode == Sale.Mode.RETAIL
        else set(Sale.PaymentMode.values)
    )
    if payment_mode not in allowed_payments:
        raise ValidationError("Select a valid payment mode for this sale.")

    normalized_lines = _validate_lines(mode, lines)
    sale = Sale.objects.create(
        mode=mode,
        status=status,
        payment_mode=payment_mode,
        customer_name=customer_name.strip(),
        customer_phone=customer_phone.strip(),
        shop=shop,
        sold_by=actor,
    )

    for product_id, quantity in normalized_lines:
        product = Product.objects.select_for_update().filter(
            pk=product_id,
            shop=shop,
            active=True,
            medicine__active=True,
        ).first()
        if product is None:
            raise ValidationError("A selected product is no longer available.")
        quantity_base = quantity
        if status == Sale.Status.COMPLETED:
            stock = _available_units(product, shop=shop)
            required_stock = quantity_base
            if required_stock > stock:
                available_for_sale = stock
                available_quantity = available_for_sale
                raise ValidationError(
                    f"Not enough unexpired stock for {product.medicine.name}. "
                    f"Available: {available_quantity} "
                    f"{product.medicine.base_unit}(s)."
                )

        price = (
            product.wholesale_selling_price
            if mode == Sale.Mode.WHOLESALE
            else product.retail_selling_price
        )
        revenue = (Decimal(quantity) * price).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        sale_item = SaleItem.objects.create(
            sale=sale,
            product=product,
            product_name=product.medicine.name,
            quantity=quantity,
            quantity_base_units=quantity_base,
            sales_unit=product.medicine.base_unit,
            unit_price=price,
            buying_price_per_base_unit=Decimal("0.00"),
            revenue=revenue,
            cost=Decimal("0.00"),
        )
        if status == Sale.Status.COMPLETED:
            cost, weighted_cost = _consume_batches(
                sale_item=sale_item,
                product=product,
                shop=shop,
                quantity_base=quantity_base,
            )
            if revenue < cost:
                raise ValidationError(
                    f"Selling price for {product.medicine.name} is below the "
                    "cost of the available stock. Contact the Owner to review "
                    "the selling price or stock cost."
                )
            sale_item.cost = cost
            sale_item.buying_price_per_base_unit = weighted_cost
            sale_item.save(update_fields=["cost", "buying_price_per_base_unit"])

    if status == Sale.Status.COMPLETED:
        AuditLog.objects.create(
            actor=actor,
            action="sale",
            details=f"{mode.title()} sale #{sale.pk} — {sale.customer_name or 'Walk-in'}",
        )
    else:
        AuditLog.objects.create(
            actor=actor,
            action="draft",
            details=f"Draft {mode} order #{sale.pk} — {sale.customer_name}",
        )
    return sale


@transaction.atomic
def complete_draft_sale(*, sale, actor):
    sale = Sale.objects.select_for_update().get(pk=sale.pk)
    if sale.status != Sale.Status.DRAFT:
        raise ValidationError("Only draft orders can be completed.")
    if not sale.shop.is_active:
        raise ValidationError("This shop is inactive; the draft cannot be completed.")
    for item in sale.items.select_related("product").all():
        product = Product.objects.select_for_update().filter(
            pk=item.product_id,
            shop=sale.shop,
            active=True,
            medicine__active=True,
        ).first()
        if product is None:
            raise ValidationError(
                "A draft contains a medicine that does not belong to its shop."
            )
        if not product.active:
            raise ValidationError(
                f"{product.medicine.name} is inactive and cannot be sold from this draft."
            )
        quantity_base = item.quantity_base_units
        stock = _available_units(product, shop=sale.shop)
        required_stock = quantity_base
        if required_stock > stock:
            raise ValidationError(
                f"Not enough unexpired stock to complete {product.medicine.name}. "
                "The draft has not reserved stock."
            )
        cost, weighted_cost = _consume_batches(
            sale_item=item,
            product=product,
            shop=sale.shop,
            quantity_base=quantity_base,
        )
        if item.revenue < cost:
            raise ValidationError(
                f"Selling price for {product.medicine.name} is below the "
                "cost of the available stock. Contact the Owner to review "
                "the selling price or stock cost."
            )
        item.cost = cost
        item.buying_price_per_base_unit = weighted_cost
        item.save(update_fields=["cost", "buying_price_per_base_unit"])
    sale.status = Sale.Status.COMPLETED
    sale.save(update_fields=["status"])
    AuditLog.objects.create(
        actor=actor,
        action="sale",
        details=f"Completed draft {sale.mode} order #{sale.pk}",
    )
    return sale


def sale_completed_at(sale):
    if sale.mode == Sale.Mode.WHOLESALE:
        completion = AuditLog.objects.filter(
            action="sale",
            details=f"Completed draft wholesale order #{sale.pk}",
        ).order_by("-created_at").first()
        if completion is not None:
            return completion.created_at
    return sale.created_at


@transaction.atomic
def reverse_sale(*, sale_id, actor, now=None):
    now = now or timezone.now()
    sale = Sale.objects.select_for_update().get(pk=sale_id)
    if sale.status != Sale.Status.COMPLETED:
        raise ValidationError("Only completed sales can be undone.")
    completed_at = sale_completed_at(sale)
    if completed_at > now or now - completed_at > timedelta(hours=2):
        raise ValidationError("Sales can only be undone within two hours of checkout.")

    items = list(sale.items.all())
    if not items:
        raise ValidationError("This sale has no recorded items and cannot be undone.")

    for item in items:
        allocations = list(
            SaleBatchAllocation.objects.select_for_update()
            .filter(sale_item=item)
            .select_related("batch")
        )
        if sum(row.quantity_base_units for row in allocations) != item.quantity_base_units:
            raise ValidationError(
                "Stock allocation records are incomplete; this sale cannot be safely undone."
            )
        for allocation in allocations:
            batch = allocation.batch
            if batch.product_id != item.product_id or batch.shop_id != sale.shop_id:
                raise ValidationError(
                    "A stock allocation does not match this sale; it cannot be safely undone."
                )
            StockBatch.objects.filter(pk=batch.pk).update(
                quantity_remaining=F("quantity_remaining")
                + allocation.quantity_base_units
            )

    sale.status = Sale.REVERSED_STATUS
    sale.save(update_fields=["status"])
    AuditLog.objects.create(
        actor=actor,
        action="sale_reversed",
        details=f"Undid sale #{sale.pk} — {sale.customer_name or 'Walk-in'}",
    )
    return sale


def sales_summary(queryset):
    totals = defaultdict(
        lambda: {
            "revenue": Decimal("0.00"),
            "cost": Decimal("0.00"),
            "profit": Decimal("0.00"),
        }
    )
    for row in queryset.filter(
        status=Sale.Status.COMPLETED,
        created_at__date__gte=financial_reporting_start_date(),
    ).values("mode").annotate(
        revenue=Sum("items__revenue"),
        cost=Sum("items__cost"),
    ):
        totals[row["mode"]]["revenue"] = (
            row["revenue"] or Decimal("0.00")
        ).quantize(Decimal("0.01"))
        totals[row["mode"]]["cost"] = (row["cost"] or Decimal("0.00")).quantize(
            Decimal("0.01")
        )
        calculated_profit = (
            totals[row["mode"]]["revenue"] - totals[row["mode"]]["cost"]
        )
        totals[row["mode"]]["profit"] = max(
            Decimal("0.00"), calculated_profit
        )
    return totals


def sellable_products(mode, *, shop=None, today=None):
    today = today or timezone.localdate()
    shop = shop or Shop.objects.get(pk=default_shop())
    price_field = (
        "wholesale_selling_price"
        if mode == Sale.Mode.WHOLESALE
        else "retail_selling_price"
    )
    stock_filter = Q(
        batches__shop=shop,
        batches__status=StockBatch.Status.ACTIVE,
        batches__expiry_date__gt=today,
    )
    rows = (
        Product.objects.filter(active=True, medicine__active=True, shop=shop)
        .annotate(
            stock_units=Coalesce(
                Sum("batches__quantity_remaining", filter=stock_filter), Value(0)
            )
        )
        .order_by("medicine__name", "id")
        .values(
            "id",
            "medicine__name",
            "medicine__sku",
            "medicine__base_unit",
            "medicine__pack_unit",
            "medicine__units_per_pack",
            "minimum_wholesale_qty",
            "retail_safety_reserve",
            "reorder_level",
            "stock_units",
            price_field,
        )
    )
    products = []
    for row in rows:
        row["name"] = row.pop("medicine__name")
        row["sku"] = row.pop("medicine__sku")
        row["base_unit"] = row.pop("medicine__base_unit")
        row["pack_unit"] = row.pop("medicine__pack_unit")
        row["units_per_pack"] = row.pop("medicine__units_per_pack")
        if row["stock_units"] <= 0:
            continue
        if mode == Sale.Mode.WHOLESALE and row["stock_units"] <= 0:
            continue
        row["stock_packs"] = row["stock_units"] // row["units_per_pack"]
        row["available_wholesale_units"] = row["stock_units"]
        row["minimum_wholesale_units"] = 1
        row["unit_price"] = row.pop(price_field)
        products.append(row)
    return products


def inventory_kpis(*, shop_ids=None, today=None):
    today = today or timezone.localdate()
    stock_filter = Q(
        batches__status=StockBatch.Status.ACTIVE,
        batches__expiry_date__gt=today,
    )
    if shop_ids is not None:
        stock_filter &= Q(batches__shop_id__in=shop_ids)
    active_products = Product.objects.filter(active=True, medicine__active=True)
    if shop_ids is not None:
        active_products = active_products.filter(shop_id__in=shop_ids)
    active_products = active_products.annotate(
        sellable_units=Coalesce(
            Sum("batches__quantity_remaining", filter=stock_filter), Value(0)
        )
    )
    active_shop_queryset = Shop.objects.filter(is_active=True)
    if shop_ids is not None:
        active_shop_queryset = active_shop_queryset.filter(pk__in=shop_ids)
    active_shop_ids = list(active_shop_queryset.values_list("pk", flat=True))
    batch_queryset = StockBatch.objects.filter(
        status=StockBatch.Status.ACTIVE,
        expiry_date__gt=today,
        product__active=True,
        product__medicine__active=True,
    )
    sale_queryset = Sale.objects.filter(
        status=Sale.Status.COMPLETED, created_at__date=today
    )
    if shop_ids is not None:
        batch_queryset = batch_queryset.filter(shop_id__in=shop_ids)
        sale_queryset = sale_queryset.filter(shop_id__in=shop_ids)
    total_units = batch_queryset.aggregate(total=Sum("quantity_remaining"))[
        "total"
    ] or 0
    sold = sale_queryset.values("mode").annotate(units=Sum("items__quantity_base_units"))
    sold_units = {
        Sale.Mode.RETAIL: 0,
        Sale.Mode.WHOLESALE: 0,
    }
    for row in sold:
        sold_units[row["mode"]] = row["units"] or 0
    expired_batches = StockBatch.objects.filter(
        status=StockBatch.Status.ACTIVE,
        quantity_remaining__gt=0,
        expiry_date__lte=today,
    )
    expiring_14_batches = StockBatch.objects.filter(
        status=StockBatch.Status.ACTIVE,
        quantity_remaining__gt=0,
        expiry_date__gt=today,
        expiry_date__lte=today + timedelta(days=14),
    )
    expiring_30_90_batches = StockBatch.objects.filter(
        status=StockBatch.Status.ACTIVE,
        quantity_remaining__gt=0,
        expiry_date__gte=today + timedelta(days=30),
        expiry_date__lte=today + timedelta(days=90),
    )
    expiring_15_30_batches = StockBatch.objects.filter(
        status=StockBatch.Status.ACTIVE,
        quantity_remaining__gt=0,
        expiry_date__gt=today + timedelta(days=14),
        expiry_date__lte=today + timedelta(days=30),
    )
    expiring_31_90_batches = StockBatch.objects.filter(
        status=StockBatch.Status.ACTIVE,
        quantity_remaining__gt=0,
        expiry_date__gt=today + timedelta(days=30),
        expiry_date__lte=today + timedelta(days=90),
    )
    if shop_ids is not None:
        expired_batches = expired_batches.filter(shop_id__in=shop_ids)
        expiring_14_batches = expiring_14_batches.filter(shop_id__in=shop_ids)
        expiring_30_90_batches = expiring_30_90_batches.filter(shop_id__in=shop_ids)
        expiring_15_30_batches = expiring_15_30_batches.filter(
            shop_id__in=shop_ids
        )
        expiring_31_90_batches = expiring_31_90_batches.filter(
            shop_id__in=shop_ids
        )
    low_stock_count = 0
    for shop_id in active_shop_ids:
        shop_stock_filter = Q(
            batches__shop_id=shop_id,
            batches__status=StockBatch.Status.ACTIVE,
            batches__expiry_date__gt=today,
        )
        low_stock_count += (
            Product.objects.filter(
                active=True,
                medicine__active=True,
                shop_id=shop_id,
            )
            .annotate(
                sellable_units=Coalesce(
                    Sum("batches__quantity_remaining", filter=shop_stock_filter),
                    Value(0),
                )
            )
            .filter(sellable_units__gt=0)
            .filter(sellable_units__lte=F("reorder_level"))
            .count()
        )
    return {
        "available_units": total_units,
        "available_products": active_products.filter(sellable_units__gt=0).count(),
        "sold_retail_units": sold_units[Sale.Mode.RETAIL],
        "sold_wholesale_units": sold_units[Sale.Mode.WHOLESALE],
        "sold_units": sum(sold_units.values()),
        "expired_batches": expired_batches.count(),
        "expiring_14_batches": expiring_14_batches.count(),
        "expiring_30_90_batches": expiring_30_90_batches.count(),
        "expiring_15_30_batches": expiring_15_30_batches.count(),
        "expiring_31_90_batches": expiring_31_90_batches.count(),
        "low_stock_products": low_stock_count,
    }


def financial_totals(queryset):
    totals = queryset.filter(
        status=Sale.Status.COMPLETED,
        created_at__date__gte=financial_reporting_start_date(),
    ).aggregate(
        revenue=Sum("items__revenue"),
        cost=Sum("items__cost"),
    )
    revenue = (totals["revenue"] or Decimal("0.00")).quantize(Decimal("0.01"))
    cost = (totals["cost"] or Decimal("0.00")).quantize(Decimal("0.01"))
    return {
        "revenue": revenue,
        "profit": max(Decimal("0.00"), revenue - cost),
    }


def financial_reporting_start_date():
    return FinancialReportingSettings.objects.get(pk=1).start_date
