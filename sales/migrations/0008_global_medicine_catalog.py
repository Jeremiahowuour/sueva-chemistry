import django.core.validators
import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def create_global_medicines(apps, schema_editor):
    Medicine = apps.get_model("sales", "Medicine")
    Product = apps.get_model("sales", "Product")
    Shop = apps.get_model("sales", "Shop")
    database = schema_editor.connection.alias
    main_shop_id = (
        Shop.objects.using(database)
        .filter(name="Main Chemist")
        .values_list("pk", flat=True)
        .first()
    )
    shops = list(Shop.objects.using(database).order_by("pk"))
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
    skus = list(
        Product.objects.using(database)
        .order_by()
        .values_list("sku", flat=True)
        .distinct()
    )

    for sku in skus:
        products = list(
            Product.objects.using(database)
            .filter(sku=sku)
            .order_by("shop_id", "pk")
        )
        source = next(
            (
                product
                for product in products
                if product.shop_id == main_shop_id
            ),
            products[0],
        )
        medicine = Medicine.objects.using(database).create(
            sku=source.sku,
            name=source.name,
            generic_name=source.generic_name,
            base_unit=source.base_unit,
            pack_unit=source.pack_unit,
            units_per_pack=source.units_per_pack,
            active=any(product.active for product in products),
        )
        for product in products:
            Product.objects.using(database).filter(pk=product.pk).update(
                medicine_id=medicine.pk
            )

        for shop in shops:
            if Product.objects.using(database).filter(
                medicine_id=medicine.pk,
                shop_id=shop.pk,
            ).exists():
                continue
            copied_fields = {
                field: getattr(source, field) for field in product_fields
            }
            copied_fields["active"] = medicine.active
            Product.objects.using(database).create(
                shop_id=shop.pk,
                medicine_id=medicine.pk,
                **copied_fields,
            )


def refuse_unsafe_reverse(apps, schema_editor):
    raise IrreversibleError(
        "Shop product variants cannot be safely merged back into the old catalog."
    )


class Migration(migrations.Migration):
    dependencies = [
        ("sales", "0007_shop_scoped_products"),
    ]

    operations = [
        migrations.CreateModel(
            name="Medicine",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("sku", models.CharField(max_length=32, unique=True)),
                ("name", models.CharField(max_length=160)),
                ("generic_name", models.CharField(blank=True, max_length=160)),
                ("base_unit", models.CharField(default="tablet", max_length=32)),
                ("pack_unit", models.CharField(default="box", max_length=32)),
                (
                    "units_per_pack",
                    models.PositiveIntegerField(
                        default=1,
                        validators=[django.core.validators.MinValueValidator(1)],
                    ),
                ),
                ("active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "ordering": ["name"],
            },
        ),
        migrations.AddConstraint(
            model_name="medicine",
            constraint=models.CheckConstraint(
                condition=models.Q(("units_per_pack__gte", 1)),
                name="medicine_pack_units_positive",
            ),
        ),
        migrations.AddField(
            model_name="product",
            name="medicine",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="shop_products",
                to="sales.medicine",
            ),
        ),
        migrations.RunPython(create_global_medicines, refuse_unsafe_reverse),
        migrations.AlterField(
            model_name="product",
            name="medicine",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="shop_products",
                to="sales.medicine",
            ),
        ),
    ]
