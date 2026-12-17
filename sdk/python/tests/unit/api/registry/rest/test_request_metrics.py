# Copyright 2026 The Feast Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import http.client
import subprocess
import sys
import threading
from unittest.mock import Mock, call

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.responses import Response
from fastapi.testclient import TestClient
from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    generate_latest,
    make_wsgi_app,
)
from prometheus_client.multiprocess import MultiProcessCollector

from feast import metrics
from feast.api.registry.rest import request_metrics
from feast.api.registry.rest.request_metrics import (
    DataRegistryRequestMetricsMiddleware,
    RequestMetrics,
    get_request_metrics,
)


def _patch_request_metrics(
    monkeypatch: pytest.MonkeyPatch,
    request_counter: Mock,
    request_duration: Mock,
    requests_in_flight: Mock,
) -> None:
    monkeypatch.setattr(
        request_metrics,
        "get_request_metrics",
        lambda: RequestMetrics(request_counter, request_duration, requests_in_flight),
    )


@pytest.mark.parametrize(
    ("method", "status_code", "status_class"),
    [
        ("GET", 200, "2xx"),
        ("PATCH", 302, "3xx"),
        ("POST", 403, "4xx"),
        ("DELETE", 503, "5xx"),
    ],
)
def test_request_metrics_use_bounded_labels(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    status_code: int,
    status_class: str,
) -> None:
    request_counter = Mock()
    request_duration = Mock()
    requests_in_flight = Mock()
    _patch_request_metrics(
        monkeypatch, request_counter, request_duration, requests_in_flight
    )

    router = APIRouter()

    async def get_namespace() -> Response:
        return Response(status_code=status_code)

    router.add_api_route(
        "/v1/{project}/namespaces/{namespace}", get_namespace, methods=[method]
    )
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(DataRegistryRequestMetricsMiddleware)
    response = TestClient(app).request(
        method,
        "/v1/customer-a/namespaces/namespace-b",
        params={"token": "must-not-be-a-label"},
    )
    assert response.status_code == status_code

    expected_labels = {
        "method": method,
        "route": "/v1/{project}/namespaces/{namespace}",
        "status_class": status_class,
    }
    request_counter.labels.assert_called_once_with(**expected_labels)
    request_counter.labels.return_value.inc.assert_called_once_with()
    request_duration.labels.assert_called_once_with(**expected_labels)
    request_duration.labels.return_value.observe.assert_called_once()
    assert requests_in_flight.labels.call_args_list == [
        call(method=method),
        call(method=method),
    ]
    requests_in_flight.labels.return_value.inc.assert_called_once_with()
    requests_in_flight.labels.return_value.dec.assert_called_once_with()


def test_health_probe_path_is_not_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_counter = Mock()
    request_duration = Mock()
    requests_in_flight = Mock()
    _patch_request_metrics(
        monkeypatch, request_counter, request_duration, requests_in_flight
    )

    app = FastAPI()

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/v1/things")
    def things() -> dict:
        return {}

    app.add_middleware(DataRegistryRequestMetricsMiddleware)
    client = TestClient(app)

    assert client.get("/healthz").status_code == 200
    request_counter.labels.assert_not_called()
    request_duration.labels.assert_not_called()
    requests_in_flight.labels.assert_not_called()

    assert client.get("/v1/things").status_code == 200
    request_counter.labels.assert_called_once_with(
        method="GET", route="/v1/things", status_class="2xx"
    )


def test_unmatched_routes_do_not_use_raw_paths_as_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_counter = Mock()
    request_duration = Mock()
    requests_in_flight = Mock()
    _patch_request_metrics(
        monkeypatch, request_counter, request_duration, requests_in_flight
    )

    app = FastAPI()
    app.add_middleware(DataRegistryRequestMetricsMiddleware)
    response = TestClient(app).request(
        "CUSTOM-customer-a", "/private/customer-a/unknown"
    )
    assert response.status_code == 404

    expected_labels = {
        "method": "OTHER",
        "route": "unmatched",
        "status_class": "4xx",
    }
    request_counter.labels.assert_called_once_with(**expected_labels)
    request_duration.labels.assert_called_once_with(**expected_labels)
    assert requests_in_flight.labels.call_args_list == [
        call(method="OTHER"),
        call(method="OTHER"),
    ]


def test_request_metrics_export_expected_names_and_seconds() -> None:
    registry = CollectorRegistry()
    MultiProcessCollector(registry)
    labels = {
        "method": "GET",
        "route": "/v1/{project}/namespaces/{collection}",
        "status_class": "2xx",
    }

    real = get_request_metrics()
    real.requests_total.labels(**labels).inc()
    real.request_duration_seconds.labels(**labels).observe(0.025)
    # Each test that writes the real in-flight gauge uses its own method label:
    # xdist workers share one Prometheus directory and this gauge sums across them.
    real.requests_in_flight.labels(method="HEAD").set(1)

    exposition = generate_latest(registry).decode()
    assert "# TYPE data_registry_http_requests_total counter" in exposition
    assert (
        'data_registry_http_requests_total{method="GET",route="/v1/{project}/namespaces/{collection}",'
        'status_class="2xx"} 1.0'
    ) in exposition
    assert "# TYPE data_registry_http_request_duration_seconds histogram" in exposition
    assert (
        'data_registry_http_request_duration_seconds_bucket{le="0.025",method="GET",'
        'route="/v1/{project}/namespaces/{collection}",status_class="2xx"} 1.0'
    ) in exposition
    assert (
        'data_registry_http_request_duration_seconds_sum{method="GET",'
        'route="/v1/{project}/namespaces/{collection}",status_class="2xx"} 0.025'
    ) in exposition
    assert "# TYPE data_registry_http_requests_in_flight gauge" in exposition
    assert 'data_registry_http_requests_in_flight{method="HEAD"} 1.0' in exposition
    assert "customer-a" not in exposition


def test_request_metrics_are_exposed_by_metrics_http_endpoint() -> None:
    labels = {
        "method": "GET",
        "route": "/v1/{project}/metrics-endpoint",
        "status_class": "2xx",
    }
    real = get_request_metrics()
    real.requests_total.labels(**labels).inc()
    real.request_duration_seconds.labels(**labels).observe(0.025)
    real.requests_in_flight.labels(method="OPTIONS").set(1)

    registry = CollectorRegistry()
    MultiProcessCollector(registry)
    httpd = metrics._make_metrics_httpd(0, make_wsgi_app(registry))
    server = threading.Thread(target=httpd.serve_forever, daemon=True)
    server.start()
    connection = http.client.HTTPConnection(
        "127.0.0.1", httpd.server_address[1], timeout=30
    )
    try:
        connection.request("GET", "/metrics")
        response = connection.getresponse()
        exposition = response.read().decode()

        assert response.status == 200
        assert (
            'data_registry_http_requests_total{method="GET",'
            'route="/v1/{project}/metrics-endpoint",status_class="2xx"} '
        ) in exposition
        assert (
            'data_registry_http_request_duration_seconds_sum{method="GET",'
            'route="/v1/{project}/metrics-endpoint",status_class="2xx"} '
        ) in exposition
        assert 'data_registry_http_requests_in_flight{method="OPTIONS"} ' in exposition
    finally:
        connection.close()
        httpd.shutdown()
        httpd.server_close()
        server.join(timeout=5)


def test_importing_feast_metrics_does_not_register_data_registry_metrics() -> None:
    """Plain Feast must not expose Data Registry metrics; they are created lazily."""
    code = (
        "import feast.metrics\n"
        "from prometheus_client import generate_latest\n"
        "assert 'data_registry' not in generate_latest().decode()\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=180
    )
    assert result.returncode == 0, result.stderr


def test_collector_exports_only_data_registry_metrics() -> None:
    source = CollectorRegistry()
    Counter("data_registry_http_requests", "dr", registry=source).inc()
    Counter("feast_online_features_request", "feast", registry=source).inc()
    Gauge("feast_feature_server_cpu_usage", "feast", registry=source).set(0)

    registry = CollectorRegistry()
    registry.register(request_metrics.DataRegistryMetricsCollector(source))
    exposition = generate_latest(registry).decode()

    assert "data_registry_http_requests_total" in exposition
    assert "feast_" not in exposition


def test_data_registry_metrics_server_hides_feast_metrics() -> None:
    """The real endpoint serves Data Registry metrics but not the Feast ones that
    ``feast.metrics`` defines at import time."""
    code = (
        "import socket, urllib.request\n"
        "import feast.metrics\n"
        "from feast.api.registry.rest import request_metrics as rm\n"
        "rm.get_request_metrics().requests_total.labels(\n"
        "    method='GET', route='/x', status_class='2xx').inc()\n"
        "s = socket.socket(); s.bind(('', 0)); port = s.getsockname()[1]; s.close()\n"
        "rm.start_data_registry_metrics_server(port)\n"
        "body = urllib.request.urlopen(\n"
        "    f'http://127.0.0.1:{port}/metrics', timeout=30).read().decode()\n"
        "assert 'data_registry_http_requests_total' in body, body\n"
        "assert 'feast_' not in body, body\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=180
    )
    assert result.returncode == 0, result.stderr
