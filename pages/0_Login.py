import streamlit as st

import auth
import branding

branding.apply()
st.title("🏭 Production + Andon Monitoring")
st.subheader("Login")
with st.form("login_form"):
    username = st.text_input("Username")
    password = st.text_input("Password", type="password")
    submitted = st.form_submit_button("Log in", width="stretch")
if submitted:
    if auth.login(username, password):
        st.rerun()
    else:
        st.error("Invalid username or password, or account is disabled.")
st.info("Welcome. Please log in to continue.")
