"""Tiny shared helper: the central guard (unified_server.auth_guard) decides WHICH section an account
may open; inside a section the pages only need to know "manager-like or staff"."""
from flask import session,g
def manager_like():
 # g.staff_section is set by the central guard only when the shared staff account was explicitly granted this section
 return session.get('role') in ('manager','mills_manager') or bool(getattr(g,'staff_section',False))
