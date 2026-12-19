"""Application authorization policy, independent of HTTP dependencies."""

from __future__ import annotations

from typing import Any

from models import PlatformRole


def check_admin(user: Any) -> None:
    """Only platform administrators may manage accounts and memberships."""
    if user is None or user.platform_role != PlatformRole.PLATFORM_ADMIN:
        raise PermissionError("Admin access required")
