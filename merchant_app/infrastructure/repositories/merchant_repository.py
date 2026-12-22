from collections import defaultdict
import json
import re

from merchant_app.domain.normalization import gov_norm, name_key, now_str

MERCH_FIELDS = [
    "governorate", "name_ar", "name_en", "manager", "activity", "service",
    "replacement_code", "machine_code", "address", "machine_type", "machine_serial",
    "phone", "commercial_reg", "tax_card", "license", "national_id", "email", "iban",
    "bank", "contract_date", "guarantor_code", "mid_card", "contract_status",
    "notes", "mcc", "rate",
]

EDIT_FIELDS = (
    ("governorate", "المحافظة"),
    ("name_ar", "الاسم بالعربية"),
    ("name_en", "الاسم بالإنجليزية"),
    ("manager", "اسم المسئول"),
    ("national_id", "الرقم القومي"),
    ("phone", "الهاتف"),
    ("email", "البريد الإلكتروني"),
    ("address", "العنوان"),
    ("activity", "النشاط"),
    ("service", "الخدمة"),
    ("mcc", "MCC"),
    ("rate", "النسبة"),
    ("machine_type", "نوع الماكينة"),
    ("machine_serial", "مسلسل الماكينة"),
    ("machine_code", "كود الماكينة"),
    ("replacement_code", "كود الاستبدال"),
    ("mid_card", "MID البطاقة"),
    ("guarantor_code", "كود الضامن"),
    ("commercial_reg", "السجل التجاري"),
    ("tax_card", "البطاقة الضريبية"),
    ("license", "الرخصة"),
    ("bank", "البنك"),
    ("iban", "IBAN"),
    ("contract_date", "تاريخ التعاقد"),
    ("contract_status", "حالة العقد"),
    ("notes", "ملاحظات"),
)

SEARCH_M = (
    "(m.name_ar LIKE :q OR m.name_en LIKE :q OR m.national_id LIKE :q OR m.phone LIKE :q "
    "OR m.guarantor_code LIKE :q OR m.machine_serial LIKE :q OR m.manager LIKE :q "
    "OR m.iban LIKE :q OR m.mid_card LIKE :q "
    "OR m.id IN (SELECT merchant_id FROM mch_merchant_keys WHERE tid LIKE :q OR mid LIKE :q))"
)

TX_SELECT = (
    "SELECT t.*, m.name_ar, m.name_en, m.national_id, m.phone, m.governorate, m.activity, "
    "m.address AS m_address, m.guarantor_code, m.machine_serial, m.bank, m.iban "
    "FROM mch_transactions t LEFT JOIN mch_merchants m ON m.id=t.merchant_id"
)


class MIndex:
    def __init__(self, conn):
        self.rows = {}
        self.by = {k: defaultdict(set) for k in ("nid", "serial", "guar", "name")}
        for r in conn.execute("SELECT id,national_id,machine_serial,guarantor_code,name_ar,name_en FROM mch_merchants"):
            self.add(r["id"], r["national_id"], r["machine_serial"], r["guarantor_code"], r["name_ar"], r["name_en"])

    def add(self, id_, nid, serial, guar, name_ar, name_en):
        names = {n for n in (name_key(name_ar), name_key(name_en)) if n}
        self.rows[id_] = dict(nid=nid or "", serial=serial or "", guar=guar or "", names=names)
        if nid:
            self.by["nid"][nid].add(id_)
        if serial:
            self.by["serial"][serial].add(id_)
        if guar:
            self.by["guar"][guar].add(id_)
        for n in names:
            self.by["name"][n].add(id_)

    def find(self, nid, serial, guar, name_ar, name_en):
        names = {n for n in (name_key(name_ar), name_key(name_en)) if n}
        cands = set()
        if nid:
            cands |= self.by["nid"].get(nid, set())
        if serial:
            cands |= self.by["serial"].get(serial, set())
        if guar:
            cands |= self.by["guar"].get(guar, set())
        for n in names:
            cands |= self.by["name"].get(n, set())
        best, best_s = None, 0
        for cid in cands:
            m = self.rows[cid]
            sc = 0
            if serial and m["serial"]:
                if serial != m["serial"]:
                    continue
                sc += 3
            if nid and m["nid"] == nid:
                sc += 3
            if names & m["names"]:
                sc += 2
            if guar and m["guar"] == guar:
                sc += 2
            if sc > best_s or (sc == best_s and best is not None and cid < best):
                best, best_s = cid, sc
        return best if best_s >= 3 else None


def save_merchant(conn, idx: MIndex, f: dict, kind: str, batch_id: int, raw: dict):
    mid = idx.find(
        f.get("national_id", ""),
        f.get("machine_serial", ""),
        f.get("guarantor_code", ""),
        f.get("name_ar", ""),
        f.get("name_en", ""),
    )
    ts = now_str()
    vals = {k: f.get(k, "") for k in MERCH_FIELDS}
    if not vals["name_en"] and f.get("alt_name"):
        vals["name_en"] = re.sub(r"^CICO\s+", "", f["alt_name"], flags=re.I)
    rawj = json.dumps(raw, ensure_ascii=False)
    if mid is None:
        cols = MERCH_FIELDS + [
            "has_request", "has_response", "request_batch_id", "response_batch_id",
            "raw_request", "raw_response", "created_at", "updated_at",
        ]
        data = [vals[k] for k in MERCH_FIELDS] + [
            1 if kind == "request" else 0,
            1 if kind == "response" else 0,
            batch_id if kind == "request" else None,
            batch_id if kind == "response" else None,
            rawj if kind == "request" else None,
            rawj if kind == "response" else None,
            ts,
            ts,
        ]
        cur = conn.execute(f"INSERT INTO mch_merchants({','.join(cols)}) VALUES({','.join('?'*len(cols))})", data)
        mid = cur.lastrowid
        status = "new"
    else:
        old = conn.execute("SELECT * FROM mch_merchants WHERE id=?", (mid,)).fetchone()
        sets, data = [], []
        for k in MERCH_FIELDS:
            nv = vals[k]
            if not nv:
                continue
            if kind == "request" or not old[k]:
                sets.append(f"{k}=?")
                data.append(nv)
        if kind == "request":
            sets += ["has_request=1", "request_batch_id=?", "raw_request=?"]
            data += [batch_id, rawj]
        else:
            sets += ["has_response=1", "rejected=0", "response_batch_id=?", "raw_response=?"]
            data += [batch_id, rawj]
        sets.append("updated_at=?")
        data.append(ts)
        data.append(mid)
        conn.execute(f"UPDATE mch_merchants SET {','.join(sets)} WHERE id=?", data)
        status = "linked" if (kind == "response" and old["has_request"]) else "updated"
    r = conn.execute("SELECT national_id,machine_serial,guarantor_code,name_ar,name_en FROM mch_merchants WHERE id=?", (mid,)).fetchone()
    idx.add(mid, r["national_id"], r["machine_serial"], r["guarantor_code"], r["name_ar"], r["name_en"])
    return mid, status


def upsert_key(conn, merchant_id: int, ktype: str, tid, mid, batch_id) -> int:
    tid, mid = tid or None, mid or None
    if not tid and not mid:
        return 0
    if tid:
        row = conn.execute("SELECT id FROM mch_merchant_keys WHERE key_type=? AND tid=?", (ktype, tid)).fetchone()
        if row:
            conn.execute(
                "UPDATE mch_merchant_keys SET merchant_id=?, mid=COALESCE(?,mid), batch_id=? WHERE id=?",
                (merchant_id, mid, batch_id, row["id"]),
            )
            return 0
        if mid:
            row = conn.execute(
                "SELECT id FROM mch_merchant_keys WHERE key_type=? AND mid=? AND merchant_id=? AND tid IS NULL",
                (ktype, mid, merchant_id),
            ).fetchone()
            if row:
                conn.execute("UPDATE mch_merchant_keys SET tid=?, batch_id=? WHERE id=?", (tid, batch_id, row["id"]))
                return 0
    else:
        if conn.execute(
            "SELECT 1 FROM mch_merchant_keys WHERE key_type=? AND mid=? AND merchant_id=?",
            (ktype, mid, merchant_id),
        ).fetchone():
            return 0
    conn.execute(
        "INSERT INTO mch_merchant_keys(merchant_id,key_type,tid,mid,batch_id,created_at) VALUES(?,?,?,?,?,?)",
        (merchant_id, ktype, tid, mid, batch_id, now_str()),
    )
    return 1


def new_batch(conn, kind: str, filename: str) -> int:
    cur = conn.execute("INSERT INTO mch_batches(kind,filename,uploaded_at) VALUES(?,?,?)", (kind, filename, now_str()))
    return cur.lastrowid


def finish_batch(conn, bid: int, **kw) -> None:
    sets = ",".join(f"{k}=?" for k in kw)
    conn.execute(f"UPDATE mch_batches SET {sets} WHERE id=?", list(kw.values()) + [bid])


def relink(conn, only_unlinked: bool = False) -> None:
    by_tid, by_mid = {}, {}
    for k in conn.execute("SELECT merchant_id,key_type,tid,mid FROM mch_merchant_keys"):
        if k["tid"]:
            by_tid[k["tid"].upper()] = k["merchant_id"]
        if k["mid"]:
            by_mid[(k["key_type"], k["mid"])] = k["merchant_id"]
    mg = {r[0]: r[1] for r in conn.execute("SELECT id,governorate FROM mch_merchants")}
    cache = {}
    q = "SELECT id,termid,entityid,op_type,merchant_id,gov,address1 FROM mch_transactions"
    if only_unlinked:
        q += " WHERE merchant_id IS NULL"
    ups = []
    for r in conn.execute(q).fetchall():
        m = by_tid.get((r["termid"] or "").upper()) or by_mid.get((r["op_type"], r["entityid"]))
        a = r["address1"] or ""
        if a not in cache:
            cache[a] = gov_norm(a)
        g_ = (mg.get(m) if m else "") or cache[a]
        if m != r["merchant_id"] or g_ != (r["gov"] or ""):
            ups.append((m, g_, r["id"]))
    conn.executemany("UPDATE mch_transactions SET merchant_id=?, gov=? WHERE id=?", ups)
