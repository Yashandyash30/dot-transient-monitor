"""NASA GCN Kafka consumer (Circulars + Notices) and REST Circular fetcher."""

from __future__ import annotations

import json
import logging
import os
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


def build_kafka_consumer(cfg: AppConfig, *, group_id: str | None = None):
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
        "group.id": group_id or cfg.gcn.get("consumer_group", "dot-alert-monitor-v1"),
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


def replay_kafka_notices(
    cfg: AppConfig,
    hours: float,
    on_alert: Callable[[ParsedAlert], None],
    *,
    topics: list[str] | None = None,
) -> dict:
    """Replay historical Kafka notices from (now - hours) to current high-watermark using an ephemeral group."""
    import confluent_kafka

    if topics:
        target_topics = [t.strip() for t in topics if t and t.strip()]
    else:
        target_topics = [t for t in cfg.gcn.get("topics", []) if t != "gcn.circulars"]
    if not target_topics:
        return {"topics": [], "messages_read": 0, "alerts_parsed": 0, "alerts_processed": 0}

    ephemeral_group = f"dot-alert-replay-{int(time.time())}-{os.getpid()}"
    consumer = build_kafka_consumer(cfg, group_id=ephemeral_group)
    enabled = cfg.enabled_categories
    patterns = cfg.filter_patterns
    start_ms = int((time.time() - float(hours) * 3600.0) * 1000)

    messages_read = 0
    alerts_parsed = 0
    alerts_processed = 0

    try:
        cluster_meta = consumer.list_topics(timeout=20)
        seek_reqs = []
        high_watermarks: dict[tuple[str, int], int] = {}

        for t_name in target_topics:
            t_meta = cluster_meta.topics.get(t_name)
            if t_meta is None or t_meta.error is not None:
                logger.warning("Replay topic unavailable on broker: %s", t_name)
                continue
            for part_id in sorted(t_meta.partitions.keys()):
                tp = confluent_kafka.TopicPartition(t_name, part_id)
                lo, hi = consumer.get_watermark_offsets(tp, timeout=15)
                if hi <= lo:
                    continue
                high_watermarks[(t_name, part_id)] = hi
                seek_reqs.append(confluent_kafka.TopicPartition(t_name, part_id, start_ms))

        if not seek_reqs:
            logger.info("No non-empty partitions found for replay topics: %s", target_topics)
            return {
                "topics": target_topics,
                "messages_read": 0,
                "alerts_parsed": 0,
                "alerts_processed": 0,
            }

        resolved = consumer.offsets_for_times(seek_reqs, timeout=20)
        active_tps = []
        remaining: dict[tuple[str, int], int] = {}
        for tp in resolved:
            hi = high_watermarks[(tp.topic, tp.partition)]
            if tp.offset is not None and tp.offset >= 0 and tp.offset < hi:
                active_tps.append(confluent_kafka.TopicPartition(tp.topic, tp.partition, tp.offset))
                remaining[(tp.topic, tp.partition)] = hi

        if not active_tps:
            logger.info("No messages within last %.1fh for topics: %s", hours, target_topics)
            return {
                "topics": target_topics,
                "messages_read": 0,
                "alerts_parsed": 0,
                "alerts_processed": 0,
            }

        consumer.assign(active_tps)
        logger.info(
            "Replaying %d partition(s) across %s from last %.1fh (ephemeral group %s)",
            len(active_tps),
            target_topics,
            hours,
            ephemeral_group,
        )

        empty_polls = 0
        while remaining and empty_polls < 10:
            msg = consumer.poll(timeout=1.5)
            if msg is None:
                empty_polls += 1
                continue
            if msg.error():
                if msg.error().code() == confluent_kafka.KafkaError._PARTITION_EOF:
                    remaining.pop((msg.topic(), msg.partition()), None)
                else:
                    logger.warning("Replay Kafka error: %s", msg.error())
                continue

            empty_polls = 0
            messages_read += 1
            t_name = msg.topic()
            part_id = msg.partition()
            off = msg.offset()
            raw_value = msg.value()

            if t_name == "gcn.circulars":
                try:
                    payload = json.loads(raw_value.decode("utf-8"))
                    alert = parse_circular(payload, patterns, enabled_categories=enabled)
                except Exception as exc:
                    logger.warning("Replay invalid JSON on gcn.circulars: %s", exc)
                    alert = None
            else:
                alert = parse_notice(t_name, raw_value, enabled_categories=enabled)

            if alert is not None:
                alerts_parsed += 1
                try:
                    on_alert(alert)
                    alerts_processed += 1
                except Exception:
                    logger.exception("Replay error handling alert %s", alert.source_id)

            hi = remaining.get((t_name, part_id))
            if hi is not None and off >= hi - 1:
                remaining.pop((t_name, part_id), None)

        return {
            "topics": target_topics,
            "messages_read": messages_read,
            "alerts_parsed": alerts_parsed,
            "alerts_processed": alerts_processed,
        }
    finally:
        try:
            consumer.close()
        except Exception:
            pass
