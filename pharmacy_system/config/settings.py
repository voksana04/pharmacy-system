import os
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = "django-insecure-local-pharmacy-demo"
DEBUG = True
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "pharmacies",
]
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": ["pharmacies.context_processors.staff_navigation"]},
}]
STATIC_URL = "/static/"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("PHARMACY_DB_PATH") or BASE_DIR / "db.sqlite3",
        "OPTIONS": {"transaction_mode": "IMMEDIATE"},
    },
}

SUPPLIER_SIMULATOR_PORT = 8011
SUPPLIER_SIMULATOR_URL = os.environ.get("PHARMACY_SUPPLIER_URL", f"http://127.0.0.1:{SUPPLIER_SIMULATOR_PORT}/api/dispatches/")
SUPPLIER_SIMULATOR_DB = BASE_DIR / "supplier_simulator.sqlite3"
SUPPLIER_RESPONSE_URL = os.environ.get("PHARMACY_SUPPLIER_RESPONSE_URL", "http://127.0.0.1:8000/api/supplier/responses/")
SUPPLIER_RESPONSE_KEY = os.environ.get("PHARMACY_SUPPLIER_RESPONSE_KEY", SECRET_KEY)

ONLINE_PLATFORM_PORT = 8012
ONLINE_ORDER_API_URL = os.environ.get("PHARMACY_ONLINE_ORDER_URL", "http://127.0.0.1:8000/api/online-orders/")
ONLINE_ORDER_KEY = os.environ.get("PHARMACY_ONLINE_ORDER_KEY", f"{SECRET_KEY}:online-orders")

EHEALTH_SIMULATOR_PORT = 8013
EHEALTH_SIMULATOR_DB = BASE_DIR / "ehealth_simulator.sqlite3"
EHEALTH_URL = os.environ.get("PHARMACY_EHEALTH_URL", f"http://127.0.0.1:{EHEALTH_SIMULATOR_PORT}/")
EHEALTH_KEY = os.environ.get("PHARMACY_EHEALTH_KEY", f"{SECRET_KEY}:ehealth")

LANGUAGE_CODE = "uk"
TIME_ZONE = "Europe/Kyiv"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
