"""Run the Flask web app without starting the Discord bot process."""

from main import app, run_web, WEB_DIR
from flask import send_from_directory


@app.get("/chicken")
def web_chicken_page():
    response = send_from_directory(str(WEB_DIR), "chicken.html", max_age=0)
    response.headers["Cache-Control"] = "no-store"
    return response


if __name__ == "__main__":
    run_web()
