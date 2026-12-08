"""Railway process entry for the live desk.

Opens the Telegram poll and the morning watch when Railway is set, then runs
Streamlit in this same process. A browser visit is not required, and this does
not spawn a second process. The laptop keeps using ``streamlit run hey_eman_app.py``.
"""

from __future__ import annotations

import os
import sys

from streamlit.web.cli import main as streamlit_main

from morning_watch import start_if_railway
from telegram_inbox import start_if_configured


def main() -> None:
    start_if_configured()
    start_if_railway()
    _run_streamlit()


def _run_streamlit() -> None:
    port = os.environ.get("PORT", "").strip() or "8080"
    sys.argv = [
        "streamlit",
        "run",
        "hey_eman_app.py",
        "--server.address=0.0.0.0",
        f"--server.port={port}",
        "--server.headless=true",
        "--server.enableCORS=false",
        "--server.enableXsrfProtection=true",
        "--browser.gatherUsageStats=false",
    ]
    streamlit_main()


if __name__ == "__main__":
    main()
