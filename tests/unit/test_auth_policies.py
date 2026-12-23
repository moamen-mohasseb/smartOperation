from __future__ import annotations

import pytest

from smart.domain.auth.policies import (
    ADMIN_ONLY,
    EDIT_GET,
    authorize,
    endpoint_section,
    nav_payload,
    readonly_section,
    visible_sections,
)
from smart.domain.auth.rules import (
    pack_permissions,
    staff_home_target,
    unpack_staff_permissions,
    unpack_user_permissions,
    validate_password_pair,
    validate_username,
)


@pytest.mark.parametrize(
    ("endpoint", "method", "perms", "expected"),
    [
        ("cash.ledger_page", "GET", {"cash_view"}, True),
        ("cash.ledger_page", "POST", {"cash_view"}, False),
        ("cash.ledger_page", "POST", {"cash_view", "cash_edit"}, True),
        ("cash.edit_page", "GET", {"cash_view"}, False),
        ("cash.edit_page", "GET", {"cash_view", "cash_edit"}, True),
        ("settlements.home", "GET", {"settlements_view"}, True),
        ("settlements.settle", "POST", {"settlements_view"}, False),
        ("settlements.settle", "POST", {"settlements_view", "settlements_edit"}, True),
        ("settlements.mark", "GET", {"settlements_view"}, False),
        ("allowances.home", "GET", {"allowances_view"}, True),
        ("allowances.give", "GET", {"allowances_view"}, False),
        ("reserve.home", "GET", {"reserve_view"}, True),
        ("reserve.home", "POST", {"reserve_view"}, False),
        ("reserve.home", "POST", {"reserve_view", "reserve_edit"}, True),
        ("staff_requests.manager", "GET", {"requests_view"}, True),
        ("staff_requests.decide", "POST", {"requests_view"}, False),
        ("staff_requests.decide", "POST", {"requests_view", "requests_edit"}, True),
        ("evaluation", "GET", {"evaluation_view"}, True),
        ("evaluation", "POST", {"evaluation_view"}, False),
        ("edit_employee", "GET", {"evaluation_view"}, False),
        ("mobile.treasury", "GET", {"cash_view"}, True),
        ("mobile.mills", "GET", {"mills_view"}, True),
        ("mobile.ops", "GET", {"merchants_view"}, True),
        ("manage_users", "GET", {"cash_view", "cash_edit"}, False),
        ("server_settings", "GET", {"cash_view", "cash_edit"}, False),
        ("download_backup", "POST", {"cash_view", "cash_edit"}, False),
        ("cash.backup", "GET", {"cash_view", "cash_edit"}, False),
    ],
)
def test_permission_matrix(endpoint: str, method: str, perms: set[str], expected: bool):
    assert authorize(endpoint, method, perms) is expected


def test_admin_only_and_readonly_helpers():
    for ep in ADMIN_ONLY:
        assert authorize(ep, "GET", {"cash_view", "cash_edit"}) is False
    for ep in EDIT_GET:
        sec = endpoint_section(ep)
        assert sec is not None
        assert authorize(ep, "GET", {f"{sec}_view"}) is False
    assert readonly_section("settlements.home", {"settlements_view"}) == "settlements"
    assert readonly_section("settlements.home", {"settlements_view", "settlements_edit"}) is None


def test_pack_unpack_and_staff_home():
    stored, err = pack_permissions({"perm_cash_view": "1", "perm_cash_edit": "1"})
    assert err == ""
    assert "cash_view" in stored and "no_mills" in stored
    perms, disabled = unpack_user_permissions(",".join(stored))
    assert perms == {"cash_view", "cash_edit"}
    assert disabled is False

    _, err = pack_permissions({"perm_cash_edit": "1"})
    assert err != ""

    sp, sdis = unpack_staff_permissions(None, has_row=False)
    assert "staff_custody" in sp and sdis is False
    assert staff_home_target({"staff_mills"}) == ("url", "/mills-analytics/")
    assert staff_home_target({"staff_custody"}) == ("endpoint", "allowances.home")
    assert validate_username("ahmed_01") is True
    assert validate_username("manager") is False
    assert validate_password_pair("StrongPass123", "StrongPass123") is True
    assert validate_password_pair("short", "short") is False
    assert [s["key"] for s in visible_sections({"cash_view", "mills_view"})] == ["cash", "mills"]
    assert len(nav_payload({"reserve_view"})) == 1
