"""Auth domain entities."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Actor:
    username: str
    role: str
    permissions: frozenset[str] = field(default_factory=frozenset)
    staff_section_granted: bool = False
    staff_settlement_view: bool = False

    @property
    def is_manager_like(self) -> bool:
        return self.role in ("manager", "mills_manager") or self.staff_section_granted

    @property
    def is_manager(self) -> bool:
        return self.role == "manager"

    def can(self, permission: str) -> bool:
        if self.role == "manager":
            return True
        return permission in self.permissions

    def can_view_settlements(self) -> bool:
        return self.is_manager_like or self.staff_settlement_view
