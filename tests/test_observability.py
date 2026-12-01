import json
import logging
from uuid import UUID

from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from app.main import app
from app.observability import http_duration, http_requests


def test_prometheus_http_metrics_and_correlation(capsys):
    labels = ("GET", "/")
    requests = http_requests.labels(*labels, "200")._value.get()
    duration = http_duration.labels(*labels)._sum.get()
    with TestClient(app) as client:
        response = client.get("/?password=private-query", headers={
            "Authorization": "Bearer private-header", "X-Request-ID": "untrusted-id",
        })
        correlation = response.headers["X-Request-ID"]
        assert UUID(correlation).version == 4
        assert client.get("/missing/private-path").headers["X-Request-ID"] != correlation
        scrape = client.get("/metrics")
        assert client.get("/metrics").text == scrape.text

    assert scrape.headers["Content-Type"].startswith("text/plain; version=")
    families = {family.name: family for family in text_string_to_metric_families(scrape.text)}
    assert families["messageops_ws_active_connections"].type == "gauge"
    assert families["messageops_http_requests"].type == "counter"
    assert families["messageops_http_request_duration_seconds"].type == "histogram"
    assert http_requests.labels(*labels, "200")._value.get() == requests + 1
    assert http_duration.labels(*labels)._sum.get() > duration
    assert 'route="<unmatched>",status="404"' in scrape.text

    output = capsys.readouterr().out
    records = [json.loads(line) for line in output.splitlines()]
    event = next(record for record in records if record.get("request_id") == correlation)
    assert event["event"] == "http_request"
    assert event["service"] == "messageops"
    assert event["severity"] == "INFO"
    assert event["timestamp"].endswith("+00:00")
    assert (event["method"], event["route"], event["status"]) == ("GET", "/", 200)
    assert event["duration_ms"] >= 0
    assert {"application_started", "application_stopped"} <= {r["event"] for r in records}
    for secret in ("private-query", "private-header", "untrusted-id", "private-path"):
        assert secret not in output
        assert secret not in scrape.text


def test_server_logs_omit_access_urls_and_exception_details(capsys, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    with TestClient(app) as client:
        client.get("/")
        logging.getLogger("uvicorn.access").warning("GET /?token=private-url")
        try:
            raise RuntimeError("private-exception")
        except RuntimeError:
            logging.getLogger("uvicorn.error").exception("private-server-message")

    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [record["event"] for record in records] == ["server_error"]
    assert all("private" not in json.dumps(record) for record in records)
