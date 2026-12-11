from collections.abc import Iterator
from contextlib import contextmanager
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import override_settings
from rest_framework.viewsets import ModelViewSet
from rest_framework_simplejwt.authentication import JWTAuthentication

from core.permissions import IsStaffOrReadOnly

_real_staff_permission = IsStaffOrReadOnly.has_permission


@contextmanager
def local_media_api(viewset: type[ModelViewSet]) -> Iterator[None]:
    """Exercise local storage with the production authentication and permission checks."""
    with (
        TemporaryDirectory() as upload_root,
        override_settings(
            MEDIA_STORAGE="local",
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": upload_root},
                }
            },
        ),
        patch.object(viewset, "authentication_classes", [JWTAuthentication]),
        patch.object(IsStaffOrReadOnly, "has_permission", _real_staff_permission),
    ):
        yield
