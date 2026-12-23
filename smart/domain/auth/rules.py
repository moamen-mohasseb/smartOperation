"""Pure authentication & permission packing rules."""
from __future__ import annotations

import re
from typing import Iterable, Mapping

from smart.domain.auth.policies import PERM_KEYS, STAFF_EXTRA_KEYS, STAFF_KEYS, perm_section, visible_sections

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{2,29}$")
MIN_PASSWORD_LENGTH = 10


def pack_permissions(form: Mapping[str, object]) -> tuple[list[str], str]:
    on = {k for k in PERM_KEYS if form.get("perm_" + k)}
    if not any(k.endswith("_view") for k in on):
        return [], "شغّل قسمًا واحدًا على الأقل."
    for key in on:
        if perm_section(key) + "_view" not in on:
            return [], "صلاحيات التعديل والإضافة والحذف تتطلب تشغيل القسم نفسه."
    stored = [k for k in PERM_KEYS if k in on and k != "mills_view"]
    if "mills_view" not in on:
        stored.append("no_mills")
    return stored, ""


def unpack_user_permissions(raw_value: str | None) -> tuple[set[str], bool]:
    stored = [p for p in (raw_value or "").split(",") if p]
    perms = {p for p in stored if p in PERM_KEYS}
    if "no_mills" not in stored:
        perms.add("mills_view")
    return perms, ("disabled" in stored)


def unpack_staff_permissions(raw_value: str | None, *, has_row: bool) -> tuple[set[str], bool]:
    if not has_row:
        return set(STAFF_KEYS), False
    stored = [p for p in (raw_value or "").split(",") if p]
    perms = {p for p in stored if p in STAFF_KEYS or p in STAFF_EXTRA_KEYS}
    return perms, ("disabled" in stored)


def staff_home_target(staff_perms: Iterable[str]) -> tuple[str, str]:
    """Return `('endpoint', name)` or `('url', path)` for the staff landing page."""
    sp = set(staff_perms or ())
    if "staff_custody" in sp:
        return "endpoint", "allowances.home"
    if "staff_requests" in sp:
        return "endpoint", "staff_requests.my_requests"
    if "staff_treasury" in sp:
        return "endpoint", "staff_requests.home"
    if "staff_mills" in sp:
        return "url", "/mills-analytics/"
    for sec in visible_sections(sp):
        return "url", sec["url"]
    return "endpoint", "change_password"


def validate_username(name: str) -> bool:
    return bool(USERNAME_RE.match(name)) and name.lower() not in ("manager", "staff")


def validate_password_pair(password: str, confirm: str) -> bool:
    return len(password) >= MIN_PASSWORD_LENGTH and password == confirm
