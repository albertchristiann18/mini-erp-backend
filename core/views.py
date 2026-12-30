from django.db.models import QuerySet
from rest_framework import viewsets

from core.models import Company
from core.permissions import IsStaffOrReadOnly
from core.serializers import CompanySerializer


class CompanyViewSet(viewsets.ModelViewSet):
    queryset = Company.objects.none()
    serializer_class = CompanySerializer
    permission_classes = [IsStaffOrReadOnly]
    http_method_names = ["get", "put", "patch", "head", "options"]

    def get_queryset(self) -> QuerySet[Company]:
        profile = getattr(self.request.user, "profile", None)
        if profile is None:
            return Company.objects.none()
        return Company.objects.filter(pk=profile.company.pk, is_active=True).order_by("pk")
