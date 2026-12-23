# -*- coding: utf-8 -*-
"""
نظام تسجيل التجار  CICO (مفتاح يبدأ بـ H)  و  PSP / قبول البطاقات (مفتاح يبدأ بـ SM)
ملفات 1* = طلبات | ملفات 2* = ردود | ملفات 3* = عمليات
"""
import hmac
import secrets
import os, re, io, json, sqlite3, datetime as dt
from collections import defaultdict
from urllib.parse import urlencode
from flask import (Flask, request, render_template, redirect, url_for,
                   flash, send_file, g, abort, session)
import openpyxl

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)                      # SMART folder (beside unified_server.py)
DB_PATH = os.environ.get("MILLS_DB") or os.path.join(ROOT, "smart.db")   # one shared SMART database
UPLOAD_DIR = os.path.join(ROOT, "merchant_uploads")
LEGACY_DB = os.path.join(ROOT, "merchant_import", "merchant.db")
os.makedirs(UPLOAD_DIR, exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "merchant-filters-local")   # replaced by unified_server
app.config.update(MAX_CONTENT_LENGTH=300 * 1024 * 1024, SESSION_COOKIE_NAME="merchant_filters",
                  SESSION_COOKIE_PATH="/merchant-system", SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax")
PAGE_SIZE = 100

# ----------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS mch_batches(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, filename TEXT, uploaded_at TEXT,
  rows_total INTEGER DEFAULT 0, rows_new INTEGER DEFAULT 0, rows_updated INTEGER DEFAULT 0,
  rows_skipped INTEGER DEFAULT 0, details TEXT);
CREATE TABLE IF NOT EXISTS mch_merchants(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  governorate TEXT, name_ar TEXT, name_en TEXT, manager TEXT, activity TEXT, service TEXT,
  replacement_code TEXT, machine_code TEXT, address TEXT, machine_type TEXT, machine_serial TEXT,
  phone TEXT, commercial_reg TEXT, tax_card TEXT, license TEXT, national_id TEXT, email TEXT,
  iban TEXT, bank TEXT, contract_date TEXT, guarantor_code TEXT, mid_card TEXT,
  contract_status TEXT, notes TEXT, mcc TEXT, rate TEXT,
  rejected INTEGER DEFAULT 0, reject_reason TEXT, rejected_at TEXT,
  has_request INTEGER DEFAULT 0, has_response INTEGER DEFAULT 0,
  request_batch_id INTEGER, response_batch_id INTEGER,
  raw_request TEXT, raw_response TEXT, created_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS mch_ix_m_nid ON mch_merchants(national_id);
CREATE TABLE IF NOT EXISTS mch_merchant_keys(
  id INTEGER PRIMARY KEY AUTOINCREMENT, merchant_id INTEGER, key_type TEXT,
  tid TEXT, mid TEXT, batch_id INTEGER, created_at TEXT);
CREATE INDEX IF NOT EXISTS mch_ix_k_m ON mch_merchant_keys(merchant_id);
CREATE INDEX IF NOT EXISTS mch_ix_k_tid ON mch_merchant_keys(tid);
CREATE TABLE IF NOT EXISTS mch_transactions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, op_type TEXT, service_type TEXT,
  mask_pan TEXT, msgtype TEXT, acceptor_name TEXT, amount REAL, refnum TEXT, respcode TEXT,
  trandate TEXT, entityid TEXT, termid TEXT, local_time TEXT, local_date TEXT, address1 TEXT,
  merchant_id INTEGER, gov TEXT,
  UNIQUE(refnum, termid, local_date, amount));
CREATE INDEX IF NOT EXISTS mch_ix_t_m ON mch_transactions(merchant_id);
CREATE INDEX IF NOT EXISTS mch_ix_t_term ON mch_transactions(termid);
CREATE INDEX IF NOT EXISTS mch_ix_t_ent ON mch_transactions(entityid);
CREATE INDEX IF NOT EXISTS mch_ix_t_date ON mch_transactions(local_date);
CREATE INDEX IF NOT EXISTS mch_ix_t_type ON mch_transactions(op_type);
CREATE TABLE IF NOT EXISTS mch_edit_log(id INTEGER PRIMARY KEY AUTOINCREMENT, merchant_id INTEGER, field TEXT, old_value TEXT, new_value TEXT, changed_by TEXT, changed_at TEXT);
CREATE INDEX IF NOT EXISTS mch_ix_edit_m ON mch_edit_log(merchant_id);
"""

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=30)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db is not None:
        db.close()

def init_db():
    c = sqlite3.connect(DB_PATH, timeout=60)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    c.commit(); c.close()
    import_legacy()

LEGACY_TABLES = (("batches", "mch_batches"), ("merchants", "mch_merchants"),
                 ("merchant_keys", "mch_merchant_keys"), ("transactions", "mch_transactions"))

def import_legacy():
    """One-time merge of the old stand-alone merchant.db into the SMART database.
    Runs only when merchant_import/merchant.db exists and the merchant tables are still empty;
    ids are kept so merchant/keys/transactions links stay valid. The file is renamed afterwards."""
    if not os.path.isfile(LEGACY_DB): return
    c = sqlite3.connect(DB_PATH, timeout=60)
    done = False
    try:
        if any(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for _, t in LEGACY_TABLES): return
        c.execute("ATTACH DATABASE ? AS old", (LEGACY_DB,))
        for old_t, new_t in LEGACY_TABLES:
            old_cols = [r[1] for r in c.execute(f"PRAGMA old.table_info({old_t})")]
            new_cols = [r[1] for r in c.execute(f"PRAGMA main.table_info({new_t})")]
            cols = ",".join(x for x in old_cols if x in new_cols)
            if cols: c.execute(f"INSERT OR IGNORE INTO main.{new_t}({cols}) SELECT {cols} FROM old.{old_t}")
        c.commit(); c.execute("DETACH DATABASE old"); done = True
    except Exception as e:
        c.rollback(); print("merchant import failed:", type(e).__name__, e, flush=True)
    finally:
        c.close()
    if done:
        try: os.replace(LEGACY_DB, LEGACY_DB + ".imported")
        except OSError: pass

# ----------------------------------------------------------------- helpers
AR_MAP = str.maketrans({"ى": "ي", "ة": "ه", "أ": "ا", "إ": "ا", "آ": "ا", "ؤ": "و", "ئ": "ي"})

def nh(h):
    t = re.sub(r"\s+", " ", str(h or "")).strip().lower().translate(AR_MAP)
    return re.sub(r"\s*/\s*", "/", t)

def s(v):
    if v is None: return ""
    if isinstance(v, float) and v.is_integer(): v = int(v)
    if isinstance(v, (dt.datetime, dt.date)): return v.strftime("%Y-%m-%d")
    return re.sub(r"\s+", " ", str(v)).strip()

def digits(v): return re.sub(r"\D", "", s(v))

def nz(v):
    v = s(v)
    return "" if v in ("0", "0.0", "nan", "None") else v

def to_date(v):
    if isinstance(v, dt.datetime): return v.strftime("%Y-%m-%d")
    if isinstance(v, dt.date): return v.isoformat()
    t = s(v).replace(" ", "")
    m = re.match(r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})$", t)
    if m:
        try: return dt.date(int(m[3]), int(m[2]), int(m[1])).isoformat()
        except ValueError: pass
    if re.match(r"^\d{4}-\d{2}-\d{2}", t): return t[:10]
    return s(v)


_GOVS = [("القاهرة", ["cairo"]), ("الجيزة", ["giza"]), ("الإسكندرية", ["alexandria", "alex", "اسكندريه"]),
 ("القليوبية", ["qalyubia", "qaloubia", "qalubia", "kalyubia", "qalioubia", "qlayobia", "qalyoubia", "qalyobia"]),
 ("الشرقية", ["sharqia", "sharkia", "sharkiya", "sharqiya", "alsharqia", "elsharqia", "sharkeya"]), ("الدقهلية", ["dakahlia", "daqahlia", "dakahliya", "daqahliya", "daqhlia", "dakahlya"]),
 ("الغربية", ["gharbia", "gharbiya"]), ("المنوفية", ["menofia", "monufia", "menoufia", "minufiyah"]),
 ("البحيرة", ["beheira", "behera", "buhaira", "bohaira", "elbehira", "behira"]), ("كفر الشيخ", ["kafr el sheikh", "kafr elsheikh", "kafrelsheikh", "kafr alsheikh", "kfr elsheikh", "kfr el sheikh", "kafr elshikh"]),
 ("دمياط", ["damietta", "dumyat", "domyat", "damyat"]), ("بورسعيد", ["port said", "portsaid"]), ("الإسماعيلية", ["ismailia", "ismaileya", "ismailiya"]),
 ("السويس", ["suez"]), ("شمال سيناء", ["north sinai"]), ("جنوب سيناء", ["south sinai"]),
 ("الفيوم", ["fayoum", "faiyum", "fayyum"]), ("بني سويف", ["beni suef", "bani suef", "benisuef", "bani swief", "beni swif", "bani suef"]),
 ("المنيا", ["minya", "menia", "minia"]), ("أسيوط", ["assiut", "asyut", "assuit"]), ("سوهاج", ["sohag", "suhag"]),
 ("قنا", ["qena", "qina", "kena"]), ("الأقصر", ["luxor"]), ("أسوان", ["aswan"]), ("البحر الأحمر", ["red sea"]),
 ("الوادي الجديد", ["new valley", "wadi el gedid"]), ("مطروح", ["matrouh", "matruh", "marsa matrouh", "marsa matroh", "matroh"])]

def _gkey(v):
    t = s(v).lower().translate(AR_MAP)
    t = t.replace("محافظه", "")
    t = re.sub(r"\b(el|al)[\s\-]+", "", t)
    t = re.sub(r"^ال", "", t.strip())
    return re.sub(r"[\W_]+", "", t)

_GOV_MAP = {}
for _ar, _vs in _GOVS:
    for _x in [_ar] + _vs: _GOV_MAP[_gkey(_x)] = _ar

def gov_norm(v):
    v = s(v)
    if not v: return ""
    return _GOV_MAP.get(_gkey(v), v)

def name_key(v): return re.sub(r"[\W_]+", "", s(v).lower().translate(AR_MAP))

def now(): return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

# canonical field -> header synonyms
SYN = {
 "governorate": ["المحافظة"],
 "name_ar": ["اسم التاجر/القانونى", "اسم العميل", "اسم التاجر"],
 "name_en": ["اسم التاجر/القانونى انجليزى", "merchant name"],
 "alt_name": ["damen entity name"],
 "manager": ["اسم المسئول"],
 "activity": ["نوع النشاط"],
 "service": ["الخدمة المقدمة", "نوع التعاقد"],
 "replacement_code": ["كود تاجر الاستبدال/كود المخبز/كود المحطة", "كود تاجر الاستبدال"],
 "machine_code": ["كود الماكينة"],
 "address": ["العنوان"],
 "machine_type": ["نوع الماكينة"],
 "machine_serial": ["مسلسل الماكينة", "serial number"],
 "phone": ["رقم الهاتف", "mobile no"],
 "commercial_reg": ["السجل التجاري"],
 "tax_card": ["البطاقة الضريبية"],
 "license": ["الرخصة"],
 "national_id": ["الرقم القومي", "national id"],
 "email": ["البريد الالكترونى"],
 "iban": ["رقم الحساب البنكي iban"],
 "bank": ["البنك"],
 "contract_date": ["تاريخ التعاقد"],
 "guarantor_code": ["كود ضامن"],
 "mid_card": ["merchant id قبول بطاقات"],
 "contract_status": ["الموقف الحالى للتعاقد"],
 "notes": ["ملاحظات"],
 "mcc": ["mcc"],
 "rate": ["نسبه", "نسبة"],
 "tid_cash": ["tid cash", "damen tid"],
 "mid_cash": ["mid cash", "smart mid"],
 "tid_sale": ["tid sale", "acceptance tid"],
 "mid_sale": ["mid sale", "bm mid"],
}
LOOKUP = {nh(x): c for c, xs in SYN.items() for x in xs}
TX_COLS = ["service_type", "mask_pan", "msgtype", "acceptorname",
           "amount", "total_amount", "fees", "net_amount", "refnum",
           "respcode", "trandate", "entityid", "termid", "local_time", "local_date", "address1"]

MERCH_FIELDS = ["governorate", "name_ar", "name_en", "manager", "activity", "service",
                "replacement_code", "machine_code", "address", "machine_type", "machine_serial",
                "phone", "commercial_reg", "tax_card", "license", "national_id", "email", "iban",
                "bank", "contract_date", "guarantor_code", "mid_card", "contract_status",
                "notes", "mcc", "rate"]

def analyse_sheet(ws):
    """يرجع (rows, header_row_index, mapping, headers, tx_hits, key_hits) أو None"""
    rows = list(ws.iter_rows(values_only=True))
    best = None
    for i in range(min(15, len(rows))):
        hs = [nh(c) for c in rows[i]]
        hits = sum(1 for h in hs if h in LOOKUP)
        txh = sum(1 for h in hs if h in TX_COLS)
        score = max(hits, txh)
        if best is None or score > best[0]:
            best = (score, i, hits, txh)
    if not best or best[0] < 4: return None
    _, i, hits, txh = best
    headers = [s(c) for c in rows[i]]
    mapping = {}
    if txh >= 6:
        for j, c in enumerate(rows[i]):
            h = nh(c)
            if h in TX_COLS and h not in mapping: mapping[h] = j
    else:
        for j, c in enumerate(rows[i]):
            h = nh(c)
            if h in LOOKUP and LOOKUP[h] not in mapping: mapping[LOOKUP[h]] = j
    return rows, i, mapping, headers, txh, hits

def detect(filename, wb):
    """التصنيف حسب محتوى الملف (الأعمدة) وليس اسمه"""
    found = [a for a in (analyse_sheet(ws) for ws in wb.worksheets) if a]
    if not found: return None, None
    for a in found:
        if a[4] >= 6: return "transactions", a
    for a in found:
        if any(k in a[2] for k in ("tid_cash", "tid_sale", "mid_cash", "mid_sale")): return "response", a
    return "request", found[0]

def raw_row(headers, row):
    d = {}
    for j, h in enumerate(headers):
        if j >= len(row): break
        v = s(row[j])
        if v == "" or not h and not v: continue
        key = h or f"col{j+1}"
        if key in d: key = f"{key} ({j+1})"
        d[key] = v
    return d

def clean_fields(mp, row):
    f = {}
    for c, j in mp.items():
        v = row[j] if j < len(row) else None
        if c == "national_id":
            d = digits(v); f[c] = d if len(d) >= 8 and set(d) != {"0"} else ""
        elif c == "governorate": f[c] = gov_norm(v)
        elif c == "machine_serial": f[c] = nz(v).upper()
        elif c == "phone":
            d = digits(v)
            if len(d) == 10 and d.startswith("1"): d = "0" + d
            f[c] = "" if set(d) <= {"0"} else d
        elif c == "iban": f[c] = s(v).replace(" ", "").upper()
        elif c == "contract_date": f[c] = to_date(v)
        elif c in ("replacement_code", "machine_code", "commercial_reg", "tax_card", "license",
                   "mid_card", "guarantor_code"): f[c] = nz(v)
        elif c in ("tid_cash", "tid_sale"): f[c] = s(v).upper().replace(" ", "")
        elif c in ("mid_cash", "mid_sale"):
            d = digits(v); f[c] = "" if set(d) <= {"0"} else d
        else: f[c] = s(v)
    return f

# ------------------------------------------------------- merchant matching
class MIndex:
    def __init__(self, conn):
        self.rows = {}
        self.by = {k: defaultdict(set) for k in ("nid", "serial", "guar", "name")}
        for r in conn.execute("SELECT id,national_id,machine_serial,guarantor_code,name_ar,name_en FROM mch_merchants"):
            self.add(r["id"], r["national_id"], r["machine_serial"], r["guarantor_code"], r["name_ar"], r["name_en"])

    def add(self, id_, nid, serial, guar, name_ar, name_en):
        names = {n for n in (name_key(name_ar), name_key(name_en)) if n}
        self.rows[id_] = dict(nid=nid or "", serial=serial or "", guar=guar or "", names=names)
        if nid: self.by["nid"][nid].add(id_)
        if serial: self.by["serial"][serial].add(id_)
        if guar: self.by["guar"][guar].add(id_)
        for n in names: self.by["name"][n].add(id_)

    def find(self, nid, serial, guar, name_ar, name_en):
        names = {n for n in (name_key(name_ar), name_key(name_en)) if n}
        cands = set()
        if nid: cands |= self.by["nid"].get(nid, set())
        if serial: cands |= self.by["serial"].get(serial, set())
        if guar: cands |= self.by["guar"].get(guar, set())
        for n in names: cands |= self.by["name"].get(n, set())
        best, best_s = None, 0
        for cid in cands:
            m = self.rows[cid]; sc = 0
            if serial and m["serial"]:
                if serial != m["serial"]: continue          # ماكينتان مختلفتان = تاجران مختلفان
                sc += 3
            if nid and m["nid"] == nid: sc += 3
            if names & m["names"]: sc += 2
            if guar and m["guar"] == guar: sc += 2
            if sc > best_s or (sc == best_s and best is not None and cid < best):
                best, best_s = cid, sc
        return best if best_s >= 3 else None

def save_merchant(conn, idx, f, kind, batch_id, raw):
    """kind = request | response ; يرجع (merchant_id, status) status: new / updated / linked"""
    mid = idx.find(f.get("national_id", ""), f.get("machine_serial", ""), f.get("guarantor_code", ""),
                   f.get("name_ar", ""), f.get("name_en", ""))
    ts = now()
    vals = {k: f.get(k, "") for k in MERCH_FIELDS}
    if not vals["name_en"] and f.get("alt_name"):
        vals["name_en"] = re.sub(r"^CICO\s+", "", f["alt_name"], flags=re.I)
    rawj = json.dumps(raw, ensure_ascii=False)
    if mid is None:
        cols = MERCH_FIELDS + ["has_request", "has_response", "request_batch_id", "response_batch_id",
                               "raw_request", "raw_response", "created_at", "updated_at"]
        data = [vals[k] for k in MERCH_FIELDS] + [
            1 if kind == "request" else 0, 1 if kind == "response" else 0,
            batch_id if kind == "request" else None, batch_id if kind == "response" else None,
            rawj if kind == "request" else None, rawj if kind == "response" else None, ts, ts]
        cur = conn.execute(f"INSERT INTO mch_merchants({','.join(cols)}) VALUES({','.join('?'*len(cols))})", data)
        mid = cur.lastrowid
        status = "new"
    else:
        old = conn.execute("SELECT * FROM mch_merchants WHERE id=?", (mid,)).fetchone()
        sets, data = [], []
        for k in MERCH_FIELDS:
            nv = vals[k]
            if not nv: continue
            if kind == "request" or not old[k]:
                sets.append(f"{k}=?"); data.append(nv)
        if kind == "request":
            sets += ["has_request=1", "request_batch_id=?", "raw_request=?"]; data += [batch_id, rawj]
        else:
            sets += ["has_response=1", "rejected=0", "response_batch_id=?", "raw_response=?"]; data += [batch_id, rawj]
        sets.append("updated_at=?"); data.append(ts); data.append(mid)
        conn.execute(f"UPDATE mch_merchants SET {','.join(sets)} WHERE id=?", data)
        if kind == "response": status = "linked" if old["has_request"] else "updated"
        else: status = "updated"
    r = conn.execute("SELECT national_id,machine_serial,guarantor_code,name_ar,name_en FROM mch_merchants WHERE id=?", (mid,)).fetchone()
    idx.add(mid, r["national_id"], r["machine_serial"], r["guarantor_code"], r["name_ar"], r["name_en"])
    return mid, status

def upsert_key(conn, merchant_id, ktype, tid, mid, batch_id):
    tid, mid = tid or None, mid or None
    if not tid and not mid: return 0
    if tid:
        row = conn.execute("SELECT id FROM mch_merchant_keys WHERE key_type=? AND tid=?", (ktype, tid)).fetchone()
        if row:
            conn.execute("UPDATE mch_merchant_keys SET merchant_id=?, mid=COALESCE(?,mid), batch_id=? WHERE id=?",
                         (merchant_id, mid, batch_id, row["id"])); return 0
        if mid:
            row = conn.execute("SELECT id FROM mch_merchant_keys WHERE key_type=? AND mid=? AND merchant_id=? AND tid IS NULL",
                               (ktype, mid, merchant_id)).fetchone()
            if row:
                conn.execute("UPDATE mch_merchant_keys SET tid=?, batch_id=? WHERE id=?", (tid, batch_id, row["id"])); return 0
    else:
        if conn.execute("SELECT 1 FROM mch_merchant_keys WHERE key_type=? AND mid=? AND merchant_id=?",
                        (ktype, mid, merchant_id)).fetchone(): return 0
    conn.execute("INSERT INTO mch_merchant_keys(merchant_id,key_type,tid,mid,batch_id,created_at) VALUES(?,?,?,?,?,?)",
                 (merchant_id, ktype, tid, mid, batch_id, now()))
    return 1

def key_type_of(tid, default):
    t = (tid or "").upper()
    if t.startswith("SM"): return "PSP"
    if t.startswith("H"): return "CICO"
    return default

# ------------------------------------------------------------- processors
def new_batch(conn, kind, filename):
    cur = conn.execute("INSERT INTO mch_batches(kind,filename,uploaded_at) VALUES(?,?,?)", (kind, filename, now()))
    return cur.lastrowid

def finish_batch(conn, bid, **kw):
    sets = ",".join(f"{k}=?" for k in kw)
    conn.execute(f"UPDATE mch_batches SET {sets} WHERE id=?", list(kw.values()) + [bid])

def process_request(conn, filename, info):
    rows, hi, mp, headers, _, _ = info
    bid = new_batch(conn, "request", filename)
    idx = MIndex(conn)
    st = defaultdict(int)
    for row in rows[hi + 1:]:
        if not any(c not in (None, "") for c in row): continue
        f = clean_fields(mp, row)
        if not (f.get("name_ar") or f.get("name_en")):
            st["skipped"] += 1; continue
        st["total"] += 1
        _, status = save_merchant(conn, idx, f, "request", bid, raw_row(headers, row))
        st["new" if status == "new" else "updated"] += 1
    relink(conn)
    finish_batch(conn, bid, rows_total=st["total"], rows_new=st["new"], rows_updated=st["updated"], rows_skipped=st["skipped"])
    return dict(kind="request", filename=filename, total=st["total"], new=st["new"], updated=st["updated"],
                skipped=st["skipped"], extra="")

def process_response(conn, filename, info):
    rows, hi, mp, headers, _, _ = info
    bid = new_batch(conn, "response", filename)
    idx = MIndex(conn)
    st = defaultdict(int)
    for row in rows[hi + 1:]:
        if not any(c not in (None, "") for c in row): continue
        f = clean_fields(mp, row)
        pairs = []
        for t, m, d in (("tid_cash", "mid_cash", "CICO"), ("tid_sale", "mid_sale", "PSP")):
            tid, mid = f.get(t, ""), f.get(m, "")
            if tid or mid: pairs.append((key_type_of(tid, d), tid, mid))
        if not pairs:
            st["skipped"] += 1; continue
        st["total"] += 1
        mid_, status = save_merchant(conn, idx, f, "response", bid, raw_row(headers, row))
        st["linked" if status == "linked" else ("new" if status == "new" else "updated")] += 1
        for kt, tid, mid in pairs:
            st["keys"] += upsert_key(conn, mid_, kt, tid, mid, bid)
    relink(conn)
    finish_batch(conn, bid, rows_total=st["total"], rows_new=st["new"], rows_updated=st["updated"] + st["linked"],
                 rows_skipped=st["skipped"], details=f"linked={st['linked']}, keys={st['keys']}")
    return dict(kind="response", filename=filename, total=st["total"], new=st["new"],
                updated=st["updated"] + st["linked"], skipped=st["skipped"],
                extra=f"مربوط بطلب سابق: {st['linked']} | بدون طلب (أُنشئ كتاجر جديد): {st['new']} | مفاتيح مضافة: {st['keys']}")

def to_amount(v):
    from smart.domain.merchants.rules import parse_merchant_amount
    return parse_merchant_amount(v)

def _find_matching_tx(conn, refnum, termid, local_date, local_time):
    return conn.execute(
        "SELECT id, amount, local_time, entityid FROM mch_transactions "
        "WHERE termid=? AND local_date=? AND (refnum=? OR LTRIM(refnum,'0')=LTRIM(?,'0')) "
        "ORDER BY CASE WHEN local_time=? THEN 0 ELSE 1 END, CASE WHEN COALESCE(amount,0)=0 THEN 0 ELSE 1 END, id",
        (termid, local_date, refnum, refnum, local_time),
    ).fetchall()

def process_transactions(conn, filename, info):
    from smart.domain.merchants.rules import extract_merchant_amount, reconcile_zero_amount_match
    rows, hi, mp, headers, _, _ = info
    bid = new_batch(conn, "transactions", filename)
    inserted = updated = skipped = total = 0
    g_ = lambda row, c: row[mp[c]] if c in mp and mp[c] < len(row) else None
    for row in rows[hi + 1:]:
        if not any(c not in (None, "") for c in row): continue
        total += 1
        stype = s(g_(row, "service_type"))
        termid = s(g_(row, "termid")).upper()
        sl = stype.lower()
        if sl in ("cash in", "cash out"): op = "CICO"
        elif sl == "sale": op = "PSP"
        else: op = "CICO" if termid.startswith("H") else ("PSP" if termid.startswith("SM") else "OTHER")
        mask_pan = s(g_(row, "mask_pan"))
        msgtype = s(g_(row, "msgtype"))
        acceptor_name = s(g_(row, "acceptorname"))
        amount = extract_merchant_amount(g_, row)
        refnum = s(g_(row, "refnum"))
        respcode = s(g_(row, "respcode"))
        trandate = to_date(g_(row, "trandate"))
        entityid = s(g_(row, "entityid"))
        local_time = s(g_(row, "local_time"))
        local_date = to_date(g_(row, "local_date")) or trandate
        address1 = s(g_(row, "address1"))

        matches = _find_matching_tx(conn, refnum, termid, local_date, local_time)
        action, target_id, stale_zero_id = reconcile_zero_amount_match(matches, amount)

        if action == "dedupe_zero":
            conn.execute("DELETE FROM mch_transactions WHERE id=?", (stale_zero_id,))
            conn.execute(
                "UPDATE mch_transactions SET batch_id=?, entityid=COALESCE(NULLIF(?, ''), entityid), "
                "acceptor_name=COALESCE(NULLIF(?, ''), acceptor_name), "
                "service_type=COALESCE(NULLIF(?, ''), service_type) WHERE id=?",
                (bid, entityid, acceptor_name, stype, target_id),
            )
            updated += 1
            continue

        if action == "update_zero":
            try:
                conn.execute(
                    "UPDATE mch_transactions SET amount=?, batch_id=?, "
                    "entityid=COALESCE(NULLIF(?, ''), entityid), "
                    "acceptor_name=COALESCE(NULLIF(?, ''), acceptor_name), "
                    "service_type=COALESCE(NULLIF(?, ''), service_type) WHERE id=?",
                    (amount, bid, entityid, acceptor_name, stype, target_id),
                )
                updated += 1
            except sqlite3.IntegrityError:
                conn.execute("DELETE FROM mch_transactions WHERE id=?", (target_id,))
                skipped += 1
            continue

        if action == "skip_exact":
            conn.execute(
                "UPDATE mch_transactions SET entityid=COALESCE(NULLIF(?, ''), entityid), "
                "acceptor_name=COALESCE(NULLIF(?, ''), acceptor_name), "
                "service_type=COALESCE(NULLIF(?, ''), service_type) WHERE id=?",
                (entityid, acceptor_name, stype, target_id),
            )
            skipped += 1
            continue

        cur = conn.execute(
            """INSERT OR IGNORE INTO mch_transactions(batch_id,op_type,service_type,mask_pan,msgtype,
               acceptor_name,amount,refnum,respcode,trandate,entityid,termid,local_time,local_date,address1)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (bid, op, stype, mask_pan, msgtype, acceptor_name, amount, refnum, respcode,
             trandate, entityid, termid, local_time, local_date, address1),
        )
        if cur.rowcount == 1:
            inserted += 1
        else:
            skipped += 1

    relink(conn, only_unlinked=False)
    linked = conn.execute("SELECT COUNT(*) FROM mch_transactions WHERE batch_id=? AND merchant_id IS NOT NULL", (bid,)).fetchone()[0]
    finish_batch(conn, bid, rows_total=total, rows_new=inserted, rows_updated=updated, rows_skipped=skipped,
                 details=f"linked={linked}, updated_amount={updated}")
    return dict(kind="transactions", filename=filename, total=total, new=inserted, updated=updated,
                skipped=skipped,
                extra=f"مربوطة بتاجر: {linked} | غير مربوطة: {max(0, total - inserted - updated - skipped)} | تم تحديث المبلغ: {updated} | مكررة بدون تغيير: {skipped}")

def relink(conn, only_unlinked=False):
    by_tid, by_mid = {}, {}
    for k in conn.execute("SELECT merchant_id,key_type,tid,mid FROM mch_merchant_keys"):
        if k["tid"]: by_tid[k["tid"].upper()] = k["merchant_id"]
        if k["mid"]: by_mid[(k["key_type"], k["mid"])] = k["merchant_id"]
    mg = {r[0]: r[1] for r in conn.execute("SELECT id,governorate FROM mch_merchants")}
    cache = {}
    q = "SELECT id,termid,entityid,op_type,merchant_id,gov,address1 FROM mch_transactions"
    if only_unlinked: q += " WHERE merchant_id IS NULL"
    ups = []
    for r in conn.execute(q).fetchall():
        m = by_tid.get((r["termid"] or "").upper()) or by_mid.get((r["op_type"], r["entityid"]))
        a = r["address1"] or ""
        if a not in cache: cache[a] = gov_norm(a)
        g_ = (mg.get(m) if m else "") or cache[a]
        if m != r["merchant_id"] or g_ != (r["gov"] or ""): ups.append((m, g_, r["id"]))
    conn.executemany("UPDATE mch_transactions SET merchant_id=?, gov=? WHERE id=?", ups)

PROCESSORS = {"request": process_request, "response": process_response, "transactions": process_transactions}

def xlsx_response(sheets, filename):
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    wb = openpyxl.Workbook(); first = True
    for name, (headers, rows) in sheets.items():
        ws = wb.active if first else wb.create_sheet(); first = False
        ws.title = name[:31]; ws.sheet_view.rightToLeft = True
        ws.append(headers)
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="1D4ED8")
            c.alignment = Alignment(horizontal="center")
        for r in rows: ws.append(list(r))
        ws.freeze_panes = "A2"
        for i, col in enumerate(ws.columns, 1):
            ws.column_dimensions[get_column_letter(i)].width = min(45, max(len(str(c.value if c.value is not None else "")) for c in col[:300]) + 3)
    bio = io.BytesIO(); wb.save(bio); bio.seek(0)
    return send_file(bio, as_attachment=True, download_name=filename,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

def status_ar(m, nkeys):
    return "تم رفض الطلب" if m["rejected"] else ("تم الرد" if nkeys else "بانتظار الرد")

# ------------------------------------------------------------------ filters
@app.template_filter("num")
def f_num(v, d=0):
    try: v = float(v or 0)
    except (TypeError, ValueError): return v
    return f"{v:,.{d}f}"

@app.template_filter("money")
def f_money(v): return f_num(v, 2)

KIND_AR = {"request": "طلب", "response": "رد", "transactions": "عمليات"}
@app.template_filter("kind_ar")
def f_kind(v): return KIND_AR.get(v, v)

# ------------------------------------------------------------------- permissions
# role/perms are put in the WSGI environ only by the SMART middleware (never from client headers)
PERM_RULES = {"upload": "merchants_add", "add_response": "merchants_add",
              "reject_merchant": "merchants_add", "unreject_merchant": "merchants_add", "edit_merchant": "merchants_edit",
              "delete_key": "merchants_delete", "delete_batch": "merchants_delete"}

def can(perm):
    role = request.environ.get("smart.role")
    if role == "manager": return True
    return role in ("mills_manager", "staff") and perm in (request.environ.get("smart.perms") or "").split(",")

@app.before_request
def guard():
    if not can(PERM_RULES.get(request.endpoint, "merchants_view")):
        return ("ليست لديك صلاحية لهذا الإجراء", 403)

@app.context_processor
def inject_perms():
    perms = (request.environ.get("smart.perms") or "").split(",")
    role = request.environ.get("smart.role")
    return dict(can_add=can("merchants_add"), can_delete=can("merchants_delete"), can_edit=can("merchants_edit"),
                smart_role=role, smart_account=request.environ.get("smart.account", ""),
                smart_nav=json.loads(request.environ.get("smart.nav") or "[]"))

# ------------------------------------------------------------------- routes
@app.route("/upload", methods=["GET", "POST"])
def upload():
    results = []
    if request.method == "POST":
        files = [f for f in request.files.getlist("files") if f and f.filename]
        if not files: flash("لم يتم اختيار ملفات", "err")
        conn = get_db(); items = []
        for f in files:                                  # 1) حفظ + تصنيف إلكتروني حسب المحتوى
            name = os.path.basename(f.filename)
            path = os.path.join(UPLOAD_DIR, dt.datetime.now().strftime("%Y%m%d_%H%M%S_") + name)
            f.save(path)
            try:
                wb = openpyxl.load_workbook(path, data_only=True)
                kind, info = detect(name, wb)
                if not info: results.append(dict(error=True, filename=name, msg="تعذر التعرف على أعمدة الملف (لا طلب ولا رد ولا عمليات)"))
                else: items.append((name, kind, info))
            except Exception as e:
                results.append(dict(error=True, filename=name, msg=f"{type(e).__name__}: {e}"))
        order = {"request": 0, "response": 1, "transactions": 2}   # 2) طلبات ثم ردود ثم عمليات
        items.sort(key=lambda x: (order[x[1]], x[0]))
        for name, kind, info in items:
            try:
                res = PROCESSORS[kind](conn, name, info); conn.commit(); results.append(res)
            except Exception as e:
                conn.rollback(); results.append(dict(error=True, filename=name, msg=f"{type(e).__name__}: {e}"))
    return render_template("upload.html", results=results)

# ---- فلتر المحافظة العام (يطبق على كل الصفحات)
def cur_gov(): return session.get("gov", "")

@app.context_processor
def inject_gov():
    db = get_db()
    opts = [r[0] for r in db.execute("""SELECT g FROM (SELECT governorate g FROM mch_merchants UNION SELECT gov FROM mch_transactions)
                                         WHERE g IS NOT NULL AND g<>'' ORDER BY g""")]
    months = [r[0] for r in db.execute("""SELECT m FROM (SELECT substr(local_date,1,7) m FROM mch_transactions UNION
        SELECT substr(created_at,1,7) FROM mch_merchants UNION SELECT substr(uploaded_at,1,7) FROM mch_batches)
        WHERE m IS NOT NULL AND m<>'' ORDER BY m DESC""")]
    return dict(gov_options=opts, gov_current=cur_gov(), month_options=months, month_current=cur_month())

def safe_next(nxt):
    return request.script_root + (nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")

@app.route("/set-filters")
def set_filters():
    for key in ("gov", "month"):
        v = request.args.get(key, "")
        if v: session[key] = v
        else: session.pop(key, None)
    nxt = request.args.get("next", "/")
    return redirect(safe_next(nxt))

@app.route("/set-gov")
def set_gov():
    g_ = request.args.get("gov", "")
    if g_: session["gov"] = g_
    else: session.pop("gov", None)
    nxt = request.args.get("next", "/")
    return redirect(safe_next(nxt))

def cur_month(): return session.get("month", "")

def month_range(m): return (m + "-01", m + "-31") if m else ("", "")

def period():
    """الفترة الفعلية: التواريخ المكتوبة صراحة، وإلا حدود الشهر المختار"""
    m1, m2 = month_range(cur_month())
    return request.args.get("from", "") or m1, request.args.get("to", "") or m2

def pwhere(alias="t", extra=None):
    d1, d2 = period(); w, a = [], []
    if d1: w.append(f"{alias}.local_date>=?"); a.append(d1)
    if d2: w.append(f"{alias}.local_date<=?"); a.append(d2)
    if cur_gov(): w.append(f"{alias}.gov=?"); a.append(cur_gov())
    if extra: w += extra
    return (" WHERE " + " AND ".join(w)) if w else "", a

@app.route("/")
def dashboard():
    db = get_db(); d1, d2 = period()
    q1 = lambda sql, a=(): db.execute(sql, a).fetchone()[0]
    k = {}
    gv = cur_gov(); mon = cur_month(); mgw = ""; mga = []
    if gv: mgw += " AND governorate=?"; mga.append(gv)
    if mon: mgw += " AND substr(created_at,1,7)=?"; mga.append(mon)
    sub = "(SELECT id FROM mch_merchants WHERE 1=1" + mgw + ")"
    k["merchants"] = q1("SELECT COUNT(*) FROM mch_merchants WHERE 1=1" + mgw, mga)
    k["requested"] = q1("SELECT COUNT(*) FROM mch_merchants WHERE has_request=1" + mgw, mga)
    k["responded"] = q1(f"SELECT COUNT(DISTINCT merchant_id) FROM mch_merchant_keys WHERE merchant_id IN {sub}", mga)
    k["resp_cico"] = q1(f"SELECT COUNT(DISTINCT merchant_id) FROM mch_merchant_keys WHERE key_type='CICO' AND merchant_id IN {sub}", mga)
    k["resp_psp"] = q1(f"SELECT COUNT(DISTINCT merchant_id) FROM mch_merchant_keys WHERE key_type='PSP' AND merchant_id IN {sub}", mga)
    k["pending"] = q1("SELECT COUNT(*) FROM mch_merchants WHERE has_request=1 AND rejected=0 AND id NOT IN (SELECT merchant_id FROM mch_merchant_keys)" + mgw, mga)
    k["rejected"] = q1("SELECT COUNT(*) FROM mch_merchants WHERE rejected=1" + mgw, mga)
    k["noreq"] = q1("SELECT COUNT(*) FROM mch_merchants WHERE has_request=0" + mgw, mga)
    w, a = pwhere("t")
    k["tx"] = q1(f"SELECT COUNT(*) FROM mch_transactions t{w}", a)
    k["amount"] = q1(f"SELECT COALESCE(SUM(amount),0) FROM mch_transactions t{w}", a)
    w2, a2 = pwhere("t", ["t.merchant_id IS NOT NULL"])
    k["active"] = q1(f"SELECT COUNT(DISTINCT merchant_id) FROM mch_transactions t{w2}", a2)
    act = {r[0]: r[1] for r in db.execute(f"SELECT op_type,COUNT(DISTINCT merchant_id) FROM mch_transactions t{w2} GROUP BY op_type", a2)}
    k["active_cico"], k["active_psp"] = act.get("CICO", 0), act.get("PSP", 0)
    w3, a3 = pwhere("t", ["t.merchant_id IS NULL"])
    k["unl_tx"] = q1(f"SELECT COUNT(*) FROM mch_transactions t{w3}", a3)
    k["unl_terms"] = q1(f"SELECT COUNT(DISTINCT termid) FROM mch_transactions t{w3}", a3)
    bytype = db.execute(f"""SELECT op_type, service_type, COUNT(*) c, COALESCE(SUM(amount),0) s,
        COALESCE(AVG(amount),0) av, COUNT(DISTINCT merchant_id) merchants, COUNT(DISTINCT termid) terms
        FROM mch_transactions t{w} GROUP BY op_type, service_type ORDER BY op_type, service_type""", a).fetchall()
    daily = db.execute(f"""SELECT local_date d, COUNT(*) c, COALESCE(SUM(amount),0) s,
        SUM(CASE WHEN op_type='CICO' THEN 1 ELSE 0 END) cico, SUM(CASE WHEN op_type='PSP' THEN 1 ELSE 0 END) psp
        FROM mch_transactions t{w} GROUP BY local_date ORDER BY local_date DESC LIMIT 31""", a).fetchall()
    mx = max([r["c"] for r in daily] or [1])
    top = db.execute(f"""SELECT m.id,m.name_ar,m.name_en,m.governorate,m.phone, COUNT(*) c, SUM(t.amount) s,
        GROUP_CONCAT(DISTINCT t.op_type) types FROM mch_transactions t JOIN mch_merchants m ON m.id=t.merchant_id
        {w2.replace('WHERE','WHERE')} GROUP BY m.id ORDER BY c DESC LIMIT 15""", a2).fetchall()
    govs = db.execute(f"""SELECT COALESCE(NULLIF(m.governorate,''),'غير محدد') g, COUNT(DISTINCT m.id) merchants,
        COUNT(*) c, SUM(t.amount) s FROM mch_transactions t JOIN mch_merchants m ON m.id=t.merchant_id
        {w2} GROUP BY g ORDER BY c DESC LIMIT 15""", a2).fetchall()
    unl = db.execute(f"""SELECT termid, entityid, MAX(acceptor_name) nm, MAX(address1) addr, MAX(op_type) op,
        COUNT(*) c, SUM(amount) s FROM mch_transactions t{w3} GROUP BY termid, entityid ORDER BY c DESC LIMIT 10""", a3).fetchall()
    if request.args.get("export"):
        d1x, d2x = period()
        summary = [("المحافظة", cur_gov() or "الكل"), ("الشهر", cur_month() or "الكل"), ("من", d1x), ("إلى", d2x),
                   ("إجمالي التجار المسجلين", k["merchants"]), ("منهم بطلب", k["requested"]),
                   ("التجار الذين تم الرد عليهم", k["responded"]), ("  CICO", k["resp_cico"]), ("  PSP", k["resp_psp"]),
                   ("بانتظار الرد", k["pending"]), ("تم رفض الطلب", k["rejected"]), ("ردود بدون طلب", k["noreq"]),
                   ("العملاء النشطين (لهم عمليات)", k["active"]), ("  CICO", k["active_cico"]), ("  PSP", k["active_psp"]),
                   ("عدد العمليات", k["tx"]), ("إجمالي المبالغ", k["amount"]),
                   ("عمليات غير مربوطة", k["unl_tx"]), ("طرفيات غير مربوطة", k["unl_terms"])]
        return xlsx_response({
            "ملخص": (["البند", "القيمة"], summary),
            "حسب النوع": (["النوع", "الخدمة", "عدد العمليات", "إجمالي المبلغ", "متوسط العملية", "تجار نشطين", "طرفيات"],
                          [(r["op_type"], r["service_type"], r["c"], r["s"], r["av"], r["merchants"], r["terms"]) for r in bytype]),
            "يومي": (["التاريخ", "العمليات", "CICO", "PSP", "المبلغ"], [(r["d"], r["c"], r["cico"], r["psp"], r["s"]) for r in daily]),
            "أعلى التجار": (["التاجر", "المحافظة", "الهاتف", "النوع", "العمليات", "المبلغ"],
                            [(r["name_ar"] or r["name_en"], r["governorate"], r["phone"], r["types"], r["c"], r["s"]) for r in top]),
            "المحافظات": (["المحافظة", "تجار", "العمليات", "المبلغ"], [(r["g"], r["merchants"], r["c"], r["s"]) for r in govs]),
            "غير مربوطة": (["TID", "MID", "النوع", "الاسم", "العنوان", "العمليات", "المبلغ"],
                           [(r["termid"], r["entityid"], r["op"], r["nm"], r["addr"], r["c"], r["s"]) for r in unl]),
        }, "dashboard.xlsx")
    return render_template("dashboard.html", k=k, bytype=bytype, daily=daily, mx=mx, top=top, govs=govs,
                           unl=unl, d1=d1, d2=d2)

def paged(total):
    page = max(1, int(request.args.get("page", 1) or 1))
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    qs = urlencode({k: v for k, v in request.args.items() if v and k != "page"})
    return page, pages, qs

SEARCH_M = "(m.name_ar LIKE :q OR m.name_en LIKE :q OR m.national_id LIKE :q OR m.phone LIKE :q OR m.guarantor_code LIKE :q OR m.machine_serial LIKE :q OR m.manager LIKE :q OR m.iban LIKE :q OR m.mid_card LIKE :q OR m.id IN (SELECT merchant_id FROM mch_merchant_keys WHERE tid LIKE :q OR mid LIKE :q))"

@app.route("/merchants")
def merchants():
    db = get_db()
    q = request.args.get("q", "").strip(); status = request.args.get("status", ""); typ = request.args.get("type", "")
    d1, d2 = period(); a = {}; dsql = ""
    if d1: dsql += " AND local_date>=:d1"; a["d1"] = d1
    if d2: dsql += " AND local_date<=:d2"; a["d2"] = d2
    act = f"SELECT merchant_id FROM mch_transactions WHERE merchant_id IS NOT NULL{dsql}"
    w = []
    if q: w.append(SEARCH_M); a["q"] = f"%{q}%"
    if cur_gov(): w.append("m.governorate=:gov"); a["gov"] = cur_gov()
    if cur_month(): w.append(f"(substr(m.created_at,1,7)=:mon OR m.id IN ({act}))"); a["mon"] = cur_month()
    if typ in ("CICO", "PSP"):
        w.append("m.id IN (SELECT merchant_id FROM mch_merchant_keys WHERE key_type=:typ)"); a["typ"] = typ
    if status == "responded": w.append("m.id IN (SELECT merchant_id FROM mch_merchant_keys)")
    if status == "pending": w.append("m.has_request=1 AND m.rejected=0 AND m.id NOT IN (SELECT merchant_id FROM mch_merchant_keys)")
    if status == "rejected": w.append("m.rejected=1")
    if status == "active": w.append(f"m.id IN ({act})")
    if status == "inactive": w.append(f"m.id IN (SELECT merchant_id FROM mch_merchant_keys) AND m.id NOT IN ({act})")
    if status == "noreq": w.append("m.has_request=0")
    where = (" WHERE " + " AND ".join(w)) if w else ""
    total = db.execute(f"SELECT COUNT(*) FROM mch_merchants m{where}", a).fetchone()[0]
    page, pages, qs = paged(total)
    sql = f"""SELECT m.*,
       (SELECT GROUP_CONCAT(tid,' ') FROM mch_merchant_keys k WHERE k.merchant_id=m.id AND key_type='CICO' AND tid IS NOT NULL) cico_tids,
       (SELECT GROUP_CONCAT(tid,' ') FROM mch_merchant_keys k WHERE k.merchant_id=m.id AND key_type='PSP' AND tid IS NOT NULL) psp_tids,
       (SELECT COUNT(*) FROM mch_merchant_keys k WHERE k.merchant_id=m.id) nkeys,
       (SELECT COUNT(*) FROM mch_transactions WHERE merchant_id=m.id{dsql}) tx_count,
       (SELECT COALESCE(SUM(amount),0) FROM mch_transactions WHERE merchant_id=m.id{dsql}) tx_sum
       FROM mch_merchants m{where} ORDER BY m.id DESC"""
    if request.args.get("export"):
        data = db.execute(sql, a).fetchall()
        return xlsx_response({"التجار": (
            ["#", "التاجر", "الاسم الإنجليزي", "الحالة", "سبب الرفض", "الرقم القومي", "الهاتف", "المحافظة", "النشاط", "الخدمة", "العنوان",
             "نوع الماكينة", "مسلسل الماكينة", "كود ضامن", "البنك", "IBAN", "TID CICO (H)", "TID PSP (SM)", "عدد العمليات", "إجمالي المبلغ"],
            [(m["id"], m["name_ar"], m["name_en"], status_ar(m, m["nkeys"]), m["reject_reason"], m["national_id"], m["phone"],
              m["governorate"], m["activity"], m["service"], m["address"], m["machine_type"], m["machine_serial"],
              m["guarantor_code"], m["bank"], m["iban"], m["cico_tids"], m["psp_tids"], m["tx_count"], m["tx_sum"]) for m in data])},
            "merchants.xlsx")
    rows = db.execute(sql + f" LIMIT {PAGE_SIZE} OFFSET {(page-1)*PAGE_SIZE}", a).fetchall()
    return render_template("merchants.html", rows=rows, total=total, page=page, pages=pages, qs=qs,
                           q=q, status=status, typ=typ)

@app.route("/merchant/<int:mid>")
def merchant(mid):
    db = get_db()
    m = db.execute("SELECT * FROM mch_merchants WHERE id=?", (mid,)).fetchone()
    if not m: abort(404)
    keys = db.execute("SELECT * FROM mch_merchant_keys WHERE merchant_id=? ORDER BY key_type, id", (mid,)).fetchall()
    d1, d2 = period(); dsql = ""; pa = [mid]
    if d1: dsql += " AND local_date>=?"; pa.append(d1)
    if d2: dsql += " AND local_date<=?"; pa.append(d2)
    stats = db.execute(f"""SELECT op_type, service_type, COUNT(*) c, SUM(amount) s, MIN(local_date) d1, MAX(local_date) d2
        FROM mch_transactions WHERE merchant_id=?{dsql} GROUP BY op_type, service_type""", pa).fetchall()
    txs = db.execute(f"SELECT * FROM mch_transactions WHERE merchant_id=?{dsql} ORDER BY local_date DESC, local_time DESC LIMIT 100", pa).fetchall()
    if request.args.get("export"):
        alltx = db.execute(f"SELECT * FROM mch_transactions WHERE merchant_id=?{dsql} ORDER BY local_date DESC, local_time DESC", pa).fetchall()
        labels = [("التاجر", m["name_ar"]), ("الاسم الإنجليزي", m["name_en"]), ("الحالة", status_ar(m, len(keys))), ("سبب الرفض", m["reject_reason"]),
                  ("المحافظة", m["governorate"]), ("اسم المسئول", m["manager"]), ("الرقم القومي", m["national_id"]), ("الهاتف", m["phone"]),
                  ("البريد", m["email"]), ("النشاط", m["activity"]), ("الخدمة", m["service"]), ("العنوان", m["address"]),
                  ("نوع الماكينة", m["machine_type"]), ("مسلسل الماكينة", m["machine_serial"]), ("كود ضامن", m["guarantor_code"]),
                  ("السجل التجاري", m["commercial_reg"]), ("البطاقة الضريبية", m["tax_card"]), ("الرخصة", m["license"]),
                  ("البنك", m["bank"]), ("IBAN", m["iban"]), ("تاريخ التعاقد", m["contract_date"])]
        return xlsx_response({
            "بيانات التاجر": (["البند", "القيمة"], [(l, v) for l, v in labels if v]),
            "المفاتيح": (["النوع", "TID", "MID"], [(k["key_type"], k["tid"], k["mid"]) for k in keys]),
            "العمليات": (["التاريخ", "الوقت", "النوع", "الخدمة", "المبلغ", "RefNum", "TID", "MID", "الكارت"],
                         [(x["local_date"], x["local_time"], x["op_type"], x["service_type"], x["amount"], x["refnum"],
                           x["termid"], x["entityid"], x["mask_pan"]) for x in alltx])},
            f"merchant_{mid}.xlsx")
    jr = json.loads(m["raw_request"]) if m["raw_request"] else {}
    jp = json.loads(m["raw_response"]) if m["raw_response"] else {}
    return render_template("merchant.html", m=m, keys=keys, stats=stats, txs=txs, jr=jr, jp=jp, d1=d1, d2=d2)


EDIT_FIELDS = (("governorate", "المحافظة"), ("name_ar", "الاسم بالعربية"), ("name_en", "الاسم بالإنجليزية"), ("manager", "اسم المسئول"),
               ("national_id", "الرقم القومي"), ("phone", "الهاتف"), ("email", "البريد الإلكتروني"), ("address", "العنوان"),
               ("activity", "النشاط"), ("service", "الخدمة"), ("mcc", "MCC"), ("rate", "النسبة"),
               ("machine_type", "نوع الماكينة"), ("machine_serial", "مسلسل الماكينة"), ("machine_code", "كود الماكينة"), ("replacement_code", "كود الاستبدال"),
               ("mid_card", "MID البطاقة"), ("guarantor_code", "كود الضامن"), ("commercial_reg", "السجل التجاري"), ("tax_card", "البطاقة الضريبية"),
               ("license", "الرخصة"), ("bank", "البنك"), ("iban", "IBAN"), ("contract_date", "تاريخ التعاقد"),
               ("contract_status", "حالة العقد"), ("notes", "ملاحظات"))

@app.route("/merchant/<int:mid>/edit", methods=["GET", "POST"])
def edit_merchant(mid):
    """Edit every merchant field (needs merchants_edit). Each change is logged; a governorate change also updates the merchant's linked operations."""
    db = get_db()
    m = db.execute("SELECT * FROM mch_merchants WHERE id=?", (mid,)).fetchone()
    if not m: abort(404)
    if "edit_csrf" not in session: session["edit_csrf"] = secrets.token_urlsafe(24)
    values = {k: (m[k] or "") for k, _ in EDIT_FIELDS}
    if request.method == "POST":
        if not hmac.compare_digest(str(request.form.get("csrf_token", "")), str(session["edit_csrf"])): abort(400)
        new = {k: " ".join(request.form.get(k, "").split()) if k != "notes" else request.form.get(k, "").strip() for k, _ in EDIT_FIELDS}
        new["governorate"] = gov_norm(new["governorate"]) or new["governorate"]
        errors = []
        if not new["name_ar"] and not new["name_en"]: errors.append("اسم التاجر مطلوب (بالعربية أو بالإنجليزية).")
        if not new["governorate"]: errors.append("المحافظة مطلوبة.")
        errors += [f"حقل «{lab}» أطول من المسموح (500 حرف)." for k, lab in EDIT_FIELDS if len(new[k]) > 500]
        if errors:
            for e in errors: flash(e, "err")
            values = new
        else:
            changes = [(k, m[k] or "", new[k]) for k, _ in EDIT_FIELDS if (m[k] or "") != new[k]]
            if not changes:
                flash("لا توجد تغييرات للحفظ", "ok"); return redirect(url_for("merchant", mid=mid))
            sets = ", ".join(f"{k}=?" for k, _, _ in changes)   # column names come from the fixed EDIT_FIELDS list
            db.execute(f"UPDATE mch_merchants SET {sets}, updated_at=? WHERE id=?", [v or None for _, _, v in changes] + [now(), mid])
            who = request.environ.get("smart.account", "")
            for k, old, val in changes:
                db.execute("INSERT INTO mch_edit_log(merchant_id,field,old_value,new_value,changed_by,changed_at) VALUES(?,?,?,?,?,?)", (mid, k, old, val, who, now()))
            if any(k == "governorate" for k, _, _ in changes):
                db.execute("UPDATE mch_transactions SET gov=? WHERE merchant_id=?", (new["governorate"], mid))
            db.commit()
            flash(f"تم حفظ {len(changes)} تعديل على بيانات التاجر", "ok")
            return redirect(url_for("merchant", mid=mid))
    log = db.execute("SELECT * FROM mch_edit_log WHERE merchant_id=? ORDER BY id DESC LIMIT 20", (mid,)).fetchall()
    labels = dict(EDIT_FIELDS)
    return render_template("edit_merchant.html", m=m, fields=EDIT_FIELDS, values=values, log=log, labels=labels, csrf=session["edit_csrf"])

@app.route("/merchant/<int:mid>/reject", methods=["POST"])
def reject_merchant(mid):
    db = get_db()
    if db.execute("SELECT 1 FROM mch_merchant_keys WHERE merchant_id=?", (mid,)).fetchone():
        flash("لا يمكن رفض تاجر له رد مسجل — احذف مفاتيح الرد أولاً", "err")
    else:
        db.execute("UPDATE mch_merchants SET rejected=1, reject_reason=?, rejected_at=?, updated_at=? WHERE id=?",
                   (request.form.get("reason", "").strip(), now(), now(), mid)); db.commit()
        flash("تم تغيير الحالة إلى: تم رفض الطلب", "ok")
    return redirect(url_for("merchant", mid=mid))

@app.route("/merchant/<int:mid>/unreject", methods=["POST"])
def unreject_merchant(mid):
    db = get_db()
    db.execute("UPDATE mch_merchants SET rejected=0, reject_reason=NULL, rejected_at=NULL, updated_at=? WHERE id=?", (now(), mid)); db.commit()
    flash("تم إلغاء الرفض — عادت الحالة إلى بانتظار الرد", "ok")
    return redirect(url_for("merchant", mid=mid))

@app.route("/merchant/<int:mid>/response", methods=["POST"])
def add_response(mid):
    db = get_db(); f = request.form
    tc, ts_ = f.get("tid_cash", "").strip().upper(), f.get("tid_sale", "").strip().upper()
    mc, ms = digits(f.get("mid_cash")), digits(f.get("mid_sale"))
    err = None
    if not (tc or ts_ or mc or ms): err = "أدخل مفتاحاً واحداً على الأقل"
    elif tc and not tc.startswith("H"): err = "TID الخاص بـ CICO يجب أن يبدأ بالحرف H"
    elif ts_ and not ts_.startswith("SM"): err = "TID الخاص بقبول البطاقات PSP يجب أن يبدأ بـ SM"
    else:
        for tid in (tc, ts_):
            o = tid and db.execute("SELECT merchant_id FROM mch_merchant_keys WHERE tid=? AND merchant_id<>?", (tid, mid)).fetchone()
            if o: err = f"الكود {tid} مسجل بالفعل لتاجر آخر (رقم {o[0]})"
    if err: flash(err, "err"); return redirect(url_for("merchant", mid=mid))
    n = upsert_key(db, mid, "CICO", tc, mc, None) + upsert_key(db, mid, "PSP", ts_, ms, None)
    raw = json.dumps({"إدخال يدوي": now(), "TID CASH": tc, "MID CASH": mc, "TID SALE": ts_, "MID SALE": ms,
                      "ملاحظات": f.get("notes", "").strip()}, ensure_ascii=False)
    db.execute("UPDATE mch_merchants SET has_response=1, rejected=0, reject_reason=NULL, rejected_at=NULL, raw_response=?, updated_at=? WHERE id=?",
               (raw, now(), mid))
    relink(db); db.commit()
    flash("تم تسجيل الرد وربط العمليات الخاصة بالمفاتيح", "ok")
    return redirect(url_for("merchant", mid=mid))

@app.route("/key/<int:kid>/delete", methods=["POST"])
def delete_key(kid):
    db = get_db()
    k = db.execute("SELECT merchant_id FROM mch_merchant_keys WHERE id=?", (kid,)).fetchone()
    if not k: abort(404)
    db.execute("DELETE FROM mch_merchant_keys WHERE id=?", (kid,))
    if not db.execute("SELECT 1 FROM mch_merchant_keys WHERE merchant_id=?", (k[0],)).fetchone():
        db.execute("UPDATE mch_merchants SET has_response=0 WHERE id=?", (k[0],))
    relink(db); db.commit()
    flash("تم حذف المفتاح", "ok")
    return redirect(url_for("merchant", mid=k[0]))

def tx_query():
    a = request.args; w, p = [], {}
    q = a.get("q", "").strip()
    if q:
        w.append("""(t.refnum LIKE :q OR t.termid LIKE :q OR t.entityid LIKE :q OR t.mask_pan LIKE :q OR t.acceptor_name LIKE :q
                 OR m.name_ar LIKE :q OR m.name_en LIKE :q OR m.national_id LIKE :q OR m.phone LIKE :q
                 OR m.guarantor_code LIKE :q OR m.machine_serial LIKE :q)""")
        p["q"] = f"%{q}%"
    if a.get("type") in ("CICO", "PSP"): w.append("t.op_type=:type"); p["type"] = a["type"]
    if a.get("service") in ("Cash In", "Cash Out", "Sale"): w.append("t.service_type=:service"); p["service"] = a["service"]
    d1, d2 = period()
    if d1: w.append("t.local_date>=:d1"); p["d1"] = d1
    if d2: w.append("t.local_date<=:d2"); p["d2"] = d2
    if a.get("merchant_id"): w.append("t.merchant_id=:mid"); p["mid"] = a["merchant_id"]
    if a.get("linked") == "1": w.append("t.merchant_id IS NOT NULL")
    if a.get("linked") == "0": w.append("t.merchant_id IS NULL")
    if cur_gov(): w.append("t.gov=:gov"); p["gov"] = cur_gov()
    if a.get("batch_id"): w.append("t.batch_id=:b"); p["b"] = a["batch_id"]
    return (" WHERE " + " AND ".join(w)) if w else "", p

TX_SELECT = """SELECT t.*, m.name_ar, m.name_en, m.national_id, m.phone, m.governorate, m.activity,
   m.address AS m_address, m.guarantor_code, m.machine_serial, m.bank, m.iban
   FROM mch_transactions t LEFT JOIN mch_merchants m ON m.id=t.merchant_id"""

@app.route("/transactions")
def transactions():
    db = get_db()
    where, p = tx_query()
    tot = db.execute(f"SELECT COUNT(*), COALESCE(SUM(t.amount),0), COUNT(DISTINCT t.merchant_id) FROM mch_transactions t LEFT JOIN mch_merchants m ON m.id=t.merchant_id{where}", p).fetchone()
    if request.args.get("export"):
        rows = db.execute(f"{TX_SELECT}{where} ORDER BY t.local_date DESC, t.local_time DESC", p).fetchall()
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "transactions"
        ws.sheet_view.rightToLeft = True
        ws.append(["النوع", "الخدمة", "التاريخ", "الوقت", "المبلغ", "RefNum", "TID", "MID", "اسم التاجر", "الاسم الإنجليزي",
                   "الرقم القومي", "الهاتف", "المحافظة", "النشاط", "كود ضامن", "مسلسل الماكينة", "البنك", "IBAN", "الكارت", "العنوان"])
        for r in rows:
            ws.append([r["op_type"], r["service_type"], r["local_date"], r["local_time"], r["amount"], r["refnum"],
                       r["termid"], r["entityid"], r["name_ar"] or r["acceptor_name"], r["name_en"], r["national_id"],
                       r["phone"], r["governorate"] or r["address1"], r["activity"], r["guarantor_code"],
                       r["machine_serial"], r["bank"], r["iban"], r["mask_pan"], r["m_address"] or r["address1"]])
        bio = io.BytesIO(); wb.save(bio); bio.seek(0)
        return send_file(bio, as_attachment=True, download_name="transactions.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    page, pages, qs = paged(tot[0])
    rows = db.execute(f"{TX_SELECT}{where} ORDER BY t.local_date DESC, t.local_time DESC LIMIT {PAGE_SIZE} OFFSET {(page-1)*PAGE_SIZE}", p).fetchall()
    return render_template("transactions.html", rows=rows, tot=tot, page=page, pages=pages, qs=qs, a=request.args)

@app.route("/batches")
def batches():
    mon = cur_month()
    rows = get_db().execute("SELECT * FROM mch_batches" + (" WHERE substr(uploaded_at,1,7)=?" if mon else "") + " ORDER BY id DESC",
                            [mon] if mon else []).fetchall()
    return render_template("batches.html", rows=rows)

@app.route("/batches/<int:bid>/delete", methods=["POST"])
def delete_batch(bid):
    db = get_db()
    b = db.execute("SELECT * FROM mch_batches WHERE id=?", (bid,)).fetchone()
    if b and b["kind"] == "transactions":
        db.execute("DELETE FROM mch_transactions WHERE batch_id=?", (bid,))
        db.execute("DELETE FROM mch_batches WHERE id=?", (bid,)); db.commit()
        flash("تم حذف ملف العمليات وعملياته", "ok")
    else:
        flash("يمكن حذف ملفات العمليات فقط", "err")
    return redirect(url_for("batches"))

def create_merchant_app(secret_key: str | None = None, template_dir: str | None = None):
    """Factory wrapper for mounting the Merchant sub-app inside unified_server."""
    from jinja2 import FileSystemLoader
    tpl = template_dir or os.path.join(BASE, "templates")
    app.template_folder = tpl
    app.jinja_loader = FileSystemLoader(tpl)
    if secret_key:
        app.secret_key = secret_key
    return app

init_db()
if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=False)
