"""
auth.py — shared login/session/role-guard helpers for every page.
"""

import bcrypt
import inspect
import os
import streamlit as st

import db
import plc_service
import scheduler

ROLE_LABELS = {
    "operator": "Operator",
    "leader": "Leader",
    "technician": "Technician",
    "engineer": "Engineer",
    "manager": "Manager",
    "admin": "Admin",
}

VALID_ROLES = list(ROLE_LABELS.keys())

# Page registry shared by the dynamic Streamlit navigation and Admin > Access
# Control. Explicit saved permissions override these defaults within the
# configured area; unsaved roles continue to use the historical access rules.
PAGE_DEFINITIONS = [
    {"key": "home", "title": "Home", "icon": "🏠", "path": "pages/0_Home.py", "roles": tuple(VALID_ROLES)},
    {"key": "leader_setup", "title": "Leader Setup", "icon": "🧑‍💼", "path": "pages/1_Leader_Setup.py", "roles": ("leader", "admin")},
    {"key": "line_board", "title": "Line Board", "icon": "🖥️", "path": "pages/2_Line_Board.py", "roles": ("operator", "leader", "admin")},
    {"key": "main_dashboard", "title": "Main Dashboard", "icon": "📊", "path": "pages/3_Main_Dashboard.py", "roles": ("leader", "manager", "admin")},
    {"key": "history", "title": "History", "icon": "📜", "path": "pages/4_History.py", "roles": ("leader", "admin")},
    {"key": "admin", "title": "Admin", "icon": "⚙️", "path": "pages/5_Admin.py", "roles": ("admin",)},
    {"key": "andon_line", "title": "Andon Line", "icon": "🚨", "path": "pages/6_Andon_Line.py", "roles": ("leader", "admin")},
    {"key": "technician", "title": "Technician", "icon": "🔧", "path": "pages/7_Technician.py", "roles": ("technician", "admin")},
    {"key": "engineer", "title": "Engineer", "icon": "✅", "path": "pages/8_Engineer.py", "roles": ("engineer", "admin")},
    {"key": "downtime_report", "title": "Downtime Report", "icon": "📝", "path": "pages/9_Downtime_Report.py", "roles": ("technician", "engineer", "manager", "admin")},
    {"key": "downtime_history", "title": "Downtime History", "icon": "📋", "path": "pages/10_Downtime_History.py", "roles": tuple(VALID_ROLES)},
    {"key": "mtbf_mttr", "title": "MTBF & MTTR Monitoring", "icon": "📈", "path": "pages/11_MTBF_MTTR_Monitoring.py", "roles": ("technician", "engineer", "admin")},
    {"key": "defect_summary", "title": "Defect Summary", "icon": "🔍", "path": "pages/12_Defect_Summary.py", "roles": ("operator", "engineer", "technician", "admin")},
]
PAGE_DEFAULT_ROLES = {p["key"]: p["roles"] for p in PAGE_DEFINITIONS}
PAGE_FILENAME_KEYS = {os.path.basename(p["path"]): p["key"] for p in PAGE_DEFINITIONS}


def page_key_from_caller():
    """Identify the registered page whose script called an auth guard."""
    frame = inspect.currentframe()
    try:
        caller = frame.f_back.f_back.f_back if frame and frame.f_back and frame.f_back.f_back else None
        filename = os.path.basename((caller.f_globals.get("__file__") or "") if caller else "")
        return PAGE_FILENAME_KEYS.get(filename)
    finally:
        del frame


def can_access_page(user, page_key):
    if not user or page_key not in PAGE_DEFAULT_ROLES:
        return False
    # The Admin console must never be granted to non-admin roles by a saved
    # page policy: its functions are privileged and are not safe for general use.
    if page_key == "admin" and user.get("role") != "admin":
        return False
    explicit = db.get_role_page_permission(user.get("area_id"), user.get("role"), page_key)
    if explicit is not None:
        return bool(explicit)
    return user.get("role") in PAGE_DEFAULT_ROLES[page_key]


def permissions_for_scope(role, area_id=None):
    """Return the inherited/effective page permissions shown in Admin UI."""
    permissions = {key: role in roles for key, roles in PAGE_DEFAULT_ROLES.items()}
    saved = db.get_role_page_permissions_for_scope(area_id, role)
    permissions.update(saved)
    # A non-admin role cannot use Access Control to grant itself the Admin console.
    if role != "admin":
        permissions["admin"] = False
    return permissions


def check_current_page_access(fallback_roles=None):
    user = current_user()
    if not user:
        return False
    page_key = page_key_from_caller()
    if not page_key:
        return user.get("role") in (fallback_roles or VALID_ROLES)
    if page_key == "admin" and user.get("role") != "admin":
        return False
    explicit = db.get_role_page_permission(user.get("area_id"), user.get("role"), page_key)
    if explicit is not None:
        return bool(explicit)
    if fallback_roles is not None:
        return user.get("role") in fallback_roles
    return user.get("role") in PAGE_DEFAULT_ROLES.get(page_key, ())


@st.cache_resource
def _ensure_db_ready():
    """Guarantee schema creation + migrations have run, even when a page is
    opened directly (e.g. a tablet bookmarked straight to the Line Board
    URL) without ever loading app.py first. Streamlit's multipage model
    only executes the script for the page actually requested — it does NOT
    run app.py's top-level code (where init_db() normally gets called)
    just because a page under pages/ was opened.

    This matters concretely for PLC counting: product_counts.source is a
    MySQL ENUM that starts life as ('tap','manual') and only gets widened
    to include 'plc' by a migration inside db.init_db(). If that migration
    never ran on this server process, every attempt to record a PLC DM
    delta (source='plc') fails at the INSERT — while a raw DM/MR read (the
    Admin PLC Test tab, or the poller's own status message) never touches
    that column, so the read looks perfectly healthy and the missing
    'actual' count looks like a mystery. Cached per server process, so
    this is a no-op after the first page load from any tablet/browser."""
    db.init_db()
    scheduler.start_scheduler()
    plc_service.start_poller()
    return True


def role_label(role) -> str:
    """Safe display label for a role — falls back to something readable
    instead of raising KeyError if the value isn't one of the three valid
    roles (e.g. a blank '' that ended up in the database from outside the
    app, such as a direct SQL edit)."""
    return ROLE_LABELS.get(role, f"⚠️ unknown ({role!r})" if role else "⚠️ no role set")


def hash_password(plain: str) -> bytes:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt())


def verify_password(plain: str, hashed: bytes) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed)
    except ValueError:
        return False


def login(username: str, password: str) -> bool:
    user = db.get_user_by_username(username)
    if not user or not user["active"]:
        return False
    if not verify_password(password, user["password_hash"]):
        return False
    st.session_state["user_id"] = user["id"]
    st.session_state["username"] = user["username"]
    st.session_state["full_name"] = user["full_name"]
    st.session_state["role"] = user["role"]
    st.session_state["area_id"] = user["area_id"]  # None = unrestricted (admin)
    return True


def logout():
    for k in ("user_id", "username", "full_name", "role", "area_id"):
        st.session_state.pop(k, None)


def is_logged_in() -> bool:
    return "user_id" in st.session_state


def current_user():
    if not is_logged_in():
        return None
    return {
        "id": st.session_state["user_id"],
        "username": st.session_state["username"],
        "full_name": st.session_state["full_name"],
        "role": st.session_state["role"],
        "area_id": st.session_state["area_id"],
    }


def require_login():
    _ensure_db_ready()
    if not is_logged_in():
        st.warning("Please log in from the main App page first.")
        st.stop()
    if not check_current_page_access():
        st.error("You don't have access to this page in your assigned Area.")
        st.stop()


def require_role(*roles):
    """Require login and enforce page-level role/area permissions.

    A saved Access Control permission overrides the historical role list for
    the current page. If no rule is saved, the existing roles argument stays
    authoritative, preserving behavior on older installations.
    """
    _ensure_db_ready()
    if not is_logged_in():
        st.warning("Please log in from the main App page first.")
        st.stop()
    if not check_current_page_access(fallback_roles=roles):
        st.error("You don't have access to this page in your assigned Area.")
        st.stop()


def scoped_area_id():
    """Return the account's assigned Area when one is set.

    A blank/NULL area_id means the account is unrestricted.  This intentionally
    includes Admin accounts: an Admin can be either unrestricted (area_id=NULL)
    or area-limited (area_id set), and an area-limited Admin must only see data
    from that assigned Area.
    """
    return st.session_state.get("area_id")


def sidebar_user_box():
    user = current_user()
    if not user:
        return
    with st.sidebar:
        st.markdown(f"**{user['full_name']}**")
        st.caption(ROLE_LABELS.get(user["role"], user["role"]))
        if st.button("Log out", width='stretch'):
            logout()
            st.rerun()
