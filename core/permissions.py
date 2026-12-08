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


class RoleOrReadOnly(BasePermission):
    """Users with a company profile read; only the `write_roles` write."""

    write_roles: tuple[str, ...] = ()

    def has_permission(self, request: Request, view: Any) -> bool:
        if not (request.user and request.user.is_authenticated):
            return False
        profile = getattr(request.user, "profile", None)
        if profile is None:
            return False
        return request.method in SAFE_METHODS or profile.role in self.write_roles


class IsAdminRoleOrReadOnly(RoleOrReadOnly):
    write_roles = (UserProfile.ROLE_ADMIN,)


class IsFinanceRoleOrReadOnly(RoleOrReadOnly):
    write_roles = (UserProfile.ROLE_ADMIN, UserProfile.ROLE_FINANCE)
