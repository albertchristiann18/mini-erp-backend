from typing import Any

from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.request import Request

from core.models import UserProfile


class IsStaffOrReadOnly(BasePermission):
    """Allow read to any authenticated user; write only to staff (admin)."""

    def has_permission(self, request: Request, view: Any) -> bool:
        if request.method in SAFE_METHODS:
            return bool(request.user and request.user.is_authenticated)
        return bool(request.user and request.user.is_staff)


class IsAdminRoleOrReadOnly(BasePermission):
    """Users with a company profile read; only company admins (profile role) write."""

    def has_permission(self, request: Request, view: Any) -> bool:
        if not (request.user and request.user.is_authenticated):
            return False
        profile = getattr(request.user, "profile", None)
        if profile is None:
            return False
        return request.method in SAFE_METHODS or profile.role == UserProfile.ROLE_ADMIN
