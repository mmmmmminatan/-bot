"""Fast lobby entrypoint: serve the public lobby and checked-in assets without importing the database-backed app.

The full game/API application is imported lazily only when a non-static route is requested.
"""
from pathlib import Path
import mimetypes
from importlib import import_module

from flask import Flask, Response, request, send_from_directory

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = (BASE_DIR / "web").resolve()

mimetypes.add_type('image/webp', '.webp')

app = Flask(__name__, static_folder=None)
_full_app = None


def _is_web_file(path: str) -> bool:
    if not path:
        return False
    candidate = (WEB_DIR / path).resolve()
    try:
        candidate.relative_to(WEB_DIR)
    except ValueError:
        return False
    return candidate.is_file()


@app.route("/", defaults={"asset_path": ""}, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
@app.route("/<path:asset_path>", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def fast_lobby_dispatch(asset_path):
    # The lobby is public HTML and must never wait for a database connection.
    if not asset_path:
        # Always serve the current lobby HTML so account-menu updates are not
        # hidden behind Safari or intermediary caches after a deployment.
        response = send_from_directory(str(WEB_DIR), "index.html", max_age=0)
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    # The support chat is a lobby overlay, not a standalone file or full-app route.
    # Serve the lobby for /chat so the page script can open the chat panel.
    if asset_path.strip("/") == "chat":
        response = send_from_directory(str(WEB_DIR), "index.html", max_age=0)
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response

    # CSS, JS, fonts and local images are served directly from the web folder.
    if _is_web_file(asset_path):
        response = send_from_directory(str(WEB_DIR), asset_path, conditional=True, max_age=0)
        # HTML, CSS and JavaScript must be revalidated after every deployment.
        # This prevents Safari and intermediary caches from keeping an older UI.
        if response.mimetype in ("text/html", "text/css", "application/javascript", "text/javascript"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        else:
            response.headers["Cache-Control"] = "public, max-age=3600"
        return response

    # Load the database-backed routes only for APIs and actual game pages.
    global _full_app
    if _full_app is None:
        _full_app = import_module("web_only").app
    return Response.from_app(_full_app, request.environ)


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(__import__("os").environ.get("SERVER_PORT") or __import__("os").environ.get("PORT", "8080")),
        threaded=True,
    )
