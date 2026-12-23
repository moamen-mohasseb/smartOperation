"""Single registry of SMART sections and pure RBAC authorization policies.

Zero Flask / SQLite imports: safe to import from domain and unit tests directly.
"""
from __future__ import annotations

from typing import Iterable

SECTIONS = (
    {
        "key": "cash",
        "label": "الخزينة الرئيسية",
        "title": "الخزينة والمصروفات Petty Cash",
        "url": "/cash/",
        "prefixes": ("/cash",),
        "desc": "إدخال الوارد والمنصرف، تفاصيل المشتريات، الأرصدة وتقارير Excel.",
        "button": "فتح قسم الخزينة",
        "actions": (("cash_edit", "تعديل: إدخال الحركات والاستيراد وتسوية العهدة وضبط الأرصدة"),),
        "extra": (("cash_edit", "تسجيل حركة جديدة", "/cash/daily-entry"),),
    },
    {
        "key": "settlements",
        "label": "التسويات",
        "title": "التسويات السابقة والحالية",
        "url": "/cash/settlements/",
        "prefixes": ("/cash/settlements",),
        "desc": "عرض التسويات السابقة والفترة الجارية، والمصروفات والعهد وأرصدة الموظفين.",
        "button": "فتح التسويات",
        "actions": (("settlements_edit", "إدارة التسويات: إنشاء التسوية وضبط بداية الكشف وحذف نقاط التسوية"),),
        "extra": (),
    },
    {
        "key": "allowances",
        "label": "عهد الموظفين",
        "title": "عهد الموظفين",
        "url": "/advances/",
        "prefixes": ("/advances",),
        "desc": "تسليم عهد للموظفين ومراقبة الصرف والاعتماد والمرتجع.",
        "button": "فتح العهد",
        "actions": (("allowances_edit", "تعديل: تسليم العهد واعتماد المصروفات ورفضها وتسجيل المرتجع"),),
        "extra": (),
    },
    {
        "key": "requests",
        "label": "طلبات الموظفين",
        "title": "طلبات الموظفين",
        "url": "/staff-cash/manager",
        "prefixes": ("/staff-cash",),
        "desc": "طلبات العهدة وطلبات مراجعة المصروفات بانتظار الاعتماد.",
        "button": "فتح الطلبات",
        "actions": (("requests_edit", "تعديل: اعتماد الطلبات ورفضها"),),
        "extra": (),
    },
    {
        "key": "reserve",
        "label": "الخزينة المجنبة",
        "title": "الخزينة المجنبة",
        "url": "/reserve/",
        "prefixes": ("/reserve",),
        "desc": "رصيد افتتاحي وحركات مستقلة ومقارنة معلوماتية مع الرئيسية.",
        "button": "فتح المجنب",
        "actions": (("reserve_edit", "تعديل: إضافة حركات المجنب وضبط رصيده"),),
        "extra": (),
    },
    {
        "key": "evaluation",
        "label": "تقييم الموظفين",
        "title": "تقييم الموظفين",
        "url": "/evaluation-section",
        "prefixes": ("/evaluation", "/criteria", "/employees", "/goals", "/reports", "/legacy", "/settings"),
        "desc": "إدارة الموظفين، المعايير، الأوزان، التقييم الشهري والتقارير وKPI.",
        "button": "فتح قسم التقييمات",
        "actions": (("evaluation_edit", "تعديل: التقييمات والمعايير والموظفون والأهداف والإعدادات"),),
        "extra": (),
    },
    {
        "key": "mills",
        "label": "تحليل المطاحن",
        "title": "تحليل المطاحن",
        "url": "/mills-analytics/",
        "prefixes": ("/mills-analytics",),
        "desc": "لوحة المطاحن والحركات والمطابقة والتقارير السابقة.",
        "button": "فتح برنامج المطاحن",
        "actions": (
            ("mills_add", "إضافة بيانات (استيراد الحركات وتعريف المطاحن، إضافة مطحن يدويًا، مطابقة Excel)"),
            ("mills_delete", "حذف سجلات الاستيراد وحذف العمليات بكود محدد أو بادئة كود"),
            ("mills_settings", "تغيير حساسية اكتشاف التكرار"),
        ),
        "extra": (),
    },
    {
        "key": "merchants",
        "label": "التجار والعمليات",
        "title": "التجار والعمليات",
        "url": "/merchant-system/",
        "prefixes": ("/merchant-system",),
        "desc": "تسجيل التجار (CICO وقبول البطاقات PSP)، رفع الطلبات والردود والعمليات، والاستعلام والتقارير.",
        "button": "فتح نظام التجار",
        "actions": (
            ("merchants_add", "رفع الملفات وإضافة الردود ورفض الطلبات"),
            ("merchants_edit", "تعديل بيانات التاجر الأساسية والتفصيلية (الاسم، المحافظة، الرقم القومي، الحساب البنكي، ...)"),
            ("merchants_delete", "حذف المفاتيح وحذف ملفات العمليات بكل عملياتها"),
        ),
        "extra": (),
    },
)

VIEW_LABEL = "تشغيل القسم (الوصول والعرض)"
PERM_GROUPS = tuple((s["label"], ((s["key"] + "_view", VIEW_LABEL),) + tuple(s["actions"])) for s in SECTIONS)
PERM_KEYS = tuple(k for _, items in PERM_GROUPS for k, _ in items)
SECTION_KEYS = tuple(s["key"] for s in SECTIONS)


def perm_section(key: str) -> str:
    return key.split("_", 1)[0]


def visible_sections(perms: Iterable[str]) -> list[dict]:
    perm_set = set(perms or ())
    return [s for s in SECTIONS if s["key"] + "_view" in perm_set]


def nav_payload(perms: Iterable[str]) -> list[dict[str, str]]:
    return [{"key": s["key"], "label": s["label"], "url": s["url"]} for s in visible_sections(perms)]


EVAL_ENDPOINTS = {
    "evaluation_home",
    "evaluation",
    "dashboard",
    "employees",
    "edit_employee",
    "criteria",
    "reports",
    "legacy_report",
    "goals",
    "settings",
    "export_csv",
}
EDIT_GET = {
    "cash.edit_page",
    "cash.daily_entry",
    "cash.import_page",
    "cash.category_page",
    "settlements.mark",
    "settlements.mark_confirm",
    "allowances.give",
    "allowances.return_cash",
    "allowances.review",
    "edit_employee",
}
ADMIN_ONLY = {"manage_users", "server_settings", "download_backup", "cash.backup"}
ALWAYS = {"change_password", "main_sections"}


def endpoint_section(ep: str | None) -> str | None:
    if not ep:
        return None
    if ep.startswith("settlements."):
        return "settlements"
    if ep.startswith("cash."):
        return "cash"
    if ep.startswith("allowances."):
        return "allowances"
    if ep.startswith("reserve."):
        return "reserve"
    if ep in ("staff_requests.manager", "staff_requests.decide", "staff_requests.review_action", "staff_requests.review_log"):
        return "requests"
    if ep == "mobile.treasury":
        return "cash"
    if ep == "mobile.mills":
        return "mills"
    if ep == "mobile.ops":
        return "merchants"
    if ep in EVAL_ENDPOINTS:
        return "evaluation"
    return None


def authorize(ep: str | None, method: str, perms: Iterable[str]) -> bool:
    """True when an account holding `perms` may call endpoint `ep` with `method`."""
    perm_set = set(perms or ())
    sec = endpoint_section(ep)
    if not sec or ep in ADMIN_ONLY or sec + "_view" not in perm_set:
        return False
    if method not in ("GET", "HEAD") or ep in EDIT_GET:
        return sec + "_edit" in perm_set
    return True


EDITABLE = {"cash", "settlements", "allowances", "requests", "reserve", "evaluation"}


def readonly_section(ep: str | None, perms: Iterable[str]) -> str | None:
    """Section key when the account may open this page read-only (no *_edit permission)."""
    perm_set = set(perms or ())
    sec = endpoint_section(ep)
    return sec if sec in EDITABLE and sec + "_view" in perm_set and sec + "_edit" not in perm_set else None


STAFF_GROUP = (
    "الموظفون (حساب مشترك)",
    (
        ("staff_custody", "عهدتي: إجمالي العهد وإضافة مصروف وتفاصيل العهدة"),
        ("staff_requests", "طلب عهدة وطلباتي ومراجعة المصروفات"),
        ("staff_treasury", "الخزينة والمصروفات والتسويات (عرض فقط)"),
        ("staff_mills", "لوحة تحكم مطاحن الأقصر (قراءة فقط)"),
    ),
)
STAFF_KEYS = tuple(k for k, _ in STAFF_GROUP[1])
STAFF_ENDPOINTS = {
    "allowances.home": "staff_custody",
    "allowances.select": "staff_custody",
    "allowances.detail": "staff_custody",
    "allowances.export": "staff_custody",
    "allowances.add_expense": "staff_custody",
    "staff_requests.my_requests": "staff_requests",
    "staff_requests.request_advance": "staff_requests",
    "staff_requests.request_review": "staff_requests",
    "staff_requests.home": "staff_treasury",
    "mobile.mills": "staff_mills",
    "settlements.home": "staff_treasury",
    "settlements.period": "staff_treasury",
    "settlements.detail": "staff_treasury",
    "settlements.current": "staff_treasury",
    "settlements.export": "staff_treasury",
    "settlements.current_export": "staff_treasury",
}

STAFF_EXTRA_SECTIONS = ("cash", "reserve", "evaluation", "merchants")
STAFF_EXTRA_GROUPS = tuple(g for g, s in zip(PERM_GROUPS, SECTIONS) if s["key"] in STAFF_EXTRA_SECTIONS)
STAFF_EXTRA_KEYS = tuple(k for _, items in STAFF_EXTRA_GROUPS for k, _ in items)
