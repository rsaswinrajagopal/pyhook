"""The four Prometheus metrics, and how /metrics renders them."""

import os

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    multiprocess,
)

events_published_total = Counter(
    "events_published_total", "Events accepted by the API", ["event_type"]
)
delivery_attempts_total = Counter(
    "delivery_attempts_total", "Delivery attempts by outcome", ["result"]
)
deliveries_pending = Gauge(
    "deliveries_pending", "Deliveries waiting to be dispatched", multiprocess_mode="mostrecent"
)
delivery_duration_seconds = Histogram("delivery_duration_seconds", "Time spent on one POST")


def render_metrics() -> bytes:
    """Prometheus text for every PyHook process, not just this one."""
    # workers are separate processes; prometheus_client shares their numbers through files in this directory
    if "PROMETHEUS_MULTIPROC_DIR" not in os.environ:
        return generate_latest()
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry)
    return generate_latest(registry)
