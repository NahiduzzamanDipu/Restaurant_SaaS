from django import forms
from django.contrib.auth.password_validation import validate_password

from apps.tenants.models import Restaurant


class LoginForm(forms.Form):
    email = forms.EmailField(widget=forms.EmailInput(attrs={"autocomplete": "email", "autofocus": True}))
    password = forms.CharField(widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}))


class RegisterForm(forms.Form):
    full_name = forms.CharField(label="Your name", max_length=150)
    email = forms.EmailField(widget=forms.EmailInput(attrs={"autocomplete": "email"}))
    phone = forms.CharField(max_length=20)
    password = forms.CharField(widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
                               help_text="At least 8 characters, not too common.")
    restaurant_name = forms.CharField(max_length=150)
    restaurant_type = forms.ChoiceField(choices=Restaurant.TYPE_CHOICES)
    city = forms.CharField(max_length=80, required=False)
    agree = forms.BooleanField(label="I agree to the terms of service and privacy policy")

    def clean_password(self):
        pw = self.cleaned_data["password"]
        validate_password(pw)
        return pw


class PasswordChangeForm(forms.Form):
    current = forms.CharField(widget=forms.PasswordInput)
    new = forms.CharField(label="New password", widget=forms.PasswordInput)

    def __init__(self, user, *a, **kw):
        self.user = user
        super().__init__(*a, **kw)

    def clean_current(self):
        if not self.user.check_password(self.cleaned_data["current"]):
            raise forms.ValidationError("Current password is incorrect.")
        return self.cleaned_data["current"]

    def clean_new(self):
        validate_password(self.cleaned_data["new"], self.user)
        return self.cleaned_data["new"]


class SetPinForm(forms.Form):
    pin = forms.RegexField(regex=r"^\d{4,6}$", help_text="4–6 digits for quick POS/KDS unlock")
