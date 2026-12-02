"""
Django settings for ClaimBucket.

All secrets and environment-specific values are read from environment
variables (see .env.example). Nothing sensitive should be committed.
"""
import os
import sys
import re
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
        key, value = key.strip(), value.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]                      # quoted: taken as is (may contain #)
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()   # "value   # comment"
        os.environ.setdefault(key, value)


_load_dotenv(BASE_DIR / ".env")


def env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).lower() in {"1", "true", "yes", "on"}


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-insecure-change-me")
DEBUG = env_bool("DJANGO_DEBUG", True)
if not DEBUG and (SECRET_KEY == "dev-insecure-change-me" or len(SECRET_KEY) < 50):
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured("Set DJANGO_SECRET_KEY to a long random value when DJANGO_DEBUG is false.")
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
    "django_q",
    "simple_history",
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "tenants",
    "expenses",
    "netsuite",
    "api",
]

# Login by email (unique per person); permissions from the active account role only.
AUTHENTICATION_BACKENDS = ["tenants.backends.EmailBackend"]

# Encryption of stored NetSuite secrets (comma-separated Fernet keys, newest first).
# python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
FIELD_ENCRYPTION_KEYS = [k for k in os.environ.get("FIELD_ENCRYPTION_KEYS", "").split(",") if k.strip()]
TESTING = sys.argv[1:2] == ["test"]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "config.csp.ContentSecurityPolicyMiddleware",   # CSP header with a per-request script nonce
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "tenants.middleware.TenantMiddleware",  # active account + role (must come before anything that queries data)
    "tenants.i18n.LanguageMiddleware",  # the person's language, else the account's, else the browser's
    "expenses.org.OrgChartMiddleware",  # org chart cached per request (approval routing)
    "expenses.employee_context.ActiveEmployeeMiddleware",
    "expenses.local_formats.SubsidiaryFormatMiddleware",  # date and amount formats of that subsidiary
    "simple_history.middleware.HistoryRequestMiddleware",  # records who made each change
    "tenants.audit.AuditSourceMiddleware",  # ... and where (web or API)
    "django.contrib.messages.middleware.MessageMiddleware",
    "tenants.middleware.AccountSecurityMiddleware",  # account security: required 2FA, inactivity timeout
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
                "config.csp.nonce",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# Production: DATABASE_URL, e.g. postgres://user:pass@host:5432/expense_portal (what Render,
# Railway, Heroku and most hosts provide). Development: SQLite.
if os.environ.get("DATABASE_URL"):
    import dj_database_url

    DATABASES = {"default": dj_database_url.parse(
        os.environ["DATABASE_URL"], conn_max_age=int(os.environ.get("DB_CONN_MAX_AGE", "60")),
        conn_health_checks=True, ssl_require=env_bool("DB_SSL_REQUIRE", False))}
elif os.environ.get("DB_ENGINE") == "postgresql":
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

# Languages (tenants/i18n.py): each person picks theirs (user menu → Security & language); otherwise the
# account's default language, otherwise the browser's. Translations live in locale/<code>/LC_MESSAGES.
LANGUAGE_CODE = "en"
LANGUAGES = [("en", "English"), ("id", "Bahasa Indonesia")]
LOCALE_PATHS = [BASE_DIR / "locale"]
TIME_ZONE = os.environ.get("DJANGO_TIME_ZONE", "UTC")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
# Receipts: local disk in development; S3-compatible object storage in production
# (AWS S3, Cloudflare R2, MinIO, or Google Cloud Storage via its S3 interoperability endpoint).
RECEIPT_STORAGE = os.environ.get("RECEIPT_STORAGE", "filesystem")
if RECEIPT_STORAGE == "s3":
    _default_storage = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": os.environ["AWS_STORAGE_BUCKET_NAME"],
            "region_name": os.environ.get("AWS_S3_REGION_NAME") or None,
            "endpoint_url": os.environ.get("AWS_S3_ENDPOINT_URL") or None,
            "location": os.environ.get("AWS_LOCATION", "media"),
            "default_acl": None,          # bucket stays private
            "querystring_auth": True,     # any URL handed out is signed and short-lived
            "querystring_expire": 300,
            "file_overwrite": False,
            "object_parameters": {"ServerSideEncryption": "AES256"}
            if env_bool("AWS_S3_SSE", True) else {},
        },
    }
else:
    _default_storage = {"BACKEND": "django.core.files.storage.FileSystemStorage"}
STORAGES = {
    "default": _default_storage,
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage" if not DEBUG
                    else "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "expenses:dashboard"
LOGOUT_REDIRECT_URL = "login"

# Receipt upload limits
MAX_RECEIPT_SIZE_MB = int(os.environ.get("MAX_RECEIPT_SIZE_MB", "10"))
# Accepted uploads. HEIC/HEIF/WebP photos are converted to JPEG, so NetSuite only ever
# receives PDF, PNG or JPG (see expenses/receipts.py).
ALLOWED_RECEIPT_EXTENSIONS = ["pdf", "png", "jpg", "jpeg", "heic", "heif", "webp"]
# Optional ClamAV (clamd) malware scan of every receipt
CLAMAV_HOST = os.environ.get("CLAMAV_HOST", "")
CLAMAV_PORT = int(os.environ.get("CLAMAV_PORT", "3310"))
CLAMAV_FAIL_CLOSED = env_bool("CLAMAV_FAIL_CLOSED", True)  # reject uploads while the scanner is down
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_RECEIPT_SIZE_MB * 1024 * 1024

# ---------------------------------------------------------------------------
# NetSuite integration
# ---------------------------------------------------------------------------
NETSUITE = {
    # "mock" (no network, for local development/demo), "oauth2" (M2M client
    # credentials, recommended) or "tba" (token-based auth, OAuth 1.0a).
    "AUTH_MODE": os.environ.get("NETSUITE_AUTH_MODE", "mock"),
    # Account ID as shown in Setup > Account > Account Information, e.g. 1234567 or 1234567_SB1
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
    "SEND_DOCUMENT_NUMBER": env_bool("NETSUITE_SEND_DOCUMENT_NUMBER", False),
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
    # NetSuite custom record / custom body fields used for transaction types and Cash Advance
    # (see netsuite_scripts/objects). Change here if your account uses other script IDs.
    "TXN_TYPE_RECORD": os.environ.get("NETSUITE_TXN_TYPE_RECORD", "customrecord_exp_txn_type"),
    "TXN_TYPE_KIND_FIELD": os.environ.get("NETSUITE_TXN_TYPE_KIND_FIELD", "custrecord_exp_ett_kind"),
    "FIELDS": {
        "transaction_type": "custbody_exp_txn_type",
        "is_settlement": "custbody_exp_is_settlement",
        "cash_advance": "custbody_exp_ca_ref",           # on a settlement: the Cash Advance
        "settlement": "custbody_exp_settlement_ref",     # on a Cash Advance: its settlement
        "advance_amount": "custbody_exp_advance_amount",
        "amount_due": "custbody_exp_amount_due",         # negative = employee returns the difference
        "return_payment_date": "custbody_exp_return_date",
    },
    # Stop retrying a report after this many failed pushes (Finance can still re-send manually).
    "MAX_PUSH_ATTEMPTS": int(os.environ.get("NETSUITE_MAX_PUSH_ATTEMPTS", "5")),
}

# ---------------------------------------------------------------------------
# REST API (for the mobile app) – see api/ and /api/v1/docs/
# ---------------------------------------------------------------------------
from datetime import timedelta  # noqa: E402

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        # Mobile app: JWT bearer tokens. Browser (docs "Try it out", browsable API): session.
        "api.authentication.TenantJWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["api.authentication.InAccount"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "NUM_PROXIES": int(os.environ.get("NUM_PROXIES", "0" if DEBUG else "1")),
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
    "TITLE": "ClaimBucket API",
    "DESCRIPTION": (
        "REST API for the ClaimBucket mobile app. Authenticate with `POST /api/v1/auth/token/` "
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
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "api.idempotency.add_idempotency_header",
    ],
    "ENUM_NAME_OVERRIDES": {
        "ExpenseReportStatusEnum": "expenses.models.ExpenseReport.Status",
        "SyncStatusEnum": "expenses.models.ExpenseReport.SyncStatus",
        "NetSuiteSettableStatusEnum": [("paid", "Paid"), ("approved", "Approved")],
    },
    # Docs are public while developing; in production only logged-in users see them.
    "SERVE_PERMISSIONS": ["rest_framework.permissions.AllowAny" if DEBUG
                          else "rest_framework.permissions.IsAuthenticated"],
}

# ---------------------------------------------------------------------------
# Background jobs (django-q2, database as the queue – no Redis needed).
# Run the worker with `python manage.py qcluster` (Docker: `worker` role).
# TASKS_SYNC=true runs jobs inline instead (default while DEBUG, so the demo
# works without a worker).
# ---------------------------------------------------------------------------
Q_CLUSTER = {
    "name": "expense-portal",
    "orm": "default",
    "workers": int(os.environ.get("TASK_WORKERS", "2")),
    "timeout": int(os.environ.get("TASK_TIMEOUT", "300")),   # seconds a job may run
    "retry": int(os.environ.get("TASK_RETRY", "360")),       # must be > timeout
    "max_attempts": 1,          # NetSuite pushes have their own retry schedule
    "catch_up": False,          # don't replay missed schedules after downtime
    "save_limit": 500,          # keep the last 500 successful jobs
    "ack_failures": True,
    "sync": env_bool("TASKS_SYNC", DEBUG),
}

# ---------------------------------------------------------------------------
# Email notifications (sent by the background worker)
# ---------------------------------------------------------------------------
# EMAIL_BACKEND (env) is the real sender; every message first passes tenants.mail.SuppressingBackend, which
# drops addresses that bounced or complained (reported by the provider's webhook, see README).
EMAIL_DELIVERY_BACKEND = os.environ.get(
    "EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend" if DEBUG else "django.core.mail.backends.smtp.EmailBackend")
EMAIL_BACKEND = "tenants.mail.SuppressingBackend"
# Secret part of the bounce webhook URL: /webhooks/email/<provider>/<EMAIL_WEBHOOK_TOKEN>/ (empty: webhook off)
EMAIL_WEBHOOK_TOKEN = os.environ.get("EMAIL_WEBHOOK_TOKEN", "")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "localhost")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
EMAIL_TIMEOUT = int(os.environ.get("EMAIL_TIMEOUT", "20"))
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "ClaimBucket <no-reply@localhost>")
EMAIL_NOTIFICATIONS = env_bool("EMAIL_NOTIFICATIONS", True)
# Remind approvers when a report has been pending this many days (repeats every N days)
APPROVAL_REMINDER_DAYS = int(os.environ.get("APPROVAL_REMINDER_DAYS", "3"))
# Approve / Reject links in approval e-mails (expenses/email_actions.py): how long they work
EMAIL_ACTION_DAYS = int(os.environ.get("EMAIL_ACTION_DAYS", "7"))
# Invitation and 'forgot password' links (expenses/onboarding.py) work for this long
PASSWORD_RESET_TIMEOUT = int(os.environ.get("PASSWORD_LINK_DAYS", "14")) * 86400
# Used to build links in emails, e.g. https://expenses.example.com
PORTAL_BASE_URL = os.environ.get("PORTAL_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

# Account data export (tenants/lifecycle.py): how long the zip can be downloaded
EXPORT_KEEP_DAYS = int(os.environ.get("EXPORT_KEEP_DAYS", "7"))

# Monitoring (tenants/monitoring.py)
HEALTHZ_TOKEN = os.environ.get("HEALTHZ_TOKEN", "")                     # protects /healthz/deep/
OPS_ALERT_EMAILS = [e.strip() for e in os.environ.get("OPS_ALERT_EMAILS", "").split(",") if e.strip()]
MONITOR_WORKER_STALE_MINUTES = int(os.environ.get("MONITOR_WORKER_STALE_MINUTES", "25"))
MONITOR_QUEUE_MAX = int(os.environ.get("MONITOR_QUEUE_MAX", "200"))
MONITOR_FAILED_JOBS_MAX = int(os.environ.get("MONITOR_FAILED_JOBS_MAX", "0"))
MONITOR_SYNC_FAILED_MAX = int(os.environ.get("MONITOR_SYNC_FAILED_MAX", "20"))
MONITOR_REALERT_MINUTES = int(os.environ.get("MONITOR_REALERT_MINUTES", "60"))

# Mobile app single sign-on: redirect URIs the app may receive its one-time code at (tenants/sso.py)
MOBILE_SSO_REDIRECTS = [u for u in os.environ.get("MOBILE_SSO_REDIRECTS", "claimbucket://sso").split() if u]

# Content Security Policy (config/csp.py)
CSP_ENABLED = env_bool("CSP_ENABLED", True)
CSP_REPORT_ONLY = env_bool("CSP_REPORT_ONLY", False)
CSP_EXTRA_IMG_SRC = [h for h in os.environ.get("CSP_EXTRA_IMG_SRC", "").split() if h]

# Sign-in lockout (tenants/lockout.py)
LOGIN_MAX_FAILURES = int(os.environ.get("LOGIN_MAX_FAILURES", "5"))          # per e-mail address
LOGIN_IP_MAX_FAILURES = int(os.environ.get("LOGIN_IP_MAX_FAILURES", "30"))   # per IP address
LOGIN_LOCKOUT_MINUTES = int(os.environ.get("LOGIN_LOCKOUT_MINUTES", "15"))
LOGIN_ATTEMPT_RETENTION_DAYS = int(os.environ.get("LOGIN_ATTEMPT_RETENTION_DAYS", "90"))
# Proxies in front of the app (the platform's load balancer): the client IP is read from X-Forwarded-For.
NUM_PROXIES = int(os.environ.get("NUM_PROXIES", "0" if DEBUG else "1"))

# Expense policy (expenses/policy.py)
EXPENSE_MAX_AGE_DAYS = int(os.environ.get("EXPENSE_MAX_AGE_DAYS", "90"))       # 0 = no limit
EXPENSE_RATE_TOLERANCE = float(os.environ.get("EXPENSE_RATE_TOLERANCE", "0.05"))  # warn if >5% off NetSuite

# Exchange rates pulled from NetSuite (days of history kept for back-dated expenses)
EXCHANGE_RATE_HISTORY_DAYS = int(os.environ.get("EXCHANGE_RATE_HISTORY_DAYS", "400"))

# API Idempotency-Key records are kept this long (retries after that run again)
IDEMPOTENCY_KEY_TTL_HOURS = int(os.environ.get("IDEMPOTENCY_KEY_TTL_HOURS", "24"))

# Integration log (expenses.IntegrationLog): purge with `manage.py purge_integration_logs`
INTEGRATION_LOG_RETENTION_DAYS = int(os.environ.get("INTEGRATION_LOG_RETENTION_DAYS", "180"))

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "WARNING")},
    "loggers": {
        "security.csp": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "netsuite": {"handlers": ["console"], "level": os.environ.get("NETSUITE_LOG_LEVEL", "INFO"),
                     "propagate": False},
        "expenses": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}

if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")  # set by the platform's load balancer
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", True)
    SECURE_REDIRECT_EXEMPT = [r"^healthz/$"]  # platform health checks often use plain HTTP
    # HSTS: browsers refuse plain HTTP for this domain. Start low (e.g. 3600) on a new domain.
    SECURE_HSTS_SECONDS = int(os.environ.get("DJANGO_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool("DJANGO_HSTS_INCLUDE_SUBDOMAINS", False)
    SECURE_HSTS_PRELOAD = env_bool("DJANGO_HSTS_PRELOAD", False)
    SECURE_REFERRER_POLICY = "same-origin"
    X_FRAME_OPTIONS = "DENY"

# Deliberate defaults: HSTS for subdomains and browser preloading are per-domain decisions
# (see DJANGO_HSTS_INCLUDE_SUBDOMAINS / DJANGO_HSTS_PRELOAD), so `check --deploy` doesn't flag them.
SILENCED_SYSTEM_CHECKS = [c for c in os.environ.get(
    "DJANGO_SILENCED_CHECKS", "security.W005,security.W021").split(",") if c]

# Error monitoring (optional): set SENTRY_DSN. Personal data is not sent.
if os.environ.get("SENTRY_DSN"):
    import sentry_sdk

    sentry_sdk.init(
        dsn=os.environ["SENTRY_DSN"],
        environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
        traces_sample_rate=float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0")),
        send_default_pii=False,
    )
