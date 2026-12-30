from django.db.models import Model, QuerySet
from rest_framework import serializers
from rest_framework.exceptions import NotFound

from core.models import Company, UserProfile
from core.selectors import get_or_not_found


def require_own(company: Company, queryset: QuerySet[Model], value: str, message: str) -> str:
    """The id of one of the company's own rows, else a field error that leaks nothing."""
    try:
        get_or_not_found(queryset, message, id=value, company=company)
    except NotFound as error:
        raise serializers.ValidationError(message) from error
    return value


class CompanyPrimaryKeyRelatedField(serializers.PrimaryKeyRelatedField):
    """A related field that only accepts and lists the request user's company rows."""

    def get_queryset(self) -> QuerySet[Model]:
        queryset: QuerySet[Model] = super().get_queryset()
        user = getattr(self.context.get("request"), "user", None)
        profile = getattr(user, "profile", None)
        if profile is None:
            return queryset.none()
        return queryset.filter(company=profile.company)


class CompanySerializer(serializers.ModelSerializer):
    class Meta:
        model = Company
        fields = "__all__"


class UserProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserProfile
        fields = ["company_id", "role"]
