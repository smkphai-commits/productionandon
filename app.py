import streamlit as st

import auth
import db
import plc_service
import scheduler

st.set_page_config(page_title="Production + Andon Monitoring", page_icon="🏭", layout="wide")
@st.cache_resource
def initialize_services():
    # Initialize schemas/migrations and long-running services only once.
    db.init_db()
    scheduler.start_scheduler()
    plc_service.start_poller()
    return True

initialize_services()

if not auth.is_logged_in():
    pages = [st.Page("pages/0_Login.py", title="Login", icon="🔐", default=True)]
else:
    current = auth.current_user()
    allowed_page_defs = [
        page for page in auth.PAGE_DEFINITIONS
        if auth.can_access_page(current, page["key"])
    ]
    if allowed_page_defs:
        # st.navigation requires one default page. Prefer Home when permitted;
        # otherwise default to the first page this user can actually open.
        default_key = "home" if any(p["key"] == "home" for p in allowed_page_defs) else allowed_page_defs[0]["key"]
        pages = [
            st.Page(page["path"], title=page["title"], icon=page["icon"], default=(page["key"] == default_key))
            for page in allowed_page_defs
        ]
    else:
        pages = [st.Page("pages/0_No_Access.py", title="No Page Access", icon="⛔", default=True)]

selected_page = st.navigation(pages, position="sidebar")
selected_page.run()
