import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(BASE_DIR / ".env")


def env_bool(name, default=False):
    return os.environ.get(name, str(default)).strip().lower() in {'1', 'true', 'yes', 'on'}


def env_list(name, default=''):
    return [value.strip() for value in os.environ.get(name, default).split(',') if value.strip()]


def env_int(name, default, minimum=None):
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise ImproperlyConfigured(f'{name} must be a whole number.') from exc
    if minimum is not None and value < minimum:
        raise ImproperlyConfigured(f'{name} must be at least {minimum}.')
    return value


SECRET_KEY = os.environ.get("SECRET_KEY", "unsafe-secret-key")
DEBUG = env_bool("DEBUG", False)

# Build runs one group of six isolated lanes.
OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION = int(
    os.environ.get("OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION", "6")
)
OPTIMIZER_ENABLE_PARALLEL_ISOLATION = (
    env_bool("OPTIMIZER_ENABLE_PARALLEL_ISOLATION", False)
)
ATLAS_V2_ENABLED = (
    os.environ.get(
        "ATLAS_V2_ENABLED",
        os.environ.get("ATLAS_V2_TEST_ENABLED", "True"),
    ).strip().lower() in {'1', 'true', 'yes', 'on'}
)
# Compatibility setting for older deployments during the product transition.
ATLAS_V2_TEST_ENABLED = ATLAS_V2_ENABLED
ATLAS_DEFAULT_OPTIMIZER_ENGINE = os.environ.get('ATLAS_DEFAULT_OPTIMIZER_ENGINE', 'V3').strip().upper()
if ATLAS_DEFAULT_OPTIMIZER_ENGINE not in ('V3', 'V2'):
    raise ImproperlyConfigured('ATLAS_DEFAULT_OPTIMIZER_ENGINE must be V3 or V2.')
if ATLAS_DEFAULT_OPTIMIZER_ENGINE == 'V2' and not ATLAS_V2_ENABLED:
    raise ImproperlyConfigured('A V2 default requires ATLAS_V2_ENABLED.')
# Every queued V2 run snapshots this internal revision. Future optimizer
# behavior ships under a new supported revision, allowing the deployment
# default to roll back without changing or relabeling already queued runs.
ATLAS_OPTIMIZER_REVISION = os.environ.get(
    'ATLAS_OPTIMIZER_REVISION', 'v2.stable.2026-10-17',
).strip()
ATLAS_SCORING_REVISION = os.environ.get(
    'ATLAS_SCORING_REVISION', 'score.2026-11-16.1',
).strip()
# The legacy V1 runner remains available only to internal development and
# regression tests while V2 still reuses its proven construction primitives.
# Production overrides this to False so no consumer request can launch V1.
ATLAS_LEGACY_V1_LAUNCH_ENABLED = env_bool(
    "ATLAS_LEGACY_V1_LAUNCH_ENABLED",
    True,
)

ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "localhost,127.0.0.1")

ATLAS_ENABLE_DEVELOPMENT_ROLE_TEST = env_bool(
    "ATLAS_ENABLE_DEVELOPMENT_ROLE_TEST",
    DEBUG,
)
ATLAS_ALLOW_SELF_SERVICE_ORGANIZATION_BOOTSTRAP = env_bool(
    "ATLAS_ALLOW_SELF_SERVICE_ORGANIZATION_BOOTSTRAP",
    DEBUG,
)
REJECT_SHARED_TEST_PASSWORD = env_bool(
    "REJECT_SHARED_TEST_PASSWORD",
    False,
)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "corsheaders",
    "apps.common",
    "apps.accounts",
    "apps.organizations",
    "apps.domains",
    "apps.facilities",
    "apps.scheduling",
    "apps.notifications",
    "apps.calendar_sync",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "apps.common.middleware.RequestObservabilityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.accounts.middleware.PasswordChangeRequiredMiddleware",
    "apps.domains.middleware.DevelopmentRoleTestMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("DB_NAME", "atlas"),
        "USER": os.environ.get("DB_USER", "atlas"),
        "PASSWORD": os.environ.get("DB_PASSWORD", "atlas"),
        "HOST": os.environ.get("DB_HOST", "postgres"),
        "PORT": os.environ.get("DB_PORT", "5432"),
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# CORS Configuration
LOCAL_FRONTEND_ORIGINS = (
    "http://localhost:5173,http://localhost:5174,"
    "http://127.0.0.1:5173,http://127.0.0.1:5174"
)
CORS_ALLOWED_ORIGINS = env_list("CORS_ALLOWED_ORIGINS", LOCAL_FRONTEND_ORIGINS)
ATLAS_PUBLIC_APPLICATION_URL = os.environ.get(
    'ATLAS_PUBLIC_APPLICATION_URL',
    CORS_ALLOWED_ORIGINS[0] if CORS_ALLOWED_ORIGINS else 'http://localhost:5173',
).rstrip('/')

# Allow credentials in CORS requests (needed for session auth)
CORS_ALLOW_CREDENTIALS = True
CORS_EXPOSE_HEADERS = ["X-Request-ID"]

ATLAS_SLOW_REQUEST_MS = env_int("ATLAS_SLOW_REQUEST_MS", 1000, minimum=1)
ATLAS_REQUEST_LOGGING = env_bool("ATLAS_REQUEST_LOGGING", False)

# CSRF Configuration - trust these origins for cross-origin requests
CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS", LOCAL_FRONTEND_ORIGINS)

# REST Framework Configuration
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticatedOrReadOnly",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "login_ip": os.environ.get("LOGIN_IP_RATE", "20/min"),
        "login_account": os.environ.get("LOGIN_ACCOUNT_RATE", "5/min"),
    },
}


# Notifications fail closed. No credentials are loaded in local development.
ATLAS_EMAIL_LIVE_RUNTIME = False
ATLAS_EMAIL_ENABLED = env_bool('ATLAS_EMAIL_ENABLED', False)
ATLAS_EMAIL_ALL_USERS_APPROVED = env_bool('ATLAS_EMAIL_ALL_USERS_APPROVED', False)
ATLAS_NOTIFICATION_OWNER_IDS = env_list('ATLAS_NOTIFICATION_OWNER_IDS')

# One-way personal calendar sync. OAuth credentials are intentionally absent
# from local development; provider adapters are exercised with mocked HTTP.
ATLAS_CALENDAR_SYNC_ENCRYPTION_KEY = os.environ.get('ATLAS_CALENDAR_SYNC_ENCRYPTION_KEY', '').strip()
ATLAS_GOOGLE_CALENDAR_CLIENT_ID = os.environ.get('ATLAS_GOOGLE_CALENDAR_CLIENT_ID', '').strip()
ATLAS_GOOGLE_CALENDAR_CLIENT_SECRET = os.environ.get('ATLAS_GOOGLE_CALENDAR_CLIENT_SECRET', '').strip()
ATLAS_MICROSOFT_CALENDAR_CLIENT_ID = os.environ.get('ATLAS_MICROSOFT_CALENDAR_CLIENT_ID', '').strip()
ATLAS_MICROSOFT_CALENDAR_CLIENT_SECRET = os.environ.get('ATLAS_MICROSOFT_CALENDAR_CLIENT_SECRET', '').strip()
