"""
branding.py — SMK visual identity, applied once at the top of every page.

Colors are sampled straight from the SMK logo (assets/smk_logo.png):
SMK blue #387DCE for the primary accent, coral-red #F0454E as the small
secondary accent — matching smk.co.jp's own site (white background, blue
nav underline, blue left-border section headings).

Call branding.apply() right after st.set_page_config() on every page —
it sets the sidebar logo (st.logo, so it's pinned above the page nav no
matter which page you're on) and injects the shared CSS + a logo masthead
at the top of the main content area.
"""

import base64
from pathlib import Path

import streamlit as st

LOGO_PATH = Path(__file__).parent / "assets" / "smk_logo.png"

SMK_BLUE = "#387DCE"
SMK_BLUE_DARK = "#2C63A6"
SMK_RED = "#F0454E"

_CSS = f"""
<style>
:root {{
    --smk-blue: {SMK_BLUE};
    --smk-blue-dark: {SMK_BLUE_DARK};
    --smk-red: {SMK_RED};
}}

/* Masthead — logo + app name, thin blue rule underneath (like smk.co.jp's
   header/nav bar) */
.smk-masthead {{
    display: flex;
    align-items: center;
    gap: 12px;
    padding-bottom: 14px;
    margin-bottom: 22px;
    border-bottom: 3px solid var(--smk-blue);
}}
.smk-masthead img {{ height: 34px; }}
.smk-masthead .smk-title {{
    font-size: 1.05rem;
    font-weight: 600;
    color: #333333;
    letter-spacing: .02em;
}}

/* Section headings (st.header/st.subheader) get SMK's blue-left-border
   treatment, e.g. "SMK Philosophy" / "Action Guidelines" on smk.co.jp */
h2, h3 {{
    border-left: 5px solid var(--smk-blue);
    padding-left: 12px !important;
}}

/* Buttons */
.stButton > button[kind="primary"], .stFormSubmitButton > button {{
    background-color: var(--smk-blue) !important;
    border-color: var(--smk-blue) !important;
}}
.stButton > button[kind="primary"]:hover, .stFormSubmitButton > button:hover {{
    background-color: var(--smk-blue-dark) !important;
    border-color: var(--smk-blue-dark) !important;
}}

/* Links */
a {{ color: var(--smk-blue) !important; }}

/* Progress bars */
.stProgress > div > div > div {{ background-color: var(--smk-blue) !important; }}

/* Tabs — active tab underline in SMK blue */
.stTabs [aria-selected="true"] {{
    color: var(--smk-blue) !important;
    border-bottom-color: var(--smk-blue) !important;
}}

/* Sidebar divider */
[data-testid="stSidebar"] {{ border-right: 1px solid #e6e6e6; }}
</style>
"""


@st.cache_data(show_spinner=False)
def _logo_b64() -> str:
    return base64.b64encode(LOGO_PATH.read_bytes()).decode()


def apply():
    """Injects the SMK theme CSS, pins the logo to the sidebar, and renders
    the logo masthead at the top of the page. Safe to call on every page,
    including the login screen — it doesn't depend on being logged in."""
    st.markdown(_CSS, unsafe_allow_html=True)

    if not LOGO_PATH.exists():
        return

    st.logo(str(LOGO_PATH))
    st.markdown(
        f'<div class="smk-masthead">'
        f'<img src="data:image/png;base64,{_logo_b64()}" alt="SMK" />'
        f'<span class="smk-title">Production Monitoring Board</span>'
        f'</div>',
        unsafe_allow_html=True,
    )
