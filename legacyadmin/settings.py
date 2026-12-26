import os
import sys
from pathlib import Path

# cPanel injects environment variables directly. Locally, `.env` values can be
# provided by the shell or the active process environment.


def env(name, default=None):
    return os.getenv(name, default)


def env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {'1', 'true', 'yes', 'on'}


def env_int(name, default=0):
    value = os.getenv(name)
    if value is None or value == '':
        return default
    return int(value)


def env_csv(name, default=''):
    value = os.getenv(name, default)
    if not value:
        return []
    return [item.strip() for item in value.split(',') if item.strip()]


# Feature flags for isolated module rollout.
FEATURE_FLAGS = {
    'SCHEME_SELF_ONBOARDING': env_bool('ENABLE_SCHEME_SELF_ONBOARDING', False),
    'EASYPAY_INTEGRATION': env_bool('ENABLE_EASYPAY_INTEGRATION', False),
}

# ─── Base directory ───────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent.parent
DEV_FIELD_ENCRYPTION_KEY = 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='


def should_use_local_sqlite():
    engine = env('DB_ENGINE', '').strip()
    name = env('DB_NAME', '').strip()
    placeholder_names = {'', 'your_cpanel_db_name', 'legacyadmin'}

    if not engine:
        return True
    if engine == 'django.db.backends.sqlite3':
        return True
    if engine == 'django.db.backends.mysql' and name in placeholder_names:
        return True
    return False

# ─── SECURITY ─────────────────────────────────────────────────────────────────
# Load from environment, with sensible defaults for development
SECRET_KEY = env('SECRET_KEY', 'django-insecure-dev-key-change-in-production')
DEBUG = env_bool('DEBUG', False)
ALLOWED_HOSTS = env_csv('ALLOWED_HOSTS', 'localhost,127.0.0.1')
CSRF_TRUSTED_ORIGINS = env_csv('CSRF_TRUSTED_ORIGINS', '')

# ─── HTTPS & SECURITY HEADERS ─────────────────────────────────────────────────
SECURE_SSL_REDIRECT = env_bool('SECURE_SSL_REDIRECT', False)
SESSION_COOKIE_SECURE = env_bool('SESSION_COOKIE_SECURE', False)
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_SECURE = env_bool('CSRF_COOKIE_SECURE', False)
SECURE_HSTS_SECONDS = env_int('SECURE_HSTS_SECONDS', 0)
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool('SECURE_HSTS_INCLUDE_SUBDOMAINS', False)
SECURE_HSTS_PRELOAD = env_bool('SECURE_HSTS_PRELOAD', False)
SECURE_CONTENT_TYPE_NOSNIFF = env_bool('SECURE_CONTENT_TYPE_NOSNIFF', True)
SECURE_REFERRER_POLICY = env('SECURE_REFERRER_POLICY', 'same-origin')
X_FRAME_OPTIONS = env('X_FRAME_OPTIONS', 'SAMEORIGIN')
if env_bool('USE_X_FORWARDED_PROTO', SECURE_SSL_REDIRECT):
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

# ─── FIELD ENCRYPTION KEY FOR PII (CRITICAL: CHANGE THIS!) ────────────────────
# Generate a new key: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key())"
# Store in .env as: FIELD_ENCRYPTION_KEY=<generated-key>
FIELD_ENCRYPTION_KEY = env('FIELD_ENCRYPTION_KEY', DEV_FIELD_ENCRYPTION_KEY)
# Note: In production, ensure a proper key is set in .env

# When going to production, in .env set:
# DEBUG=False
# SECURE_SSL_REDIRECT=True
# SESSION_COOKIE_SECURE=True
# CSRF_COOKIE_SECURE=True
# SECURE_HSTS_SECONDS=31536000

# ─── Installed apps ──────────────────────────────────────────────────────────
INSTALLED_APPS = [
    # Django Core Apps
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    
    # Third-Party Apps
    'crispy_forms',
    'crispy_bootstrap5',
    'widget_tweaks',
    'encrypted_model_fields',  # For PII encryption
    
    # Local Apps - Accounts must come first as it defines the custom user model
    'accounts.apps.AccountsConfig',
    
    # Other Local Apps
    'import_data',
    'members',
    'dashboard',
    'users',
    'schemes',
    'settings_app',
    'reports',
    'theme',
    'supplements',
    'sms_templates',
    'payments',
    'claims',
    'branches',
    'members.communications',
    'whatsapp_gateway',
    'audit',  # For audit logging
]

# ─── Middleware (WhiteNoise right after SecurityMiddleware) ────────────────────
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'legacyadmin.security.SecurityHeadersMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'legacyadmin.security.LoginBruteForceMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    # Audit logging middleware - captures request context for audit trail
    'audit.middleware.AuditContextMiddleware',
    # Custom middleware for auto-save functionality
    'members.middleware.AutoSaveSessionMiddleware',
    'members.middleware.AgentDetectionMiddleware',
]

ROOT_URLCONF = 'legacyadmin.urls'

# ─── Templates ────────────────────────────────────────────────────────────────
TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [
            BASE_DIR / 'templates',  # The root templates folder
        ],
        'APP_DIRS': True,  # This ensures Django looks for templates inside each app's 'templates' folder
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'settings_app.context_processors.settings_context',  # Custom context processor
                'accounts.context_processors.user_permissions',     # User permissions context processor
                'django.template.context_processors.media',         # For media files
                'django.template.context_processors.static',        # For static files
            ],
        },
    },
]

WSGI_APPLICATION = 'legacyadmin.wsgi.application'

# ─── Database ────────────────────────────────────────────────────────────────
if should_use_local_sqlite():
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': env('SQLITE_DB_NAME', str(BASE_DIR / 'db.sqlite3')),
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': env('DB_ENGINE', 'django.db.backends.mysql'),
            'NAME': env('DB_NAME', 'your_cpanel_db_name'),
            'USER': env('DB_USER', 'your_cpanel_db_user'),
            'PASSWORD': env('DB_PASSWORD', 'your_db_password'),
            'HOST': env('DB_HOST', 'localhost'),
            'PORT': env('DB_PORT', '3306'),
            'CONN_HEALTH_CHECKS': True,
            'OPTIONS': {'connect_timeout': 15},
        }
    }
# DB_USER=postgres
# DB_PASSWORD=<secure-password>
# DB_HOST=your-db-host.com
# DB_PORT=5432

# ─── Custom User Model ──────────────────────────────────────────────────────
AUTH_USER_MODEL = 'accounts.User'

# ─── Password validation ───────────────────────────────────────────────────────
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# ─── Internationalization ─────────────────────────────────────────────────────
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Africa/Johannesburg'
USE_I18N = True
USE_TZ = True


# ─── Static files ─────────────────────────────────────────────────────────────
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [
    BASE_DIR / 'static',
    BASE_DIR / 'theme' / 'static',
]
USE_MANIFEST_STATICFILES = env_bool('USE_MANIFEST_STATICFILES', not should_use_local_sqlite())
STATICFILES_STORAGE = (
    'whitenoise.storage.CompressedManifestStaticFilesStorage'
    if USE_MANIFEST_STATICFILES
    else 'django.contrib.staticfiles.storage.StaticFilesStorage'
)

# ─── Media files ──────────────────────────────────────────────────────────────
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'
DATA_UPLOAD_MAX_MEMORY_SIZE = env_int('DATA_UPLOAD_MAX_MEMORY_SIZE', 52428800)   # 50 MB
FILE_UPLOAD_MAX_MEMORY_SIZE = env_int('FILE_UPLOAD_MAX_MEMORY_SIZE', 52428800)   # 50 MB
DATA_UPLOAD_MAX_NUMBER_FIELDS = env_int('DATA_UPLOAD_MAX_NUMBER_FIELDS', 25000)

# ─── AI Providers (Google Gemini, OpenAI, Local Open-Source LLM) ──────────────
OPENAI_API_KEY = env('OPENAI_API_KEY', '')
GEMINI_API_KEY = env('GEMINI_API_KEY', '') or env('GOOGLE_API_KEY', '')
AI_DEFAULT_PROVIDER = env('AI_DEFAULT_PROVIDER', 'gemini')
AI_DEFAULT_GEMINI_MODEL = env('AI_DEFAULT_GEMINI_MODEL', 'gemini-4-hydrogen')
AI_LOCAL_BASE_URL = env('AI_LOCAL_BASE_URL', 'http://localhost:11434/v1')
AI_LOCAL_MODEL = env('AI_LOCAL_MODEL', 'llama3.1')

# ─── Custom settings ──────────────────────────────────────────────────────────
EASYPAY_URL = env('EASYPAY_URL', 'https://www.easypay.co.za/api/v1/payment/create')
EASYPAY_API_KEY = env('EASYPAY_API_KEY', '')
EASY_PAY_RECEIVER_ID = env('EASY_PAY_RECEIVER_ID', '')
EASY_PAY_ACCOUNT_LENGTH = env_int('EASY_PAY_ACCOUNT_LENGTH', 12)
EASY_PAY_OUTPUT_DIR = env('EASY_PAY_OUTPUT_DIR', '/tmp/')
EASYPAY_API_VERSION = env('EASYPAY_API_VERSION', '1.0')
EASYPAY_PROCESS = env('EASYPAY_PROCESS', 'Legacy Admin')

# ─── PayFast Recurring Subscriptions ─────────────────────────────────────────
PAYFAST_MERCHANT_ID = env('PAYFAST_MERCHANT_ID', '')
PAYFAST_MERCHANT_KEY = env('PAYFAST_MERCHANT_KEY', '')
PAYFAST_PASSPHRASE = env('PAYFAST_PASSPHRASE', '')
PAYFAST_SANDBOX = env_bool('PAYFAST_SANDBOX', False)
PAYFAST_VALIDATE_REMOTE = env_bool('PAYFAST_VALIDATE_REMOTE', True)

# ─── SMS Configuration ────────────────────────────────────────────────────────
SMS_API_KEY = env('SMS_API_KEY', '')
SMS_API_SECRET = env('SMS_API_SECRET', '')
BULKSMS_API_TOKEN = env('BULKSMS_API_TOKEN', '')
BULKSMS_USERNAME = env('BULKSMS_USERNAME', '')
BULKSMS_PASSWORD = env('BULKSMS_PASSWORD', '')

# ─── Stripe (for future use) ──────────────────────────────────────────────────
STRIPE_TEST_PUBLIC_KEY = env('STRIPE_TEST_PUBLIC_KEY', '')
STRIPE_TEST_SECRET_KEY = env('STRIPE_TEST_SECRET_KEY', '')

# ─── Twilio (for WhatsApp) ────────────────────────────────────────────────────
TWILIO_ACCOUNT_SID = env('TWILIO_ACCOUNT_SID', '')
TWILIO_AUTH_TOKEN = env('TWILIO_AUTH_TOKEN', '')
TWILIO_PHONE_NUMBER = env('TWILIO_PHONE_NUMBER', '')

# Django Admin Interface Customization (For branding)
DJANGO_ADMIN_INTERFACE = {
    'CUSTOM_LOGO': 'path/to/your/logo.png',
    'THEME_COLOR': 'blue',  # Set theme colors here
}

# ─── Default primary key field type ───────────────────────────────────────────
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Ensure the accounts app is first in INSTALLED_APPS
if 'accounts.apps.AccountsConfig' in INSTALLED_APPS:
    INSTALLED_APPS.remove('accounts.apps.AccountsConfig')
INSTALLED_APPS.insert(0, 'accounts.apps.AccountsConfig')


# ─── Session Settings ───────────────────────────────────────────────────────
SESSION_COOKIE_AGE = 3600  # 1 hour
SESSION_SAVE_EVERY_REQUEST = True

# ─── Crispy Forms ───────────────────────────────────────────────────────────
CRISPY_ALLOWED_TEMPLATE_PACKS = "bootstrap5"
CRISPY_TEMPLATE_PACK = "bootstrap5"

# ─── Email settings for PDF attachments and notifications
EMAIL_BACKEND = env('EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend')
EMAIL_HOST = env('EMAIL_HOST', 'localhost')
EMAIL_PORT = env_int('EMAIL_PORT', 587)
EMAIL_USE_TLS = env_bool('EMAIL_USE_TLS', True)
EMAIL_HOST_USER = env('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = env('EMAIL_HOST_PASSWORD', '')
DEFAULT_FROM_EMAIL = env('DEFAULT_FROM_EMAIL', 'noreply@legacyadmin.co.za')
SITE_URL = env('SITE_URL', 'http://localhost:8000')

# Optional short-link integration for enrollment links
SHORT_LINK_TIMEOUT = env_int('SHORT_LINK_TIMEOUT', 10)
BITLY_ACCESS_TOKEN = env('BITLY_ACCESS_TOKEN', '')
TINYURL_API_TOKEN = env('TINYURL_API_TOKEN', '')
REDIS_URL = env('REDIS_URL', '')

# ─── Cache & Rate-Limiting / Brute-Force Protection ──────────────────────────
if REDIS_URL:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': REDIS_URL,
        }
    }
elif 'test' in sys.argv or should_use_local_sqlite():
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'legacyadmin-local-cache',
        }
    }
else:
    _file_cache_dir = BASE_DIR / 'tmp' / 'django_cache'
    _file_cache_dir.mkdir(parents=True, exist_ok=True)
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.filebased.FileBasedCache',
            'LOCATION': str(_file_cache_dir),
        }
    }

LOGIN_MAX_ATTEMPTS = env_int('LOGIN_MAX_ATTEMPTS', 5)
LOGIN_IP_MAX_ATTEMPTS = env_int('LOGIN_IP_MAX_ATTEMPTS', 15)
LOGIN_LOCKOUT_SECONDS = env_int('LOGIN_LOCKOUT_SECONDS', 900)
PUBLIC_SIGNUP_RATE_LIMIT = env_int('PUBLIC_SIGNUP_RATE_LIMIT', 15)
OTP_SEND_RATE_LIMIT = env_int('OTP_SEND_RATE_LIMIT', 5)

# ─── OpenAI API Configuration ───────────────────────────────────────────────
# Set a default OpenAI model if not specified in environment
DEFAULT_OPENAI_MODEL = env('DEFAULT_OPENAI_MODEL', 'gpt-4o')

# Brand settings
BRAND_NAME = env('BRAND_NAME', 'Legacy Core')
COMPANY_NAME = env('COMPANY_NAME', BRAND_NAME)
COMPANY_LOGO = env('COMPANY_LOGO', '/static/images/legacy-core-logo.svg')
COMPANY_LOGO_URL = env('COMPANY_LOGO_URL', COMPANY_LOGO)

# Visible marker to confirm which deployment/build is serving the UI
DEPLOYMENT_MARKER = env('DEPLOYMENT_MARKER', 'release-2026-04-legacyadmin-v2')

# ─── Authentication redirects ─────────────────────────────────────────────────
# Always use literal URL paths for login/logout so Django never tries to reverse() them:
LOGIN_URL           = '/accounts/login/'
LOGIN_REDIRECT_URL  = '/'                # after a successful login
LOGOUT_REDIRECT_URL = '/accounts/login/'  # after logging out

# ─── Audit Logging Configuration ──────────────────────────────────────────────
# List of models to exclude from automatic audit logging
AUDIT_EXCLUDED_MODELS = [
    'audit.AuditLog',           # Don't log audit logs themselves (avoid recursion)
    'audit.DataAccess',         # Don't log data access logs
    'admin.LogEntry',           # Don't log Django admin actions
    'sessions.Session',         # Don't log session changes
]

# List of sensitive models that should have all actions logged
AUDIT_SENSITIVE_MODELS = [
    'auth.User',                # Track all user changes (passwords, permissions)
    'members.Member',           # Track member information changes
    'members.Policy',           # Track policy status and premium changes
    'claims.Claim',             # Track claim creation, status changes, approval
    'payments.Payment',         # Track payment creation and status changes
]

# Audit log retention (days) - old logs beyond this period can be archived
AUDIT_LOG_RETENTION_DAYS = 365  # Keep 1 year of audit logs

# ─── Meta WhatsApp Cloud API (v21.0+) ─────────────────────────────────────────
# Strictly transactional (Authentication OTPs & Utility policy notifications).
META_WA_PHONE_NUMBER_ID = env('META_WA_PHONE_NUMBER_ID', '').strip()
META_WA_WABA_ID = env('META_WA_WABA_ID', '').strip()
META_WA_ACCESS_TOKEN = env('META_WA_ACCESS_TOKEN', '').strip()
META_WA_APP_SECRET = env('META_WA_APP_SECRET', '').strip()
META_WA_VERIFY_TOKEN = env('META_WA_VERIFY_TOKEN', '').strip()
META_WA_API_VERSION = env('META_WA_API_VERSION', 'v21.0').strip() or 'v21.0'
META_WA_DEFAULT_COUNTRY_CODE = env('META_WA_DEFAULT_COUNTRY_CODE', '27').strip() or '27'
META_WA_TIMEOUT_SECONDS = env_int('META_WA_TIMEOUT_SECONDS', 15)
# Strictly opt-in: stays dormant and hidden until META_WA_ENABLED=True is set.
META_WA_ENABLED = env_bool('META_WA_ENABLED', False)
# Granular opt-in switches for automated transactional triggers (OFF until pricing is finalized)
META_WA_AUTO_SEND_POLICY_PDF = env_bool('META_WA_AUTO_SEND_POLICY_PDF', False)
META_WA_AUTO_SEND_PAYMENT_RECEIPT = env_bool('META_WA_AUTO_SEND_PAYMENT_RECEIPT', False)
# Arrear & lapse reminder runner safety lock (OFF so only OTP messaging runs until approved)
META_WA_REMINDERS_ENABLED = env_bool('META_WA_REMINDERS_ENABLED', False)

# ─── Billing Start Date (New Insurer Launch) ──────────────────────────────────
# All policies start billing with the new insurer on 1 January 2027
# (first monthly payment due by 7 January 2027). No pre-launch arrears,
# grace periods, or lapses are calculated before this date.
LEGACYCORE_BILLING_START_DATE = env('LEGACYCORE_BILLING_START_DATE', '2027-01-01').strip() or '2027-01-01'


