import django.db.models.deletion
import sales.models
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def split_products_by_shop(apps, schema_editor):
    Product = apps.get_model("sales", "Product")
    SaleItem = apps.get_model("sales", "SaleItem")
    Sale = apps.get_model("sales", "Sale")
    Shop = apps.get_model("sales", "Shop")
    StockBatch = apps.get_model("sales", "StockBatch")
    database = schema_editor.connection.alias

    main_shop = Shop.objects.using(database).filter(name="Main Chemist").first()
    if main_shop is None:
        raise RuntimeError("The Main Chemist shop must exist before splitting products.")

    product_fields = (
        "sku",
        "name",
        "generic_name",
        "base_unit",
        "pack_unit",
        "units_per_pack",
        "buying_price",
        "retail_selling_price",
        "wholesale_selling_price",
        "minimum_wholesale_qty",
        "retail_safety_reserve",
        "reorder_level",
        "active",
    )
    products = list(Product.objects.using(database).order_by("pk"))
    for product in products:
        stock_shop_ids = set(
            StockBatch.objects.using(database)
            .filter(product_id=product.pk)
            .values_list("shop_id", flat=True)
        )
        sale_shop_ids = set(
            SaleItem.objects.using(database)
            .filter(product_id=product.pk)
            .values_list("sale__shop_id", flat=True)
        )
        shop_ids = stock_shop_ids | sale_shop_ids
        primary_shop_id = (
            main_shop.pk
            if not shop_ids or main_shop.pk in shop_ids
            else min(shop_ids)
        )
        product.shop_id = primary_shop_id
        product.save(using=database, update_fields=["shop"])

        for shop_id in sorted(shop_ids - {primary_shop_id}):
            copied_fields = {field: getattr(product, field) for field in product_fields}
            shop_product = Product.objects.using(database).create(
                shop_id=shop_id,
                **copied_fields,
            )
            StockBatch.objects.using(database).filter(
                product_id=product.pk,
                shop_id=shop_id,
            ).update(product_id=shop_product.pk)
            SaleItem.objects.using(database).filter(
                product_id=product.pk,
                sale__shop_id=shop_id,
            ).update(product_id=shop_product.pk)


def refuse_unsafe_reverse(apps, schema_editor):
    raise IrreversibleError(
        "Shop-specific product copies cannot be safely merged back into a shared catalog."
    )


class Migration(migrations.Migration):
    dependencies = [
        ("sales", "0006_shop_remove_stockbatch_unique_product_batch_code_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="product",
            name="shop",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="products",
                to="sales.shop",
            ),
        ),
        migrations.AlterField(
            model_name="product",
            name="sku",
            field=models.CharField(max_length=32),
        ),
        migrations.RunPython(split_products_by_shop, refuse_unsafe_reverse),
        migrations.AlterField(
            model_name="product",
            name="shop",
            field=models.ForeignKey(
                default=sales.models.default_shop,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="products",
                to="sales.shop",
            ),
        ),
        migrations.AddConstraint(
            model_name="product",
            constraint=models.UniqueConstraint(
                fields=("shop", "sku"),
                name="unique_shop_product_sku",
            ),
        ),
    ]
