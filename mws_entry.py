"""MWS web-only entry point.

Set the MWS site's entry point to mws_entry.py.
Loads MWS's .env.enc before importing the Flask app.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=BASE_DIR / ".env.enc", override=False)
load_dotenv(dotenv_path=BASE_DIR / ".env", override=False)

from fast_web import app  # noqa: E402

if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8080")),
        use_reloader=False,
    )
