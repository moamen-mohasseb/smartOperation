# -*- coding: utf-8 -*-
"""Safe, offline-capable merge of SMART evaluation and Mills SQLite databases.

Run: python merge_databases.py --evaluation smart_evaluations.sqlite3
                               --mills mills_app/data/mills.db --output smart.db
Never modifies either source; refuses to overwrite the output.
"""
import argparse
from contextlib import contextmanager
import os
import sqlite3
import tempfile
from pathlib import Path

RESERVED = {'sqlite_sequence', 'sqlite_stat1', 'sqlite_stat4'}


@contextmanager
def db_connection(*args, **kwargs):
    """Unlike `with db_connection(...)`, actually closes the file handle."""
    conn = sqlite3.connect(*args, **kwargs)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _names(c, typ='table', schema='main'):
    return {r[0] for r in c.execute(
        f"SELECT name FROM {schema}.sqlite_master WHERE type=? AND name NOT LIKE 'sqlite_%'", (typ,))}


def _verify_db(path):
    path = Path(path).resolve()
    if not path.is_file() or path.stat().st_size < 100:
        raise ValueError('ملف قاعدة البيانات غير موجود أو فارغ: ' + str(path))
    with db_connection(f'file:{path.as_posix()}?mode=ro', uri=True) as c:
        if c.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('قاعدة البيانات بها مشكلة سلامة: ' + str(path))
        tables = _names(c)
    return tables


def merge(evaluation, mills, output):
    evaluation, mills, output = map(lambda x: Path(x).resolve(), (evaluation, mills, output))
    if len({evaluation, mills, output}) != 3:
        raise ValueError('يجب أن تكون ملفات المصدر والنتيجة مختلفة.')
    if output.exists():
        raise FileExistsError('قاعدة smart.db موجودة بالفعل. لن يتم استبدالها. احتفظ بنسخة منها أولًا.')
    eval_tables = _verify_db(evaluation)
    mills_tables = _verify_db(mills)
    if not {'employees', 'evaluations', 'cash_entries'}.issubset(eval_tables):
        raise ValueError('ملف التقييم لا يحتوي على جداول SMART المتوقعة.')
    if not {'mills_profile', 'mill_transactions', 'upload_batches'}.issubset(mills_tables):
        raise ValueError('ملف المطاحن لا يحتوي على الجداول المتوقعة.')
    overlap = eval_tables & mills_tables
    if overlap - {'settings'}:
        raise ValueError('أسماء جداول متعارضة غير مدعومة: ' + ', '.join(sorted(overlap - {'settings'})))
    if 'mills_settings' in mills_tables or 'mills_settings' in eval_tables:
        raise ValueError('جدول mills_settings موجود بالفعل؛ يلزم مراجعة يدوية.')

    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.smart_merging_', suffix='.db', dir=output.parent)
    os.close(fd)
    temp = Path(temp_name)
    try:
        print("STEP 1/5: Creating Mills backup...", flush=True)
        # SQLite backup creates a self-consistent snapshot of the entire Mills source.
        with db_connection(f'file:{mills.as_posix()}?mode=ro', uri=True) as src, db_connection(temp) as dst:
            src.backup(dst)
        print("STEP 2/5: Copying evaluation tables...", flush=True)
        with db_connection(temp) as db:
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute('PRAGMA busy_timeout=30000')
            db.execute('PRAGMA journal_mode=DELETE')
            if 'settings' in mills_tables:
                db.execute('ALTER TABLE settings RENAME TO mills_settings')
            # ATTACH a read-only snapshot. Source is never written to.
            db.execute('ATTACH DATABASE ? AS eval_src', (f'file:{evaluation.as_posix()}?mode=ro',))
            try:
                schema_rows = db.execute("SELECT type,name,tbl_name,sql FROM eval_src.sqlite_master "
                                         "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                                         "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 WHEN 'trigger' THEN 2 ELSE 3 END, name").fetchall()
                existing_objects = {r[0] for r in db.execute("SELECT name FROM main.sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
                for typ, name, table, sql in schema_rows:
                    if typ == 'table':
                        if name in existing_objects:
                            raise ValueError('تعارض اسم جدول: ' + name)
                        db.execute(sql)
                # PK/FK values and exact row content are preserved. SQLite manages sequence high-water marks.
                counts = {}
                for name in sorted(eval_tables):
                    quoted = '"' + name.replace('"', '""') + '"'
                    db.execute(f'INSERT INTO main.{quoted} SELECT * FROM eval_src.{quoted}')
                    source_count = db.execute(f'SELECT COUNT(*) FROM eval_src.{quoted}').fetchone()[0]
                    target_count = db.execute(f'SELECT COUNT(*) FROM main.{quoted}').fetchone()[0]
                    if source_count != target_count:
                        raise ValueError('اختلاف عدد السجلات في ' + name)
                    counts[name] = target_count
                for typ, name, table, sql in schema_rows:
                    if typ in ('index', 'trigger', 'view'):
                        if name in existing_objects:
                            raise ValueError('تعارض اسم فهرس أو كائن: ' + name)
                        db.execute(sql)
                fk_issues = db.execute('PRAGMA foreign_key_check').fetchmany(10)
                if fk_issues:
                    raise ValueError('مفاتيح خارجية غير سليمة بعد الدمج: ' + repr(fk_issues))
                for name in sorted(mills_tables - {'settings'}):
                    quoted = '"' + name.replace('"', '""') + '"'
                    with db_connection(f'file:{mills.as_posix()}?mode=ro', uri=True) as original:
                        original_count = original.execute(f'SELECT COUNT(*) FROM {quoted}').fetchone()[0]
                    combined_count = db.execute(f'SELECT COUNT(*) FROM main.{quoted}').fetchone()[0]
                    if original_count != combined_count:
                        raise ValueError('اختلاف عدد سجلات المطاحن في ' + name)
                if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('فشل فحص سلامة قاعدة البيانات الناتجة.')
                db.commit()
            finally:
                db.execute('DETACH DATABASE eval_src')
        print("STEP 3/5: Checking data and IDs...", flush=True)
        # sqlite_sequence / autoincrement: high-water marks may exceed max(id) after deletes.
        # Restore evaluation historical sequence counters to avoid ID reuse.
        with db_connection(f'file:{evaluation.as_posix()}?mode=ro', uri=True) as src, db_connection(temp) as dst:
            try:
                sequence = src.execute('SELECT name, seq FROM sqlite_sequence').fetchall()
            except sqlite3.OperationalError:
                sequence = []
            if sequence:
                for name, seq in sequence:
                    if name in eval_tables:
                        row = dst.execute('SELECT seq FROM sqlite_sequence WHERE name=?', (name,)).fetchone()
                        if row:
                            dst.execute('UPDATE sqlite_sequence SET seq=? WHERE name=?', (max(row[0], seq), name))
                        else:
                            dst.execute('INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)', (name, seq))
            dst.commit()
            if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('فشل الفحص النهائي لسلامة البيانات.')
        print("STEP 4/5: Closing database and publishing result...", flush=True)
        # Refuse overwrite, even if another process created the destination meanwhile.
        if output.exists():
            raise FileExistsError('smart.db موجودة الآن؛ تم إيقاف النقل تجنبًا لاستبدالها.')
        os.rename(temp, output)  # Windows refuses to overwrite an existing target
        print("STEP 5/5: Database created successfully.", flush=True)
        return {'evaluation_tables': len(eval_tables), 'mills_tables': len(mills_tables),
                'evaluation_rows': sum(counts.values()), 'output': str(output)}
    finally:
        # No live connections from this script remain at this point.
        try:
            temp.unlink(missing_ok=True)
        except PermissionError:
            print("WARNING: Temporary file remains locked; do not use it as the final database.")


if __name__ == '__main__':
    p = argparse.ArgumentParser(description='Merge SMART SQLite databases without modifying sources')
    p.add_argument('--evaluation', required=True)
    p.add_argument('--mills', required=True)
    p.add_argument('--output', required=True)
    args = p.parse_args()
    try:
        result = merge(args.evaluation, args.mills, args.output)
        print('SUCCESS:', result, flush=True)
    except Exception as exc:
        p.exit(1, 'FAILED: ' + str(exc) + '\n')
