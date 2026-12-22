from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.db.models.signals import post_migrate, post_save
from django.dispatch import receiver

from .models import Shop, UserProfile


@receiver(post_save, sender=get_user_model(), dispatch_uid="sales.ensure_user_profile")
def ensure_user_profile(sender, instance, created, **kwargs):
    if created or instance.is_superuser:
        profile, profile_created = UserProfile.objects.get_or_create(
            user=instance,
            defaults={
                "role": (
                    UserProfile.Role.OWNER
                    if instance.is_superuser
                    else UserProfile.Role.RETAIL_CASHIER
                )
            },
        )
        if profile_created and not instance.is_superuser:
            shop, _ = Shop.objects.get_or_create(
                name="Main Chemist",
                defaults={"is_active": True},
            )
            profile.shops.add(shop)


ROLE_PERMISSIONS = {
    UserProfile.Role.OWNER: {
        "product": {"view_product", "add_product", "change_product", "delete_product", "view_cost_prices"},
        "stockbatch": {
            "view_stockbatch",
            "add_stockbatch",
            "change_stockbatch",
            "delete_stockbatch",
            "manage_inventory",
            "view_inventory_alerts",
        },
        "sale": {"view_sale", "add_sale", "view_financial_metrics"},
        "saleitem": {"view_saleitem"},
        "auditlog": {"view_auditlog"},
        "userprofile": {"view_userprofile", "add_userprofile", "change_userprofile"},
    },
    UserProfile.Role.MANAGER: {
        "stockbatch": {
            "add_stockbatch",
            "change_stockbatch",
            "manage_inventory",
            "view_inventory_alerts",
        },
        "auditlog": {"view_auditlog"},
    },
    UserProfile.Role.RETAIL_CASHIER: {
        "sale": {"add_sale"},
    },
    UserProfile.Role.WHOLESALE_CLERK: {
        "sale": {"add_sale"},
    },
    UserProfile.Role.DUAL_SALES: {
        "sale": {"add_sale"},
    },
}


@receiver(post_migrate, dispatch_uid="sales.configure_role_groups")
def configure_role_groups(sender, **kwargs):
    if sender.name != "sales":
        return

    content_types = {
        content_type.model: content_type
        for content_type in ContentType.objects.filter(
            app_label="sales",
            model__in={
                "product",
                "stockbatch",
                "sale",
                "saleitem",
                "auditlog",
                "userprofile",
            },
        )
    }

    for role, _label in UserProfile.Role.choices:
        group, _ = Group.objects.get_or_create(name=f"sueva:{role}")
        permission_map = ROLE_PERMISSIONS.get(role, {})
        permission_ids = []
        for model_name, codenames in permission_map.items():
            content_type = content_types.get(model_name)
            if content_type is None:
                continue
            permission_ids.extend(
                Permission.objects.filter(
                    content_type=content_type, codename__in=codenames
                ).values_list("pk", flat=True)
            )
        group.permissions.set(permission_ids)

    for profile in UserProfile.objects.select_related("user").iterator():
        role_group = Group.objects.filter(name=f"sueva:{profile.role}").first()
        role_groups = profile.user.groups.filter(name__startswith="sueva:")
        if role_group is None:
            profile.user.groups.remove(*role_groups)
        else:
            profile.user.groups.remove(*role_groups.exclude(pk=role_group.pk))
            profile.user.groups.add(role_group)
