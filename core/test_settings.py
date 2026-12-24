"""Test settings — inherits everything from main settings, but disables auth for tests."""

import os

# core.settings' .env load never overwrites set variables: these beat .env, shell overrides beat these.
os.environ.setdefault("DB_USER", "postgres")
os.environ.setdefault("DB_PASSWORD", "postgres")
os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5433")

from core.settings import *  # noqa: E402, F401, F403

REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"] = []  # type: ignore[name-defined]  # noqa: F405
REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"] = [  # type: ignore[name-defined]  # noqa: F405
    "rest_framework.authentication.SessionAuthentication",
]

# Override permission classes on all views during tests
REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"] = [  # type: ignore[name-defined]  # noqa: F405
    "rest_framework.permissions.AllowAny",
]

# Use in-memory storage during tests — prevents S3 endpoint validation errors in CI
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.InMemoryStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}
