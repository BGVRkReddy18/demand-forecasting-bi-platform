"""Reading and publishing the pipeline's results ("artifacts").

The pipeline writes one JSON file per dashboard area into artifacts/. For the
daily update, those files are packed into a single gzip bundle that a GitHub
Action publishes to the repository's `data` branch. The web app downloads that
bundle at start-up and every REFRESH_MINUTES, so the live site always shows the
latest forecast without being redeployed.
"""
from __future__ import annotations

import gzip
import json
import os
import urllib.request
from pathlib import Path

from .config import ARTIFACT_DIR, ROOT

NAMES = ["meta", "overview", "performance", "forecast", "inventory", "pricing", "anomalies", "history"]
BUNDLE = ROOT / "dist" / "artifacts.json.gz"


class ArtifactError(RuntimeError):
    pass


def _check(data: dict) -> dict:
    missing = [n for n in NAMES if n not in data]
    if missing:
        raise ArtifactError(f"Missing artifacts {missing}.")
    return data


def load_local(folder: Path = ARTIFACT_DIR) -> dict:
    """The results saved in the repository (used when no newer ones are available)."""
    missing = [n for n in NAMES if not (folder / f"{n}.json").exists()]
    if missing:
        raise ArtifactError(f"Missing artifacts {missing}. Run:  python -m forecastiq.pipeline")
    return {n: json.loads((folder / f"{n}.json").read_text()) for n in NAMES}


def make_bundle(folder: Path = ARTIFACT_DIR, out: Path = BUNDLE) -> Path:
    """Pack every artifact into one compressed file for publishing."""
    data = load_local(folder)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(gzip.compress(json.dumps(data, separators=(",", ":")).encode(), compresslevel=9))
    return out


def remote_url() -> str | None:
    """Where the daily bundle lives.

    ARTIFACTS_URL wins if set. On Render, RENDER_GIT_REPO_SLUG ("user/repo") is
    set automatically, so the deployed app finds its own data branch with no setup.
    """
    if os.environ.get("ARTIFACTS_URL"):
        return os.environ["ARTIFACTS_URL"]
    slug = os.environ.get("RENDER_GIT_REPO_SLUG")
    if slug:
        return f"https://raw.githubusercontent.com/{slug}/data/artifacts.json.gz"
    return None


def load_remote(url: str, timeout: float = 15) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "forecastiq"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:      # noqa: S310 (URL is configured, not user input)
        raw = resp.read()
    try:
        data = json.loads(gzip.decompress(raw))
    except (OSError, ValueError) as exc:
        raise ArtifactError("The downloaded bundle is not valid.") from exc
    return _check(data)


if __name__ == "__main__":
    path = make_bundle()
    print(f"bundle written: {path} ({path.stat().st_size / 1e6:.2f} MB)")
