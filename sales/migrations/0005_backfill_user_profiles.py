from django.conf import settings
from django.db import migrations


def create_missing_profiles(apps, schema_editor):
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    UserProfile = apps.get_model("sales", "UserProfile")
    database = schema_editor.connection.alias

    for user in User.objects.using(database).all().iterator():
        UserProfile.objects.using(database).get_or_create(
            user_id=user.pk,
            defaults={
                "role": "owner" if user.is_superuser else "retail_cashier",
            },
        )


class Migration(migrations.Migration):
    dependencies = [
        ("sales", "0004_alter_stockbatch_batch_code"),
    ]

    operations = [
        migrations.RunPython(create_missing_profiles, migrations.RunPython.noop),
    ]
