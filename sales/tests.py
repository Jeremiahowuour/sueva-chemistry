from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from .forms import StaffForm
from .models import (
    Product,
    Sale,
    SaleBatchAllocation,
    StockBatch,
    StockLocation,
    Shop,
    UserProfile,
)
from .services import complete_draft_sale, create_sale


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
            wholesale_selling_price=Decimal("18.00"),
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

    def test_wholesale_sale_deducts_pack_equivalent_and_snapshots_profit(self):
        sale = create_sale(
            actor=self.user,
            mode=Sale.Mode.WHOLESALE,
            customer_name="Rural Clinic",
            customer_phone="0700000000",
            lines=[(self.product.pk, 5)],
        )

        self.batch.refresh_from_db()
        item = sale.items.get()
        self.assertEqual(self.batch.quantity_remaining, 500)
        self.assertEqual(item.quantity_base_units, 500)
        self.assertEqual(item.revenue, Decimal("90.00"))
        self.assertEqual(item.cost, Decimal("50.00"))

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

    def test_wholesale_minimum_and_retail_reserve_are_enforced(self):
        self.product.minimum_wholesale_qty = 2
        self.product.retail_safety_reserve = 200
        self.product.save(update_fields=["minimum_wholesale_qty", "retail_safety_reserve"])

        with self.assertRaisesMessage(ValidationError, "Wholesale minimum"):
            create_sale(
                actor=self.user,
                mode=Sale.Mode.WHOLESALE,
                customer_name="Clinic",
                customer_phone="0700000000",
                lines=[(self.product.pk, 1)],
            )
        with self.assertRaisesMessage(ValidationError, "Available: 8 box(s)"):
            create_sale(
                actor=self.user,
                mode=Sale.Mode.WHOLESALE,
                customer_name="Clinic",
                customer_phone="0700000000",
                lines=[(self.product.pk, 9)],
            )
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.quantity_remaining, 1000)
        self.assertEqual(Sale.objects.count(), 0)

    def test_draft_does_not_reserve_stock_and_can_be_completed_later(self):
        draft = create_sale(
            actor=self.user,
            mode=Sale.Mode.WHOLESALE,
            customer_name="Rural Clinic",
            customer_phone="0700000000",
            lines=[(self.product.pk, 3)],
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

    def test_draft_can_hold_unavailable_quantity_and_completion_rechecks_stock(self):
        draft = create_sale(
            actor=self.user,
            mode=Sale.Mode.WHOLESALE,
            customer_name="Rural Clinic",
            customer_phone="0700000000",
            lines=[(self.product.pk, 15)],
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

    def test_wholesale_cashier_is_redirected_to_wholesale_and_retail_is_denied(self):
        self.profile.role = UserProfile.Role.WHOLESALE_CLERK
        self.profile.save()
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get("/sales/").url,
            f"/sales/shops/{self.batch.shop_id}/wholesale/",
        )
        self.assertEqual(self.client.get("/sales/retail/").status_code, 403)

    def test_wholesale_dashboard_exposes_only_wholesale_price_and_pack_quantity(self):
        self.profile.role = UserProfile.Role.WHOLESALE_CLERK
        self.profile.save()
        self.client.force_login(self.user)

        response = self.client.get("/sales/wholesale/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-price="18.00"')
        self.assertNotContains(response, "0.25")
        self.assertNotContains(response, "0.10")
        self.assertEqual(response.context["products"][0]["available_wholesale_packs"], 10)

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
        self.assertEqual(stats["available_units"], 1072)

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

    def test_stock_batch_number_is_optional_and_blank_batch_codes_do_not_collide(self):
        first = StockBatch.objects.create(
            product=self.product,
            batch_code=None,
            quantity_received=10,
            quantity_remaining=10,
            expiry_date=timezone.localdate() + timedelta(days=30),
            received_by=self.user,
        )
        second = StockBatch.objects.create(
            product=self.product,
            batch_code=None,
            quantity_received=5,
            quantity_remaining=5,
            expiry_date=timezone.localdate() + timedelta(days=60),
            received_by=self.user,
        )

        self.assertIsNone(first.batch_code)
        self.assertIsNone(second.batch_code)

    def test_owner_product_and_stock_creation_return_to_their_lists(self):
        owner = get_user_model().objects.create_superuser(
            username="redirect-owner",
            password="test-password",
            email="owner@example.com",
        )
        location = StockLocation.objects.get(name="Main Chemist")
        self.client.force_login(owner)

        product_response = self.client.post(
            "/admin-portal/products/new/",
            {
                "sku": "PARA-500",
                "name": "Paracetamol 500mg",
                "generic_name": "",
                "base_unit": "tablet",
                "pack_unit": "box",
                "units_per_pack": 100,
                "buying_price": "0.05",
                "retail_selling_price": "0.10",
                "wholesale_selling_price": "8.00",
                "minimum_wholesale_qty": 1,
                "retail_safety_reserve": 0,
                "reorder_level": 20,
                "active": "on",
            },
        )
        self.assertRedirects(product_response, "/admin-portal/products/")

        stock_response = self.client.post(
            "/admin-portal/stock-in/",
            {
                "product": self.product.pk,
                "shop": self.batch.shop_id,
                "location": location.pk,
                "batch_code": "",
                "quantity_received": 20,
                "expiry_date": (timezone.localdate() + timedelta(days=120)).isoformat(),
                "buying_price_per_base_unit": "0.12",
            },
        )
        self.assertRedirects(stock_response, "/admin-portal/stock/")
        self.assertTrue(
            StockBatch.objects.filter(product=self.product, batch_code__isnull=True).exists()
        )

    def test_shop_stock_and_sales_are_isolated_and_owner_can_switch_shops(self):
        second_shop = Shop.objects.create(name="Outpatient Counter")
        second_batch = StockBatch.objects.create(
            product=self.product,
            shop=second_shop,
            batch_code="B-001",
            quantity_received=50,
            quantity_remaining=50,
            expiry_date=timezone.localdate() + timedelta(days=120),
            buying_price_per_base_unit=Decimal("0.12"),
            received_by=self.user,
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
                "product_ids": [self.product.pk],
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
        self.assertEqual(Sale.objects.get(shop=second_shop).items.get().quantity, 5)

    def test_staff_is_limited_to_assigned_shops_and_sees_shop_scoped_stock(self):
        second_shop = Shop.objects.create(name="Ward Pharmacy")
        StockBatch.objects.create(
            product=self.product,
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
        self.assertContains(shared_stock, "Ward Pharmacy")
        self.assertNotContains(shared_stock, "B-001")

    def test_owner_shop_management_cards_and_archive_preserve_history(self):
        owner = get_user_model().objects.create_superuser(
            username="shop-owner",
            password="test-password",
            email="owner@example.com",
        )
        second_shop = Shop.objects.create(name="Theatre Dispensary")
        StockBatch.objects.create(
            product=self.product,
            shop=second_shop,
            batch_code="THEATRE-1",
            quantity_received=10,
            quantity_remaining=10,
            expiry_date=timezone.localdate() + timedelta(days=90),
            received_by=owner,
        )
        self.client.force_login(owner)

        dashboard = self.client.get("/admin-portal/")
        shop_page = self.client.get("/admin-portal/shops/")
        delete_response = self.client.post(
            f"/admin-portal/shops/{second_shop.pk}/delete/"
        )
        second_shop.refresh_from_db()

        self.assertContains(dashboard, "Active shops")
        self.assertContains(dashboard, "2", html=False)
        self.assertEqual(shop_page.status_code, 200)
        self.assertContains(shop_page, "Theatre Dispensary")
        self.assertEqual(delete_response.status_code, 302)
        self.assertFalse(second_shop.is_active)
        self.assertTrue(second_shop.stock_batches.exists())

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
