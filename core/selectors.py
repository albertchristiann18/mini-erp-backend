from typing import Any, TypeVar

from django.core.exceptions import (
    ObjectDoesNotExist,
    ValidationError as DjangoValidationError,
)
from django.db.models import Model, QuerySet
from rest_framework.exceptions import NotFound

M = TypeVar("M", bound=Model)


def get_or_not_found(queryset: QuerySet[M], message: str, **lookup: Any) -> M:
    """One row, else 404 — also for a malformed id, which the ORM rejects with ValueError etc."""
    try:
        return queryset.get(**lookup)
    except (ObjectDoesNotExist, DjangoValidationError, ValueError, TypeError):
        raise NotFound(message)
