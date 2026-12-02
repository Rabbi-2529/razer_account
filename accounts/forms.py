from django import forms

from .models import Order, RazerAccount, Region


class BootstrapMixin:
    """Apply Bootstrap classes without repeating widget attrs on every field."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            widget = field.widget
            if isinstance(widget, (forms.CheckboxInput,)):
                widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(widget, forms.Select):
                css = widget.attrs.get("class", "")
                widget.attrs["class"] = f"{css} form-select select2".strip()
            else:
                css = widget.attrs.get("class", "")
                widget.attrs["class"] = f"{css} form-control".strip()


class RazerAccountForm(BootstrapMixin, forms.ModelForm):
    """
    Add or edit a Razer account.

    `password` is write-only: the stored value is encrypted and never rendered
    back into the form. Leaving it blank on an edit keeps the existing one.
    """

    password = forms.CharField(
        label="Razer password",
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
        required=True,
        help_text="Stored encrypted. Needed to re-establish the session when cookies expire.",
    )
    auth_key = forms.CharField(
        label="2FA secret (TOTP)",
        required=False,
        widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Leave blank if 2FA is off"}),
        help_text="The base32 authenticator key, not a 6-digit code.",
    )

    class Meta:
        model = RazerAccount
        fields = ["label", "email", "region", "is_active"]
        widgets = {
            "email": forms.EmailInput(attrs={"autocomplete": "off"}),
            "label": forms.TextInput(attrs={"placeholder": "Optional nickname"}),
        }

    def __init__(self, *args, owner=None, **kwargs):
        self.owner = owner
        super().__init__(*args, **kwargs)
        self.fields["region"].queryset = Region.objects.filter(is_active=True)
        self.fields["region"].empty_label = "Global (default)"

        if self.instance.pk:
            # Editing: an unchanged password should not have to be retyped.
            self.fields["password"].required = False
            self.fields["password"].help_text = (
                "Leave blank to keep the stored password."
            )
            if self.instance.has_2fa:
                self.fields["auth_key"].help_text = (
                    "A 2FA secret is already stored. Leave blank to keep it."
                )

    def clean_email(self):
        email = (self.cleaned_data["email"] or "").strip().lower()
        qs = RazerAccount.objects.filter(owner=self.owner, email=email)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError("You have already added this Razer account.")
        return email

    def clean_auth_key(self):
        key = (self.cleaned_data.get("auth_key") or "").strip().replace(" ", "")
        if not key:
            return ""
        if key.isdigit():
            raise forms.ValidationError(
                "That looks like a 6-digit code. Paste the authenticator setup "
                "key instead -- the codes it generates change every 30 seconds."
            )
        return key.upper()

    def save(self, commit=True):
        account = super().save(commit=False)
        if self.owner and not account.owner_id:
            account.owner = self.owner

        password = self.cleaned_data.get("password")
        if password:
            account.password = password

        auth_key = self.cleaned_data.get("auth_key")
        if auth_key:
            account.auth_key = auth_key
        elif not self.instance.pk:
            account.auth_key = ""

        # Credentials changed, so any saved cookie jar is no longer trustworthy.
        if password:
            account.status = RazerAccount.STATUS_OFFLINE

        if commit:
            account.save()
        return account


class OrderFilterForm(BootstrapMixin, forms.Form):
    """
    The dashboard filter bar.

    Everything is optional: an empty form means "every order from every
    account", and the quick Today button just fills both date fields.
    """

    PRESET_CHOICES = [
        ("", "Custom range"),
        ("today", "Today"),
        ("yesterday", "Yesterday"),
        ("7d", "Last 7 days"),
        ("30d", "Last 30 days"),
        ("month", "This month"),
    ]

    account = forms.ModelChoiceField(
        queryset=RazerAccount.objects.none(),
        required=False,
        empty_label="All accounts",
    )
    status = forms.ChoiceField(
        choices=[("", "Any status")]
        + [(str(value), label) for value, label in Order.STATUS_CHOICES],
        required=False,
    )
    txn_type = forms.ChoiceField(choices=[("", "Any type")], required=False)
    date_from = forms.DateField(
        required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    date_to = forms.DateField(
        required=False, widget=forms.DateInput(attrs={"type": "date"})
    )

    def __init__(self, *args, owner=None, **kwargs):
        super().__init__(*args, **kwargs)
        if owner is not None:
            self.fields["account"].queryset = RazerAccount.objects.filter(owner=owner)
            types = (
                Order.objects.filter(account__owner=owner)
                .exclude(txn_tab_type="")
                .values_list("txn_tab_type", flat=True)
                .distinct()
                .order_by("txn_tab_type")
            )
            self.fields["txn_type"].choices = [("", "Any type")] + [
                (t, t.replace("_", " ").title()) for t in types
            ]

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("date_from"), cleaned.get("date_to")
        if start and end and start > end:
            raise forms.ValidationError('"From" date is after the "To" date.')
        return cleaned
