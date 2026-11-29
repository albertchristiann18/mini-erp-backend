from typing import Any

from django.db.models import ProtectedError
from rest_framework.exceptions import APIException, ValidationError

from apps.finance.models import Subcategory
from core.models import Company


class SubcategoryInUse(APIException):
    status_code = 409

    def __init__(self) -> None:
        super().__init__({"error": "Subcategory is in use — deactivate it instead"})


def _assert_unique(
    company: Company, category: str, name: str, exclude: Subcategory | None = None
) -> None:
    clash = Subcategory.objects.filter(company=company, category=category, name=name)
    if exclude is not None:
        clash = clash.exclude(pk=exclude.pk)
    if clash.exists():
        raise ValidationError({"name": "This subcategory already exists"})


def create_subcategory(company: Company, data: dict[str, Any]) -> Subcategory:
    _assert_unique(company, data["category"], data["name"])
    return Subcategory.objects.create(company=company, **data)


def update_subcategory(subcategory: Subcategory, data: dict[str, Any]) -> Subcategory:
    """Only the name and active flag change; the category is fixed once created."""
    if "name" in data:
        _assert_unique(subcategory.company, subcategory.category, data["name"], exclude=subcategory)
        subcategory.name = data["name"]
    if "is_active" in data:
        subcategory.is_active = data["is_active"]
    subcategory.save()
    return subcategory


def delete_subcategory(subcategory: Subcategory) -> None:
    try:
        subcategory.delete()
    except ProtectedError:
        raise SubcategoryInUse()
