from importlib.resources import files  # noqa: N999

import streamlit as st

from fcs_studio.views import home

icon = str(files("assets") / "icon.ico")

st.set_page_config(
        page_title="FCS Studio",
        page_icon=icon,
        layout="wide",
    )

home.main()