import streamlit as st

import auth
import branding

branding.apply()
auth.require_login()
auth.sidebar_user_box()
user = auth.current_user()
st.title("🏭 Production + Andon Monitoring")
st.success(f"Logged in as **{user['full_name']}** ({auth.role_label(user['role'])})")
st.markdown("""
### Unified Production + Andon System

This application combines the **Production Monitoring Board** and **Andon downtime workflow** in one system.

- **Leader Setup / Line Board** — configure production plans, counts, and PLC counting.
- **Andon Line** — raise machine alarms and complete downtime sign-off.
- **Main Dashboard** — production target/actual, efficiency, and machine status.
- **History / Downtime History** — production and downtime reporting.
- **MTBF & MTTR Monitoring / Defect Summary** — reliability and model-specific defect tracking.
- **Admin** — configure Areas, Lines, Machines, Models, user access, and area-specific mail alerts.

Use the left navigation to open a page you are permitted to access.
""")
