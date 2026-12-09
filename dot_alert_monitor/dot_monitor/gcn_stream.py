"""NASA GCN Kafka consumer (Circulars + Notices) and REST Circular fetcher."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Callable

import certifi
import requests

from .config import AppConfig
from .parser import ParsedAlert, parse_circular, parse_notice

logger = logging.getLogger(__name__)


def fetch_circular_rest(circular_id: int, cfg: AppConfig, timeout: int = 15) -> dict:
    """Fetch a single GCN Circular JSON via the public NASA GCN REST endpoint."""
    url_tpl = cfg.gcn.get("rest_circular_url", "https://gcn.nasa.gov/circulars/{circular_id}.json")
    url = url_tpl.format(circular_id=circular_id)
    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _event_search_queries(event_id: str) -> list[str]:
    """Return spaced and unspaced search variants for a transient ID."""
    raw = (event_id or "").strip()
    if not raw:
        return []
    compact = re.sub(r"\s+", "", raw)
    variants: list[str] = []
    m = re.match(r"^(GRB|EP|FRB|AT|SN|IceCube)[-_]?(\d{6,8}[A-Za-z]?)$", compact, re.IGNORECASE)
    if m:
        prefix, body = m.group(1), m.group(2)
        spaced = f"{prefix} {body}"
        for v in (spaced, compact):
            if v not in variants:
                variants.append(v)
    else:
        variants.append(raw)
        if compact not in variants:
            variants.append(compact)
    return variants


def search_circulars_for_event(event_id: str, cfg: AppConfig, timeout: int = 15) -> list[int]:
    """Search NASA GCN Circulars web archive for all circular IDs mentioning event_id."""
    search_url = cfg.gcn.get("search_circulars_url", "https://gcn.nasa.gov/circulars")
    found_ids: set[int] = set()
    for q in _event_search_queries(event_id):
        try:
            resp = requests.get(search_url, params={"query": f'"{q}"'}, timeout=timeout)
            resp.raise_for_status()
            for m in re.finditer(r"/circulars/(\d+)", resp.text):
                found_ids.add(int(m.group(1)))
        except Exception as exc:
            logger.warning("GCN circular search failed for %r: %s", q, exc)
    return sorted(found_ids)


def build_kafka_consumer(cfg: AppConfig):
    """Build a confluent_kafka Consumer with Python OAuth2 token callback (avoids static-curl CA issues)."""
    try:
        import confluent_kafka
    except ImportError as exc:
        raise RuntimeError(
            "confluent-kafka / gcn-kafka is not installed. Run: pip install gcn-kafka"
        ) from exc

    if not cfg.gcn_client_id or not cfg.gcn_client_secret:
        raise RuntimeError(
            "Missing GCN_CLIENT_ID / GCN_CLIENT_SECRET in environment or .env. "
            "Create free credentials at https://gcn.nasa.gov/quickstart"
        )

    domain = cfg.gcn.get("domain", "gcn.nasa.gov")
    token_url = f"https://auth.{domain}/oauth2/token"

    def oauth_cb(_config_str: str) -> tuple[str, float]:
        resp = requests.post(
            token_url,
            data={"grant_type": "client_credentials"},
            auth=(cfg.gcn_client_id, cfg.gcn_client_secret),
            timeout=15,
        )
        resp.raise_for_status()
        tok = resp.json()
        return tok["access_token"], time.time() + float(tok.get("expires_in", 3600))

    kafka_conf = {
        "bootstrap.servers": f"kafka.{domain}",
        "security.protocol": "sasl_ssl",
        "sasl.mechanisms": "OAUTHBEARER",
        "ssl.ca.location": certifi.where(),
        "group.id": cfg.gcn.get("consumer_group", "dot-alert-monitor-v1"),
        "auto.offset.reset": cfg.gcn.get("auto_offset_reset", "latest"),
        "enable.auto.commit": False,
        "oauth_cb": oauth_cb,
    }
    return confluent_kafka.Consumer(kafka_conf)


def run_kafka_consumer(cfg: AppConfig, on_alert: Callable[[ParsedAlert], None]) -> None:
    """Connect to NASA GCN Kafka and dispatch matching alerts to on_alert."""
    desired_topics = list(cfg.gcn.get("topics", ["gcn.circulars"]))
    enabled = cfg.enabled_categories
    patterns = cfg.filter_patterns

    backoff = 5
    while True:
        consumer = None
        try:
            consumer = build_kafka_consumer(cfg)

            try:
                available = set(consumer.list_topics(timeout=20).topics.keys())
                active_topics = [t for t in desired_topics if t in available]
                missing = [t for t in desired_topics if t not in available]
                if missing:
                    logger.warning("Skipping unavailable GCN Kafka topics: %s", missing)
                if not active_topics:
                    active_topics = ["gcn.circulars"]
            except Exception as exc:
                logger.warning("Could not list topics (%s); subscribing directly to %s", exc, desired_topics)
                active_topics = desired_topics

            consumer.subscribe(active_topics)
            logger.info("Subscribed to %d GCN Kafka topics: %s", len(active_topics), active_topics)
            backoff = 5

            while True:
                msg = consumer.poll(timeout=1.0)
                if msg is None:
                    continue
                if msg.error():
                    logger.error("Kafka message error: %s", msg.error())
                    continue

                topic = msg.topic()
                raw_value = msg.value()
                alert: ParsedAlert | None = None

                if topic == "gcn.circulars":
                    try:
                        payload = json.loads(raw_value.decode("utf-8"))
                    except Exception as exc:
                        logger.warning("Invalid JSON on gcn.circulars: %s", exc)
                        consumer.commit(msg)
                        continue
                    alert = parse_circular(payload, patterns, enabled_categories=enabled)
                else:
                    alert = parse_notice(topic, raw_value, enabled_categories=enabled)

                if alert is not None:
                    try:
                        on_alert(alert)
                    except Exception:
                        logger.exception("Error handling alert %s", alert.source_id)
                        continue

                consumer.commit(msg)

        except KeyboardInterrupt:
            logger.info("Shutting down GCN Kafka consumer.")
            break
        except Exception:
            logger.exception("GCN Kafka stream error; reconnecting in %ss", backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)
        finally:
            if consumer is not None:
                try:
                    consumer.close()
                except Exception:
                    pass
