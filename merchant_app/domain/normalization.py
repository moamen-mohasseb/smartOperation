import datetime as dt
import re

AR_MAP = str.maketrans({"ى": "ي", "ة": "ه", "أ": "ا", "إ": "ا", "آ": "ا", "ؤ": "و", "ئ": "ي"})

_GOVS = [
    ("القاهرة", ["cairo"]),
    ("الجيزة", ["giza"]),
    ("الإسكندرية", ["alexandria", "alex", "اسكندريه"]),
    ("القليوبية", ["qalyubia", "qaloubia", "qalubia", "kalyubia", "qalioubia", "qlayobia", "qalyoubia", "qalyobia"]),
    ("الشرقية", ["sharqia", "sharkia", "sharkiya", "sharqiya", "alsharqia", "elsharqia", "sharkeya"]),
    ("الدقهلية", ["dakahlia", "daqahlia", "dakahliya", "daqahliya", "daqhlia", "dakahlya"]),
    ("الغربية", ["gharbia", "gharbiya"]),
    ("المنوفية", ["menofia", "monufia", "menoufia", "minufiyah"]),
    ("البحيرة", ["beheira", "behera", "buhaira", "bohaira", "elbehira", "behira"]),
    ("كفر الشيخ", ["kafr el sheikh", "kafr elsheikh", "kafrelsheikh", "kafr alsheikh", "kfr elsheikh", "kfr el sheikh", "kafr elshikh"]),
    ("دمياط", ["damietta", "dumyat", "domyat", "damyat"]),
    ("بورسعيد", ["port said", "portsaid"]),
    ("الإسماعيلية", ["ismailia", "ismaileya", "ismailiya"]),
    ("السويس", ["suez"]),
    ("شمال سيناء", ["north sinai"]),
    ("جنوب سيناء", ["south sinai"]),
    ("الفيوم", ["fayoum", "faiyum", "fayyum"]),
    ("بني سويف", ["beni suef", "bani suef", "benisuef", "bani swief", "beni swif"]),
    ("المنيا", ["minya", "menia"]),
    ("أسيوط", ["assiut", "asyut", "assuit"]),
    ("سوهاج", ["sohag", "suhag"]),
    ("قنا", ["qena", "qina", "kena"]),
    ("الأقصر", ["luxor"]),
    ("أسوان", ["aswan"]),
    ("البحر الأحمر", ["red sea"]),
    ("الوادي الجديد", ["new valley", "wadi el gedid"]),
    ("مطروح", ["matrouh", "matruh", "marsa matrouh", "marsa matroh", "matroh"]),
]


def nh(h) -> str:
    t = re.sub(r"\s+", " ", str(h or "")).strip().lower().translate(AR_MAP)
    return re.sub(r"\s*/\s*", "/", t)


def s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, (dt.datetime, dt.date)):
        return v.strftime("%Y-%m-%d")
    return re.sub(r"\s+", " ", str(v)).strip()


def digits(v) -> str:
    return re.sub(r"\D", "", s(v))


def nz(v) -> str:
    val = s(v)
    return "" if val in ("0", "0.0", "nan", "None") else val


def to_date(v) -> str:
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, dt.date):
        return v.isoformat()
    t = s(v).replace(" ", "")
    m = re.match(r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})$", t)
    if m:
        try:
            return dt.date(int(m[3]), int(m[2]), int(m[1])).isoformat()
        except ValueError:
            pass
    if re.match(r"^\d{4}-\d{2}-\d{2}", t):
        return t[:10]
    return s(v)


def to_amount(v) -> float:
    if v is None or isinstance(v, bool):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    txt = str(v).strip()
    if not txt:
        return 0.0
    cleaned = re.sub(r"[^\d.,\-+]", "", txt)
    if not cleaned:
        return 0.0
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[-1]) == 2:
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _gkey(v) -> str:
    t = s(v).lower().translate(AR_MAP)
    t = t.replace("محافظه", "")
    t = re.sub(r"\b(el|al)[\s\-]+", "", t)
    t = re.sub(r"^ال", "", t.strip())
    return re.sub(r"[\W_]+", "", t)


_GOV_MAP = {}
for _ar, _vs in _GOVS:
    for _x in [_ar] + _vs:
        _GOV_MAP[_gkey(_x)] = _ar


def gov_norm(v) -> str:
    val = s(v)
    if not val:
        return ""
    return _GOV_MAP.get(_gkey(val), val)


def name_key(v) -> str:
    return re.sub(r"[\W_]+", "", s(v).lower().translate(AR_MAP))


def now_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def key_type_of(tid: str, default: str) -> str:
    t = (tid or "").upper()
    if t.startswith("SM"):
        return "PSP"
    if t.startswith("H"):
        return "CICO"
    return default


def status_ar(m, nkeys: int) -> str:
    return "تم رفض الطلب" if m["rejected"] else ("تم الرد" if nkeys else "بانتظار الرد")
