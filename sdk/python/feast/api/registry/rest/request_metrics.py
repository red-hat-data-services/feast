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

"""HTTP request metrics for the Data Registry REST server.

These metrics are specific to Data Registry mode (``DATA_REGISTRY_ENABLED=true``).
They are created lazily, the first time the middleware is built, so importing
Feast or this module registers nothing in the Prometheus registry.
"""

import functools
import logging
import threading
import time
from typing import Iterable, NamedTuple, Optional

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    make_wsgi_app,
)
from prometheus_client.core import Metric
from prometheus_client.multiprocess import MultiProcessCollector
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

_METRIC_NAME_PREFIX = "data_registry_http_"

# Paths that are not user traffic (Kubernetes probes), so they are not counted.
_EXCLUDED_PATHS = frozenset({"/healthz"})

_STANDARD_HTTP_METHODS = frozenset(
    {"CONNECT", "DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "TRACE"}
)


class RequestMetrics(NamedTuple):
    requests_total: Counter
    request_duration_seconds: Histogram
    requests_in_flight: Gauge


@functools.lru_cache(maxsize=None)
def get_request_metrics() -> RequestMetrics:
    """Create the Data Registry request metrics once per process."""
    return RequestMetrics(
        requests_total=Counter(
            "data_registry_http_requests_total",
            "Total number of HTTP requests to the Data Registry",
            ["method", "route", "status_class"],
        ),
        request_duration_seconds=Histogram(
            "data_registry_http_request_duration_seconds",
            "Duration of HTTP requests to the Data Registry in seconds",
            ["method", "route", "status_class"],
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
        ),
        requests_in_flight=Gauge(
            "data_registry_http_requests_in_flight",
            "Number of HTTP requests currently being handled by the Data Registry",
            ["method"],
            multiprocess_mode="livesum",
        ),
    )


def _matched_route_template(scope: Scope) -> str:
    """Return FastAPI's matched route template, or a bounded fallback label."""
    route = scope.get("route")
    if route is None:
        return "unmatched"
    return (
        getattr(route, "path_format", None)
        or getattr(route, "path", None)
        or "unmatched"
    )


class DataRegistryRequestMetricsMiddleware:
    """Record request rate, duration, and concurrency for Data Registry HTTP."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.metrics = get_request_metrics()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in _EXCLUDED_PATHS:
            await self.app(scope, receive, send)
            return

        request_method = scope.get("method", "UNKNOWN").upper()
        method = request_method if request_method in _STANDARD_HTTP_METHODS else "OTHER"
        started_at = time.perf_counter()
        status_code = 500
        self.metrics.requests_in_flight.labels(method=method).inc()

        async def send_with_status(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        finally:
            # FastAPI populates scope["route"] while dispatching. Read it after
            # the downstream app has routed the request; included routers may
            # not appear as concrete paths in app.router.routes beforehand.
            route = _matched_route_template(scope)
            labels = {
                "method": method,
                "route": route,
                "status_class": f"{status_code // 100}xx",
            }
            try:
                self.metrics.requests_total.labels(**labels).inc()
                self.metrics.request_duration_seconds.labels(**labels).observe(
                    time.perf_counter() - started_at
                )
            except Exception:
                logger.debug(
                    "Failed to record Data Registry request metrics", exc_info=True
                )
            finally:
                self.metrics.requests_in_flight.labels(method=method).dec()


class DataRegistryMetricsCollector:
    """Yield only the Data Registry metric families from a source registry.

    Feast defines its own feature-server metrics when ``feast.metrics`` is
    imported, and they are exported (with zero values) even when nothing records
    them. This filter keeps them off the Data Registry ``/metrics`` endpoint.
    """

    def __init__(self, source: Optional[CollectorRegistry] = None) -> None:
        self._source = source

    def collect(self) -> Iterable[Metric]:
        source = self._source
        if source is None:
            source = CollectorRegistry()
            MultiProcessCollector(source)
        for family in source.collect():
            if family.name.startswith(_METRIC_NAME_PREFIX):
                yield family


def start_data_registry_metrics_server(port: int) -> None:
    """Serve only the Data Registry metrics at ``/metrics`` on *port*.

    Runs in a daemon thread in this process. Unlike
    ``feast.metrics.start_metrics_server`` there is no separate scrape process;
    the registry is small and low-traffic.
    """
    # Importing feast.metrics sets up the Prometheus multiprocess directory that
    # the metrics above are written to.
    from feast.metrics import _make_metrics_httpd

    registry = CollectorRegistry()
    registry.register(DataRegistryMetricsCollector())
    httpd = _make_metrics_httpd(port, make_wsgi_app(registry))
    threading.Thread(
        target=httpd.serve_forever, daemon=True, name="data-registry-metrics"
    ).start()
