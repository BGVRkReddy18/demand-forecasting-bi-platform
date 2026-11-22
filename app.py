"""ForecastIQ web application: REST API + single-page dashboard.

The app only reads pre-computed results ("artifacts") produced by the training
pipeline, so it starts in about a second and fits a free 512 MB instance.

Keeping it current: a GitHub Action retrains every night and publishes a fresh
bundle of results to the repository's `data` branch. This app downloads that
bundle when it starts and checks for a newer one every REFRESH_MINUTES. If the
download fails, it keeps serving the last results it has (or the copy saved in
the repository), so the site never goes down because of an update.
"""
from __future__ import annotations

import logging
import os
import threading
import time

import pandas as pd
from flask import Flask, Response, jsonify, render_template, request

from forecastiq import __version__
from forecastiq import analytics as A
from forecastiq.quick import UploadError, forecast_series, parse_csv
from forecastiq.store import ArtifactError, load_local, load_remote, remote_url

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
app.json.sort_keys = False
log = logging.getLogger("forecastiq")

REFRESH_MINUTES = int(os.environ.get("REFRESH_MINUTES", "30"))
STORE: dict = {}
_lock = threading.Lock()


def _activate(data: dict, source: str) -> None:
    """Swap in a complete new set of results in one step (requests never see half an update)."""
    global STORE
    new = dict(data)
    new["scenario_base"] = pd.DataFrame(data["pricing"]["scenario_base"])
    new["response"] = {r["category"]: r for r in data["pricing"]["response"]}
    new["nodes"] = [dict(id=k, level=v["level"], label=v["label"]) for k, v in data["forecast"].items()]
    new["source"] = source
    new["checked_at"] = time.time()
    with _lock:
        STORE = new


def load_artifacts() -> None:
    """Prefer the newest published results; fall back to the copy in the repository."""
    url = remote_url()
    if url:
        try:
            _activate(load_remote(url, timeout=10), "daily update")
            return
        except (OSError, ArtifactError) as exc:
            log.warning("Could not download the latest results (%s); using the saved copy.", exc)
    _activate(load_local(), "saved copy")


def refresh_if_newer() -> bool:
    """Download the published bundle and switch to it if it is newer. Returns True if it switched."""
    url = remote_url()
    if not url:
        return False
    try:
        data = load_remote(url)
    except (OSError, ArtifactError) as exc:
        log.warning("Refresh failed (%s); keeping current results.", exc)
        return False
    current = STORE["meta"].get("data_end", ""), STORE["meta"].get("generated_at", "")
    latest = data["meta"].get("data_end", ""), data["meta"].get("generated_at", "")
    if latest > current:
        _activate(data, "daily update")
        log.info("Switched to results with data up to %s.", latest[0])
        return True
    STORE["checked_at"] = time.time()
    return False


def _refresher() -> None:
    while True:
        time.sleep(REFRESH_MINUTES * 60)
        refresh_if_newer()


load_artifacts()
if remote_url() and REFRESH_MINUTES > 0:
    threading.Thread(target=_refresher, daemon=True, name="artifact-refresh").start()


@app.get("/")
def index():
    return render_template("index.html", version=__version__)


@app.get("/api/health")
def health():
    m = STORE["meta"]
    return jsonify(status="ok", version=__version__, generated_at=m["generated_at"],
                   data_end=m.get("data_end", m["history"][1]), forecast_window=m["forecast_window"],
                   source=STORE["source"])


@app.get("/api/meta")
def meta():
    return jsonify(dict(STORE["meta"], nodes=STORE["nodes"], source=STORE["source"]))


@app.get("/api/overview")
def overview():
    return jsonify(STORE["overview"])


@app.get("/api/performance")
def performance():
    return jsonify(STORE["performance"])


@app.get("/api/forecast")
def forecast():
    node = request.args.get("node", "total:All stores")
    if node not in STORE["forecast"]:
        return jsonify(error=f"Unknown node '{node}'."), 404
    return jsonify(STORE["forecast"][node])


@app.get("/api/history")
def history():
    """Full daily history (units and revenue) for one node, for the Trends page."""
    node = request.args.get("node", "total:All stores")
    h = STORE["history"]
    if node not in h["nodes"]:
        return jsonify(error=f"Unknown node '{node}'."), 404
    return jsonify(node=node, start=h["start"], end=h["end"], units=h["nodes"][node]["u"],
                   revenue=h["nodes"][node]["r"])


@app.get("/api/inventory")
def inventory():
    return jsonify(STORE["inventory"])


@app.get("/api/pricing")
def pricing():
    return jsonify(response=STORE["pricing"]["response"])


@app.get("/api/anomalies")
def anomalies():
    return jsonify(STORE["anomalies"])


@app.post("/api/scenario")
def scenario():
    body = request.get_json(silent=True) or {}
    try:
        change = float(body.get("price_change", 0))
    except (TypeError, ValueError):
        return jsonify(error="price_change must be a number."), 400
    if not -0.5 <= change <= 0.5:
        return jsonify(error="price_change must be between -0.5 and 0.5."), 400
    promo = bool(body.get("promo", False))
    base = STORE["scenario_base"]
    if body.get("category") and body["category"] != "all":
        base = base[base.category == body["category"]]
    if body.get("store") and body["store"] != "all":
        base = base[base.store_id == body["store"]]
    if base.empty:
        return jsonify(error="No products match that selection."), 404
    return jsonify(result=A.simulate(base, change, promo, STORE["response"]),
                   curve=A.profit_curve(base, promo, STORE["response"]), n_series=int(len(base)))


@app.post("/api/forecast-upload")
def forecast_upload():
    f = request.files.get("file")
    if f is None:
        return jsonify(error="Attach a CSV file in the 'file' field."), 400
    try:
        return jsonify(forecast_series(parse_csv(f.read())))
    except UploadError as exc:
        return jsonify(error=str(exc)), 400


@app.get("/api/sample.csv")
def sample_csv():
    node = STORE["forecast"]["category:Apparel"]
    rows = "date,units\n" + "\n".join(f"{d},{v}" for d, v in zip(node["hist_dates"], node["hist"]))
    return Response(rows, mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=sample_demand.csv"})


@app.errorhandler(413)
def too_large(_):
    return jsonify(error="File is larger than 2 MB."), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 7860)), debug=False)
