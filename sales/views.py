from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from html import escape
from io import BytesIO
from pathlib import Path

import reportlab
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.contrib.auth.views import LoginView
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import (
    MedicineForm,
    ProductPricingForm,
    StaffEditForm,
    StaffForm,
    StaffProfileForm,
    StaffRoleForm,
    ShopForm,
    StaffAuthenticationForm,
    StockBatchEditForm,
    StockInForm,
    staff_role_choices,
)
from .models import (
    AuditLog,
    Medicine,
    Product,
    Sale,
    SaleItem,
    Shop,
    StockBatch,
    UserProfile,
    ensure_shop_products,
)
from .services import (
    complete_draft_sale,
    create_sale,
    financial_totals,
    financial_reporting_start_date,
    inventory_kpis,
    reverse_sale,
    sale_completed_at,
    sales_summary,
    sellable_products,
)


def profile_for(user):
    if not user.is_authenticated:
        return None
    try:
        return user.profile
    except UserProfile.DoesNotExist:
        return None


def is_owner(user):
    profile = profile_for(user)
    return bool(profile and profile.role == UserProfile.Role.OWNER)


def can_manage(user):
    profile = profile_for(user)
    if profile is not None:
        return profile.can_manage
    return user.is_superuser


def require_owner(user):
    if not is_owner(user):
        raise PermissionDenied


def require_staff_profile(user):
    if profile_for(user) is None:
        raise PermissionDenied


def accessible_shops(user):
    if is_owner(user):
        return Shop.objects.filter(is_active=True)
    profile = profile_for(user)
    if profile is None:
        return Shop.objects.none()
    return profile.shops.filter(is_active=True)


def require_shop_access(user, shop):
    if not shop.is_active or not accessible_shops(user).filter(pk=shop.pk).exists():
        raise PermissionDenied


def default_accessible_shop(user):
    shops = accessible_shops(user)
    if is_owner(user):
        main_shop = shops.filter(name="Main Chemist").first()
        if main_shop is not None:
            return main_shop
    shop = shops.order_by("name", "pk").first()
    if shop is None:
        raise PermissionDenied
    return shop


def allowed_mode(user, mode):
    if is_owner(user):
        return True
    profile = profile_for(user)
    if profile is None:
        return False
    return (
        mode == Sale.Mode.RETAIL
        and profile.role in {UserProfile.Role.RETAIL_CASHIER, UserProfile.Role.DUAL_SALES}
    ) or (
        mode == Sale.Mode.WHOLESALE
        and profile.role
        in {UserProfile.Role.WHOLESALE_CLERK, UserProfile.Role.DUAL_SALES}
    )


def home(request):
    if not request.user.is_authenticated:
        return redirect("login")
    if can_manage(request.user):
        return redirect("management")
    return redirect("sales_home")


class SuevaLoginView(LoginView):
    template_name = "registration/login.html"
    redirect_authenticated_user = True
    authentication_form = StaffAuthenticationForm


@login_required
def sales_home(request):
    if can_manage(request.user):
        return redirect("management")
    profile = profile_for(request.user)
    if profile is None:
        raise PermissionDenied
    shop = default_accessible_shop(request.user)
    if profile.role == UserProfile.Role.WHOLESALE_CLERK:
        return redirect(
            "shop_sales_mode", shop_id=shop.pk, mode=Sale.Mode.WHOLESALE
        )
    if profile.role in {
        UserProfile.Role.RETAIL_CASHIER,
        UserProfile.Role.DUAL_SALES,
    }:
        return redirect("shop_sales_mode", shop_id=shop.pk, mode=Sale.Mode.RETAIL)
    raise PermissionDenied


@login_required
def staff_overview(request):
    require_staff_profile(request.user)
    today = timezone.localdate()
    shop_ids = list(accessible_shops(request.user).values_list("pk", flat=True))
    stats = inventory_kpis(shop_ids=shop_ids, today=today)
    low_stock = [
        row
        for row in _stock_product_rows(today, shop_ids=shop_ids)
        if 0 < row["stock_units"] <= row["reorder_level"]
    ][:8]
    return render(
        request,
        "staff/overview.html",
        {"today": today, "stats": stats, "low_stock": low_stock},
    )


@login_required
def staff_shared_stats(request):
    require_staff_profile(request.user)
    shop_ids = list(accessible_shops(request.user).values_list("pk", flat=True))
    return JsonResponse(inventory_kpis(shop_ids=shop_ids, today=timezone.localdate()))


@login_required
def staff_sale_history(request):
    require_staff_profile(request.user)
    shops = accessible_shops(request.user)
    return render(
        request,
        "staff/sales_history.html",
        {
            "sales": _sales_history_rows(shops),
            "is_owner": is_owner(request.user),
        },
    )


def _sales_history_rows(shops=None):
    sale_queryset = Sale.objects.filter(status=Sale.Status.COMPLETED)
    if shops is not None:
        sale_queryset = sale_queryset.filter(shop__in=shops)
    sales = list(
        sale_queryset.values(
            "id",
            "mode",
            "customer_name",
            "customer_phone",
            "payment_mode",
            "created_at",
            "sold_by__username",
            "shop__name",
        )
    )
    items_by_sale = defaultdict(list)
    for item in SaleItem.objects.filter(
        sale_id__in=[sale["id"] for sale in sales]
    ).values(
        "sale_id",
        "product_name",
        "quantity",
        "quantity_base_units",
        "sales_unit",
        "revenue",
    ):
        items_by_sale[item.pop("sale_id")].append(item)
    for sale in sales:
        sale["items"] = items_by_sale[sale["id"]]
        sale["total"] = sum(
            (item["revenue"] for item in sale["items"]), Decimal("0.00")
        )
    return sales


@login_required
def owner_print_sales_history(request):
    require_owner(request.user)
    return render(
        request,
        "staff/sales_history_print.html",
        {"sales": _sales_history_rows()},
    )


@login_required
def shop_list(request):
    require_owner(request.user)
    shops = Shop.objects.annotate(
        stock_batch_count=Count("stock_batches", distinct=True),
        sale_count=Count("sales", distinct=True),
        staff_count=Count("staff_profiles", distinct=True),
    )
    return render(request, "management/shops.html", {"shops": shops})


@login_required
def shop_create(request):
    require_owner(request.user)
    form = ShopForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            shop = form.save()
            ensure_shop_products(shop)
        AuditLog.objects.create(
            actor=request.user,
            action="shop",
            details=f"Created shop {shop.name}",
        )
        messages.success(request, f"{shop.name} is ready to receive stock and sales.")
        return redirect("shops")
    return render(
        request,
        "management/form.html",
        {"form": form, "title": "Add shop", "cancel_url": "shops"},
    )


@login_required
def shop_edit(request, shop_id):
    require_owner(request.user)
    shop = get_object_or_404(Shop, pk=shop_id)
    form = ShopForm(request.POST or None, instance=shop)
    if request.method == "POST" and form.is_valid():
        updated_shop = form.save()
        ensure_shop_products(updated_shop)
        AuditLog.objects.create(
            actor=request.user,
            action="shop",
            details=f"Updated shop {updated_shop.name}",
        )
        messages.success(request, f"{updated_shop.name} was updated.")
        return redirect("shops")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Edit shop · {shop.name}",
            "cancel_url": "shops",
        },
    )


@login_required
@require_POST
def shop_deactivate(request, shop_id):
    require_owner(request.user)
    with transaction.atomic():
        shop = get_object_or_404(
            Shop.objects.select_for_update(),
            pk=shop_id,
        )
        if shop.is_active:
            shop.is_active = False
            shop.save(update_fields=["is_active", "updated_at"])
            AuditLog.objects.create(
                actor=request.user,
                action="shop",
                details=f"Deactivated shop {shop.name}",
            )
            messages.success(
                request,
                f"{shop.name} was deactivated. Its inventory and sales history "
                "are preserved. You can now delete it permanently or reactivate it.",
            )
        else:
            messages.info(request, f"{shop.name} is already deactivated.")
    return redirect("shops")


@login_required
@require_POST
def shop_delete(request, shop_id):
    require_owner(request.user)
    with transaction.atomic():
        shop = get_object_or_404(
            Shop.objects.select_for_update(),
            pk=shop_id,
        )
        if shop.is_active:
            messages.error(
                request,
                "Deactivate this shop before permanently deleting it.",
            )
            return redirect("shops")
        shop_name = shop.name
        shop.sales.all().delete()
        shop.stock_batches.all().delete()
        shop.products.all().delete()
        shop.delete()
        AuditLog.objects.create(
            actor=request.user,
            action="shop",
            details=f"Permanently deleted shop {shop_name} and its sales and inventory records.",
        )
    messages.success(
        request,
        f"{shop_name} and its shop-specific products, stock, sales history, "
        "and staff assignments were permanently deleted. Audit logs and the "
        "shared medicine catalog were retained.",
    )
    return redirect("shops")


@login_required
def staff_profile(request):
    require_staff_profile(request.user)
    form = StaffProfileForm(request.POST or None, instance=request.user)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Your profile details have been updated.")
        return redirect("staff_profile")
    return render(
        request,
        "accounts/profile.html",
        {"form": form},
    )


@login_required
def staff_password_change(request):
    require_staff_profile(request.user)
    form_class = SetPasswordForm if is_owner(request.user) else PasswordChangeForm
    form = form_class(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        update_session_auth_hash(request, user)
        messages.success(request, "Your password has been changed.")
        return redirect("staff_profile")
    return render(request, "accounts/password_change.html", {"form": form})


def _recent_sale_rows(user, mode, shop):
    rows = (
        Sale.objects.filter(
            sold_by=user,
            shop=shop,
            mode=mode,
            status=Sale.Status.COMPLETED,
        )
        .annotate(
            total=Coalesce(Sum("items__revenue"), Value(Decimal("0.00"))),
            item_count=Count("items"),
        )
        .values("id", "customer_name", "created_at", "total", "item_count")[:8]
    )
    return list(rows)


@login_required
def sales_mode(request, mode, shop_id=None):
    if mode not in Sale.Mode.values or not allowed_mode(request.user, mode):
        raise PermissionDenied
    if shop_id is not None:
        shop = get_object_or_404(Shop, pk=shop_id)
    else:
        shop = default_accessible_shop(request.user)
    require_shop_access(request.user, shop)
    products = sellable_products(mode, shop=shop)
    recent_sales = _recent_sale_rows(request.user, mode, shop)
    drafts = []
    if mode == Sale.Mode.WHOLESALE:
        drafts = list(
            Sale.objects.filter(
                shop=shop,
                mode=mode,
                status=Sale.Status.DRAFT,
                sold_by=request.user,
            )
            .annotate(total=Coalesce(Sum("items__revenue"), Value(Decimal("0.00"))))
            .values(
                "id",
                "customer_name",
                "customer_phone",
                "created_at",
                "total",
            )[:10]
        )
    profile = profile_for(request.user)
    context = {
        "mode": mode,
        "shop": shop,
        "shops": accessible_shops(request.user),
        "products": products,
        "recent_sales": recent_sales,
        "drafts": drafts,
        "can_switch": is_owner(request.user)
        or (profile is not None and profile.role == UserProfile.Role.DUAL_SALES),
        "can_manage": can_manage(request.user),
    }
    return render(request, "sales/dashboard.html", context)


@login_required
def sale_create(request, mode, shop_id=None):
    if mode not in Sale.Mode.values or not allowed_mode(request.user, mode):
        raise PermissionDenied
    shop = get_object_or_404(Shop, pk=shop_id) if shop_id else default_accessible_shop(request.user)
    require_shop_access(request.user, shop)
    if request.method != "POST":
        return redirect("shop_sales_mode", shop_id=shop.pk, mode=mode)

    product_ids = request.POST.getlist("product_ids")
    quantities = request.POST.getlist("quantities")
    lines = []
    try:
        if not product_ids or len(product_ids) != len(quantities):
            raise ValidationError("Add at least one product to the sale.")
        for product_id, raw_quantity in zip(product_ids, quantities):
            if not product_id and not raw_quantity:
                continue
            if not product_id or not raw_quantity:
                raise ValidationError("Complete each product and quantity row.")
            quantity = int(raw_quantity)
            lines.append((int(product_id), quantity))
        order_status = request.POST.get(
            "order_status", Sale.Status.COMPLETED
        )
        if mode != Sale.Mode.WHOLESALE and order_status != Sale.Status.COMPLETED:
            raise ValidationError("Only wholesale orders can be held as drafts.")
        sale = create_sale(
            actor=request.user,
            mode=mode,
            customer_name=request.POST.get("customer_name", ""),
            customer_phone=request.POST.get("customer_phone", ""),
            lines=lines,
            payment_mode=request.POST.get("payment_mode", Sale.PaymentMode.CASH),
            status=order_status,
            shop=shop,
        )
    except (ValidationError, ValueError) as exc:
        error = (
            exc.messages[0]
            if isinstance(exc, ValidationError)
            else "Enter a valid product and quantity."
        )
        messages.error(request, error)
        return redirect("shop_sales_mode", shop_id=shop.pk, mode=mode)
    if sale.status == Sale.Status.DRAFT:
        messages.success(
            request, "Draft saved. No stock was reserved; retail sales can continue."
        )
        return redirect(
            "shop_sales_mode", shop_id=shop.pk, mode=Sale.Mode.WHOLESALE
        )
    return redirect("sale_receipt", sale_id=sale.pk)


@login_required
@require_POST
def draft_complete(request, sale_id):
    sale = get_object_or_404(
        Sale, pk=sale_id, mode=Sale.Mode.WHOLESALE, status=Sale.Status.DRAFT
    )
    if not allowed_mode(request.user, Sale.Mode.WHOLESALE):
        raise PermissionDenied
    require_shop_access(request.user, sale.shop)
    if sale.sold_by_id != request.user.id and not is_owner(request.user):
        raise PermissionDenied
    try:
        complete_draft_sale(sale=sale, actor=request.user)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect(
            "shop_sales_mode", shop_id=sale.shop_id, mode=Sale.Mode.WHOLESALE
        )
    return redirect("sale_receipt", sale_id=sale.pk)


def _sale_receipt_data(request, sale_id):
    sale = get_object_or_404(
        Sale.objects.select_related("sold_by").prefetch_related("items"),
        pk=sale_id,
    )
    if sale.sold_by_id != request.user.id and not is_owner(request.user):
        raise PermissionDenied
    if not allowed_mode(request.user, sale.mode):
        raise PermissionDenied
    require_shop_access(request.user, sale.shop)
    total = sale.items.aggregate(total=Sum("revenue"))["total"] or Decimal("0.00")
    lines = list(
        sale.items.values(
            "product_name",
            "quantity",
            "sales_unit",
            "unit_price",
            "revenue",
        )
    )
    receipt = {
        "id": sale.pk,
        "mode": sale.mode,
        "shop": sale.shop,
        "status": sale.status,
        "payment_mode": sale.get_payment_mode_display(),
        "customer_name": sale.customer_name,
        "customer_phone": sale.customer_phone,
        "created_at": sale.created_at,
        "sold_by_name": sale.sold_by.get_full_name() or sale.sold_by.username,
        "total": total,
        "lines": lines,
    }
    return receipt


@login_required
def sale_receipt(request, sale_id):
    receipt = _sale_receipt_data(request, sale_id)
    return render(request, "sales/receipt.html", {"sale": receipt})


def _register_receipt_fonts():
    if "SuevaReceipt" in pdfmetrics.getRegisteredFontNames():
        return
    font_dir = Path(reportlab.__file__).parent / "fonts"
    pdfmetrics.registerFont(TTFont("SuevaReceipt", str(font_dir / "Vera.ttf")))
    pdfmetrics.registerFont(TTFont("SuevaReceipt-Bold", str(font_dir / "VeraBd.ttf")))


def _receipt_pdf(receipt):
    _register_receipt_fonts()
    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=f"Sueva Enterprises receipt #{receipt['id']}",
        author="Sueva Enterprises",
    )
    base_styles = getSampleStyleSheet()
    styles = {
        "brand": ParagraphStyle(
            "ReceiptBrand",
            parent=base_styles["Title"],
            fontName="SuevaReceipt-Bold",
            fontSize=19,
            leading=23,
            textColor=colors.HexColor("#195c4b"),
            alignment=TA_CENTER,
            spaceAfter=3,
        ),
        "subtitle": ParagraphStyle(
            "ReceiptSubtitle",
            parent=base_styles["Normal"],
            fontName="SuevaReceipt",
            fontSize=10,
            leading=14,
            alignment=TA_CENTER,
            textColor=colors.HexColor("#52615c"),
            spaceAfter=14,
        ),
        "body": ParagraphStyle(
            "ReceiptBody",
            parent=base_styles["Normal"],
            fontName="SuevaReceipt",
            fontSize=9,
            leading=13,
            textColor=colors.HexColor("#1d2925"),
        ),
        "small": ParagraphStyle(
            "ReceiptSmall",
            parent=base_styles["Normal"],
            fontName="SuevaReceipt",
            fontSize=8,
            leading=11,
            textColor=colors.HexColor("#52615c"),
        ),
        "table_header": ParagraphStyle(
            "ReceiptTableHeader",
            parent=base_styles["Normal"],
            fontName="SuevaReceipt-Bold",
            fontSize=8,
            leading=10,
            textColor=colors.white,
        ),
        "table_body": ParagraphStyle(
            "ReceiptTableBody",
            parent=base_styles["Normal"],
            fontName="SuevaReceipt",
            fontSize=8,
            leading=11,
            textColor=colors.HexColor("#1d2925"),
        ),
        "right": ParagraphStyle(
            "ReceiptRight",
            parent=base_styles["Normal"],
            fontName="SuevaReceipt",
            fontSize=8,
            leading=11,
            alignment=TA_RIGHT,
            textColor=colors.HexColor("#1d2925"),
        ),
        "total": ParagraphStyle(
            "ReceiptTotal",
            parent=base_styles["Normal"],
            fontName="SuevaReceipt-Bold",
            fontSize=10,
            leading=13,
            alignment=TA_RIGHT,
            textColor=colors.HexColor("#195c4b"),
        ),
    }

    def paragraph(value, style):
        return Paragraph(escape(str(value)), styles[style])

    def format_money(value, places=2, trim=False):
        formatted = f"{Decimal(value):,.{places}f}"
        if trim and "." in formatted:
            formatted = formatted.rstrip("0").rstrip(".")
        return formatted

    subtitle = (
        "Wholesale delivery note / invoice"
        if receipt["mode"] == Sale.Mode.WHOLESALE
        else "Retail receipt"
    )
    created_at = timezone.localtime(receipt["created_at"])
    story = [
        paragraph("Sueva Enterprises", "brand"),
        paragraph(subtitle, "subtitle"),
    ]
    metadata = [
        [
            paragraph("Invoice", "small"),
            paragraph(f"#{receipt['id']}", "body"),
            paragraph("Shop", "small"),
            paragraph(receipt["shop"].name, "body"),
        ],
        [
            paragraph("Date", "small"),
            paragraph(created_at.strftime("%d %b %Y, %H:%M"), "body"),
            paragraph("Served by", "small"),
            paragraph(receipt["sold_by_name"], "body"),
        ],
        [
            paragraph("Payment", "small"),
            paragraph(receipt["payment_mode"], "body"),
            paragraph("Status", "small"),
            paragraph(
                "Draft · no stock reserved"
                if receipt["status"] == Sale.Status.DRAFT
                else "Completed",
                "body",
            ),
        ],
    ]
    metadata_table = Table(metadata, colWidths=[22 * mm, 55 * mm, 25 * mm, 68 * mm])
    metadata_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f3f7f5")),
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#dce7e1")),
            ]
        )
    )
    story.extend([metadata_table, Spacer(1, 12)])
    if receipt["customer_name"]:
        customer = receipt["customer_name"]
        if receipt["customer_phone"]:
            customer = f"{customer} · {receipt['customer_phone']}"
        story.extend(
            [
                paragraph(f"Customer / clinic: {customer}", "body"),
                Spacer(1, 10),
            ]
        )

    rows = [[
        paragraph("Item", "table_header"),
        paragraph("Qty", "table_header"),
        paragraph("Price (KSh)", "table_header"),
        paragraph("Amount (KSh)", "table_header"),
    ]]
    for item in receipt["lines"]:
        rows.append(
            [
                paragraph(item["product_name"], "table_body"),
                paragraph(f'{item["quantity"]} {item["sales_unit"]}', "table_body"),
                paragraph(format_money(item["unit_price"], 6, trim=True), "right"),
                paragraph(format_money(item["revenue"]), "right"),
            ]
        )
    rows.append(
        [
            "",
            "",
            paragraph("Total", "total"),
            paragraph(f'KSh {format_money(receipt["total"])}', "total"),
        ]
    )
    items_table = Table(
        rows,
        colWidths=[195, 57, 82, document.width - 334],
        repeatRows=1,
        hAlign="LEFT",
    )
    items_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#195c4b")),
                ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f3f7f5")),
                ("LINEBELOW", (0, 0), (-1, 0), 0.7, colors.HexColor("#195c4b")),
                ("LINEBELOW", (0, 1), (-1, -2), 0.35, colors.HexColor("#dce7e1")),
                ("LINEABOVE", (0, -1), (-1, -1), 0.7, colors.HexColor("#195c4b")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (1, 0), (1, -1), "LEFT"),
                ("LEFTPADDING", (0, 0), (-1, -1), 7),
                ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ("SPAN", (0, -1), (1, -1)),
            ]
        )
    )
    story.extend([items_table, Spacer(1, 14)])
    note = (
        "Please verify quantities and batch expiry on delivery. Thank you for your business."
        if receipt["mode"] == Sale.Mode.WHOLESALE
        else "Thank you. Get well soon."
    )
    story.append(Paragraph(escape(note), styles["small"]))
    document.build(story)
    return buffer.getvalue()


@login_required
def sale_receipt_pdf(request, sale_id):
    receipt = _sale_receipt_data(request, sale_id)
    filename = f"sueva-receipt-{receipt['id']}-{receipt['mode']}.pdf"
    response = HttpResponse(_receipt_pdf(receipt), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    return response


def _stock_product_rows(today, *, shop_ids=None):
    shops = Shop.objects.filter(is_active=True)
    if shop_ids is not None:
        shops = shops.filter(pk__in=shop_ids)
    rows = []
    for shop in shops.values("id", "name"):
        stock_filter = Q(
            batches__shop_id=shop["id"],
            batches__status=StockBatch.Status.ACTIVE,
            batches__expiry_date__gt=today,
        )
        shop_rows = Product.objects.filter(
            active=True,
            medicine__active=True,
            shop_id=shop["id"],
        ).annotate(
            stock_units=Coalesce(
                Sum("batches__quantity_remaining", filter=stock_filter), Value(0)
            )
        ).values(
            "id",
            "medicine__name",
            "medicine__sku",
            "medicine__base_unit",
            "medicine__pack_unit",
            "medicine__units_per_pack",
            "reorder_level",
            "stock_units",
        )
        for row in shop_rows:
            row["name"] = row.pop("medicine__name")
            row["sku"] = row.pop("medicine__sku")
            row["base_unit"] = row.pop("medicine__base_unit")
            row["pack_unit"] = row.pop("medicine__pack_unit")
            row["units_per_pack"] = row.pop("medicine__units_per_pack")
            row["shop_id"] = shop["id"]
            row["shop_name"] = shop["name"]
            rows.append(row)
    return sorted(rows, key=lambda row: (row["name"], row["shop_name"]))


def _shop_stock_rows(today):
    sellable_batches = Q(
        stock_batches__status=StockBatch.Status.ACTIVE,
        stock_batches__quantity_remaining__gt=0,
        stock_batches__expiry_date__gt=today,
        stock_batches__product__active=True,
        stock_batches__product__medicine__active=True,
    )
    return list(
        Shop.objects.filter(is_active=True)
        .annotate(
            available_units=Coalesce(
                Sum(
                    "stock_batches__quantity_remaining",
                    filter=sellable_batches,
                ),
                Value(0),
            ),
            available_products=Count(
                "stock_batches__product",
                filter=sellable_batches,
                distinct=True,
            ),
            stock_value=Coalesce(
                Sum(
                    ExpressionWrapper(
                        F("stock_batches__quantity_remaining")
                        * F("stock_batches__buying_price_per_base_unit"),
                        output_field=DecimalField(max_digits=20, decimal_places=2),
                    ),
                    filter=sellable_batches,
                ),
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=20, decimal_places=2),
            ),
            retail_stock_value=Coalesce(
                Sum(
                    ExpressionWrapper(
                        F("stock_batches__quantity_remaining")
                        * F("stock_batches__product__retail_selling_price"),
                        output_field=DecimalField(max_digits=20, decimal_places=2),
                    ),
                    filter=sellable_batches,
                ),
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=20, decimal_places=2),
            ),
            wholesale_stock_value=Coalesce(
                Sum(
                    ExpressionWrapper(
                        F("stock_batches__quantity_remaining")
                        * F("stock_batches__product__wholesale_selling_price"),
                        output_field=DecimalField(max_digits=20, decimal_places=6),
                    ),
                    filter=sellable_batches,
                ),
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=20, decimal_places=6),
            ),
        )
        .values(
            "id",
            "name",
            "available_units",
            "available_products",
            "stock_value",
            "retail_stock_value",
            "wholesale_stock_value",
        )
    )


def _shop_alert_rows(alert_type, today, shop_ids):
    shops = Shop.objects.filter(pk__in=shop_ids, is_active=True).order_by("name")
    stock_rows = {
        row["id"]: row for row in _shop_stock_rows(today)
    } if alert_type == "available-stock" else {}
    cards = []
    for shop in shops:
        card = {"id": shop.pk, "name": shop.name}
        if alert_type == "available-stock":
            card.update(stock_rows.get(shop.pk, {}))
        elif alert_type in {"sold-today", "sold-month"}:
            sales = Sale.objects.filter(
                shop=shop,
                status=Sale.Status.COMPLETED,
            )
            if alert_type == "sold-today":
                sales = sales.filter(created_at__date=today)
            else:
                sales = sales.filter(created_at__date__gte=today.replace(day=1))
            totals = SaleItem.objects.filter(sale__in=sales).aggregate(
                units=Coalesce(Sum("quantity_base_units"), Value(0)),
                lines=Count("pk"),
            )
            card.update(
                sold_units=totals["units"],
                sold_lines=totals["lines"],
            )
        elif alert_type in {"profit-today", "profit-month"}:
            sales = Sale.objects.filter(shop=shop, status=Sale.Status.COMPLETED)
            if alert_type == "profit-today":
                sales = sales.filter(created_at__date=today)
            else:
                sales = sales.filter(
                    created_at__date__gte=today.replace(day=1),
                    created_at__date__lte=today,
                )
            totals = financial_totals(sales)
            card.update(
                revenue=totals["revenue"],
                profit=totals["profit"],
            )
        elif alert_type == "low-stock":
            low_stock = [
                row
                for row in _stock_product_rows(today, shop_ids=[shop.pk])
                if 0 < row["stock_units"] <= row["reorder_level"]
            ]
            card["low_stock_products"] = len(low_stock)
        elif alert_type == "expired":
            batches = StockBatch.objects.filter(
                shop=shop,
                status=StockBatch.Status.ACTIVE,
                quantity_remaining__gt=0,
                expiry_date__lte=today,
            )
            totals = batches.aggregate(
                batches=Count("pk"),
                units=Coalesce(Sum("quantity_remaining"), Value(0)),
            )
            card.update(batch_count=totals["batches"], units=totals["units"])
        else:
            days = {
                "expiring-14": (1, 14),
                "expiring-30": (15, 30),
                "expiring-90": (31, 90),
            }[alert_type]
            batches = StockBatch.objects.filter(
                shop=shop,
                status=StockBatch.Status.ACTIVE,
                quantity_remaining__gt=0,
                expiry_date__gt=today + timedelta(days=days[0] - 1),
                expiry_date__lte=today + timedelta(days=days[1]),
            )
            totals = batches.aggregate(
                batches=Count("pk"),
                units=Coalesce(Sum("quantity_remaining"), Value(0)),
            )
            card.update(batch_count=totals["batches"], units=totals["units"])
        cards.append(card)
    return cards


@login_required
def management(request):
    if not can_manage(request.user):
        raise PermissionDenied
    today = timezone.localdate()
    shop_ids = list(accessible_shops(request.user).values_list("pk", flat=True))
    stats = inventory_kpis(shop_ids=shop_ids, today=today)
    low_stock = [
        row
        for row in _stock_product_rows(today, shop_ids=shop_ids)
        if row["stock_units"] <= row["reorder_level"]
    ][:8]
    expiring_soon = list(
        StockBatch.objects.filter(
            status=StockBatch.Status.ACTIVE,
            quantity_remaining__gt=0,
            shop_id__in=shop_ids,
            expiry_date__gt=today,
            expiry_date__lte=today + timedelta(days=90),
        )
        .select_related("product")
        .order_by("product__medicine__name", "expiry_date", "pk")
        .values(
            "id",
            "product__medicine__name",
            "product__medicine__base_unit",
            "batch_code",
            "quantity_remaining",
            "expiry_date",
            "shop__name",
        )[:8]
    )
    for row in expiring_soon:
        row["within_30_days"] = row["expiry_date"] <= today + timedelta(days=30)
    context = {
        "today": today,
        "stats": stats,
        "low_stock": low_stock,
        "expiring_soon": expiring_soon,
        "recent_audit": AuditLog.objects.select_related("actor")[:8],
        "is_owner": is_owner(request.user),
    }
    if is_owner(request.user):
        context["shop_count"] = Shop.objects.filter(is_active=True).count()
        context["shop_stock_cards"] = _shop_stock_rows(today)
        stats["retail_stock_value"] = sum(
            (row["retail_stock_value"] for row in context["shop_stock_cards"]),
            Decimal("0.00"),
        )
        stats["wholesale_stock_value"] = sum(
            (row["wholesale_stock_value"] for row in context["shop_stock_cards"]),
            Decimal("0.00"),
        )
    if is_owner(request.user):
        context["financial_reporting_start_date"] = (
            financial_reporting_start_date()
        )
        now = timezone.now()
        recent_sales = list(
            Sale.objects.filter(
                status__in=[Sale.Status.COMPLETED, Sale.REVERSED_STATUS]
            )
            .select_related("shop", "sold_by")
            .prefetch_related("items")
            .order_by("-created_at")[:10]
        )
        for sale in recent_sales:
            completed_at = sale_completed_at(sale)
            sale.dashboard_total = sum(
                (item.revenue for item in sale.items.all()), Decimal("0.00")
            )
            sale.undo_available = (
                sale.status == Sale.Status.COMPLETED
                and completed_at <= now
                and now - completed_at <= timedelta(hours=2)
            )
        context["recent_sales"] = recent_sales
        today_sales = Sale.objects.filter(created_at__date=today)
        month_start = today.replace(day=1)
        month_sales = Sale.objects.filter(
            status=Sale.Status.COMPLETED,
            created_at__date__gte=month_start,
            created_at__date__lte=today,
        )
        stats["month_sold_units"] = SaleItem.objects.filter(
            sale__in=month_sales
        ).aggregate(units=Coalesce(Sum("quantity_base_units"), Value(0)))["units"]
        stats.update(
            {
                "today_financials": financial_totals(today_sales),
                "month_financials": financial_totals(month_sales),
            }
        )
        context["today_split"] = sales_summary(today_sales)
    return render(request, "management/dashboard.html", context)


@login_required
@require_POST
def sale_undo(request, sale_id):
    require_owner(request.user)
    get_object_or_404(Sale, pk=sale_id)
    try:
        sale = reverse_sale(sale_id=sale_id, actor=request.user)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    else:
        messages.success(
            request,
            f"Sale #{sale.pk} was undone and its stock was returned to the original batches.",
        )
    return redirect("management")


@login_required
def management_stats(request):
    if not can_manage(request.user):
        raise PermissionDenied
    today = timezone.localdate()
    shop_ids = list(accessible_shops(request.user).values_list("pk", flat=True))
    stats = inventory_kpis(shop_ids=shop_ids, today=today)
    if is_owner(request.user):
        stats["shop_count"] = Shop.objects.filter(is_active=True).count()
        stats["shop_stock"] = _shop_stock_rows(today)
        stats["retail_stock_value"] = sum(
            (row["retail_stock_value"] for row in stats["shop_stock"]),
            Decimal("0.00"),
        )
        stats["wholesale_stock_value"] = sum(
            (row["wholesale_stock_value"] for row in stats["shop_stock"]),
            Decimal("0.00"),
        )
        stats["financial_reporting_start_date"] = (
            financial_reporting_start_date().isoformat()
        )
        month_start = today.replace(day=1)
        month_sales = Sale.objects.filter(
            status=Sale.Status.COMPLETED,
            created_at__date__gte=month_start,
            created_at__date__lte=today,
        )
        stats["month_sold_units"] = SaleItem.objects.filter(
            sale__in=month_sales
        ).aggregate(units=Coalesce(Sum("quantity_base_units"), Value(0)))["units"]
        stats["today_financials"] = financial_totals(
            Sale.objects.filter(created_at__date=today)
        )
        stats["month_financials"] = financial_totals(month_sales)
        stats["today_split"] = sales_summary(
            Sale.objects.filter(created_at__date=today)
        )
    return JsonResponse(stats)


@login_required
def inventory_alert(request, alert_type, shop_id=None):
    if profile_for(request.user) is None:
        raise PermissionDenied
    today = timezone.localdate()
    titles = {
        "available-stock": "Available stock",
        "sold-today": "Today's sold stock",
        "sold-month": "This month's sold stock",
        "expired": "Expired & quarantine",
        "expiring-14": "Expiring within 14 days",
        "expiring-30": "Expiring in 15–30 days",
        "expiring-90": "Expiring in 31–90 days",
        "expiring-30-90": "Expiring in 30–90 days",
        "low-stock": "Medicines to reorder",
        "profit-today": "Today's profit breakdown",
        "profit-month": "This month's profit breakdown",
    }
    if alert_type not in titles:
        raise PermissionDenied
    profit_alert = alert_type in {"profit-today", "profit-month"}
    if profit_alert:
        require_owner(request.user)
        context_financial_start_date = financial_reporting_start_date()
    else:
        context_financial_start_date = None
    shop_ids = list(accessible_shops(request.user).values_list("pk", flat=True))
    selected_shop = (
        get_object_or_404(accessible_shops(request.user), pk=shop_id)
        if shop_id is not None
        else None
    )

    context = {
        "title": (
            f"Available stock · {selected_shop.name}"
            if alert_type == "available-stock" and selected_shop is not None
            else titles[alert_type]
        ),
        "alert_type": alert_type,
        "today": today,
        "can_manage": can_manage(request.user),
        "is_owner": is_owner(request.user),
        "selected_shop": selected_shop,
        "financial_reporting_start_date": context_financial_start_date,
    }
    shop_picker_alerts = {
        "available-stock",
        "sold-today",
        "sold-month",
        "profit-today",
        "profit-month",
        "low-stock",
        "expired",
        "expiring-14",
        "expiring-30",
        "expiring-90",
    }
    if (
        is_owner(request.user)
        and selected_shop is None
        and alert_type in shop_picker_alerts
    ):
        context["show_shop_picker"] = True
        context["shop_alert_cards"] = _shop_alert_rows(alert_type, today, shop_ids)
        if alert_type == "available-stock":
            context["shop_stock_cards"] = context["shop_alert_cards"]
        return render(request, "management/alert.html", context)
    visible_shop_ids = [selected_shop.pk] if selected_shop is not None else shop_ids
    if alert_type == "available-stock":
        batches = StockBatch.objects.filter(
            status=StockBatch.Status.ACTIVE,
            quantity_remaining__gt=0,
            expiry_date__gt=today,
            product__active=True,
            product__medicine__active=True,
            shop_id__in=visible_shop_ids,
        )
        search = request.GET.get("q", "").strip()
        if search:
            batches = batches.filter(
                Q(product__medicine__name__icontains=search)
                | Q(product__medicine__sku__icontains=search)
                | Q(batch_code__icontains=search)
            )
        context["batches"] = batches.order_by(
            "product__medicine__name", "expiry_date", "pk"
        ).values(
            "product__medicine__name",
            "product__medicine__sku",
            "product__medicine__base_unit",
            "batch_code",
            "quantity_remaining",
            "expiry_date",
            "location__name",
            "shop__name",
        )
        context["query"] = search
    elif alert_type in {"sold-today", "sold-month"}:
        sale_items = SaleItem.objects.filter(
            sale__status=Sale.Status.COMPLETED,
            sale__shop_id__in=visible_shop_ids,
        )
        if alert_type == "sold-today":
            sale_items = sale_items.filter(sale__created_at__date=today)
        else:
            sale_items = sale_items.filter(
                sale__created_at__date__gte=today.replace(day=1),
                sale__created_at__date__lte=today,
            )
        context["sold_items"] = sale_items.order_by(
            "product_name", "sale__created_at", "pk"
        ).values(
            "sale_id",
            "sale__mode",
            "sale__customer_name",
            "sale__sold_by__username",
            "sale__created_at",
            "sale__shop__name",
            "product_name",
            "quantity",
            "quantity_base_units",
            "sales_unit",
            "revenue",
        )
    elif alert_type == "expired":
        context["batches"] = StockBatch.objects.filter(
            status=StockBatch.Status.ACTIVE,
            quantity_remaining__gt=0,
            expiry_date__lte=today,
            shop_id__in=visible_shop_ids,
        ).order_by("product__medicine__name", "expiry_date", "pk").values(
            "id",
            "product__medicine__name",
            "product__medicine__sku",
            "product__medicine__base_unit",
            "batch_code",
            "quantity_remaining",
            "expiry_date",
            "location__name",
            "shop__name",
        )
        context["quarantined_batches"] = StockBatch.objects.filter(
            status=StockBatch.Status.QUARANTINED,
            quantity_remaining__gt=0,
            expiry_date__lte=today,
            shop_id__in=visible_shop_ids,
        ).order_by("product__medicine__name", "expiry_date", "pk").values(
            "product__medicine__name",
            "product__medicine__sku",
            "product__medicine__base_unit",
            "batch_code",
            "quantity_remaining",
            "expiry_date",
            "location__name",
            "shop__name",
        )
    elif alert_type in {"expiring-14", "expiring-30", "expiring-90", "expiring-30-90"}:
        date_window = {
            "expiring-14": (today, today + timedelta(days=14)),
            "expiring-30": (today + timedelta(days=14), today + timedelta(days=30)),
            "expiring-90": (today + timedelta(days=30), today + timedelta(days=90)),
            "expiring-30-90": (
                today + timedelta(days=29),
                today + timedelta(days=90),
            ),
        }[alert_type]
        batches = StockBatch.objects.filter(
            status=StockBatch.Status.ACTIVE,
            quantity_remaining__gt=0,
            expiry_date__gt=date_window[0],
            expiry_date__lte=date_window[1],
            shop_id__in=visible_shop_ids,
        )
        if alert_type == "expiring-14":
            batches = batches.filter(expiry_date__gt=today)
        context["batches"] = batches.order_by(
            "product__medicine__name", "expiry_date", "pk"
        ).values(
            "product__medicine__name",
            "product__medicine__sku",
            "product__medicine__base_unit",
            "batch_code",
            "quantity_remaining",
            "expiry_date",
            "location__name",
            "shop__name",
        )
    elif alert_type == "low-stock":
        context["products"] = [
            row
            for row in _stock_product_rows(today, shop_ids=visible_shop_ids)
            if 0 < row["stock_units"] <= row["reorder_level"]
        ]
    elif alert_type in {"profit-today", "profit-month"}:
        queryset = Sale.objects.filter(status=Sale.Status.COMPLETED)
        queryset = queryset.filter(shop_id__in=visible_shop_ids)
        if alert_type == "profit-today":
            queryset = queryset.filter(created_at__date=today)
        else:
            queryset = queryset.filter(
                created_at__date__gte=today.replace(day=1),
                created_at__date__lte=today,
            )
        context["split"] = sales_summary(queryset)
        context["totals"] = financial_totals(queryset)
        context["profit_items"] = []
        for item in SaleItem.objects.filter(sale__in=queryset).order_by(
            "product_name", "sale__created_at", "pk"
        ).values(
            "product_name",
            "sale_id",
            "sale__created_at",
            "sale__mode",
            "quantity",
            "sales_unit",
            "quantity_base_units",
            "revenue",
            "cost",
        ):
            item["profit"] = max(
                Decimal("0.00"), item["revenue"] - item["cost"]
            )
            context["profit_items"].append(item)
    return render(request, "management/alert.html", context)


@login_required
@require_POST
def expired_batch_action(request, batch_id):
    if not can_manage(request.user):
        raise PermissionDenied
    today = timezone.localdate()
    batch = get_object_or_404(
        StockBatch,
        pk=batch_id,
        status=StockBatch.Status.ACTIVE,
        quantity_remaining__gt=0,
        expiry_date__lte=today,
    )
    require_shop_access(request.user, batch.shop)
    action = request.POST.get("action")
    if action not in {StockBatch.Status.QUARANTINED, StockBatch.Status.DISPOSED}:
        raise PermissionDenied
    batch.status = action
    batch.save(update_fields=["status"])
    AuditLog.objects.create(
        actor=request.user,
        action=action,
        details=f"{batch.product.medicine.name} batch {batch.batch_code}: {batch.get_status_display()}",
    )
    messages.success(
        request, f"Batch {batch.batch_code} marked {batch.get_status_display().lower()}."
    )
    return redirect("inventory_alert", alert_type="expired")


@login_required
def product_list(request):
    require_owner(request.user)
    return render(
        request,
        "management/products.html",
        {
            "medicines": Medicine.objects.prefetch_related(
                "shop_products__shop",
                "shop_products__batches",
            )
        },
    )


@login_required
def shared_stock_list(request):
    require_staff_profile(request.user)
    shop_ids = list(accessible_shops(request.user).values_list("pk", flat=True))
    batches = StockBatch.objects.filter(
        status=StockBatch.Status.ACTIVE,
        quantity_remaining__gt=0,
        expiry_date__gt=timezone.localdate(),
        product__active=True,
        product__medicine__active=True,
        shop_id__in=shop_ids,
    ).select_related("product__medicine", "location", "shop").order_by(
        "product__medicine__name", "expiry_date", "pk"
    )
    search = request.GET.get("q", "").strip()
    if search:
        batches = batches.filter(
            Q(product__medicine__name__icontains=search)
            | Q(product__medicine__sku__icontains=search)
            | Q(batch_code__icontains=search)
        )
    return render(
        request,
        "staff/available_stock.html",
        {"batches": batches, "query": search, "shops": accessible_shops(request.user)},
    )


@login_required
def owner_stock_list(request):
    require_owner(request.user)
    batches = StockBatch.objects.select_related(
        "product__medicine", "location", "received_by", "shop"
    ).order_by("product__medicine__name", "expiry_date", "pk")
    return render(request, "management/stock.html", {"batches": batches})


@login_required
def product_create(request):
    require_owner(request.user)
    form = MedicineForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            medicine = form.save()
            for shop in Shop.objects.all():
                ensure_shop_products(shop, [medicine])
        AuditLog.objects.create(
            actor=request.user,
            action="product",
            details=f"Added medicine {medicine.name} to the shop catalogs",
        )
        messages.success(request, f"{medicine.name} is now available in all shops.")
        return redirect("products")
    return render(
        request,
        "management/form.html",
        {"form": form, "title": "Add medicine"},
    )


@login_required
def product_edit(request, product_id):
    require_owner(request.user)
    medicine = get_object_or_404(Medicine, pk=product_id)
    form = MedicineForm(request.POST or None, instance=medicine)
    if request.method == "POST" and form.is_valid():
        medicine = form.save()
        Product.objects.filter(medicine=medicine).update(
            name=medicine.name,
            sku=medicine.sku,
            generic_name=medicine.generic_name,
            base_unit=medicine.base_unit,
            pack_unit=medicine.pack_unit,
            units_per_pack=medicine.units_per_pack,
        )
        AuditLog.objects.create(
            actor=request.user,
            action="product",
            details=f"Updated medicine details for {medicine.name}",
        )
        messages.success(request, "Medicine details were updated across all shops.")
        return redirect("products")
    return render(
        request,
        "management/form.html",
        {"form": form, "title": "Edit medicine"},
    )


@login_required
def product_pricing_edit(request, product_id):
    require_owner(request.user)
    product = get_object_or_404(
        Product.objects.select_related("medicine", "shop"),
        pk=product_id,
    )
    form = ProductPricingForm(request.POST or None, instance=product)
    if request.method == "POST" and form.is_valid():
        form.save()
        AuditLog.objects.create(
            actor=request.user,
            action="product",
            details=(
                f"Updated selling prices for {product.medicine.name} "
                f"at {product.shop.name}"
            ),
        )
        messages.success(
            request,
            f"{product.medicine.name} prices were updated for {product.shop.name}.",
        )
        return redirect("products")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Edit prices · {product.medicine.name}",
            "subtitle": f"{product.shop.name}",
        },
    )


@login_required
@require_POST
def product_delete(request, product_id):
    require_owner(request.user)
    medicine = get_object_or_404(Medicine, pk=product_id)
    shop_products = medicine.shop_products.all()
    has_history = any(
        product.batches.exists() or product.sale_items.exists()
        for product in shop_products
    )
    if has_history:
        shop_products.update(active=False)
        medicine.active = False
        medicine.save(update_fields=["active"])
        message = f"{medicine.name} was archived to preserve stock and sales history."
    else:
        message = f"{medicine.name} was deleted."
        medicine.delete()
    AuditLog.objects.create(
        actor=request.user,
        action="product",
        details=message,
    )
    messages.success(request, message)
    return redirect("products")


@login_required
def stock_in(request):
    if not can_manage(request.user):
        raise PermissionDenied
    owner = is_owner(request.user)
    shops = accessible_shops(request.user)
    form = StockInForm(request.POST or None, owner=owner, shops=shops)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                batch = form.save(commit=False)
                batch.product.save()
                batch.received_by = request.user
                batch.save()
                AuditLog.objects.create(
                    actor=request.user,
                    action="stock",
                    details=f"Received {batch.quantity_received} "
                    f"{batch.product.medicine.base_unit}(s) of "
                    f"{batch.product.medicine.name} at {batch.shop.name} "
                    f"(batch {batch.batch_code or 'no batch number'})",
                )
        except IntegrityError:
            form.add_error(
                "batch_code",
                "This medicine and batch number already exist. Check the batch number and try again.",
            )
            return render(
                request,
                "management/form.html",
                {"form": form, "title": "Receive stock"},
            )
        messages.success(
            request,
            f"Stock batch received into {batch.shop.name}'s inventory.",
        )
        return redirect("owner_stock_list" if owner else "management")
    return render(request, "management/form.html", {"form": form, "title": "Receive stock"})


@login_required
def stock_batch_edit(request, batch_id):
    require_owner(request.user)
    batch = get_object_or_404(
        StockBatch.objects.select_related("product__medicine"), pk=batch_id
    )
    form = StockBatchEditForm(request.POST or None, instance=batch)
    if request.method == "POST" and form.is_valid():
        old_quantity = batch.quantity_remaining
        old_batch_cost = batch.buying_price_per_base_unit
        old_retail_price = batch.product.retail_selling_price
        old_wholesale_price = batch.product.wholesale_selling_price
        updated_batch = form.save()
        AuditLog.objects.create(
            actor=request.user,
            action="stock",
            details=f"Updated {updated_batch.product.medicine.name} batch "
            f"{updated_batch.batch_code or '(no batch number)'}; "
            f"remaining units {old_quantity} → {updated_batch.quantity_remaining}; "
            f"buying cost {old_batch_cost} → {updated_batch.buying_price_per_base_unit}; "
            f"retail {old_retail_price} → {updated_batch.product.retail_selling_price}; "
            f"wholesale {old_wholesale_price} → {updated_batch.product.wholesale_selling_price}",
        )
        messages.success(request, "Stock batch updated.")
        return redirect("owner_stock_list")
    return render(
        request,
        "management/form.html",
        {"form": form, "title": f"Edit stock batch · {batch.product.medicine.name}"},
    )


@login_required
@require_POST
def stock_batch_delete(request, batch_id):
    require_owner(request.user)
    batch = get_object_or_404(
        StockBatch.objects.select_related("product__medicine"), pk=batch_id
    )
    details = (
        f"Deleted {batch.product.medicine.name} batch "
        f"{batch.batch_code or '(no batch number)'}"
    )
    if batch.sale_allocations.exists():
        batch.status = StockBatch.Status.DISPOSED
        batch.quantity_remaining = 0
        batch.save(update_fields=["status", "quantity_remaining"])
        details = f"{details}; marked disposed because it is referenced by sales"
    else:
        batch.delete()
    AuditLog.objects.create(actor=request.user, action="stock", details=details)
    messages.success(request, "Stock batch removed from inventory.")
    return redirect("owner_stock_list")


@login_required
def staff_list(request):
    require_owner(request.user)
    staff = get_user_model().objects.select_related("profile").all()
    staff = list(staff)
    for member in staff:
        member.can_edit = not member.is_superuser and member.pk != request.user.pk
    return render(
        request,
        "management/staff.html",
        {"staff": staff, "role_choices": staff_role_choices(is_owner=True)},
    )


@login_required
def staff_edit(request, user_id):
    require_owner(request.user)
    staff_user = get_object_or_404(
        get_user_model().objects.select_related("profile"), pk=user_id
    )
    form = StaffEditForm(
        request.POST or None,
        staff_user=staff_user,
        is_owner=True,
    )
    if request.method == "POST" and form.is_valid():
        updated_user = form.save()
        AuditLog.objects.create(
            actor=request.user,
            action="staff",
            details=f"Updated staff account {updated_user.username}",
        )
        messages.success(request, f"Updated {updated_user.username}'s staff profile.")
        return redirect("staff")
    return render(
        request,
        "management/form.html",
        {"form": form, "title": f"Edit staff · {staff_user.username}"},
    )


@login_required
def staff_password_reset(request, user_id):
    require_owner(request.user)
    staff_user = get_object_or_404(get_user_model(), pk=user_id)
    form = SetPasswordForm(staff_user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        updated_user = form.save()
        if updated_user.pk == request.user.pk:
            update_session_auth_hash(request, updated_user)
        AuditLog.objects.create(
            actor=request.user,
            action="staff",
            details=f"Reset password for {staff_user.username}",
        )
        messages.success(request, f"Password updated for {staff_user.username}.")
        return redirect("staff")
    return render(
        request,
        "accounts/password_change.html",
        {
            "form": form,
            "title": f"Set password · {staff_user.username}",
            "owner_reset": True,
        },
    )


@login_required
def staff_create(request):
    require_owner(request.user)
    form = StaffForm(request.POST or None, is_owner=True)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.role = form.cleaned_data["role"]
        profile.save(update_fields=["role"])
        AuditLog.objects.create(
            actor=request.user, action="staff", details=f"Created staff account {user.username}"
        )
        messages.success(request, "Staff login created with the selected role.")
        return redirect("staff")
    return render(request, "management/form.html", {"form": form, "title": "Add staff member"})


@login_required
@require_POST
def staff_role_update(request, user_id):
    require_owner(request.user)
    staff_user = get_object_or_404(
        get_user_model().objects.select_related("profile"),
        pk=user_id,
        is_superuser=False,
    )
    if staff_user.pk == request.user.pk:
        raise PermissionDenied
    target_profile = profile_for(staff_user)
    if target_profile is not None and target_profile.role == UserProfile.Role.OWNER:
        raise PermissionDenied

    form = StaffRoleForm(request.POST, is_owner=True)
    if form.is_valid():
        role = form.cleaned_data["role"]
        if target_profile is None:
            UserProfile.objects.create(user=staff_user, role=role)
        else:
            target_profile.role = role
            target_profile.save(update_fields=["role"])
        AuditLog.objects.create(
            actor=request.user,
            action="staff",
            details=f"Changed {staff_user.username}'s role to "
            f"{UserProfile.Role(role).label}",
        )
        messages.success(request, f"Updated {staff_user.username}'s role.")
    else:
        messages.error(request, "Select a role you are permitted to assign.")
    return redirect("staff")


@login_required
@require_POST
def staff_delete(request, user_id):
    require_owner(request.user)
    staff_user = get_object_or_404(
        get_user_model().objects.select_related("profile"),
        pk=user_id,
        is_superuser=False,
    )
    if staff_user.pk == request.user.pk:
        raise PermissionDenied
    profile = profile_for(staff_user)
    if profile is not None and profile.role == UserProfile.Role.OWNER:
        raise PermissionDenied

    has_history = (
        staff_user.sales.exists()
        or staff_user.stock_batches.exists()
        or staff_user.audit_events.exists()
    )
    if has_history:
        staff_user.is_active = False
        staff_user.save(update_fields=["is_active"])
        message = f"{staff_user.username} was deactivated to preserve linked records."
    else:
        username = staff_user.username
        staff_user.delete()
        message = f"{username} was deleted."
    AuditLog.objects.create(actor=request.user, action="staff", details=message)
    messages.success(request, message)
    return redirect("staff")


@login_required
def sales_report(request):
    require_owner(request.user)
    sales = Sale.objects.filter(status=Sale.Status.COMPLETED).select_related(
        "sold_by", "shop"
    ).prefetch_related("items")
    return render(
        request,
        "management/sales.html",
        {
            "sales": sales[:100],
            "split": sales_summary(sales),
            "financial_reporting_start_date": financial_reporting_start_date(),
        },
    )


@login_required
def audit_log(request):
    if not can_manage(request.user):
        raise PermissionDenied
    entries = AuditLog.objects.select_related("actor").all()[:200]
    return render(request, "management/audit.html", {"entries": entries})
