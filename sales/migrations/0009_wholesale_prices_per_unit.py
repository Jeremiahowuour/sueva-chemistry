from decimal import Decimal, ROUND_HALF_UP

from django.db import migrations, models
import django.core.validators


PRICE_QUANTUM = Decimal("0.000001")
LEGACY_PRICE_QUANTUM = Decimal("0.01")


def convert_prices_to_unit_prices(apps, schema_editor):
    Product = apps.get_model("sales", "Product")
    database = schema_editor.connection.alias
    products = list(
        Product.objects.using(database).select_related("medicine").iterator()
    )
    for product in products:
        unit_count = product.medicine.units_per_pack
        if unit_count < 1:
            raise ValueError(
                f"Medicine {product.medicine_id} has an invalid pack size."
            )
        unit_price = (product.wholesale_selling_price / unit_count).quantize(
            PRICE_QUANTUM, rounding=ROUND_HALF_UP
        )
        Product.objects.using(database).filter(pk=product.pk).update(
            wholesale_selling_price=unit_price
        )


def restore_pack_prices(apps, schema_editor):
    Product = apps.get_model("sales", "Product")
    database = schema_editor.connection.alias
    products = list(
        Product.objects.using(database).select_related("medicine").iterator()
    )
    for product in products:
        pack_price = (
            product.wholesale_selling_price * product.medicine.units_per_pack
        ).quantize(LEGACY_PRICE_QUANTUM, rounding=ROUND_HALF_UP)
        Product.objects.using(database).filter(pk=product.pk).update(
            wholesale_selling_price=pack_price
        )


class Migration(migrations.Migration):
    dependencies = [
        ("sales", "0008_global_medicine_catalog"),
    ]

    operations = [
        migrations.AlterField(
            model_name="product",
            name="wholesale_selling_price",
            field=models.DecimalField(
                decimal_places=6,
                max_digits=12,
                validators=[django.core.validators.MinValueValidator(0)],
                verbose_name="Wholesale selling price per unit",
            ),
        ),
        migrations.RunPython(convert_prices_to_unit_prices, restore_pack_prices),
        migrations.AlterField(
            model_name="saleitem",
            name="unit_price",
            field=models.DecimalField(decimal_places=6, max_digits=12),
        ),
    ]
