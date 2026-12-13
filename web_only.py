"""Run the Flask web app without starting the Discord bot process."""

from main import app, run_web, WEB_DIR
from flask import send_from_directory


@app.get("/chicken")
@app.get("/chicken.html")
def web_chicken_page():
    response = send_from_directory(str(WEB_DIR / "new-chicken"), "index.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/chicken-classic-road")
@app.get("/chicken-classic-road/")
def web_chicken_classic_road_page():
    response = send_from_directory(str(WEB_DIR / "chicken-classic-road"), "index.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/clash")
@app.get("/clash.html")
def web_clash_page():
    response = send_from_directory(str(WEB_DIR), "clash.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


if __name__ == "__main__":
    run_web()
