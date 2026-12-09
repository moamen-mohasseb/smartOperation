import ast
import os
import shutil
from datetime import datetime

TARGET = "unified_server.py"
BACKUP_DIR = "backups_patch"
MARKER = "# === FIX_AUTH_GUARD_LOOP_V2 ==="


def fix_auth_guard():
    if not os.path.exists(TARGET):
        print("[WARN] unified_server.py غير موجود.")
        return

    code = open(TARGET, "r", encoding="utf-8").read()
    if MARKER in code:
        print("[INFO] التعديل مطبق بالفعل في unified_server.py.")
        return

    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    shutil.copy2(TARGET, os.path.join(BACKUP_DIR, f"unified_server.py.authfix.{ts}.bak"))

    lines = code.splitlines(keepends=True)
    new_lines = []
    in_auth_guard = False

    for ln in lines:
        s = ln.strip()
        if s.startswith("def auth_guard"):
            in_auth_guard = True
            new_lines.append(ln)
            continue

        if in_auth_guard:
            # الخروج من جسم auth_guard عند الوصول لدالة أو ديكوريتور جديد على مستوى أعلى
            if ln and not ln[0].isspace() and not ln.startswith("#"):
                in_auth_guard = False

        if in_auth_guard and "redirect(url_for('manage_users'))" in ln:
            if "not has_users()" in ln:
                ln = ln.replace("redirect(url_for('manage_users'))", "redirect(url_for('first_setup'))")
            else:
                ln = ln.replace("redirect(url_for('manage_users'))", "redirect(url_for('login'))")

        # في login(): إذا لم يكن هناك مستخدمون، وجّه إلى first_setup وليس manage_users
        if "if not has_users():" in ln and "redirect(url_for('manage_users'))" in ln:
            ln = ln.replace("redirect(url_for('manage_users'))", "redirect(url_for('first_setup'))")

        new_lines.append(ln)

    updated = "".join(new_lines) + f"\n{MARKER}\n"
    ast.parse(updated)
    with open(TARGET, "w", encoding="utf-8") as f:
        f.write(updated)
    print("[OK] تم إصلاح مسارات التوجيه في auth_guard و login داخل unified_server.py بنجاح.")


if __name__ == "__main__":
    fix_auth_guard()