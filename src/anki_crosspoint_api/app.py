"""The HTTP side: checks the token and runs one worker at a time."""

import hmac
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from flask import Flask, Response, abort, jsonify, request
from werkzeug.exceptions import HTTPException

from .config import ConfigError, load_config
from .formats import FormatError, read_answer_log

log = logging.getLogger(__name__)

MAX_LOG_BYTES = 1024 * 1024  # about 32,000 answers
MIN_TOKEN_CHARS = 32
WORKER_TIMEOUT_SECS = 240
LOCK_TIMEOUT_SECS = 30
KEPT_LOGS = 500


class WorkerError(Exception):
    pass


class Worker:
    """Anki allows one process on a collection, so jobs wait for each other."""

    def __init__(self, data_dir: Path, config_path: Path, shim: Path) -> None:
        self._data_dir = data_dir
        self._config_path = config_path
        self._shim = shim
        self._lock = threading.Lock()

    def run(self, job: str, path: Path) -> str:
        if not self._lock.acquire(timeout=LOCK_TIMEOUT_SECS):
            raise WorkerError("another sync is still running")
        try:
            done = subprocess.run(
                [sys.executable, "-m", "anki_crosspoint_api.worker", self._data_dir, self._config_path, job, path],
                env={**os.environ, "LD_PRELOAD": str(self._shim)},
                stdout=subprocess.PIPE,
                timeout=WORKER_TIMEOUT_SECS,
                text=True,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise WorkerError(f"{job} took over {WORKER_TIMEOUT_SECS} seconds") from error
        finally:
            self._lock.release()
        if done.returncode != 0:
            raise WorkerError(f"{job} failed; see the log above")
        return done.stdout


def create_app(data_dir: Path, config_path: Path, shim: Path, token: str) -> Flask:
    if len(token) < MIN_TOKEN_CHARS:
        raise ConfigError(f"READER_TOKEN must have at least {MIN_TOKEN_CHARS} characters")
    if not shim.is_file():
        raise ConfigError(f"{shim} does not exist; see README.md")
    load_config(config_path)  # fail at start rather than on the first sync
    data_dir.mkdir(parents=True, exist_ok=True)
    worker = Worker(data_dir, config_path, shim)
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_LOG_BYTES

    @app.before_request
    def check_token() -> None:
        if request.endpoint == "health":
            return
        given = request.headers.get("Authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
            abort(401)

    @app.errorhandler(HTTPException)
    def http_error(error: HTTPException) -> tuple[Response, int]:
        return jsonify(error=error.name), error.code or 500

    @app.errorhandler(WorkerError)
    def worker_error(error: WorkerError) -> tuple[Response, int]:
        log.error("%s", error)
        return jsonify(error=str(error)), 502

    @app.get("/healthz")
    def health() -> str:
        return "ok"

    @app.post("/api/v1/answers")
    def answers() -> Response | tuple[Response, int]:
        data = request.get_data()
        try:
            read_answer_log(data)
        except FormatError as error:
            return jsonify(error=str(error)), 400
        # The reader deletes its copy after a 200. Keep the original in case an
        # answer was skipped or something here turns out to be wrong.
        return jsonify(json.loads(worker.run("answers", _keep(data_dir / "answers", data))))

    @app.get("/api/v1/cards")
    def cards() -> Response:
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "cards.bin"
            worker.run("cards", path)
            return Response(path.read_bytes(), mimetype="application/octet-stream")

    return app


def _keep(folder: Path, data: bytes) -> Path:
    folder.mkdir(exist_ok=True)
    logs = sorted(folder.glob("*.log"))
    path = folder / f"{time.time_ns()}.log"
    path.write_bytes(data)
    # The reader sends its log until it gets through, a bit longer each time. Don't
    # let that push out the older ones.
    if logs and data.startswith(logs[-1].read_bytes()):
        logs.pop().unlink()
    for old in [*logs, path][:-KEPT_LOGS]:
        old.unlink(missing_ok=True)
    return path


def main() -> None:
    from waitress import serve

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = create_app(
        data_dir=Path(os.environ.get("DATA_DIR", "/data")),
        config_path=Path(os.environ.get("CONFIG_PATH", "config.toml")),
        shim=Path(os.environ.get("CLOCKSHIM", "/usr/local/lib/clockshim.so")),
        token=os.environ.get("READER_TOKEN", ""),
    )
    serve(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5000")),
        threads=4,
        # Waitress stores the whole body before Flask can check the token.
        max_request_body_size=MAX_LOG_BYTES + 1,
    )


if __name__ == "__main__":
    main()
