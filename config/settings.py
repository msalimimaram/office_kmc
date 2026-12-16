import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")
DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() == "true"
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "dev-only-insecure-key-do-not-deploy"
    else:
        raise RuntimeError("DJANGO_SECRET_KEY must be set when DJANGO_DEBUG=False")

_allowed_hosts_raw = os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")
if not DEBUG and not os.getenv("DJANGO_ALLOWED_HOSTS"):
    raise RuntimeError("DJANGO_ALLOWED_HOSTS must be explicitly set when DJANGO_DEBUG=False")
ALLOWED_HOSTS = [x.strip() for x in _allowed_hosts_raw.split(",") if x.strip()]
if not ALLOWED_HOSTS:
    raise RuntimeError("DJANGO_ALLOWED_HOSTS must contain at least one host")

_csrf_origins_raw = os.getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "")
CSRF_TRUSTED_ORIGINS = [x.strip() for x in _csrf_origins_raw.split(",") if x.strip()]

INSTALLED_APPS = [
    "django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    "core", "accounts", "organizations", "insurance", "claims", "requests_portal",
    "tasks", "documents", "imports", "auditlog", "dashboard", "assets", "announcements", "correspondence", "workflow", "delegations", "reports",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.middleware.RestrictAdminAccessMiddleware",
    "accounts.middleware.RequirePasswordChangeMiddleware",
    "accounts.middleware.RequireAssignedPersonDataCompletionMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
        "accounts.context_processors.access_flags",
    ]},
}]
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith(("postgres://", "postgresql://")):
    import urllib.parse

    parsed = urllib.parse.urlparse(DATABASE_URL)
    database_name = parsed.path.lstrip("/").split("?", 1)[0]
    if not database_name:
        raise RuntimeError("DATABASE_URL must include a PostgreSQL database name")
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": database_name,
            "USER": urllib.parse.unquote(parsed.username or ""),
            "PASSWORD": urllib.parse.unquote(parsed.password or ""),
            "HOST": parsed.hostname or "localhost",
            "PORT": parsed.port or 5432,
            "OPTIONS": {"sslmode": os.getenv("DB_SSLMODE", "prefer")},
            "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "60")),
            "CONN_HEALTH_CHECKS": True,
        }
    }
elif not DATABASE_URL and DEBUG:
    try:
        SQLITE_TIMEOUT = float(os.getenv("SQLITE_TIMEOUT", "180"))
    except ValueError as exc:
        raise RuntimeError("SQLITE_TIMEOUT must be a positive number of seconds") from exc
    if SQLITE_TIMEOUT <= 0:
        raise RuntimeError("SQLITE_TIMEOUT must be a positive number of seconds")
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            # Large roster confirmations are intentionally atomic and can
            # hold SQLite's single-writer lock for longer than its 5s default.
            "OPTIONS": {"timeout": SQLITE_TIMEOUT},
        }
    }
elif not DATABASE_URL:
    raise RuntimeError("DATABASE_URL must point to PostgreSQL when DJANGO_DEBUG=False")
else:
    raise RuntimeError("DATABASE_URL must use postgres:// or postgresql://")

# Login throttling is process-local only in DEBUG. Production must use a shared
# Redis backend so counters are consistent across Gunicorn workers and servers.
if DEBUG:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "office-kmc-local-login-throttle",
            "TIMEOUT": 900,
        }
    }
else:
    REDIS_URL = os.getenv("REDIS_URL", "").strip()
    if not REDIS_URL:
        raise RuntimeError("REDIS_URL must be configured in production for shared login throttling")
    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": REDIS_URL,
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
                "IGNORE_EXCEPTIONS": False,
            },
            "TIMEOUT": 900,
        }
    }

AUTH_USER_MODEL = "accounts.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "fa"
TIME_ZONE = "Asia/Tehran"
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
MEDIA_URL = "/private-media/"
MEDIA_ROOT = BASE_DIR / "private_media"
CLAMD_HOST = os.getenv("CLAMD_HOST", "").strip()
try:
    CLAMD_PORT = int(os.getenv("CLAMD_PORT", "3310"))
    CLAMD_TIMEOUT = float(os.getenv("CLAMD_TIMEOUT", "10"))
except ValueError as exc:
    raise RuntimeError("CLAMD_PORT and CLAMD_TIMEOUT must be numeric") from exc
if not 1 <= CLAMD_PORT <= 65535 or CLAMD_TIMEOUT <= 0:
    raise RuntimeError("ClamAV port/timeout configuration is invalid")
if not DEBUG and not CLAMD_HOST:
    raise RuntimeError("CLAMD_HOST must be configured in production; uploads fail closed without malware scanning")
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"

SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = int(os.getenv("DJANGO_SESSION_COOKIE_AGE", "1800"))
SESSION_SAVE_EVERY_REQUEST = True
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
if not DEBUG:
    SECURE_SSL_REDIRECT = os.getenv("DJANGO_SECURE_SSL_REDIRECT", "True").lower() == "true"
    if os.getenv("DJANGO_TRUST_PROXY_SSL_HEADER", "False").lower() == "true":
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = int(os.getenv("DJANGO_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = os.getenv("DJANGO_HSTS_INCLUDE_SUBDOMAINS", "False").lower() == "true"
    SECURE_HSTS_PRELOAD = os.getenv("DJANGO_HSTS_PRELOAD", "False").lower() == "true"


# Account recovery SMS delivery. In DEBUG without a provider key, codes are
# emitted to the local development console only; production fails closed.
ACCOUNT_RECOVERY_SMS_BACKEND = os.getenv(
    "ACCOUNT_RECOVERY_SMS_BACKEND",
    "accounts.sms.KavenegarSMSBackend",
).strip()
ACCOUNT_RECOVERY_SMS_API_KEY = os.getenv("ACCOUNT_RECOVERY_SMS_API_KEY", "").strip()
ACCOUNT_RECOVERY_SMS_SENDER = os.getenv("ACCOUNT_RECOVERY_SMS_SENDER", "").strip()
