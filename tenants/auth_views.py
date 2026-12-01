"""Login with an optional second step (authenticator code or recovery code), and the Security page."""
import time

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model, login, update_session_auth_hash
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.urls import reverse

from . import security

PENDING = "two_factor_pending"
MAX_TRIES = 5


class LoginView(auth_views.LoginView):
    """Password first; people with two-factor authentication then enter a code (LoginCodeView)."""

    def form_valid(self, form):
        user = form.get_user()
        if security.has_two_factor(user):
            self.request.session[PENDING] = {"user": user.pk, "backend": user.backend, "next": self.get_success_url(),
                                             "at": time.time(), "tries": 0}
            return redirect("login_code")
        return super().form_valid(form)


def login_code(request):
    pending = request.session.get(PENDING)
    if not pending or time.time() - pending["at"] > 300:          # 5 minutes to enter the code
        request.session.pop(PENDING, None)
        messages.error(request, "Please sign in again.")
        return redirect("login")
    user = get_user_model().objects.filter(pk=pending["user"], is_active=True).first()
    error = ""
    if request.method == "POST" and user is not None:
        if security.verify(user, request.POST.get("code", "")):
            request.session.pop(PENDING, None)
            login(request, user, backend=pending["backend"])
            return redirect(pending["next"] or "/")
        pending["tries"] += 1
        request.session[PENDING] = pending
        if pending["tries"] >= MAX_TRIES:
            request.session.pop(PENDING, None)
            messages.error(request, "Too many wrong codes. Please sign in again.")
            return redirect("login")
        error = "That code is not right. Enter the 6-digit code from your authenticator app, or a recovery code."
    return render(request, "registration/login_code.html", {"error": error})


class PasswordChangeForm(forms.Form):
    old_password = forms.CharField(label="Current password", widget=forms.PasswordInput)
    new_password1 = forms.CharField(label="New password", widget=forms.PasswordInput)
    new_password2 = forms.CharField(label="Repeat the new password", widget=forms.PasswordInput)

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        for f in self.fields.values():
            f.widget.attrs["class"] = "input"
        length, complexity = security.password_rules(user)
        self.fields["new_password1"].help_text = (f"At least {length} characters"
                                                  + (", with upper and lower case and a digit" if complexity else "")
                                                  + ".")

    def clean_old_password(self):
        if not self.user.check_password(self.cleaned_data["old_password"]):
            raise forms.ValidationError("Your current password is not right.")
        return self.cleaned_data["old_password"]

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("new_password1"), data.get("new_password2")
        if p1 and p1 != p2:
            self.add_error("new_password2", "The passwords do not match.")
        elif p1:
            try:
                security.check_password(p1, self.user)
            except ValidationError as exc:
                self.add_error("new_password1", exc)
        return data


@login_required
def security_page(request):
    """My security: change the password and manage two-factor authentication."""
    from .models import TwoFactor

    user = request.user
    tf = TwoFactor.objects.filter(user=user).first()
    form = PasswordChangeForm(user)
    context = {"required": security.two_factor_required(user)}
    action = request.POST.get("action") if request.method == "POST" else None
    if action == "password":
        form = PasswordChangeForm(user, request.POST)
        if form.is_valid():
            user.set_password(form.cleaned_data["new_password1"])
            user.save(update_fields=["password"])
            update_session_auth_hash(request, user)
            messages.success(request, "Password changed.")
            return redirect("security")
    elif action == "start":
        if tf is None or not tf.active:
            tf, _ = TwoFactor.objects.update_or_create(user=user, defaults={
                "secret": security.new_secret(), "confirmed_at": None, "last_step": 0, "recovery_codes": []})
    elif action == "confirm" and tf and not tf.active:
        if security.confirm(tf, request.POST.get("code", "")):
            context["recovery_codes"] = security.new_recovery_codes(tf)
            messages.success(request, "Two-factor authentication is on.")
        else:
            context["code_error"] = "That code is not right. Check the time on your phone and try the next code."
    elif action in ("new_codes", "disable") and tf and tf.active:
        if not security.verify(user, request.POST.get("code", "")):
            context["code_error"] = "Enter a current code from your authenticator app (or a recovery code)."
        elif action == "new_codes":
            context["recovery_codes"] = security.new_recovery_codes(tf)
        elif context["required"]:
            context["code_error"] = "An account you work in requires two-factor authentication: it cannot be turned off."
        else:
            tf.delete()
            messages.success(request, "Two-factor authentication is off.")
            return redirect("security")
    if tf and not tf.active:
        uri = security.otpauth_uri(tf.secret, user.email or user.get_username())
        context.update(setup_qr=security.qr_svg_data_uri(uri), setup_secret=tf.secret)
    context.update(form=form, two_factor=tf, active=bool(tf and tf.active),
                   recovery_left=len(tf.recovery_codes) if tf and tf.active else 0,
                   password_rules=security.password_rules(user))
    return render(request, "registration/security.html", context)


class SetPasswordForm(forms.Form):
    new_password1 = forms.CharField(label="New password", widget=forms.PasswordInput)
    new_password2 = forms.CharField(label="Repeat the new password", widget=forms.PasswordInput)

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        for f in self.fields.values():
            f.widget.attrs["class"] = "input"
        length, complexity = security.password_rules(user)
        self.fields["new_password1"].help_text = (f"At least {length} characters"
                                                  + (", with upper and lower case and a digit" if complexity else "")
                                                  + ".")

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("new_password1"), data.get("new_password2")
        if p1 and p1 != p2:
            self.add_error("new_password2", "The passwords do not match.")
        elif p1:
            try:
                security.check_password(p1, self.user)
            except ValidationError as exc:
                self.add_error("new_password1", exc)
        return data


def set_password(request, uidb64, token):
    """The link in an invitation or a 'forgot password' e-mail: choose a password, then sign in."""
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.http import urlsafe_base64_decode

    try:
        user = get_user_model().objects.get(pk=urlsafe_base64_decode(uidb64).decode(), is_active=True)
    except Exception:
        user = None
    if user is None or not default_token_generator.check_token(user, token):
        return render(request, "registration/set_password.html", {"invalid": True}, status=410)
    form = SetPasswordForm(user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        user.set_password(form.cleaned_data["new_password1"])
        user.save(update_fields=["password"])
        if security.has_two_factor(user):     # two-factor logins still sign in with their code
            messages.success(request, "Password set. Sign in with it and your authenticator code.")
            return redirect("login")
        login(request, user, backend="tenants.backends.EmailBackend")
        messages.success(request, "Password set. Welcome!")
        return redirect("/")
    return render(request, "registration/set_password.html", {"form": form, "person": user})


def forgot_password(request):
    """Send a 'set a new password' link; the page never says whether the address exists."""
    sent = False
    if request.method == "POST":
        email = (request.POST.get("email") or "").strip()
        user = get_user_model().objects.filter(email__iexact=email, is_active=True).order_by("pk").first() \
            if email else None
        if user is not None:
            from expenses.onboarding import send_password_reset
            try:
                send_password_reset(user)
            except Exception:   # a mail problem must not tell anything either
                import logging
                logging.getLogger("tenants").exception("Could not send the password reset e-mail")
        sent = True
    return render(request, "registration/forgot_password.html", {"sent": sent})
