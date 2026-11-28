"""
Django settings for the NetSuite Expense Portal.

All secrets and environment-specific values are read from environment
variables (see .env.example). Nothing sensitive should be committed.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader so python-dotenv is not a hard dependency."""
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(BASE_DIR / ".env")


def env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).lower() in {"1", "true", "yes", "on"}


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-insecure-change-me")
DEBUG = env_bool("DJANGO_DEBUG", True)
ALLOWED_HOSTS = [h for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h]
CSRF_TRUSTED_ORIGINS = [o for o in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "expenses",
    "netsuite",
    "api",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "expenses.employee_context.ActiveEmployeeMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "expenses.context_processors.portal",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# SQLite by default; set DATABASE_URL-style vars for PostgreSQL in production.
if os.environ.get("DB_ENGINE") == "postgresql":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("DB_NAME", "expense_portal"),
            "USER": os.environ.get("DB_USER", ""),
            "PASSWORD": os.environ.get("DB_PASSWORD", ""),
            "HOST": os.environ.get("DB_HOST", "localhost"),
            "PORT": os.environ.get("DB_PORT", "5432"),
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = os.environ.get("DJANGO_TIME_ZONE", "UTC")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage" if not DEBUG
                    else "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "expenses:report_list"
LOGOUT_REDIRECT_URL = "login"

# Receipt upload limits
MAX_RECEIPT_SIZE_MB = int(os.environ.get("MAX_RECEIPT_SIZE_MB", "10"))
ALLOWED_RECEIPT_EXTENSIONS = ["pdf", "png", "jpg", "jpeg"]
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_RECEIPT_SIZE_MB * 1024 * 1024

# ---------------------------------------------------------------------------
# NetSuite integration
# ---------------------------------------------------------------------------
NETSUITE = {
    # "mock" (no network, for local development/demo), "oauth2" (M2M client
    # credentials, recommended) or "tba" (token-based auth, OAuth 1.0a).
    "AUTH_MODE": os.environ.get("NETSUITE_AUTH_MODE", "mock"),
    # Account ID as shown in Setup > Company > Company Information, e.g. 1234567 or 1234567_SB1
    "ACCOUNT_ID": os.environ.get("NETSUITE_ACCOUNT_ID", ""),
    # OAuth 2.0 client credentials (M2M)
    "CLIENT_ID": os.environ.get("NETSUITE_CLIENT_ID", ""),
    "CERTIFICATE_ID": os.environ.get("NETSUITE_CERTIFICATE_ID", ""),
    "PRIVATE_KEY_PATH": os.environ.get("NETSUITE_PRIVATE_KEY_PATH", ""),
    "JWT_ALGORITHM": os.environ.get("NETSUITE_JWT_ALGORITHM", "PS256"),
    # Token-based authentication (legacy)
    "CONSUMER_KEY": os.environ.get("NETSUITE_CONSUMER_KEY", ""),
    "CONSUMER_SECRET": os.environ.get("NETSUITE_CONSUMER_SECRET", ""),
    "TOKEN_ID": os.environ.get("NETSUITE_TOKEN_ID", ""),
    "TOKEN_SECRET": os.environ.get("NETSUITE_TOKEN_SECRET", ""),
    # Behaviour
    "TIMEOUT": int(os.environ.get("NETSUITE_TIMEOUT", "60")),
    # Push to NetSuite immediately when a report is approved. If False, run
    # `python manage.py push_expense_reports` from cron / a task scheduler.
    "SYNC_ON_APPROVE": env_bool("NETSUITE_SYNC_ON_APPROVE", True),
    # Set the NetSuite supervisor-approval checkbox, since approval already
    # happened in this portal.
    "MARK_SUPERVISOR_APPROVED": env_bool("NETSUITE_MARK_SUPERVISOR_APPROVED", True),
    # Prefix for externalId so records created by the portal are recognisable
    # and pushes are idempotent (upsert by external ID).
    "EXTERNAL_ID_PREFIX": os.environ.get("NETSUITE_EXTERNAL_ID_PREFIX", "EXPPORTAL-"),
    # Receipts are uploaded through the RESTlet in netsuite_scripts/ (REST
    # Web Services cannot create File Cabinet files). Leave blank to skip.
    "RECEIPT_RESTLET_SCRIPT_ID": os.environ.get("NETSUITE_RECEIPT_RESTLET_SCRIPT_ID", ""),
    "RECEIPT_RESTLET_DEPLOY_ID": os.environ.get("NETSUITE_RECEIPT_RESTLET_DEPLOY_ID", ""),
    # Shared secret NetSuite sends (header "Authorization: Api-Key <token>") when it reports
    # payment status to /api/v1/netsuite/expense-report-status/. Blank = endpoint disabled.
    # Generate with: python -c "import secrets; print(secrets.token_urlsafe(48))"
    "INBOUND_TOKEN": os.environ.get("NETSUITE_INBOUND_TOKEN", ""),
}

# ---------------------------------------------------------------------------
# REST API (for the mobile app) – see api/ and /api/v1/docs/
# ---------------------------------------------------------------------------
from datetime import timedelta  # noqa: E402

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        # Mobile app: JWT bearer tokens. Browser (docs "Try it out", browsable API): session.
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": os.environ.get("API_THROTTLE_ANON", "30/min"),
        "user": os.environ.get("API_THROTTLE_USER", "600/min"),
        "auth": os.environ.get("API_THROTTLE_AUTH", "10/min"),  # login / refresh attempts per IP
        "netsuite": os.environ.get("API_THROTTLE_NETSUITE", "300/min"),  # inbound calls from NetSuite
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=int(os.environ.get("JWT_ACCESS_MINUTES", "15"))),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=int(os.environ.get("JWT_REFRESH_DAYS", "14"))),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Expense Portal API",
    "DESCRIPTION": (
        "REST API for the Expense Portal mobile app. Authenticate with `POST /api/v1/auth/token/` "
        "and send `Authorization: Bearer <access>`. All business rules (approval workflow, "
        "visibility through the NetSuite supervisor hierarchy, segments following the employee "
        "record) are the same as in the web portal."
    ),
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
    "COMPONENT_SPLIT_REQUEST": True,
    "ENUM_NAME_OVERRIDES": {
        "ExpenseReportStatusEnum": "expenses.models.ExpenseReport.Status",
        "SyncStatusEnum": "expenses.models.ExpenseReport.SyncStatus",
        "NetSuiteSettableStatusEnum": [("paid", "Paid"), ("approved", "Approved")],
    },
    # Docs are public while developing; in production only logged-in users see them.
    "SERVE_PERMISSIONS": ["rest_framework.permissions.AllowAny" if DEBUG
                          else "rest_framework.permissions.IsAuthenticated"],
}

# Integration log (expenses.IntegrationLog): purge with `manage.py purge_integration_logs`
INTEGRATION_LOG_RETENTION_DAYS = int(os.environ.get("INTEGRATION_LOG_RETENTION_DAYS", "180"))

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {
        "netsuite": {"handlers": ["console"], "level": os.environ.get("NETSUITE_LOG_LEVEL", "INFO")},
        "expenses": {"handlers": ["console"], "level": "INFO"},
    },
}

if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_CONTENT_TYPE_NOSNIFF = True
