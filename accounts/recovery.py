"""Verified two-channel account recovery for insured users."""
import hashlib
import hmac
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.db.models import Q
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_http_methods

from .models import User
from .provisioning import normalize_mobile
from .sms import SMSDeliveryError, send_sms


CHALLENGE_TTL = 600
MAX_ATTEMPTS = 5


def _identity_key(national_id):
    return hashlib.sha256(national_id.encode("utf-8")).hexdigest()


def _challenge_cache_key(national_id):
    return f"account-recovery:challenge:{_identity_key(national_id)}"


def _otp_digest(challenge_id, code):
    return salted_hmac(
        "accounts.account-recovery",
        f"{challenge_id}:{code}",
        secret=settings.SECRET_KEY,
    ).hexdigest()


def _valid_code(challenge, submitted):
    submitted = str(submitted or "").translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")).strip()
    if not submitted or challenge.get("expires_at", 0) < timezone.now().timestamp():
        return False
    expected = challenge.get("code_digest", "")
    return bool(expected) and hmac.compare_digest(
        expected, _otp_digest(challenge["challenge_id"], submitted.strip())
    )


def _normalize_national_id(value):
    from organizations.models import normalize_national_id
    return normalize_national_id(value)


def _generic_start_response(request, national_id=""):
    messages.success(
        request,
        "اگر حساب فعال و شماره همراه ثبت‌شده‌ای با این کد ملی وجود داشته باشد، کد تأیید ارسال می‌شود.",
    )
    if len(national_id) == 10:
        key = _challenge_cache_key(national_id)
        challenge = cache.get(key)
        if challenge is None:
            challenge_id = uuid.uuid4().hex
            challenge = {
                "challenge_id": challenge_id,
                "user_id": None,
                "phase": "verify_registered_mobile",
                "code_digest": _otp_digest(challenge_id, secrets.token_hex(24)),
                "expires_at": (timezone.now() + timedelta(seconds=CHALLENGE_TTL)).timestamp(),
                "attempts": 0,
                "pending_mobile": "",
            }
            cache.set(key, challenge, CHALLENGE_TTL)
        request.session["account_recovery_national_id"] = national_id
        return redirect("account_recovery_verify")
    return redirect("account_recovery")


@require_http_methods(["GET", "POST"])
def account_recovery(request):
    if request.method == "GET":
        return render(request, "registration/recovery_start.html")
    national_id = _normalize_national_id(request.POST.get("national_id", ""))
    if len(national_id) != 10:
        return _generic_start_response(request)
    identity_key = _identity_key(national_id)
    ip = request.META.get("REMOTE_ADDR", "unknown")
    if not cache.add(f"account-recovery:rate:id:{identity_key}", 1, 60):
        return _generic_start_response(request, national_id)
    ip_key = hashlib.sha256(ip.encode("utf-8")).hexdigest()
    if not cache.add(f"account-recovery:rate:ip:{ip_key}", 1, 15):
        return _generic_start_response(request, national_id)

    user = User.objects.filter(is_active=True).filter(
        Q(national_id=national_id) | Q(username=national_id)
    ).exclude(mobile="").first()
    if user is None:
        # Keep the response identical to avoid disclosing whether an account exists.
        return _generic_start_response(request, national_id)

    code = f"{secrets.randbelow(900000) + 100000:06d}"
    challenge_id = uuid.uuid4().hex
    challenge = {
        "challenge_id": challenge_id,
        "user_id": user.pk,
        "phase": "verify_registered_mobile",
        "code_digest": _otp_digest(challenge_id, code),
        "expires_at": (timezone.now() + timedelta(seconds=CHALLENGE_TTL)).timestamp(),
        "attempts": 0,
        "pending_mobile": "",
    }
    try:
        send_sms(user.mobile, f"کد تأیید بازیابی حساب اداره بیمه: {code} - اعتبار ۱۰ دقیقه")
    except SMSDeliveryError:
        return _generic_start_response(request, national_id)
    cache.set(_challenge_cache_key(national_id), challenge, CHALLENGE_TTL)
    request.session["account_recovery_national_id"] = national_id
    messages.success(request, "اگر حساب فعال و شماره همراه ثبت‌شده‌ای با این کد ملی وجود داشته باشد، کد تأیید ارسال می‌شود.")
    return redirect("account_recovery_verify")


def _load_challenge(request):
    national_id = request.session.get("account_recovery_national_id", "")
    if not national_id:
        return "", None
    return national_id, cache.get(_challenge_cache_key(national_id))


@require_http_methods(["GET", "POST"])
def account_recovery_verify(request):
    national_id, challenge = _load_challenge(request)
    if not challenge or challenge.get("phase") != "verify_registered_mobile":
        messages.error(request, "درخواست بازیابی معتبر یا فعال نیست. دوباره آغاز کنید.")
        return redirect("account_recovery")
    if request.method == "GET":
        return render(request, "registration/recovery_verify.html", {"phase": "registered"})
    if challenge.get("attempts", 0) >= MAX_ATTEMPTS:
        cache.delete(_challenge_cache_key(national_id))
        messages.error(request, "تعداد تلاش‌ها بیش از حد مجاز است. دوباره درخواست دهید.")
        return redirect("account_recovery")
    code = request.POST.get("code", "").strip()
    if not _valid_code(challenge, code):
        challenge["attempts"] = challenge.get("attempts", 0) + 1
        cache.set(_challenge_cache_key(national_id), challenge, max(1, int(challenge["expires_at"] - timezone.now().timestamp())))
        messages.error(request, "کد تأیید معتبر نیست یا مهلت آن پایان یافته است.")
        return redirect("account_recovery_verify")
    challenge["phase"] = "choose_new_mobile"
    challenge["code_digest"] = ""
    challenge["attempts"] = 0
    cache.set(_challenge_cache_key(national_id), challenge, max(1, int(challenge["expires_at"] - timezone.now().timestamp())))
    return redirect("account_recovery_mobile")


@require_http_methods(["GET", "POST"])
def account_recovery_mobile(request):
    national_id, challenge = _load_challenge(request)
    if not challenge or challenge.get("phase") != "choose_new_mobile":
        messages.error(request, "ابتدا شماره همراه فعلی را تأیید کنید.")
        return redirect("account_recovery")
    if request.method == "GET":
        return render(request, "registration/recovery_mobile.html")
    try:
        mobile = normalize_mobile(request.POST.get("mobile", ""))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
        return redirect("account_recovery_mobile")
    if len(mobile) != 11 or not mobile.startswith("09"):
        messages.error(request, "شماره همراه باید با قالب 09xxxxxxxxx وارد شود.")
        return redirect("account_recovery_mobile")
    user = User.objects.filter(pk=challenge["user_id"], is_active=True).first()
    if not user:
        return redirect("account_recovery")
    if not cache.add(f"account-recovery:rate:new-mobile:{challenge['challenge_id']}", 1, 60):
        messages.error(request, "برای ارسال مجدد کد باید کمی صبر کنید.")
        return redirect("account_recovery_mobile")
    if User.objects.filter(mobile=mobile, is_active=True).exclude(pk=user.pk).exists():
        messages.error(request, "این شماره همراه قبلاً برای حساب دیگری ثبت شده است.")
        return redirect("account_recovery_mobile")
    code = f"{secrets.randbelow(900000) + 100000:06d}"
    challenge.update({
        "phase": "verify_new_mobile",
        "pending_mobile": mobile,
        "code_digest": _otp_digest(challenge["challenge_id"], code),
        "attempts": 0,
        "expires_at": (timezone.now() + timedelta(seconds=CHALLENGE_TTL)).timestamp(),
    })
    try:
        send_sms(mobile, f"کد تأیید شماره همراه جدید در سامانه اداره بیمه: {code} - اعتبار ۱۰ دقیقه")
    except SMSDeliveryError:
        messages.error(request, "ارسال کد به شماره جدید انجام نشد؛ تنظیمات پیامک را بررسی کنید.")
        return redirect("account_recovery_mobile")
    cache.set(_challenge_cache_key(national_id), challenge, CHALLENGE_TTL)
    return redirect("account_recovery_complete")


@require_http_methods(["GET", "POST"])
def account_recovery_complete(request):
    national_id, challenge = _load_challenge(request)
    if not challenge or challenge.get("phase") != "verify_new_mobile":
        messages.error(request, "ابتدا شماره همراه جدید را ثبت و تأیید کنید.")
        return redirect("account_recovery")
    if request.method == "GET":
        return render(request, "registration/recovery_complete.html")
    if challenge.get("attempts", 0) >= MAX_ATTEMPTS:
        cache.delete(_challenge_cache_key(national_id))
        messages.error(request, "تعداد تلاش‌ها بیش از حد مجاز است. دوباره درخواست دهید.")
        return redirect("account_recovery")
    code = request.POST.get("code", "").strip()
    if not _valid_code(challenge, code):
        challenge["attempts"] = challenge.get("attempts", 0) + 1
        cache.set(_challenge_cache_key(national_id), challenge, max(1, int(challenge["expires_at"] - timezone.now().timestamp())))
        messages.error(request, "کد تأیید معتبر نیست یا مهلت آن پایان یافته است.")
        return redirect("account_recovery_complete")
    password = request.POST.get("new_password", "")
    confirmation = request.POST.get("confirm_password", "")
    if password != confirmation:
        messages.error(request, "رمز عبور و تکرار آن یکسان نیستند.")
        return redirect("account_recovery_complete")
    user = User.objects.filter(pk=challenge["user_id"], is_active=True).first()
    if not user:
        cache.delete(_challenge_cache_key(national_id))
        return redirect("account_recovery")
    try:
        validate_password(password, user=user)
    except ValidationError as exc:
        for error in exc.messages:
            messages.error(request, error)
        return redirect("account_recovery_complete")
    user.mobile = challenge["pending_mobile"]
    user.set_password(password)
    user.must_change_password = False
    user.save(update_fields=["mobile", "password", "must_change_password"])
    cache.delete(_challenge_cache_key(national_id))
    request.session.pop("account_recovery_national_id", None)
    messages.success(request, "شماره همراه و رمز عبور با موفقیت به‌روزرسانی شد. اکنون می‌توانید وارد شوید.")
    return redirect("login")
