from django.db import migrations, models


def backfill_missing_batch_codes(apps, schema_editor):
    StockBatch = apps.get_model("sales", "StockBatch")
    database = schema_editor.connection.alias
    batches = StockBatch.objects.using(database).order_by("pk").iterator()
    for batch in batches:
        if (batch.batch_code or "").strip():
            continue
        base_code = f"LEGACY-{batch.pk}"
        code = base_code
        suffix = 1
        while StockBatch.objects.using(database).filter(
            shop_id=batch.shop_id,
            product_id=batch.product_id,
            batch_code=code,
        ).exclude(pk=batch.pk).exists():
            code = f"{base_code}-{suffix}"
            suffix += 1
        StockBatch.objects.using(database).filter(pk=batch.pk).update(batch_code=code)


class Migration(migrations.Migration):
    dependencies = [
        ("sales", "0010_financialreportingsettings"),
    ]

    operations = [
        migrations.RunPython(
            backfill_missing_batch_codes,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="stockbatch",
            name="batch_code",
            field=models.CharField(max_length=64),
        ),
    ]
