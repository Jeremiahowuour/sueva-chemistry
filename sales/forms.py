from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.db.models import Q

from .models import (
    Medicine,
    Product,
    Shop,
    StockBatch,
    StockLocation,
    UserProfile,
    ensure_shop_products,
)

User = get_user_model()


def staff_role_choices(is_owner):
    choices = [
        (UserProfile.Role.RETAIL_CASHIER, UserProfile.Role.RETAIL_CASHIER.label),
        (UserProfile.Role.WHOLESALE_CLERK, UserProfile.Role.WHOLESALE_CLERK.label),
        (UserProfile.Role.DUAL_SALES, UserProfile.Role.DUAL_SALES.label),
    ]
    if is_owner:
        choices.extend(
            [
                (UserProfile.Role.OWNER, UserProfile.Role.OWNER.label),
                (UserProfile.Role.MANAGER, UserProfile.Role.MANAGER.label),
                (UserProfile.Role.DOCTOR, UserProfile.Role.DOCTOR.label),
                (UserProfile.Role.LAB_TECH, UserProfile.Role.LAB_TECH.label),
                (UserProfile.Role.WARD_NURSE, UserProfile.Role.WARD_NURSE.label),
                (
                    UserProfile.Role.CHIEF_PHARMACIST,
                    UserProfile.Role.CHIEF_PHARMACIST.label,
                ),
            ]
        )
    return choices


class MedicineForm(forms.ModelForm):
    class Meta:
        model = Medicine
        fields = [
            "name",
            "sku",
            "generic_name",
            "base_unit",
            "pack_unit",
            "units_per_pack",
        ]
        labels = {
            "sku": "SKU",
            "base_unit": "Basic Unit",
            "pack_unit": "Pack Unit",
            "units_per_pack": "Unit per pack",
        }
        widgets = {
            "units_per_pack": forms.NumberInput(attrs={"min": "1"}),
        }


class StockInForm(forms.Form):
    medicine = forms.ModelChoiceField(
        queryset=Medicine.objects.filter(active=True),
        label="Name",
        empty_label="Choose medicine",
    )
    shop = forms.ModelChoiceField(
        queryset=Shop.objects.filter(is_active=True),
        label="Shop",
    )
    batch_code = forms.CharField(max_length=64, required=False)
    expiry_date = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    quantity_received = forms.IntegerField(min_value=1)
    buying_price_per_base_unit = forms.DecimalField(
        required=False,
        min_value=0,
        max_digits=10,
        decimal_places=2,
        label="Buying price",
        help_text="Supplier cost per smallest unit in this batch.",
    )
    retail_selling_price = forms.DecimalField(
        required=False,
        min_value=0,
        max_digits=10,
        decimal_places=2,
        label="Retail selling price",
    )
    wholesale_selling_price = forms.DecimalField(
        required=False,
        min_value=0,
        max_digits=12,
        decimal_places=6,
        label="Wholesale selling price per unit",
        help_text="Wholesale selling price per smallest unit.",
    )
    reorder_level = forms.IntegerField(required=False, min_value=0)
    retail_safety_reserve = forms.IntegerField(
        required=False,
        min_value=0,
        help_text=(
            "Minimum units to keep for walk-in retail. Wholesale sales cannot use "
            "these reserved units."
        ),
    )
    location = forms.ModelChoiceField(
        queryset=StockLocation.objects.filter(active=True),
        initial=1,
        label="Internal storage location",
    )

    def __init__(self, *args, owner=False, shops=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = owner
        available_shops = (
            shops if shops is not None else Shop.objects.filter(is_active=True)
        )
        self.fields["shop"].queryset = available_shops
        if shops is not None:
            if shops.count() == 1:
                self.fields["shop"].initial = shops.first()
        self.fields["medicine"].queryset = Medicine.objects.filter(active=True)
        self.fields["location"].queryset = StockLocation.objects.filter(active=True)
        default_location = StockLocation.objects.filter(
            name="Main Chemist", active=True
        ).values_list("pk", flat=True).first()
        if default_location is not None:
            self.fields["location"].initial = default_location
        self.fields["reorder_level"].initial = 20
        self.fields["retail_safety_reserve"].initial = 0
        if owner:
            for field_name in (
                "buying_price_per_base_unit",
                "retail_selling_price",
                "wholesale_selling_price",
                "reorder_level",
                "retail_safety_reserve",
            ):
                self.fields[field_name].required = True
        else:
            for field_name in (
                "buying_price_per_base_unit",
                "retail_selling_price",
                "wholesale_selling_price",
                "reorder_level",
                "retail_safety_reserve",
            ):
                self.fields.pop(field_name)

    def clean(self):
        cleaned_data = super().clean()
        medicine = cleaned_data.get("medicine")
        shop = cleaned_data.get("shop")
        if medicine and not medicine.active:
            self.add_error("medicine", "Choose an active medicine.")
        if shop and not shop.is_active:
            self.add_error("shop", "Choose an active shop.")
        if medicine and shop and not self.owner:
            product = Product.objects.filter(medicine=medicine, shop=shop).first()
            if product is None or product.buying_price <= 0:
                self.add_error(
                    "medicine",
                    "Ask the Owner to configure this shop's medicine prices before receiving stock.",
                )
        return cleaned_data

    def clean_batch_code(self):
        batch_code = self.cleaned_data["batch_code"].strip()
        if batch_code and StockBatch.objects.filter(
            product__medicine=self.cleaned_data.get("medicine"),
            shop=self.cleaned_data.get("shop"),
            batch_code=batch_code,
        ).exists():
            raise forms.ValidationError(
                "This batch number is already recorded for this medicine."
            )
        return batch_code or None

    def save(self, commit=True):
        medicine = self.cleaned_data["medicine"]
        shop = self.cleaned_data["shop"]
        ensure_shop_products(shop, [medicine])
        product = Product.objects.get(medicine=medicine, shop=shop)
        price = self.cleaned_data.get("buying_price_per_base_unit")
        if price is not None:
            product.buying_price = price
        for field_name in (
            "retail_selling_price",
            "wholesale_selling_price",
            "reorder_level",
            "retail_safety_reserve",
        ):
            value = self.cleaned_data.get(field_name)
            if value is not None:
                setattr(product, field_name, value)
        batch = StockBatch(
            product=product,
            shop=shop,
            location=self.cleaned_data["location"],
            batch_code=self.cleaned_data["batch_code"],
            quantity_received=self.cleaned_data["quantity_received"],
            quantity_remaining=self.cleaned_data["quantity_received"],
            expiry_date=self.cleaned_data["expiry_date"],
            buying_price_per_base_unit=price if price is not None else product.buying_price,
        )
        if commit:
            product.save()
            batch.save()
        return batch


class StaffForm(UserCreationForm):
    role = forms.ChoiceField(choices=UserProfile.Role.choices)
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150, required=False)
    shops = forms.ModelMultipleChoiceField(
        queryset=Shop.objects.filter(is_active=True),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Assigned shops",
    )

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "first_name", "last_name")

    def __init__(self, *args, is_owner=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].choices = staff_role_choices(is_owner)
        self.fields["shops"].queryset = Shop.objects.filter(is_active=True)

    def clean(self):
        cleaned_data = super().clean()
        if (
            cleaned_data.get("role") != UserProfile.Role.OWNER
            and not cleaned_data.get("shops")
        ):
            self.add_error("shops", "Assign this staff member to at least one active shop.")
        return cleaned_data

    def save(self, commit=True):
        user = super().save(commit=commit)
        if commit:
            profile, _ = UserProfile.objects.get_or_create(
                user=user,
                defaults={"role": self.cleaned_data["role"]},
            )
            profile.role = self.cleaned_data["role"]
            profile.save(update_fields=["role"])
            profile.shops.set(self.cleaned_data.get("shops", []))
        return user


class StaffRoleForm(forms.Form):
    role = forms.ChoiceField()

    def __init__(self, *args, is_owner=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].choices = staff_role_choices(is_owner)


class StaffEditForm(forms.Form):
    username = forms.CharField(max_length=150)
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150, required=False)
    email = forms.EmailField(required=False)
    role = forms.ChoiceField()
    is_active = forms.BooleanField(required=False, label="Account can sign in")
    shops = forms.ModelMultipleChoiceField(
        queryset=Shop.objects.filter(is_active=True),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Assigned shops",
    )

    def __init__(self, *args, staff_user, is_owner=True, **kwargs):
        self.staff_user = staff_user
        initial = kwargs.pop("initial", {})
        initial.update(
            {
                "username": staff_user.username,
                "first_name": staff_user.first_name,
                "last_name": staff_user.last_name,
                "email": staff_user.email,
                "is_active": staff_user.is_active,
                "role": getattr(
                    getattr(staff_user, "profile", None),
                    "role",
                    UserProfile.Role.RETAIL_CASHIER,
                ),
                "shops": (
                    staff_user.profile.shops.filter(is_active=True)
                    if hasattr(staff_user, "profile")
                    else Shop.objects.none()
                ),
            }
        )
        super().__init__(*args, initial=initial, **kwargs)
        self.fields["role"].choices = staff_role_choices(is_owner)
        self.fields["shops"].queryset = Shop.objects.filter(is_active=True)

    def clean_username(self):
        username = self.cleaned_data["username"]
        if User.objects.filter(~Q(pk=self.staff_user.pk), username__iexact=username).exists():
            raise forms.ValidationError("That username is already in use.")
        return username

    def clean_role(self):
        role = self.cleaned_data["role"]
        if self.staff_user.is_superuser and role != UserProfile.Role.OWNER:
            raise forms.ValidationError(
                "Superuser accounts must retain the Owner role. Remove superuser access first."
            )
        return role

    def clean(self):
        cleaned_data = super().clean()
        if (
            cleaned_data.get("role") != UserProfile.Role.OWNER
            and not cleaned_data.get("shops")
        ):
            self.add_error("shops", "Assign this staff member to at least one active shop.")
        return cleaned_data

    def save(self):
        user = self.staff_user
        user.username = self.cleaned_data["username"]
        user.first_name = self.cleaned_data["first_name"]
        user.last_name = self.cleaned_data["last_name"]
        user.email = self.cleaned_data["email"]
        user.is_active = self.cleaned_data["is_active"]
        user.save(
            update_fields=[
                "username",
                "first_name",
                "last_name",
                "email",
                "is_active",
            ]
        )
        profile, _ = UserProfile.objects.get_or_create(
            user=user,
            defaults={"role": self.cleaned_data["role"]},
        )
        if profile.role != self.cleaned_data["role"]:
            profile.role = self.cleaned_data["role"]
            profile.save(update_fields=["role"])
        profile.shops.set(self.cleaned_data.get("shops", []))
        return user


class StaffProfileForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email"]


class StaffAuthenticationForm(AuthenticationForm):
    def clean(self):
        try:
            cleaned_data = super().clean()
        except forms.ValidationError:
            username = self.cleaned_data.get("username", "")
            user = User.objects.filter(username__iexact=username).first()
            if user is not None and not user.is_active:
                raise forms.ValidationError(
                    "This staff account is inactive. Please contact the owner."
                )
            raise

        user = self.get_user()
        if user is not None:
            try:
                profile = user.profile
            except UserProfile.DoesNotExist:
                profile = None
            if (
                profile is not None
                and profile.role != UserProfile.Role.OWNER
                and not profile.shops.filter(is_active=True).exists()
            ):
                raise forms.ValidationError(
                    "No active shop is assigned to this account. Please contact the owner."
                )
        return cleaned_data


class StockBatchEditForm(forms.ModelForm):
    shop = forms.ModelChoiceField(queryset=Shop.objects.filter(is_active=True))

    class Meta:
        model = StockBatch
        fields = [
            "shop",
            "batch_code",
            "location",
            "quantity_remaining",
            "expiry_date",
            "status",
            "buying_price_per_base_unit",
        ]
        widgets = {
            "expiry_date": forms.DateInput(attrs={"type": "date"}),
            "quantity_remaining": forms.NumberInput(attrs={"min": "0"}),
            "buying_price_per_base_unit": forms.NumberInput(
                attrs={"step": "0.01", "min": "0"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["shop"].queryset = Shop.objects.filter(pk=self.instance.shop_id)
        self.fields["shop"].disabled = True
        self.fields["shop"].initial = self.instance.shop_id

    def clean_batch_code(self):
        batch_code = (self.cleaned_data.get("batch_code") or "").strip() or None
        if batch_code and StockBatch.objects.filter(
            product=self.instance.product,
            shop=self.cleaned_data.get("shop"),
            batch_code=batch_code,
        ).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError(
                "This batch number is already recorded for this medicine."
            )
        return batch_code

    def clean_quantity_remaining(self):
        quantity = self.cleaned_data["quantity_remaining"]
        if quantity > self.instance.quantity_received:
            raise forms.ValidationError(
                "Remaining quantity cannot be greater than the quantity received."
            )
        return quantity


class ShopForm(forms.ModelForm):
    class Meta:
        model = Shop
        fields = ["name", "address", "phone", "is_active"]

    def clean_name(self):
        name = self.cleaned_data["name"]
        if (
            self.instance.pk
            and self.instance.name == "Main Chemist"
            and name != "Main Chemist"
        ):
            raise forms.ValidationError(
                "The default Main Chemist shop name cannot be changed."
            )
        return name

    def clean_is_active(self):
        is_active = self.cleaned_data["is_active"]
        if self.instance.pk and self.instance.name == "Main Chemist" and not is_active:
            raise forms.ValidationError(
                "The Main Chemist shop must stay active as the default location."
            )
        return is_active
