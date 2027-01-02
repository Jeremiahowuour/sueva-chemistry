from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from .forms import StaffForm, StockInForm
from .models import (
    AuditLog,
    FinancialReportingSettings,
    Medicine,
    Product,
    Sale,
    SaleBatchAllocation,
    StockBatch,
    StockLocation,
    Shop,
    UserProfile,
    default_shop,
)
from .services import (
    complete_draft_sale,
    create_sale,
    financial_totals,
    reverse_sale,
    sales_summary,
    sellable_products,
    inventory_kpis,
)


class CurrencyFormattingTests(SimpleTestCase):
    def test_currency_amounts_use_thousands_separators(self):
        template = Template(
            "{% load humanize %}{{ amount|floatformat:2|intcomma }}"
        )
        examples = (
            (Decimal("1000"), "1,000.00"),
            (Decimal("1000000"), "1,000,000.00"),
            (Decimal("-1234.5"), "-1,234.50"),
        )

        for amount, expected in examples:
            with self.subTest(amount=amount):
                self.assertEqual(
                    template.render(Context({"amount": amount})), expected
                )


class SalesWorkflowTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="cashier", password="test-password"
        )
        self.profile = UserProfile.objects.get(
            user=self.user
        )
        self.product = Product.objects.create(
            sku="AMOX-500",
            name="Amoxicillin 500mg",
            base_unit="capsule",
            pack_unit="box",
            units_per_pack=100,
            buying_price=Decimal("0.10"),
            retail_selling_price=Decimal("0.25"),
            wholesale_selling_price=Decimal("0.18"),
        )
        self.batch = StockBatch.objects.create(
            product=self.product,
            batch_code="B-001",
            quantity_received=1000,
            quantity_remaining=1000,
            expiry_date=timezone.localdate() + timedelta(days=180),
            buying_price_per_base_unit=Decimal("0.10"),
            received_by=self.user,
        )

    def create_shop_product(self, shop, **overrides):
        fields = {
            "shop": shop,
            "sku": self.product.sku,
            "name": self.product.name,
            "generic_name": self.product.generic_name,
            "base_unit": self.product.base_unit,
            "pack_unit": self.product.pack_unit,
            "units_per_pack": self.product.units_per_pack,
            "buying_price": self.product.buying_price,
            "retail_selling_price": self.product.retail_selling_price,
            "wholesale_selling_price": self.product.wholesale_selling_price,
            "minimum_wholesale_qty": self.product.minimum_wholesale_qty,
            "retail_safety_reserve": self.product.retail_safety_reserve,
            "reorder_level": self.product.reorder_level,
        }
        fields.update(overrides)
        return Product.objects.create(**fields)

    def test_sellable_products_are_alphabetical_for_search_selection(self):
        shop = self.batch.shop
        first_medicine = self.product.medicine
        first_medicine.name = "Aspirin Tablets"
        first_medicine.save(update_fields=["name"])
        second_medicine = Medicine.objects.create(
            sku="ZINC-001",
            name="Zinc Tablets",
            base_unit="tablet",
            pack_unit="box",
            units_per_pack=100,
        )
        second_product = self.create_shop_product(
            shop,
            name="Zinc Tablets",
            sku="ZINC-001",
            medicine=second_medicine,
        )
        StockBatch.objects.create(
            product=second_product,
            shop=shop,
            batch_code="ZINC-BATCH",
            quantity_received=10,
            quantity_remaining=10,
            expiry_date=timezone.localdate() + timedelta(days=90),
            buying_price_per_base_unit=Decimal("0.10"),
            received_by=self.user,
        )

        products = sellable_products(Sale.Mode.RETAIL, shop=shop)

        names = [product["name"] for product in products]
        self.assertEqual(names, sorted(names, key=str.casefold))

    def test_financial_totals_start_at_reset_date_without_deleting_history(self):
        old_sale = create_sale(
            actor=self.user,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            lines=[(self.product.pk, 4)],
        )
        reset_date = FinancialReportingSettings.objects.get(pk=1).start_date
        old_timestamp = timezone.make_aware(
            datetime.combine(reset_date - timedelta(days=1), datetime.min.time())
        )
        Sale.objects.filter(pk=old_sale.pk).update(created_at=old_timestamp)

        create_sale(
            actor=self.user,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            lines=[(self.product.pk, 2)],
        )

        totals = financial_totals(Sale.objects.all())
        split = sales_summary(Sale.objects.all())

        self.assertEqual(totals["revenue"], Decimal("0.50"))
        self.assertEqual(totals["profit"], Decimal("0.30"))
        self.assertEqual(split[Sale.Mode.RETAIL]["revenue"], Decimal("0.50"))
        self.assertTrue(Sale.objects.filter(pk=old_sale.pk).exists())

    def test_wholesale_sale_uses_unit_price_quantity_and_actual_profit(self):
        sale = create_sale(
            actor=self.user,
            mode=Sale.Mode.WHOLESALE,
            customer_name="Rural Clinic",
            customer_phone="0700000000",
            lines=[(self.product.pk, 100)],
        )

        self.batch.refresh_from_db()
        item = sale.items.get()
        self.assertEqual(self.batch.quantity_remaining, 900)
        self.assertEqual(item.quantity, 100)
        self.assertEqual(item.quantity_base_units, 100)
        self.assertEqual(item.sales_unit, "capsule")
        self.assertEqual(item.unit_price, Decimal("0.180000"))
        self.assertEqual(item.revenue, Decimal("18.00"))
        self.assertEqual(item.cost, Decimal("10.00"))
        self.assertEqual(sale.profit, Decimal("8.00"))

        self.profile.role = UserProfile.Role.WHOLESALE_CLERK
        self.profile.save(update_fields=["role"])
        self.client.force_login(self.user)
        pdf_response = self.client.get(
            f"/sales/receipt/{sale.pk}/download/"
        )
        self.assertEqual(pdf_response.status_code, 200)
        self.assertTrue(pdf_response.content.startswith(b"%PDF-"))
        self.assertIn(
            f"sueva-receipt-{sale.pk}-wholesale.pdf",
            pdf_response["Content-Disposition"],
        )

    def test_wholesale_sale_below_fefo_cost_is_rejected_without_consuming_stock(self):
        self.product.wholesale_selling_price = Decimal("0.09")
        self.product.save(update_fields=["wholesale_selling_price"])

        with self.assertRaisesMessage(ValidationError, "below the cost"):
            create_sale(
                actor=self.user,
                mode=Sale.Mode.WHOLESALE,
                customer_name="Rural Clinic",
                customer_phone="0700000000",
                lines=[(self.product.pk, 100)],
            )

        self.batch.refresh_from_db()
        self.assertEqual(self.batch.quantity_remaining, 1000)
        self.assertFalse(Sale.objects.exists())

    def test_retail_sale_deducts_exact_units_and_uses_retail_price(self):
        sale = create_sale(
            actor=self.user,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            payment_mode=Sale.PaymentMode.MPESA,
            lines=[(self.product.pk, 4)],
        )

        self.batch.refresh_from_db()
        item = sale.items.get()
        self.assertEqual(self.batch.quantity_remaining, 996)
        self.assertEqual(item.revenue, Decimal("1.00"))
        self.assertEqual(item.cost, Decimal("0.40"))
        self.assertEqual(sale.payment_mode, Sale.PaymentMode.MPESA)

    def test_retail_sale_below_fefo_cost_is_rejected_without_consuming_stock(self):
        self.product.retail_selling_price = Decimal("0.09")
        self.product.save(update_fields=["retail_selling_price"])

        with self.assertRaisesMessage(ValidationError, "below the cost"):
            create_sale(
                actor=self.user,
                mode=Sale.Mode.RETAIL,
                customer_name="",
                customer_phone="",
                lines=[(self.product.pk, 1)],
            )

        self.batch.refresh_from_db()
        self.assertEqual(self.batch.quantity_remaining, 1000)
        self.assertFalse(Sale.objects.exists())

    def test_sale_allocates_cost_and_units_by_fefo_batch(self):
        earlier = StockBatch.objects.create(
            product=self.product,
            batch_code="B-EARLY",
            quantity_received=2,
            quantity_remaining=2,
            expiry_date=timezone.localdate() + timedelta(days=10),
            buying_price_per_base_unit=Decimal("0.30"),
            received_by=self.user,
        )
        sale = create_sale(
            actor=self.user,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            lines=[(self.product.pk, 4)],
        )

        item = sale.items.get()
        self.batch.refresh_from_db()
        earlier.refresh_from_db()
        allocations = list(
            SaleBatchAllocation.objects.filter(sale_item=item).order_by("batch__expiry_date")
        )
        self.assertEqual(earlier.quantity_remaining, 0)
        self.assertEqual(self.batch.quantity_remaining, 998)
        self.assertEqual([row.quantity_base_units for row in allocations], [2, 2])
        self.assertEqual(item.cost, Decimal("0.80"))

    def test_expiry_today_is_not_sellable_and_not_counted_as_available(self):
        self.batch.expiry_date = timezone.localdate()
        self.batch.save(update_fields=["expiry_date"])

        self.assertEqual(self.product.stock_units, 0)
        with self.assertRaises(ValidationError):
            create_sale(
                actor=self.user,
                mode=Sale.Mode.RETAIL,
                customer_name="",
                customer_phone="",
                lines=[(self.product.pk, 1)],
            )

    def test_wholesale_can_sell_one_unit_even_with_retail_reserve_configured(self):
        self.product.minimum_wholesale_qty = 2
        self.product.retail_safety_reserve = 200
        self.product.save(update_fields=["minimum_wholesale_qty", "retail_safety_reserve"])

        sale = create_sale(
            actor=self.user,
            mode=Sale.Mode.WHOLESALE,
            customer_name="Clinic",
            customer_phone="0700000000",
            lines=[(self.product.pk, 1)],
        )

        self.batch.refresh_from_db()
        self.assertEqual(sale.items.get().quantity, 1)
        self.assertEqual(sale.items.get().quantity_base_units, 1)
        self.assertEqual(self.batch.quantity_remaining, 999)

    def test_draft_does_not_reserve_stock_and_can_be_completed_later(self):
        draft = create_sale(
            actor=self.user,
            mode=Sale.Mode.WHOLESALE,
            customer_name="Rural Clinic",
            customer_phone="0700000000",
            lines=[(self.product.pk, 300)],
            status=Sale.Status.DRAFT,
        )
        self.batch.refresh_from_db()
        self.assertEqual(draft.status, Sale.Status.DRAFT)
        self.assertEqual(self.batch.quantity_remaining, 1000)

        complete_draft_sale(sale=draft, actor=self.user)
        draft.refresh_from_db()
        self.batch.refresh_from_db()
        self.assertEqual(draft.status, Sale.Status.COMPLETED)
        self.assertEqual(self.batch.quantity_remaining, 700)
        self.assertEqual(draft.items.get().cost, Decimal("30.00"))

    def test_draft_completion_rejects_wholesale_price_below_fefo_cost(self):
        draft = create_sale(
            actor=self.user,
            mode=Sale.Mode.WHOLESALE,
            customer_name="Rural Clinic",
            customer_phone="0700000000",
            lines=[(self.product.pk, 100)],
            status=Sale.Status.DRAFT,
        )
        self.batch.buying_price_per_base_unit = Decimal("0.20")
        self.batch.save(update_fields=["buying_price_per_base_unit"])

        with self.assertRaisesMessage(ValidationError, "below the cost"):
            complete_draft_sale(sale=draft, actor=self.user)

        self.batch.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(draft.status, Sale.Status.DRAFT)
        self.assertEqual(self.batch.quantity_remaining, 1000)

    def test_draft_can_hold_unavailable_quantity_and_completion_rechecks_stock(self):
        draft = create_sale(
            actor=self.user,
            mode=Sale.Mode.WHOLESALE,
            customer_name="Rural Clinic",
            customer_phone="0700000000",
            lines=[(self.product.pk, 1500)],
            status=Sale.Status.DRAFT,
        )
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.quantity_remaining, 1000)

        with self.assertRaisesMessage(ValidationError, "not reserved"):
            complete_draft_sale(sale=draft, actor=self.user)
        draft.refresh_from_db()
        self.batch.refresh_from_db()
        self.assertEqual(draft.status, Sale.Status.DRAFT)
        self.assertEqual(self.batch.quantity_remaining, 1000)

    def test_wholesale_requires_buyer_name_and_phone(self):
        with self.assertRaisesMessage(ValidationError, "buyer name and phone"):
            create_sale(
                actor=self.user,
                mode=Sale.Mode.WHOLESALE,
                customer_name="Clinic",
                customer_phone="",
                lines=[(self.product.pk, 1)],
            )

    def test_retail_cashier_is_redirected_to_retail_and_denied_wholesale(self):
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get("/sales/").url,
            f"/sales/shops/{self.batch.shop_id}/retail/",
        )
        self.assertEqual(self.client.get("/sales/wholesale/").status_code, 403)

    def test_sale_dashboard_has_immediate_medicine_autocomplete(self):
        self.client.force_login(self.user)
        response = self.client.get("/sales/retail/")

        self.assertContains(response, 'class="medicine-search"')
        self.assertContains(response, 'placeholder="Choose medicine"')
        self.assertContains(response, 'aria-label="Choose medicine"')
        self.assertContains(response, 'class="medicine-suggestions" role="listbox"')
        self.assertContains(response, 'class="selected-product-id"')

    def test_retail_context_and_receipt_never_include_cost_fields(self):
        self.client.force_login(self.user)
        response = self.client.get("/sales/retail/")
        product = response.context["products"][0]
        self.assertNotIn("buying_price", product)
        self.assertEqual(product["unit_price"], Decimal("0.25"))
        self.assertContains(response, 'data-price="0.25"')
        self.assertNotContains(response, "0.10")

        sale = create_sale(
            actor=self.user,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            lines=[(self.product.pk, 1)],
        )
        receipt_response = self.client.get(f"/sales/receipt/{sale.pk}/")
        self.assertEqual(receipt_response.status_code, 200)
        self.assertNotIn("cost", receipt_response.context["sale"])
        self.assertNotIn("buying_price_per_base_unit", receipt_response.context["sale"]["lines"][0])
        self.assertContains(receipt_response, "Download PDF")

        pdf_response = self.client.get(
            f"/sales/receipt/{sale.pk}/download/"
        )
        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(pdf_response["Content-Type"], "application/pdf")
        self.assertIn("attachment;", pdf_response["Content-Disposition"])
        self.assertTrue(pdf_response.content.startswith(b"%PDF-"))
        self.assertTrue(pdf_response.content.rstrip().endswith(b"%%EOF"))

        owner = get_user_model().objects.create_superuser(
            username="receipt-owner",
            password="test-password",
            email="receipt-owner@example.com",
        )
        self.client.force_login(owner)
        owner_pdf_response = self.client.get(
            f"/sales/receipt/{sale.pk}/download/"
        )
        self.assertEqual(owner_pdf_response.status_code, 200)
        self.assertTrue(owner_pdf_response.content.startswith(b"%PDF-"))

        other_staff = get_user_model().objects.create_user(
            username="other-receipt-staff",
            password="test-password",
        )
        self.client.force_login(other_staff)
        self.assertEqual(
            self.client.get(f"/sales/receipt/{sale.pk}/download/").status_code,
            403,
        )
    def test_wholesale_cashier_is_redirected_to_wholesale_and_retail_is_denied(self):
        self.profile.role = UserProfile.Role.WHOLESALE_CLERK
        self.profile.save()
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get("/sales/").url,
            f"/sales/shops/{self.batch.shop_id}/wholesale/",
        )
        self.assertEqual(self.client.get("/sales/retail/").status_code, 403)

    def test_wholesale_dashboard_exposes_only_wholesale_unit_price_and_quantity(self):
        self.profile.role = UserProfile.Role.WHOLESALE_CLERK
        self.profile.save()
        self.client.force_login(self.user)

        response = self.client.get("/sales/wholesale/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-price="0.180000"')
        self.assertNotContains(response, "0.25")
        self.assertNotContains(response, "0.10")
        self.assertContains(response, "Qty (units)")
        self.assertContains(response, "Payable total")
        self.assertEqual(response.context["products"][0]["available_wholesale_units"], 1000)

    def test_dual_cashier_can_switch_but_cannot_open_management(self):
        self.profile.role = UserProfile.Role.DUAL_SALES
        self.profile.save()
        self.client.force_login(self.user)

        self.assertEqual(self.client.get("/sales/retail/").status_code, 200)
        self.assertEqual(self.client.get("/sales/wholesale/").status_code, 200)
        self.assertEqual(self.client.get("/admin-portal/").status_code, 403)

    def test_role_profile_syncs_to_extensible_django_group(self):
        self.assertTrue(self.user.groups.filter(name="sueva:retail_cashier").exists())
        self.assertTrue(self.user.has_perm("sales.add_sale"))
        self.assertFalse(self.user.has_perm("sales.view_cost_prices"))
        self.assertTrue(StockLocation.objects.filter(name="Main Chemist").exists())
        self.assertEqual(self.batch.location.name, "Main Chemist")

    def test_manager_can_view_stock_tools_but_receives_no_profit_or_cost_data(self):
        self.profile.role = UserProfile.Role.MANAGER
        self.profile.save()
        self.client.force_login(self.user)

        dashboard = self.client.get("/admin-portal/")
        stock_form = self.client.get("/admin-portal/stock-in/")
        stats_response = self.client.get("/admin-portal/stats.json")
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(stock_form.status_code, 200)
        self.assertNotIn("buying_price_per_base_unit", stock_form.context["form"].fields)
        self.assertEqual(self.client.get("/admin-portal/stock-in/").status_code, 200)
        self.assertEqual(self.client.get("/admin-portal/products/").status_code, 403)
        self.assertEqual(self.client.get("/admin-portal/sales/").status_code, 403)
        self.assertNotIn("today_financials", dashboard.context["stats"])
        self.assertNotIn("month_financials", dashboard.context["stats"])
        self.assertNotIn("buying_price", dashboard.context)
        self.assertNotIn("shop_stock_cards", dashboard.context)
        self.assertNotIn("profit", stats_response.json())
        self.assertNotIn("cost", stats_response.json())
        self.assertNotIn("today_financials", stats_response.json())
        self.assertTrue(self.user.has_perm("sales.manage_inventory"))
        self.assertFalse(self.user.has_perm("sales.view_cost_prices"))
        self.assertFalse(self.user.has_perm("sales.view_stockbatch"))
        self.assertEqual(self.client.get("/admin-portal/audit/").status_code, 200)

    def test_inventory_kpis_use_exact_expiry_windows_and_ignore_quarantined_stock(self):
        today = timezone.localdate()
        batches = [
            ("EXPIRED-TODAY", today, 10, StockBatch.Status.ACTIVE),
            ("URGENT-14", today + timedelta(days=14), 11, StockBatch.Status.ACTIVE),
            ("GAP-15", today + timedelta(days=15), 12, StockBatch.Status.ACTIVE),
            ("WINDOW-30", today + timedelta(days=30), 13, StockBatch.Status.ACTIVE),
            ("WINDOW-90", today + timedelta(days=90), 17, StockBatch.Status.ACTIVE),
            ("GAP-91", today + timedelta(days=91), 19, StockBatch.Status.ACTIVE),
            ("QUARANTINED", today + timedelta(days=5), 23, StockBatch.Status.QUARANTINED),
        ]
        for code, expiry, quantity, status in batches:
            StockBatch.objects.create(
                product=self.product,
                batch_code=code,
                quantity_received=quantity,
                quantity_remaining=quantity,
                expiry_date=expiry,
                status=status,
                buying_price_per_base_unit=Decimal("0.10"),
                received_by=self.user,
            )
        self.profile.role = UserProfile.Role.MANAGER
        self.profile.save()
        self.client.force_login(self.user)

        response = self.client.get("/admin-portal/stats.json")
        stats = response.json()
        self.assertEqual(stats["expired_batches"], 1)
        self.assertEqual(stats["expiring_14_batches"], 1)
        self.assertEqual(stats["expiring_30_90_batches"], 2)
        self.assertEqual(stats["expiring_15_30_batches"], 2)
        self.assertEqual(stats["expiring_31_90_batches"], 1)
        self.assertEqual(stats["available_units"], 1072)
        expiring_30 = self.client.get("/admin-portal/alerts/expiring-30/")
        expiring_90 = self.client.get("/admin-portal/alerts/expiring-90/")
        self.assertEqual(
            [row["batch_code"] for row in expiring_30.context["batches"]],
            ["GAP-15", "WINDOW-30"],
        )
        self.assertEqual(
            [row["batch_code"] for row in expiring_90.context["batches"]],
            ["WINDOW-90"],
        )

    def test_manager_alert_views_show_batches_without_cost_values(self):
        self.batch.expiry_date = timezone.localdate() - timedelta(days=1)
        self.batch.save(update_fields=["expiry_date"])
        self.profile.role = UserProfile.Role.MANAGER
        self.profile.save()
        self.client.force_login(self.user)

        expired = self.client.get("/admin-portal/alerts/expired/")
        stock = self.client.get("/admin-portal/alerts/available-stock/")
        sold = self.client.get("/admin-portal/alerts/sold-today/")
        self.assertEqual(expired.status_code, 200)
        self.assertContains(expired, "B-001")
        self.assertEqual(stock.status_code, 200)
        self.assertNotContains(stock, "0.10")
        self.assertEqual(sold.status_code, 200)
        for alert in ("expiring-14", "expiring-30-90", "low-stock"):
            self.assertEqual(
                self.client.get(f"/admin-portal/alerts/{alert}/").status_code, 200
            )

    def test_owner_available_stock_shows_shop_cards_then_only_selected_shop_stock(self):
        other_shop = Shop.objects.create(name="Town Counter")
        other_product = self.create_shop_product(other_shop)
        other_batch = StockBatch.objects.create(
            product=other_product,
            shop=other_shop,
            batch_code="TOWN-001",
            quantity_received=12,
            quantity_remaining=12,
            expiry_date=timezone.localdate() + timedelta(days=90),
            buying_price_per_base_unit=Decimal("0.50"),
            received_by=self.user,
        )
        owner = get_user_model().objects.create_superuser(
            username="stock-owner",
            password="test-password",
            email="owner@example.com",
        )
        self.client.force_login(owner)

        shop_picker = self.client.get("/admin-portal/alerts/available-stock/")
        filtered_stock = self.client.get(
            f"/admin-portal/shops/{other_shop.pk}/stock/"
        )

        self.assertEqual(shop_picker.status_code, 200)
        self.assertEqual(len(shop_picker.context["shop_stock_cards"]), 2)
        self.assertContains(shop_picker, "Main Chemist")
        self.assertContains(shop_picker, "Town Counter")
        self.assertContains(
            shop_picker,
            f'href="/admin-portal/shops/{other_shop.pk}/alerts/available-stock/"',
        )
        self.assertContains(shop_picker, "Buying cost")
        self.assertContains(shop_picker, "Retail value")
        self.assertContains(shop_picker, "Wholesale value")
        self.assertEqual(
            next(
                card["stock_value"]
                for card in shop_picker.context["shop_stock_cards"]
                if card["id"] == other_shop.pk
            ),
            Decimal("6"),
        )
        self.assertEqual(
            next(
                card["stock_value"]
                for card in shop_picker.context["shop_stock_cards"]
                if card["id"] == self.batch.shop_id
            ),
            Decimal("100"),
        )
        other_card = next(
            card
            for card in shop_picker.context["shop_stock_cards"]
            if card["id"] == other_shop.pk
        )
        self.assertEqual(other_card["retail_stock_value"], Decimal("3.00"))
        self.assertEqual(other_card["wholesale_stock_value"], Decimal("2.160000"))
        self.assertEqual(filtered_stock.status_code, 200)
        batch_rows = list(filtered_stock.context["batches"])
        self.assertEqual(len(batch_rows), 1)
        self.assertEqual(batch_rows[0]["batch_code"], other_batch.batch_code)
        self.assertEqual(batch_rows[0]["shop__name"], other_shop.name)
        self.assertNotContains(filtered_stock, self.batch.batch_code)

    def test_owner_sold_and_profit_alerts_drill_down_to_shop_item_lists(self):
        shop = Shop.objects.create(name="Clinic Counter")
        product = self.create_shop_product(shop, medicine=self.product.medicine)
        StockBatch.objects.create(
            product=product,
            shop=shop,
            batch_code="CLINIC-001",
            quantity_received=20,
            quantity_remaining=20,
            expiry_date=timezone.localdate() + timedelta(days=90),
            buying_price_per_base_unit=Decimal("0.10"),
            received_by=self.user,
        )
        owner = get_user_model().objects.create_superuser(
            username="drilldown-owner",
            password="test-password",
            email="drilldown-owner@example.com",
        )
        sale = create_sale(
            actor=owner,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            lines=[(product.pk, 2)],
            shop=shop,
        )
        self.client.force_login(owner)

        for alert_type in (
            "sold-today",
            "sold-month",
            "profit-today",
            "profit-month",
        ):
            picker = self.client.get(f"/admin-portal/alerts/{alert_type}/")
            self.assertEqual(picker.status_code, 200)
            shop_card = next(
                card
                for card in picker.context["shop_alert_cards"]
                if card["id"] == shop.pk
            )
            self.assertGreater(shop_card.get("sold_units", shop_card.get("profit", 1)), 0)
            detail = self.client.get(
                f"/admin-portal/shops/{shop.pk}/alerts/{alert_type}/"
            )
            self.assertEqual(detail.status_code, 200)
            if alert_type.startswith("sold-"):
                self.assertEqual(
                    [item["sale_id"] for item in detail.context["sold_items"]],
                    [sale.pk],
                )
            else:
                profit_items = detail.context["profit_items"]
                self.assertEqual(len(profit_items), 1)
                self.assertEqual(profit_items[0]["profit"], Decimal("0.30"))
                self.assertEqual(profit_items[0]["sale_id"], sale.pk)

    def test_owner_only_stats_include_today_and_month_profit(self):
        UserProfile.objects.filter(user=self.user).update(role=UserProfile.Role.OWNER)
        create_sale(
            actor=self.user,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            lines=[(self.product.pk, 4)],
        )
        self.client.force_login(self.user)

        response = self.client.get("/admin-portal/stats.json")
        financials = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(financials["today_financials"]["revenue"], "1.00")
        self.assertEqual(financials["today_financials"]["profit"], "0.60")
        self.assertEqual(financials["month_financials"]["profit"], "0.60")
        self.assertEqual(financials["today_split"]["retail"]["profit"], "0.60")

    def test_owner_can_undo_sale_and_restore_stock_to_original_fefo_batches_once(self):
        earliest = StockBatch.objects.create(
            product=self.product,
            batch_code="UNDO-EARLY",
            quantity_received=3,
            quantity_remaining=3,
            expiry_date=timezone.localdate() + timedelta(days=30),
            buying_price_per_base_unit=Decimal("0.12"),
            received_by=self.user,
        )
        sale = create_sale(
            actor=self.user,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            lines=[(self.product.pk, 5)],
        )
        owner = get_user_model().objects.create_superuser(
            username="undo-owner",
            password="test-password",
            email="undo-owner@example.com",
        )
        self.client.force_login(owner)

        dashboard = self.client.get("/admin-portal/")
        overview_html = dashboard.content.decode()
        card_grid_start = overview_html.index(
            '<section class="metric-grid alert-grid"'
        )
        card_grid_end = overview_html.index("</section>", card_grid_start)
        card_grid = overview_html[card_grid_start:card_grid_end]
        ordered_card_paths = [
            "/admin-portal/alerts/available-stock/",
            "/admin-portal/alerts/sold-today/",
            "/admin-portal/alerts/sold-month/",
            "/admin-portal/alerts/profit-today/",
            "/admin-portal/alerts/profit-month/",
            "/admin-portal/alerts/low-stock/",
            "/admin-portal/alerts/expired/",
            "/admin-portal/alerts/expiring-14/",
            "/admin-portal/alerts/expiring-30/",
            "/admin-portal/alerts/expiring-90/",
            "/admin-portal/shops/",
        ]
        self.assertEqual(card_grid.count('class="metric-card alert-card'), 11)
        card_positions = [card_grid.index(path) for path in ordered_card_paths]
        self.assertEqual(card_positions, sorted(card_positions))
        undo_response = self.client.post(f"/admin-portal/sales/{sale.pk}/undo/")
        sale.refresh_from_db()
        earliest.refresh_from_db()
        self.batch.refresh_from_db()

        self.assertContains(dashboard, "Recent sales · undo within 2 hours")
        self.assertContains(dashboard, "Undo sale")
        self.assertEqual(undo_response.status_code, 302)
        self.assertEqual(sale.status, Sale.REVERSED_STATUS)
        self.assertEqual(earliest.quantity_remaining, 3)
        self.assertEqual(self.batch.quantity_remaining, 1000)
        self.assertEqual(AuditLog.objects.filter(action="sale_reversed").count(), 1)

        self.client.post(f"/admin-portal/sales/{sale.pk}/undo/")
        earliest.refresh_from_db()
        self.batch.refresh_from_db()
        self.assertEqual(earliest.quantity_remaining, 3)
        self.assertEqual(self.batch.quantity_remaining, 1000)
        self.assertEqual(AuditLog.objects.filter(action="sale_reversed").count(), 1)

    def test_sale_undo_is_owner_only_and_rejects_sales_over_two_hours(self):
        sale = create_sale(
            actor=self.user,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            lines=[(self.product.pk, 4)],
        )
        self.client.force_login(self.user)

        forbidden = self.client.post(f"/admin-portal/sales/{sale.pk}/undo/")
        with self.assertRaisesMessage(ValidationError, "within two hours"):
            reverse_sale(
                sale_id=sale.pk,
                actor=self.user,
                now=sale.created_at + timedelta(hours=2, seconds=1),
            )
        sale.refresh_from_db()
        self.batch.refresh_from_db()

        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(sale.status, Sale.Status.COMPLETED)
        self.assertEqual(self.batch.quantity_remaining, 996)
        self.assertFalse(AuditLog.objects.filter(action="sale_reversed").exists())

    def test_completed_draft_undo_window_starts_at_completion(self):
        draft = create_sale(
            actor=self.user,
            mode=Sale.Mode.WHOLESALE,
            customer_name="Rural Clinic",
            customer_phone="0700000000",
            lines=[(self.product.pk, 2)],
            status=Sale.Status.DRAFT,
        )
        Sale.objects.filter(pk=draft.pk).update(
            created_at=timezone.now() - timedelta(hours=3)
        )
        draft.refresh_from_db()
        completed_sale = complete_draft_sale(sale=draft, actor=self.user)

        reversed_sale = reverse_sale(
            sale_id=completed_sale.pk,
            actor=self.user,
            now=timezone.now() + timedelta(minutes=1),
        )

        self.batch.refresh_from_db()
        self.assertEqual(reversed_sale.status, Sale.REVERSED_STATUS)
        self.assertEqual(self.batch.quantity_remaining, 1000)

    def test_manager_cannot_view_profit_alert_and_superuser_without_owner_role(self):
        manager = get_user_model().objects.create_user(
            username="manager", password="test-password", is_staff=True, is_superuser=True
        )
        profile = manager.profile
        profile.role = UserProfile.Role.MANAGER
        profile.save()
        self.client.force_login(manager)
        self.assertEqual(self.client.get("/admin-portal/alerts/profit-today/").status_code, 403)
        self.assertEqual(self.client.get("/django-admin/").status_code, 302)

    def test_explicit_sales_role_overrides_superuser_bypass_on_portal_routes(self):
        cashier = get_user_model().objects.create_superuser(
            username="sales-admin", password="test-password", email="sales@example.com"
        )
        profile = cashier.profile
        profile.role = UserProfile.Role.RETAIL_CASHIER
        profile.save()
        profile.shops.add(self.batch.shop)
        self.client.force_login(cashier)

        self.assertEqual(self.client.get("/sales/retail/").status_code, 200)
        self.assertEqual(self.client.get("/admin-portal/").status_code, 403)
        self.assertEqual(self.client.get("/admin-portal/stats.json").status_code, 403)

    def test_expired_batches_can_be_quarantined_and_are_removed_from_active_stock(self):
        self.batch.expiry_date = timezone.localdate() - timedelta(days=1)
        self.batch.save(update_fields=["expiry_date"])
        UserProfile.objects.filter(user=self.user).update(role=UserProfile.Role.MANAGER)
        self.client.force_login(self.user)

        response = self.client.post(
            f"/admin-portal/expired-batches/{self.batch.pk}/action/",
            {"action": StockBatch.Status.QUARANTINED},
        )
        self.batch.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.batch.status, StockBatch.Status.QUARANTINED)
        self.assertEqual(self.product.stock_units, 0)

    def test_owner_dashboard_and_staff_tools_render_with_role_updates(self):
        owner = get_user_model().objects.create_superuser(
            username="owner", password="test-password", email="owner@example.com"
        )
        UserProfile.objects.get_or_create(user=owner, defaults={"role": UserProfile.Role.OWNER})
        self.client.force_login(owner)

        dashboard = self.client.get("/admin-portal/")
        staff_response = self.client.get("/admin-portal/staff/")
        products_response = self.client.get("/admin-portal/products/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertContains(dashboard, "This month's net profit")
        self.assertEqual(staff_response.status_code, 200)
        self.assertEqual(products_response.status_code, 200)

    def test_owner_can_assign_manager_and_future_hospital_roles(self):
        owner = get_user_model().objects.create_superuser(
            username="role-owner", password="test-password", email="role-owner@example.com"
        )
        staff_user = get_user_model().objects.create_user(
            username="future-nurse", password="test-password"
        )
        self.client.force_login(owner)

        response = self.client.post(
            f"/admin-portal/staff/{staff_user.pk}/role/",
            {"role": UserProfile.Role.WARD_NURSE},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            UserProfile.objects.get(user=staff_user).role, UserProfile.Role.WARD_NURSE
        )
        self.assertTrue(staff_user.groups.filter(name="sueva:ward_nurse").exists())

    def test_staff_forms_block_manager_role_assignment(self):
        form = StaffForm(
            data={
                "username": "newstaff",
                "first_name": "New",
                "last_name": "Staff",
                "role": UserProfile.Role.MANAGER,
                "password1": "a-strong-test-password",
                "password2": "a-strong-test-password",
            },
            is_owner=False,
        )
        self.assertFalse(form.is_valid())

    def test_staff_shared_history_and_stock_are_read_only_and_non_owner_cannot_print(self):
        create_sale(
            actor=self.user,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            lines=[(self.product.pk, 2)],
        )
        self.client.force_login(self.user)

        overview = self.client.get("/staff/overview/")
        stock = self.client.get("/staff/available-stock/")
        history = self.client.get("/staff/sales-history/")

        self.assertEqual(overview.status_code, 200)
        self.assertEqual(stock.status_code, 200)
        self.assertEqual(history.status_code, 200)
        self.assertNotContains(history, "Print sale history")
        self.assertNotContains(history, "buying_price")
        self.assertNotContains(history, "0.10")
        self.assertEqual(
            self.client.get("/admin-portal/sales-history/print/").status_code, 403
        )
        self.assertEqual(self.client.get("/admin-portal/stock/").status_code, 403)

    def test_owner_can_print_history_and_manage_product_and_stock(self):
        owner = get_user_model().objects.create_superuser(
            username="print-owner",
            password="test-password",
            email="owner@example.com",
        )
        self.client.force_login(owner)

        print_page = self.client.get("/admin-portal/sales-history/print/")
        stock_page = self.client.get("/admin-portal/stock/")
        product_page = self.client.get("/admin-portal/products/")

        self.assertEqual(print_page.status_code, 200)
        self.assertEqual(stock_page.status_code, 200)
        self.assertEqual(product_page.status_code, 200)
        self.assertContains(stock_page, "Buying cost / unit")

    def test_staff_can_update_profile_and_password(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get("/accounts/profile/").status_code, 200)
        self.assertEqual(self.client.get("/accounts/password/").status_code, 200)
        profile_response = self.client.post(
            "/accounts/profile/",
            {
                "username": "updated-cashier",
                "first_name": "Updated",
                "last_name": "Cashier",
                "email": "cashier@example.com",
            },
        )
        self.user.refresh_from_db()
        self.assertEqual(profile_response.status_code, 302)
        self.assertEqual(self.user.username, "updated-cashier")
        self.assertEqual(self.user.first_name, "Updated")

        password_response = self.client.post(
            "/accounts/password/",
            {
                "old_password": "test-password",
                "new_password1": "a-new-strong-test-password",
                "new_password2": "a-new-strong-test-password",
            },
        )
        self.user.refresh_from_db()
        self.assertEqual(password_response.status_code, 302)
        self.assertTrue(self.user.check_password("a-new-strong-test-password"))

    def test_owner_can_create_staff_with_signal_provisioned_profile(self):
        owner = get_user_model().objects.create_superuser(
            username="staff-creator",
            password="test-password",
            email="owner@example.com",
        )
        self.client.force_login(owner)

        response = self.client.post(
            "/admin-portal/staff/new/",
            {
                "username": "new-cashier",
                "first_name": "New",
                "last_name": "Cashier",
                "role": UserProfile.Role.RETAIL_CASHIER,
                "shops": [self.batch.shop_id],
                "password1": "a-strong-staff-password",
                "password2": "a-strong-staff-password",
            },
        )

        new_user = get_user_model().objects.get(username="new-cashier")
        self.assertRedirects(response, "/admin-portal/staff/")
        self.assertEqual(new_user.profile.role, UserProfile.Role.RETAIL_CASHIER)

    def test_stock_batch_code_is_required_for_stock_intake(self):
        form = StockInForm(
            data={
                "medicine": self.product.medicine_id,
                "shop": self.batch.shop_id,
                "batch_code": "",
                "expiry_date": timezone.localdate() + timedelta(days=30),
                "quantity_received": 1,
                "buying_price_per_base_unit": "0.10",
                "retail_selling_price": "0.25",
                "wholesale_selling_price": "0.18",
                "reorder_level": 0,
                "retail_safety_reserve": 0,
                "location": self.batch.location_id,
            },
            owner=True,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("batch_code", form.errors)

    def test_stock_intake_medicine_field_provides_searchable_picker(self):
        owner = get_user_model().objects.create_superuser(
            username="search-owner",
            password="test-password",
            email="search-owner@example.com",
        )
        self.client.force_login(owner)

        response = self.client.get("/admin-portal/stock-in/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="stock-medicine-search"')
        self.assertContains(response, 'role="combobox"')
        self.assertContains(response, 'role="listbox"')
        self.assertContains(response, 'name="medicine"')
        self.assertContains(response, "Choose or search medicine")
        self.assertNotContains(response, 'aria-expanded="false" hidden')
        self.assertEqual(
            response.context["form"].fields["medicine"].widget.attrs["style"],
            "display:none",
        )

    def test_stock_intake_uses_one_medicine_with_shop_specific_prices(self):
        second_shop = Shop.objects.create(name="Independent Counter")
        owner = get_user_model().objects.create_superuser(
            username="intake-owner",
            password="test-password",
            email="intake-owner@example.com",
        )
        self.client.force_login(owner)

        response = self.client.post(
            "/admin-portal/stock-in/",
            {
                "medicine": self.product.medicine_id,
                "shop": second_shop.pk,
                "location": StockLocation.objects.get(name="Main Chemist").pk,
                "batch_code": "SECOND-SHOP",
                "expiry_date": (
                    timezone.localdate() + timedelta(days=90)
                ).isoformat(),
                "quantity_received": 3,
                "buying_price_per_base_unit": "0.15",
                "retail_selling_price": "0.35",
                "wholesale_selling_price": "22.00",
                "reorder_level": 30,
                "retail_safety_reserve": 4,
            },
        )
        shop_product = Product.objects.get(
            medicine=self.product.medicine,
            shop=second_shop,
        )
        batch = StockBatch.objects.get(batch_code="SECOND-SHOP")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Medicine.objects.filter(sku=self.product.sku).count(), 1)
        self.assertEqual(batch.product, shop_product)
        self.assertEqual(shop_product.buying_price, Decimal("0.15"))
        self.assertEqual(shop_product.retail_selling_price, Decimal("0.35"))
        self.assertEqual(shop_product.wholesale_selling_price, Decimal("22.00"))
        self.assertEqual(shop_product.reorder_level, 30)
        self.assertEqual(shop_product.retail_safety_reserve, 4)

    def test_owner_can_edit_batch_buying_and_shop_selling_prices(self):
        owner = get_user_model().objects.create_superuser(
            username="batch-pricing-owner",
            password="test-password",
            email="batch-pricing-owner@example.com",
        )
        self.client.force_login(owner)

        response = self.client.post(
            f"/admin-portal/stock/{self.batch.pk}/edit/",
            {
                "batch_code": "B-001",
                "location": self.batch.location_id,
                "quantity_remaining": "900",
                "expiry_date": self.batch.expiry_date.isoformat(),
                "status": StockBatch.Status.ACTIVE,
                "buying_price_per_base_unit": "0.12",
                "retail_selling_price": "0.30",
                "wholesale_selling_price": "0.20",
            },
        )

        self.assertRedirects(response, "/admin-portal/stock/")
        self.batch.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.batch.quantity_remaining, 900)
        self.assertEqual(self.batch.buying_price_per_base_unit, Decimal("0.12"))
        self.assertEqual(self.product.buying_price, Decimal("0.12"))
        self.assertEqual(self.product.retail_selling_price, Decimal("0.30"))
        self.assertEqual(self.product.wholesale_selling_price, Decimal("0.20"))

    def test_owner_cannot_edit_batch_or_prices_below_positive_profit(self):
        owner = get_user_model().objects.create_superuser(
            username="loss-pricing-owner",
            password="test-password",
            email="loss-pricing-owner@example.com",
        )
        self.client.force_login(owner)

        response = self.client.post(
            f"/admin-portal/stock/{self.batch.pk}/edit/",
            {
                "batch_code": "B-001",
                "location": self.batch.location_id,
                "quantity_remaining": "1000",
                "expiry_date": self.batch.expiry_date.isoformat(),
                "status": StockBatch.Status.ACTIVE,
                "buying_price_per_base_unit": "0.30",
                "retail_selling_price": "0.25",
                "wholesale_selling_price": "0.18",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "negative gross profit")
        self.batch.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.batch.buying_price_per_base_unit, Decimal("0.10"))
        self.assertEqual(self.product.retail_selling_price, Decimal("0.25"))
        self.assertEqual(self.product.wholesale_selling_price, Decimal("0.18"))

    def test_owner_stock_intake_rejects_cost_above_selling_prices(self):
        owner = get_user_model().objects.create_superuser(
            username="pricing-owner",
            password="test-password",
            email="pricing-owner@example.com",
        )
        self.client.force_login(owner)

        response = self.client.post(
            "/admin-portal/stock-in/",
            {
                "medicine": self.product.medicine_id,
                "shop": self.batch.shop_id,
                "location": StockLocation.objects.get(name="Main Chemist").pk,
                "batch_code": "LOSS-BATCH",
                "expiry_date": (
                    timezone.localdate() + timedelta(days=90)
                ).isoformat(),
                "quantity_received": 3,
                "buying_price_per_base_unit": "0.30",
                "retail_selling_price": "0.25",
                "wholesale_selling_price": "0.18",
                "reorder_level": 20,
                "retail_safety_reserve": 0,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "is higher than")
        self.assertFalse(StockBatch.objects.filter(batch_code="LOSS-BATCH").exists())

    def test_stock_intake_rejects_unconfigured_prices_for_manager(self):
        second_shop = Shop.objects.create(name="Unconfigured Counter")
        form = StockInForm(
            data={
                "medicine": self.product.medicine_id,
                "shop": second_shop.pk,
                "location": StockLocation.objects.get(name="Main Chemist").pk,
                "batch_code": "UNCONFIGURED",
                "quantity_received": 3,
                "expiry_date": (
                    timezone.localdate() + timedelta(days=90)
                ).isoformat(),
            },
            owner=False,
            shops=Shop.objects.filter(is_active=True),
        )

        self.assertFalse(form.is_valid())
        self.assertIn("configure this shop", form.errors["medicine"][0])

    def test_owner_product_and_stock_creation_return_to_their_lists(self):
        owner = get_user_model().objects.create_superuser(
            username="redirect-owner",
            password="test-password",
            email="owner@example.com",
        )
        second_shop = Shop.objects.create(name="Second Counter")
        location = StockLocation.objects.get(name="Main Chemist")
        self.client.force_login(owner)

        medicine_form = self.client.get("/admin-portal/products/new/")
        self.assertEqual(
            list(medicine_form.context["form"].fields),
            [
                "name",
                "sku",
                "generic_name",
                "base_unit",
                "pack_unit",
                "units_per_pack",
            ],
        )
        product_response = self.client.post(
            "/admin-portal/products/new/",
            {
                "name": "Paracetamol 500mg",
                "sku": "PARA-500",
                "generic_name": "",
                "base_unit": "tablet",
                "pack_unit": "box",
                "units_per_pack": 100,
            },
        )
        self.assertRedirects(product_response, "/admin-portal/products/")
        medicine = Medicine.objects.get(sku="PARA-500")
        self.assertSetEqual(
            set(medicine.shop_products.values_list("shop_id", flat=True)),
            {self.batch.shop_id, second_shop.pk},
        )
        stock_form = self.client.get("/admin-portal/stock-in/")
        self.assertTrue(
            {
                "medicine",
                "shop",
                "batch_code",
                "expiry_date",
                "quantity_received",
                "buying_price_per_base_unit",
                "retail_selling_price",
                "wholesale_selling_price",
                "reorder_level",
                "retail_safety_reserve",
            }.issubset(stock_form.context["form"].fields)
        )
        self.assertContains(stock_form, "Units reserved for walk-in retail stock planning.")

        stock_response = self.client.post(
            "/admin-portal/stock-in/",
            {
                "medicine": self.product.medicine_id,
                "shop": self.batch.shop_id,
                "location": location.pk,
                "batch_code": "",
                "quantity_received": 20,
                "expiry_date": (timezone.localdate() + timedelta(days=120)).isoformat(),
                "buying_price_per_base_unit": "0.12",
                "retail_selling_price": "0.30",
                "wholesale_selling_price": "20.00",
                "reorder_level": "25",
                "retail_safety_reserve": "10",
            },
        )
        self.assertRedirects(stock_response, "/admin-portal/stock/")
        self.assertTrue(
            StockBatch.objects.filter(product=self.product, batch_code__isnull=True).exists()
        )

    def test_shop_stock_and_sales_are_isolated_and_owner_can_switch_shops(self):
        second_shop = Shop.objects.create(name="Outpatient Counter")
        second_product = self.create_shop_product(
            second_shop,
            name="Amoxicillin Clinic Pack",
            retail_selling_price=Decimal("0.40"),
        )
        second_batch = StockBatch.objects.create(
            product=second_product,
            shop=second_shop,
            batch_code="B-001",
            quantity_received=50,
            quantity_remaining=50,
            expiry_date=timezone.localdate() + timedelta(days=120),
            buying_price_per_base_unit=Decimal("0.12"),
            received_by=self.user,
        )
        with self.assertRaisesMessage(
            ValidationError, "selected product is no longer available"
        ):
            create_sale(
                actor=self.user,
                mode=Sale.Mode.RETAIL,
                customer_name="",
                customer_phone="",
                lines=[(self.product.pk, 1)],
                shop=second_shop,
            )
        owner = get_user_model().objects.create_superuser(
            username="multi-shop-owner",
            password="test-password",
            email="owner@example.com",
        )
        self.client.force_login(owner)

        main_dashboard = self.client.get(
            f"/sales/shops/{self.batch.shop_id}/retail/"
        )
        second_dashboard = self.client.get(
            f"/sales/shops/{second_shop.pk}/retail/"
        )
        sale_response = self.client.post(
            f"/sales/shops/{second_shop.pk}/retail/checkout/",
            {
                "product_ids": [second_product.pk],
                "quantities": [5],
                "payment_mode": Sale.PaymentMode.CASH,
                "order_status": Sale.Status.COMPLETED,
            },
        )

        self.batch.refresh_from_db()
        second_batch.refresh_from_db()
        self.assertEqual(main_dashboard.context["products"][0]["stock_units"], 1000)
        self.assertEqual(second_dashboard.context["products"][0]["stock_units"], 50)
        self.assertEqual(sale_response.status_code, 302)
        self.assertEqual(self.batch.quantity_remaining, 1000)
        self.assertEqual(second_batch.quantity_remaining, 45)
        second_sale_item = Sale.objects.get(shop=second_shop).items.get()
        self.assertEqual(second_sale_item.quantity, 5)
        self.assertEqual(second_sale_item.product, second_product)
        self.assertEqual(second_sale_item.unit_price, Decimal("0.40"))

    def test_staff_is_limited_to_assigned_shops_and_sees_shop_scoped_stock(self):
        second_shop = Shop.objects.create(name="Ward Pharmacy")
        second_product = self.create_shop_product(second_shop)
        StockBatch.objects.create(
            product=second_product,
            shop=second_shop,
            batch_code="WARD-01",
            quantity_received=7,
            quantity_remaining=7,
            expiry_date=timezone.localdate() + timedelta(days=90),
            received_by=self.user,
        )
        self.profile.role = UserProfile.Role.DUAL_SALES
        self.profile.save()
        self.profile.shops.set([second_shop])
        self.client.force_login(self.user)

        assigned_dashboard = self.client.get(
            f"/sales/shops/{second_shop.pk}/retail/"
        )
        wrong_shop_dashboard = self.client.get(
            f"/sales/shops/{self.batch.shop_id}/retail/"
        )
        shared_stock = self.client.get("/staff/available-stock/")

        self.assertEqual(assigned_dashboard.status_code, 200)
        self.assertEqual(
            assigned_dashboard.context["products"][0]["stock_units"], 7
        )
        self.assertEqual(wrong_shop_dashboard.status_code, 403)
        self.assertContains(shared_stock, second_product.name)
        self.assertContains(shared_stock, "Ward Pharmacy")
        self.assertNotContains(shared_stock, "B-001")

    def test_owner_shop_management_cards_and_permanent_delete_removes_shop_history(self):
        owner = get_user_model().objects.create_superuser(
            username="shop-owner",
            password="test-password",
            email="owner@example.com",
        )
        second_shop = Shop.objects.create(name="Theatre Dispensary")
        second_product = self.create_shop_product(second_shop)
        second_batch = StockBatch.objects.create(
            product=second_product,
            shop=second_shop,
            batch_code="THEATRE-1",
            quantity_received=10,
            quantity_remaining=10,
            expiry_date=timezone.localdate() + timedelta(days=90),
            received_by=owner,
        )
        sale = create_sale(
            actor=owner,
            mode=Sale.Mode.RETAIL,
            customer_name="",
            customer_phone="",
            lines=[(second_product.pk, 2)],
            shop=second_shop,
        )
        assigned_staff = get_user_model().objects.create_user(
            username="shop-assigned-staff",
            password="test-password",
        )
        assigned_staff.profile.shops.set([second_shop])
        self.client.force_login(owner)

        dashboard = self.client.get("/admin-portal/")
        shop_stock = self.client.get(f"/admin-portal/shops/{second_shop.pk}/stock/")
        stats_response = self.client.get("/admin-portal/stats.json")
        shop_page = self.client.get("/admin-portal/shops/")
        active_delete_response = self.client.post(
            f"/admin-portal/shops/{second_shop.pk}/delete/"
        )

        self.assertContains(dashboard, "Active shops")
        self.assertContains(dashboard, "2", html=False)
        shop_cards = {
            shop["id"]: shop for shop in dashboard.context["shop_stock_cards"]
        }
        self.assertEqual(len(shop_cards), 2)
        self.assertEqual(shop_cards[second_shop.pk]["available_units"], 8)
        self.assertEqual(shop_cards[self.batch.shop_id]["available_units"], 1000)
        self.assertEqual(shop_stock.status_code, 200)
        self.assertContains(shop_stock, "THEATRE-1")
        self.assertNotContains(shop_stock, "B-001")
        self.assertEqual(
            {
                row["id"]: row["available_units"]
                for row in stats_response.json()["shop_stock"]
            }[second_shop.pk],
            8,
        )
        self.assertEqual(shop_page.status_code, 200)
        self.assertContains(shop_page, "Theatre Dispensary")
        self.assertContains(shop_page, "Deactivate")
        self.assertNotContains(shop_page, "Delete permanently")
        self.assertEqual(active_delete_response.status_code, 302)
        self.assertTrue(Shop.objects.filter(pk=second_shop.pk).exists())
        self.assertTrue(StockBatch.objects.filter(pk=second_batch.pk).exists())

        deactivate_response = self.client.post(
            f"/admin-portal/shops/{second_shop.pk}/deactivate/"
        )
        shop_page = self.client.get("/admin-portal/shops/")
        self.assertEqual(deactivate_response.status_code, 302)
        self.assertContains(shop_page, "Delete permanently")

        delete_response = self.client.post(
            f"/admin-portal/shops/{second_shop.pk}/delete/"
        )
        self.assertContains(shop_page, "Delete permanently")
        self.assertEqual(delete_response.status_code, 302)
        self.assertFalse(Shop.objects.filter(pk=second_shop.pk).exists())
        self.assertFalse(Product.objects.filter(pk=second_product.pk).exists())
        self.assertFalse(StockBatch.objects.filter(pk=second_batch.pk).exists())
        self.assertFalse(Sale.objects.filter(pk=sale.pk).exists())
        self.assertFalse(SaleBatchAllocation.objects.filter(batch=second_batch).exists())
        self.assertFalse(assigned_staff.profile.shops.exists())
        self.assertTrue(
            AuditLog.objects.filter(
                actor=owner,
                action="shop",
                details__contains="Permanently deleted shop Theatre Dispensary",
            ).exists()
        )

        main_shop = self.batch.shop
        replacement_shop = Shop.objects.create(name="Replacement Shop")
        main_shop_deactivate_response = self.client.post(
            f"/admin-portal/shops/{main_shop.pk}/deactivate/"
        )
        main_shop_response = self.client.post(
            f"/admin-portal/shops/{main_shop.pk}/delete/"
        )

        self.assertEqual(main_shop_deactivate_response.status_code, 302)
        self.assertEqual(main_shop_response.status_code, 302)
        self.assertFalse(Shop.objects.filter(pk=main_shop.pk).exists())
        self.assertFalse(Product.objects.filter(pk=self.product.pk).exists())
        self.assertFalse(StockBatch.objects.filter(pk=self.batch.pk).exists())
        self.assertTrue(Medicine.objects.filter(pk=self.product.medicine_id).exists())
        self.assertEqual(default_shop(), replacement_shop.pk)
        self.assertFalse(Shop.objects.filter(name="Main Chemist").exists())
        new_staff = get_user_model().objects.create_user(
            username="replacement-shop-staff",
            password="test-password",
        )
        self.assertEqual(
            list(new_staff.profile.shops.values_list("pk", flat=True)),
            [replacement_shop.pk],
        )

    def test_owner_cannot_rename_default_shop(self):
        owner = get_user_model().objects.create_superuser(
            username="default-shop-owner",
            password="test-password",
            email="owner@example.com",
        )
        self.client.force_login(owner)

        response = self.client.post(
            f"/admin-portal/shops/{self.batch.shop_id}/edit/",
            {
                "name": "Renamed Chemist",
                "address": "",
                "phone": "",
                "is_active": "on",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.batch.shop.refresh_from_db()
        self.assertEqual(self.batch.shop.name, "Main Chemist")
        self.assertContains(response, "default Main Chemist shop name cannot be changed")

    def test_owner_can_change_own_password_and_reset_staff_password_without_old_password(self):
        owner = get_user_model().objects.create_superuser(
            username="password-owner",
            password="test-password",
            email="owner@example.com",
        )
        self.client.force_login(owner)

        own_password_response = self.client.post(
            "/accounts/password/",
            {
                "new_password1": "Cobalt-Distance-94-Mango-River",
                "new_password2": "Cobalt-Distance-94-Mango-River",
            },
        )
        staff_password_response = self.client.post(
            f"/admin-portal/staff/{self.user.pk}/password/",
            {
                "new_password1": "Tundra-Maple-73-Harbor-Pine",
                "new_password2": "Tundra-Maple-73-Harbor-Pine",
            },
        )
        owner.refresh_from_db()
        self.user.refresh_from_db()

        self.assertEqual(own_password_response.status_code, 302)
        self.assertEqual(staff_password_response.status_code, 302)
        self.assertTrue(owner.check_password("Cobalt-Distance-94-Mango-River"))
        self.assertTrue(self.user.check_password("Tundra-Maple-73-Harbor-Pine"))

    def test_login_discloses_inactive_account_and_no_active_shop(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        inactive_account = self.client.post(
            "/accounts/login/",
            {"username": "cashier", "password": "test-password"},
        )
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])
        inactive_shop = self.batch.shop
        inactive_shop.is_active = False
        inactive_shop.save(update_fields=["is_active"])
        no_active_shop = self.client.post(
            "/accounts/login/",
            {"username": "cashier", "password": "test-password"},
        )

        self.assertContains(inactive_account, "This staff account is inactive")
        self.assertContains(no_active_shop, "No active shop is assigned")

    def test_low_stock_alerts_only_count_available_units_in_each_shop(self):
        self.batch.quantity_remaining = 0
        self.batch.save(update_fields=["quantity_remaining"])
        self.product.reorder_level = 20
        self.product.save(update_fields=["reorder_level"])

        second_shop = Shop.objects.create(name="Second Low Stock Shop")
        second_product = self.create_shop_product(
            second_shop,
            reorder_level=20,
        )
        StockBatch.objects.create(
            product=second_product,
            shop=second_shop,
            batch_code="LOW-STOCK-SECOND",
            quantity_received=8,
            quantity_remaining=8,
            expiry_date=timezone.localdate() + timedelta(days=90),
            buying_price_per_base_unit=Decimal("0.10"),
            received_by=self.user,
        )

        stats = inventory_kpis(
            shop_ids=[self.batch.shop_id, second_shop.pk],
            today=timezone.localdate(),
        )
        owner = get_user_model().objects.create_superuser(
            username="low-stock-owner",
            password="test-password",
            email="low-stock-owner@example.com",
        )
        self.client.force_login(owner)
        alert = self.client.get("/admin-portal/alerts/low-stock/")
        cards = {
            card["id"]: card for card in alert.context["shop_alert_cards"]
        }

        self.assertEqual(stats["low_stock_products"], 1)
        self.assertEqual(alert.status_code, 200)
        self.assertEqual(cards[self.batch.shop_id]["low_stock_products"], 0)
        self.assertEqual(cards[second_shop.pk]["low_stock_products"], 1)
