"""The installer's waits on what it has just started (the rehearsal of 2026-12-10).

Phase 3 waits for the database job's server before its installation script, and phase 5
asks the model runtime's `/api/tags` on loopback for the pins, retried while the runtime
it has just bootstrapped comes up. Each case runs against a real HTTP server on loopback.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from docsuri_ops.arrangement import installer
from docsuri_ops.local_models import MODEL_PINS


def _serve(bodies: list[bytes]) -> tuple[HTTPServer, str]:
    """A loopback server answering each GET with the next body (the last one repeats)."""
    answers = list(bodies)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the standard library's name
            body = answers.pop(0) if len(answers) > 1 else answers[0]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return None

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/api/tags"


def _tags(names: dict[str, str]) -> bytes:
    return json.dumps({"models": [{"name": n, "digest": d} for n, d in names.items()]}).encode()


def test_production_context_wires_the_model_runtime_query():
    source = installer.production_context.__code__.co_names
    assert "model_runtime_tags" in source


def test_the_pins_are_read_from_the_runtime():
    server, url = _serve([_tags(MODEL_PINS)])
    try:
        answer = installer.model_runtime_tags(url, seconds=5)
    finally:
        server.shutdown()
    assert {item["name"]: item["digest"] for item in answer["models"]} == MODEL_PINS


def test_a_runtime_still_loading_its_models_is_asked_again():
    first = dict(list(MODEL_PINS.items())[:1])
    server, url = _serve([_tags({}), _tags(first), _tags(MODEL_PINS)])
    try:
        answer = installer.model_runtime_tags(url, seconds=10, sleep=lambda _: None)
    finally:
        server.shutdown()
    assert {item["name"] for item in answer["models"]} == set(MODEL_PINS)


def test_no_runtime_answers_empty_within_its_bound():
    times = iter(range(0, 1000))
    answer = installer.model_runtime_tags("http://127.0.0.1:9/api/tags", seconds=3,
                                          sleep=lambda _: None, clock=lambda: next(times))
    assert answer == {}


def test_wait_until_answers_whether_it_became_ready():
    calls = iter([False, False, True])
    assert installer.wait_until(lambda: next(calls), seconds=10, sleep=lambda _: None)
    times = iter(range(0, 1000))
    assert not installer.wait_until(lambda: False, seconds=3, sleep=lambda _: None,
                                    clock=lambda: next(times))
