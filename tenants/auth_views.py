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
from django.utils.translation import gettext as _, gettext_lazy

from . import security

PENDING = "two_factor_pending"
MAX_TRIES = 5


class LoginView(auth_views.LoginView):
    """Password first; people with two-factor authentication then enter a code (LoginCodeView)."""

    def form_invalid(self, form):
        from . import lockout

        minutes = lockout.locked_minutes(self.request.POST.get("username", ""), lockout.client_ip(self.request))
        if minutes:
            form.errors.clear()
            form.add_error(None, lockout.message(minutes))
        return self.render_to_response(self.get_context_data(form=form, locked=bool(minutes)))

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
        messages.error(request, _("Please sign in again."))
        return redirect("login")
    user = get_user_model().objects.filter(pk=pending["user"], is_active=True).first()
    error = ""
    if request.method == "POST" and user is not None:
        from . import lockout

        minutes = lockout.locked_minutes(user.email or user.get_username(), lockout.client_ip(request))
        if minutes:
            request.session.pop(PENDING, None)
            lockout.record(request, user.email or user.get_username(), False, stage="code", locked_out=True)
            messages.error(request, lockout.message(minutes))
            return redirect("login")
        if security.verify(user, request.POST.get("code", "")):
            request.session.pop(PENDING, None)
            login(request, user, backend=pending["backend"])
            return redirect(pending["next"] or "/")
        lockout.record(request, user.email or user.get_username(), False, stage="code")
        pending["tries"] += 1
        request.session[PENDING] = pending
        if pending["tries"] >= MAX_TRIES:
            request.session.pop(PENDING, None)
            messages.error(request, _("Too many wrong codes. Please sign in again."))
            return redirect("login")
        error = _("That code is not right. Enter the 6-digit code from your authenticator app, or a recovery code.")
    return render(request, "registration/login_code.html", {"error": error})


class PasswordChangeForm(forms.Form):
    old_password = forms.CharField(label=gettext_lazy("Current password"), widget=forms.PasswordInput)
    new_password1 = forms.CharField(label=gettext_lazy("New password"), widget=forms.PasswordInput)
    new_password2 = forms.CharField(label=gettext_lazy("Repeat the new password"), widget=forms.PasswordInput)

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        for f in self.fields.values():
            f.widget.attrs["class"] = "input"
        length, complexity = security.password_rules(user)
        self.fields["new_password1"].help_text = (
            _("At least %(n)d characters, with upper and lower case and a digit.") if complexity
            else _("At least %(n)d characters.")) % {"n": length}

    def clean_old_password(self):
        if not self.user.check_password(self.cleaned_data["old_password"]):
            raise forms.ValidationError(_("Your current password is not right."))
        return self.cleaned_data["old_password"]

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("new_password1"), data.get("new_password2")
        if p1 and p1 != p2:
            self.add_error("new_password2", _("The passwords do not match."))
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
            messages.success(request, _("Password changed."))
            return redirect("security")
    elif action == "start":
        if tf is None or not tf.active:
            tf, _created = TwoFactor.objects.update_or_create(user=user, defaults={
                "secret": security.new_secret(), "confirmed_at": None, "last_step": 0, "recovery_codes": []})
    elif action == "confirm" and tf and not tf.active:
        if security.confirm(tf, request.POST.get("code", "")):
            context["recovery_codes"] = security.new_recovery_codes(tf)
            messages.success(request, _("Two-factor authentication is on."))
        else:
            context["code_error"] = _("That code is not right. Check the time on your phone and try the next code.")
    elif action in ("new_codes", "disable") and tf and tf.active:
        if not security.verify(user, request.POST.get("code", "")):
            context["code_error"] = _("Enter a current code from your authenticator app (or a recovery code).")
        elif action == "new_codes":
            context["recovery_codes"] = security.new_recovery_codes(tf)
        elif context["required"]:
            context["code_error"] = _("An account you work in requires two-factor authentication: it cannot be turned off.")
        else:
            tf.delete()
            messages.success(request, _("Two-factor authentication is off."))
            return redirect("security")
    if tf and not tf.active:
        uri = security.otpauth_uri(tf.secret, user.email or user.get_username())
        context.update(setup_qr=security.qr_svg_data_uri(uri), setup_secret=tf.secret)
    from django.conf import settings as conf

    from .i18n import user_language

    tenant = getattr(request, "tenant", None)
    names = dict(conf.LANGUAGES)
    context.update(languages=conf.LANGUAGES, my_language=user_language(user),
                   account_language=names.get(tenant.language if tenant else conf.LANGUAGE_CODE, "English"))
    context.update(form=form, two_factor=tf, active=bool(tf and tf.active),
                   recovery_left=len(tf.recovery_codes) if tf and tf.active else 0,
                   password_rules=security.password_rules(user))
    return render(request, "registration/security.html", context)


class SetPasswordForm(forms.Form):
    new_password1 = forms.CharField(label=gettext_lazy("New password"), widget=forms.PasswordInput)
    new_password2 = forms.CharField(label=gettext_lazy("Repeat the new password"), widget=forms.PasswordInput)

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        for f in self.fields.values():
            f.widget.attrs["class"] = "input"
        length, complexity = security.password_rules(user)
        self.fields["new_password1"].help_text = (
            _("At least %(n)d characters, with upper and lower case and a digit.") if complexity
            else _("At least %(n)d characters.")) % {"n": length}

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("new_password1"), data.get("new_password2")
        if p1 and p1 != p2:
            self.add_error("new_password2", _("The passwords do not match."))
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
            messages.success(request, _("Password set. Sign in with it and your authenticator code."))
            return redirect("login")
        login(request, user, backend="tenants.backends.EmailBackend")
        messages.success(request, _("Password set. Welcome!"))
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
