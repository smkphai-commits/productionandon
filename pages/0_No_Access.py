import streamlit as st

import auth
import branding

branding.apply()
auth.require_login()
auth.sidebar_user_box()

st.title("⛔ No Page Access")
st.warning("Your account does not currently have access to any pages. Please contact an administrator to review Access Control settings.")
