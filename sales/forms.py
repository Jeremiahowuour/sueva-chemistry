from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.db.models import Q

from .models import Product, StockBatch, StockLocation, UserProfile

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


class ProductForm(forms.ModelForm):
    class Meta:
        model = Product
        fields = [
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
        ]
        widgets = {
            "buying_price": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "retail_selling_price": forms.NumberInput(
                attrs={"step": "0.01", "min": "0"}
            ),
            "wholesale_selling_price": forms.NumberInput(
                attrs={"step": "0.01", "min": "0"}
            ),
        }


class StockInForm(forms.Form):
    product = forms.ChoiceField(label="Medicine")
    location = forms.ModelChoiceField(
        queryset=StockLocation.objects.filter(active=True),
        initial=1,
    )
    batch_code = forms.CharField(max_length=64, required=False)
    quantity_received = forms.IntegerField(min_value=1)
    expiry_date = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    buying_price_per_base_unit = forms.DecimalField(
        required=False,
        min_value=0,
        max_digits=10,
        decimal_places=2,
        label="Buying price per base unit",
    )

    def __init__(self, *args, owner=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].choices = [("", "Choose medicine")] + list(
            Product.objects.filter(active=True).values_list("pk", "name")
        )
        self.fields["location"].queryset = StockLocation.objects.filter(active=True)
        default_location = StockLocation.objects.filter(
            name="Main Chemist", active=True
        ).values_list("pk", flat=True).first()
        if default_location is not None:
            self.fields["location"].initial = default_location
        if not owner:
            self.fields.pop("buying_price_per_base_unit")

    def clean_product(self):
        product_id = self.cleaned_data["product"]
        if not Product.objects.filter(pk=product_id, active=True).exists():
            raise forms.ValidationError("Choose an active medicine.")
        return int(product_id)

    def clean_batch_code(self):
        batch_code = self.cleaned_data["batch_code"].strip()
        if batch_code and StockBatch.objects.filter(
            product_id=self.cleaned_data.get("product"),
            batch_code=batch_code,
        ).exists():
            raise forms.ValidationError(
                "This batch number is already recorded for this medicine."
            )
        return batch_code or None

    def save(self, commit=True):
        product_id = self.cleaned_data["product"]
        price = self.cleaned_data.get("buying_price_per_base_unit")
        if price is None:
            price = Product.objects.values_list("buying_price", flat=True).get(
                pk=product_id
            )
        batch = StockBatch(
            product_id=product_id,
            location=self.cleaned_data["location"],
            batch_code=self.cleaned_data["batch_code"],
            quantity_received=self.cleaned_data["quantity_received"],
            quantity_remaining=self.cleaned_data["quantity_received"],
            expiry_date=self.cleaned_data["expiry_date"],
            buying_price_per_base_unit=price,
        )
        if commit:
            batch.save()
        return batch


class StaffForm(UserCreationForm):
    role = forms.ChoiceField(choices=UserProfile.Role.choices)
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150, required=False)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "first_name", "last_name")

    def __init__(self, *args, is_owner=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].choices = staff_role_choices(is_owner)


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
            }
        )
        super().__init__(*args, initial=initial, **kwargs)
        self.fields["role"].choices = staff_role_choices(is_owner)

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
        return user


class StaffProfileForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email"]


class StockBatchEditForm(forms.ModelForm):
    class Meta:
        model = StockBatch
        fields = [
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

    def clean_batch_code(self):
        batch_code = (self.cleaned_data.get("batch_code") or "").strip() or None
        if batch_code and StockBatch.objects.filter(
            product=self.instance.product,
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
