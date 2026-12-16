"""SMS delivery adapter for account recovery.

Production deployments must configure a real provider. Development falls back to
the console so the full recovery flow can be exercised without sending SMS.
"""
import json
import logging
import urllib.parse
import urllib.request

from django.conf import settings
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)


class SMSDeliveryError(Exception):
    pass


class KavenegarSMSBackend:
    endpoint = "https://api.kavenegar.com/v1/{api_key}/sms/send.json"

    def send(self, mobile, message):
        api_key = getattr(settings, "ACCOUNT_RECOVERY_SMS_API_KEY", "").strip()
        if not api_key:
            raise SMSDeliveryError("کلید سرویس پیامک تنظیم نشده است.")
        payload = {"receptor": mobile, "message": message}
        sender = getattr(settings, "ACCOUNT_RECOVERY_SMS_SENDER", "").strip()
        if sender:
            payload["sender"] = sender
        body = urllib.parse.urlencode(payload).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint.format(api_key=urllib.parse.quote(api_key, safe="")),
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                result = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            logger.exception("Account recovery SMS provider request failed")
            raise SMSDeliveryError("ارسال پیامک بازیابی انجام نشد.") from exc
        entries = (result.get("return") or {}).get("status")
        if entries != 200:
            raise SMSDeliveryError("سرویس پیامک ارسال را تأیید نکرد.")


class ConsoleSMSBackend:
    """Development-only delivery; OTP is visible only in the local server console."""

    def send(self, mobile, message):
        if not settings.DEBUG:
            raise SMSDeliveryError("ارسال پیامک در محیط عملیاتی پیکربندی نشده است.")
        logger.warning("DEVELOPMENT SMS to %s: %s", mobile, message)


def send_sms(mobile, message):
    backend_path = getattr(
        settings, "ACCOUNT_RECOVERY_SMS_BACKEND",
        "accounts.sms.KavenegarSMSBackend",
    )
    if settings.DEBUG and not getattr(settings, "ACCOUNT_RECOVERY_SMS_API_KEY", "").strip():
        backend = ConsoleSMSBackend()
    else:
        try:
            backend = import_string(backend_path)()
        except (ImportError, TypeError, ValueError) as exc:
            raise SMSDeliveryError("درگاه پیامک پیکربندی نشده است.") from exc
    backend.send(mobile, message)
