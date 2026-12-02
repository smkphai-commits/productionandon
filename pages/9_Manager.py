import streamlit as st
import auth

# The legacy Manager workflow has been retired. Only an Admin can view this
# informational page if it is opened directly; it is not in app navigation.
auth.require_role("admin")
auth.sidebar_user_box()
st.title("Manager Approval Retired")
st.info("Downtime approval is now handled by Engineer review. Use the Downtime Report page for official reporting and oversight.")
