"""The embedding client gives up in seconds, not minutes.

Found on the 2026-12-04 stall hunt.  The Titan embedding client was built
with botocore's defaults.  The memory-relevance step of every turn start
calls it on the four-worker turn pool, so with an endpoint that accepted the
connection and never answered, four turn starts held the pool for 308 s and a
fifth job waited 307 s for a worker.

The first test drives the real client against such an endpoint.
"""
import socket
import threading
import time

import pytest

from app.services import embedding_service as es
from app.utils.infra_errors import ServiceInfraError


@pytest.fixture
def silent_endpoint(monkeypatch, tmp_path):
    """A listener that accepts connections and never answers."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    held = []
    stop = threading.Event()

    def accept():
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                held.append(server.accept()[0])
            except OSError:
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    creds = tmp_path / "credentials"
    creds.write_text("[default]\naws_access_key_id = AKIDEXAMPLE\naws_secret_access_key = secret\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", f"http://127.0.0.1:{server.getsockname()[1]}")
    for var in ("AWS_PROFILE", "ZIYA_AWS_PROFILE", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(var, raising=False)
    yield held
    stop.set()
    thread.join()
    for conn in held:
        conn.close()
    server.close()


def test_a_silent_endpoint_is_given_up_on_within_the_bounds(silent_endpoint, monkeypatch):
    monkeypatch.setattr(es, "EMBED_READ_TIMEOUT_S", 1)
    monkeypatch.setattr(es, "EMBED_CONNECT_TIMEOUT_S", 1)
    provider = es.BedrockTitanProvider(aws_profile="default")
    t0 = time.monotonic()
    with pytest.raises(ServiceInfraError):     # reported as an outage, as before
        provider.embed_text("is this conversation about locks")
    elapsed = time.monotonic() - t0
    assert len(silent_endpoint) >= 1, "the request never reached the endpoint"
    # Two attempts of one second each plus backoff; botocore's defaults took
    # five attempts of sixty.
    assert elapsed < 15, f"held the caller for {elapsed:.0f} s"
    assert len(silent_endpoint) <= es.EMBED_MAX_ATTEMPTS


def test_shipped_bounds_keep_a_turn_start_well_under_a_minute():
    worst = es.EMBED_MAX_ATTEMPTS * max(es.EMBED_READ_TIMEOUT_S, es.EMBED_CONNECT_TIMEOUT_S)
    assert worst <= 30
