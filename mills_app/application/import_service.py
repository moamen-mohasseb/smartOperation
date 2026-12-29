import json
import re
import threading
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from openpyxl import load_workbook

from mills_app.infrastructure.db import conn, db_write_with_retry
from mills_app.infrastructure.repositories.mills_repository import money

IMPORT_LOCK = threading.Lock()
QUEUE_LOCK = threading.Lock()
IMPORT_THREADS = {}

COLUMN_ALIASES = {
    "TERMID": ("TERMID", "TERMINAL", "TERMINAL_ID", "TERMINAL ID", "رقم الجهاز", "رقم الماكينة"),
    "MASK_PAN": ("MASK_PAN", "MASKED_PAN", "MASK PAN", "MASKED PAN", "رقم البطاقة المقنع", "البطاقة"),
    "TRANDATE": ("TRANDATE", "TRAN_DATE", "TRANSACTION_DATE", "TRANSACTION DATE", "تاريخ العملية", "التاريخ"),
    "8": ("8", "AMOUNT", "TRAN_AMOUNT", "TRANSACTION_AMOUNT", "TRANSACTION AMOUNT", "المبلغ", "القيمة"),
    "REFNUM": ("REFNUM", "REFERENCE", "REFERENCE_NUMBER", "RRN", "رقم المرجع"),
    "RESPCODE": ("RESPCODE", "RESPONSE_CODE", "RESPONSE CODE", "كود الاستجابة"),
    "LOCAL_TIME": ("LOCAL_TIME", "TRAN_TIME", "TIME", "وقت العملية"),
    "MSGTYPE": ("MSGTYPE", "MESSAGE_TYPE"),
    "PCODE": ("PCODE", "PROCESSING_CODE"),
    "ENTITYID": ("ENTITYID", "ENTITY_ID"),
    "CARDPRODUCT": ("CARDPRODUCT", "CARD_PRODUCT"),
    "ISSUER": ("ISSUER",),
    "ADDRESS1": ("ADDRESS1", "ADDRESS"),
    "MILL_NAME": ("MILL_NAME", "MILL NAME", "اسم التاجر/ القانونى", "اسم المطحن", "المطحن"),
    "REGION": ("REGION", "المحافظة", "المحافظه"),
}


def clean(v) -> str:
    return str(v).strip() if v is not None else ""


def dt(v) -> str:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if 1 <= float(v) <= 2958465:
            return (datetime(1899, 12, 30) + timedelta(days=float(v))).strftime("%Y-%m-%d")
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, date):
        return v.isoformat()
    s = clean(v)
    if re.fullmatch(r"\d{5}(?:\.\d+)?", s):
        return (datetime(1899, 12, 30) + timedelta(days=float(s))).strftime("%Y-%m-%d")
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise ValueError("تاريخ غير صالح: " + s)


def time_str(v) -> str:
    s = clean(v)
    if isinstance(v, datetime) or hasattr(v, "strftime"):
        return v.strftime("%H:%M:%S")
    try:
        return datetime.strptime(s, "%H:%M:%S").strftime("%H:%M:%S")
    except ValueError:
        return "00:00:00"


def detect_best_sheet(wb, kind: str = "transactions", requested: str = "") -> str:
    """Pick the best worksheet automatically by matching expected header columns.

    If `requested` matches an existing sheet name, use it directly.
    Otherwise prefer default sheet names (`MillsData` / `MillTRans`) if they
    contain the required columns, else score every worksheet by column hits.
    """
    sheetnames = list(wb.sheetnames)
    if not sheetnames:
        raise ValueError("ملف Excel لا يحتوي على أي أوراق عمل")
    req = clean(requested)
    if req and req in sheetnames:
        return req

    required = ("TERMID", "TRANDATE", "8", "MASK_PAN") if kind == "transactions" else ("TERMID",)
    preferred = "MillsData" if kind == "mills" else "MillTRans"

    def score_sheet(name: str):
        ws = wb[name]
        try:
            first_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
        except StopIteration:
            return None
        if not first_row:
            return None
        cols = column_mapping(first_row)
        req_hits = sum(1 for f in required if cols.get(f) is not None)
        total_hits = sum(1 for v in cols.values() if v is not None)
        all_req = 1 if req_hits == len(required) else 0
        pref = 1 if name == preferred else 0
        if kind == "mills":
            mills_hits = sum(1 for f in ("MILL_NAME", "REGION") if cols.get(f) is not None)
            tx_only = sum(1 for f in ("MASK_PAN", "TRANDATE", "8", "RESPCODE") if cols.get(f) is not None)
            return (all_req, req_hits, mills_hits - tx_only, total_hits, pref)
        return (all_req, req_hits, 0, total_hits, pref)

    best_name = None
    best_score = (0, 0, -999, 0, 0)
    for name in sheetnames:
        sc = score_sheet(name)
        if sc and sc > best_score:
            best_score = sc
            best_name = name

    if best_name and best_score[1] > 0:
        if best_score[0] == 1:
            return best_name
        # If none had all required columns, still prefer a single-sheet workbook or raise clearly
        if len(sheetnames) == 1:
            return sheetnames[0]
        return best_name
    if len(sheetnames) == 1:
        return sheetnames[0]
    raise ValueError("تعذر تحديد الشيت تلقائيًا. الأوراق الموجودة: " + ", ".join(sheetnames))


def xlsx_rows(path, sheet: str = "", kind: str = "transactions"):
    w = load_workbook(path, read_only=True, data_only=True)
    try:
        chosen = detect_best_sheet(w, kind=kind, requested=sheet)
        yield from w[chosen].iter_rows(values_only=True)
    finally:
        w.close()


def normalized_header(value) -> str:
    return re.sub(r"[\s_\-]+", "", clean(value).strip().casefold())


def column_mapping(header):
    normalized = {normalized_header(x): i for i, x in enumerate(header) if clean(x)}
    return {
        field: next((normalized[normalized_header(alias)] for alias in aliases if normalized_header(alias) in normalized), None)
        for field, aliases in COLUMN_ALIASES.items()
    }


def mapped_value(row, cols, field):
    idx = cols.get(field)
    return row[idx] if idx is not None and idx < len(row) else None


def validate_core_columns(cols, kind: str = "transactions") -> None:
    required = ("TERMID", "TRANDATE", "8", "MASK_PAN") if kind == "transactions" else ("TERMID",)
    absent = [field for field in required if cols.get(field) is None]
    if absent:
        raise ValueError("أعمدة أساسية مفقودة ولا يمكن استيراد الملف بأمان: " + ", ".join(absent))


def import_mills(path, sheet: str = ""):
    it = iter(xlsx_rows(path, sheet, kind="mills"))
    try:
        cols = column_mapping(next(it))
    except StopIteration:
        raise ValueError("شيت فارغ")
    validate_core_columns(cols, "mills")
    total = skipped = 0
    buffer = []
    sql = (
        "INSERT INTO mills_profile(terminal_id,mill_name,region) VALUES(?,?,?) "
        "ON CONFLICT(terminal_id) DO UPDATE SET "
        "mill_name=CASE WHEN ?<>'' THEN ? ELSE mills_profile.mill_name END, "
        "region=CASE WHEN ?<>'' THEN ? ELSE mills_profile.region END"
    )

    def flush_mills():
        if not buffer:
            return
        db_write_with_retry(lambda c: c.executemany(sql, buffer))
        buffer.clear()

    for row in it:
        term = clean(mapped_value(row, cols, "TERMID"))
        if not term:
            skipped += 1
            continue
        name = clean(mapped_value(row, cols, "MILL_NAME"))
        region = clean(mapped_value(row, cols, "REGION"))
        buffer.append((term, name or term, region, name, name, region, region))
        total += 1
        if len(buffer) >= 200:
            flush_mills()
    flush_mills()
    return {"inserted_or_updated": total, "skipped": skipped}


def import_transactions(path, sheet: str = "", filename=None):
    it = iter(xlsx_rows(path, sheet, kind="transactions"))
    cols = column_mapping(next(it))
    validate_core_columns(cols)
    bid = str(uuid.uuid4())
    inserted = skipped = unknown = issue_count = 0
    errors = []
    with conn() as c:
        known = {r[0] for r in c.execute("SELECT terminal_id FROM mills_profile")}
        c.execute("INSERT INTO upload_batches(id,file_name,kind) VALUES(?,?,?)", (bid, filename or Path(path).name, "transactions"))
        buffer, audit, issues = [], [], []

        def add_issue(nr, row, typ, field, field_value, term, reason):
            nonlocal issue_count
            issue_count += 1
            issues.append(
                (bid, nr, typ, field, clean(field_value), term, reason, json.dumps([str(v) if v is not None else "" for v in row], ensure_ascii=False, default=str))
            )
            if len(issues) >= 500:
                c.executemany(
                    "INSERT INTO import_issues(batch_id,source_row,issue_type,field_name,field_value,terminal_id,reason,original_row) VALUES(?,?,?,?,?,?,?,?)",
                    issues,
                )
                issues.clear()

        for nr, row in enumerate(it, start=2):
            if not any(v is not None for v in row):
                continue
            term = clean(mapped_value(row, cols, "TERMID"))
            if term not in known:
                unknown += 1
                audit.append((bid, nr, term, "Terminal غير موجود في بيانات المطاحن"))
                add_issue(nr, row, "جهاز غير معروف", "TERMID", term, term, "رقم الجهاز غير مسجل في بيانات المطاحن")
                continue
            try:
                pan = clean(mapped_value(row, cols, "MASK_PAN"))
                day = dt(mapped_value(row, cols, "TRANDATE"))
                cents = money(mapped_value(row, cols, "8"))
                if not pan:
                    raise ValueError("رقم البطاقة فارغ")
                tim = time_str(mapped_value(row, cols, "LOCAL_TIME"))
                ref = clean(mapped_value(row, cols, "REFNUM"))
                key = "|".join([term, pan, day, tim, str(cents), ref, clean(mapped_value(row, cols, "MSGTYPE")), clean(mapped_value(row, cols, "PCODE"))])
                code = clean(mapped_value(row, cols, "RESPCODE"))
                status = "Success" if code in ("0", "00") else ("Declined" if code else "Unknown")
                buffer.append(
                    (key, term, pan, day + " " + tim, day, cents, status, bid, ref, clean(mapped_value(row, cols, "MSGTYPE")), clean(mapped_value(row, cols, "ENTITYID")), tim, clean(mapped_value(row, cols, "CARDPRODUCT")), clean(mapped_value(row, cols, "ISSUER")), clean(mapped_value(row, cols, "PCODE")), clean(mapped_value(row, cols, "ADDRESS1")), nr)
                )
            except Exception as e:
                skipped += 1
                if len(errors) < 20:
                    errors.append(f"صف {nr}: {e}")
                reason = str(e)
                field = "MASK_PAN" if "البطاقة" in reason else ("TRANDATE" if "تاريخ" in reason else ("8" if "مبلغ" in reason else "غير محدد"))
                add_issue(nr, row, "بيانات غير صالحة", field, mapped_value(row, cols, field) if field != "غير محدد" else "", term, reason)
            if len(buffer) >= 2000:
                before = c.total_changes
                c.executemany(
                    "INSERT OR IGNORE INTO mill_transactions(transaction_key,terminal_id,masked_pan,transaction_date,transaction_day,amount_cents,transaction_status,upload_batch_id,refnum,msgtype,entity_id,local_time,cardproduct,issuer,pcode,address1,source_row) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    buffer,
                )
                n = c.total_changes - before
                inserted += n
                skipped += len(buffer) - n
                buffer.clear()
            if len(audit) >= 1000:
                c.executemany("INSERT INTO audit_log(batch_id,source_row,terminal_id,reason) VALUES(?,?,?,?)", audit)
                audit.clear()
        if buffer:
            before = c.total_changes
            c.executemany(
                "INSERT OR IGNORE INTO mill_transactions(transaction_key,terminal_id,masked_pan,transaction_date,transaction_day,amount_cents,transaction_status,upload_batch_id,refnum,msgtype,entity_id,local_time,cardproduct,issuer,pcode,address1,source_row) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                buffer,
            )
            n = c.total_changes - before
            inserted += n
            skipped += len(buffer) - n
        if issues:
            c.executemany(
                "INSERT INTO import_issues(batch_id,source_row,issue_type,field_name,field_value,terminal_id,reason,original_row) VALUES(?,?,?,?,?,?,?,?)",
                issues,
            )
        if audit:
            c.executemany("INSERT INTO audit_log(batch_id,source_row,terminal_id,reason) VALUES(?,?,?,?)", audit)
        c.execute("UPDATE upload_batches SET inserted=?,skipped=?,unknown=?,errors=? WHERE id=?", (inserted, skipped, unknown, "\n".join(errors), bid))
    return {"batch_id": bid, "inserted": inserted, "skipped": skipped, "unknown": unknown, "issue_count": issue_count, "errors": errors}


def stream_import_transactions(bid: str, path: str, sheet: str, filename: str) -> None:
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        chosen = detect_best_sheet(wb, kind="transactions", requested=sheet)
        ws = wb[chosen]
        total = max(0, (ws.max_row or 1) - 1)
        iterator = ws.iter_rows(values_only=True)
        try:
            cols = column_mapping(next(iterator))
        except StopIteration:
            raise ValueError("شيت فارغ")
        validate_core_columns(cols)
        with conn() as c:
            known = {r[0] for r in c.execute("SELECT terminal_id FROM mills_profile")}

        def start_batch(c):
            c.execute("UPDATE import_jobs SET total=? WHERE id=?", (total, bid))
            c.execute("INSERT OR IGNORE INTO upload_batches(id,file_name,kind) VALUES(?,?,?)", (bid, filename, "transactions"))

        db_write_with_retry(start_batch)
        inserted = skipped = unknown = issue_count = processed = 0
        tx, issues, audit = [], [], []
        insert_sql = (
            "INSERT OR IGNORE INTO mill_transactions(transaction_key,terminal_id,masked_pan,transaction_date,transaction_day,amount_cents,transaction_status,upload_batch_id,refnum,msgtype,entity_id,local_time,cardproduct,issuer,pcode,address1,source_row) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        issue_sql = (
            "INSERT INTO import_issues(batch_id,source_row,issue_type,field_name,field_value,terminal_id,reason,original_row) "
            "VALUES(?,?,?,?,?,?,?,?)"
        )

        def add_issue(nr, row, typ, col, value, term, reason):
            nonlocal issue_count
            issue_count += 1
            issues.append(
                (bid, nr, typ, col, clean(value)[:200], term, reason, json.dumps([str(v) if v is not None else "" for v in row], ensure_ascii=False, default=str)[:20000])
            )

        def flush():
            nonlocal inserted, skipped

            def save_chunk(c):
                n = 0
                if tx:
                    before = c.total_changes
                    c.executemany(insert_sql, tx)
                    n = c.total_changes - before
                if issues:
                    c.executemany(issue_sql, issues)
                if audit:
                    c.executemany("INSERT INTO audit_log(batch_id,source_row,terminal_id,reason) VALUES(?,?,?,?)", audit)
                c.execute("UPDATE upload_batches SET inserted=?,skipped=?,unknown=? WHERE id=?", (inserted + n, skipped + len(tx) - n, unknown, bid))
                c.execute("UPDATE import_jobs SET processed=?,inserted=?,skipped=?,unknown=?,issue_count=? WHERE id=?", (processed, inserted + n, skipped + len(tx) - n, unknown, issue_count, bid))
                return n

            n = db_write_with_retry(save_chunk)
            inserted += n
            skipped += len(tx) - n
            tx.clear()
            issues.clear()
            audit.clear()

        for nr, row in enumerate(iterator, start=2):
            processed += 1
            if not any(v is not None for v in row):
                if processed % 500 == 0:
                    flush()
                continue
            term = clean(mapped_value(row, cols, "TERMID"))
            if term not in known:
                unknown += 1
                audit.append((bid, nr, term, "Terminal غير موجود في بيانات المطاحن"))
                add_issue(nr, row, "جهاز غير معروف", "TERMID", term, term, "رقم الجهاز غير مسجل في بيانات المطاحن")
            else:
                try:
                    pan = clean(mapped_value(row, cols, "MASK_PAN"))
                    day = dt(mapped_value(row, cols, "TRANDATE"))
                    cents = money(mapped_value(row, cols, "8"))
                    if not pan:
                        raise ValueError("رقم البطاقة فارغ")
                    tim = time_str(mapped_value(row, cols, "LOCAL_TIME"))
                    ref = clean(mapped_value(row, cols, "REFNUM"))
                    key = "|".join([term, pan, day, tim, str(cents), ref, clean(mapped_value(row, cols, "MSGTYPE")), clean(mapped_value(row, cols, "PCODE"))])
                    code = clean(mapped_value(row, cols, "RESPCODE"))
                    status = "Success" if code in ("0", "00") else ("Declined" if code else "Unknown")
                    tx.append(
                        (key, term, pan, day + " " + tim, day, cents, status, bid, ref, clean(mapped_value(row, cols, "MSGTYPE")), clean(mapped_value(row, cols, "ENTITYID")), tim, clean(mapped_value(row, cols, "CARDPRODUCT")), clean(mapped_value(row, cols, "ISSUER")), clean(mapped_value(row, cols, "PCODE")), clean(mapped_value(row, cols, "ADDRESS1")), nr)
                    )
                except (ValueError, TypeError) as exc:
                    skipped += 1
                    reason = str(exc)
                    col = "MASK_PAN" if "البطاقة" in reason else ("TRANDATE" if "تاريخ" in reason else ("8" if "مبلغ" in reason else "غير محدد"))
                    add_issue(nr, row, "بيانات غير صالحة", col, mapped_value(row, cols, col), term, reason)
            if processed % 500 == 0:
                flush()
        flush()
    finally:
        wb.close()


def run_import_job(logger, job_id: str, file_path: str, filename: str, kind: str, sheet: str) -> None:
    try:
        with IMPORT_LOCK:
            db_write_with_retry(lambda c: c.execute("UPDATE import_jobs SET status='running' WHERE id=?", (job_id,)))
            if kind == "mills":
                result = import_mills(file_path, sheet)
                with conn() as c:
                    c.execute(
                        "UPDATE import_jobs SET processed=?,inserted=?,skipped=? WHERE id=?",
                        (result["inserted_or_updated"] + result["skipped"], result["inserted_or_updated"], result["skipped"], job_id),
                    )
            else:
                stream_import_transactions(job_id, file_path, sheet, filename)
        db_write_with_retry(lambda c: c.execute("UPDATE import_jobs SET status='completed',finished_at=CURRENT_TIMESTAMP WHERE id=?", (job_id,)))
    except Exception as exc:
        logger.exception("Import job %s failed", job_id)
        try:
            db_write_with_retry(lambda c: c.execute("UPDATE import_jobs SET status='failed',error_message=?,finished_at=CURRENT_TIMESTAMP WHERE id=?", (str(exc)[:1000], job_id)))
        except Exception:
            logger.exception("Could not record failure status")
    finally:
        Path(file_path).unlink(missing_ok=True)
        IMPORT_THREADS.pop(job_id, None)
