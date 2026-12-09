"""SQLite state store for deduplication, canonical event grouping, and anti-spam tracking."""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .parser import extract_event_date, normalize_event_id, parse_utc_timestamp

STATUS_RANK = {
    "NOT_OBSERVABLE": 0,
    "MARGINAL": 1,
    "OBSERVABLE_TONIGHT": 2,
    "OBSERVABLE_NOW": 3,
}

# Spatio-temporal grouping constants
T0_MATCH_WINDOW_SEC = 30.0            # Burst T0 match (links trigger notices to GRB even across degree-scale shifts)
NO_COORD_WINDOW_SEC = 120.0
COORD_WINDOW_SEC = 300.0
MIN_MATCH_RADIUS_DEG = 60.0 / 3600.0  # 60 arcsec floor
MAX_MATCH_RADIUS_DEG = 3.0            # 3 deg cap
FALLBACK_ERROR_ARCSEC = 15.0 * 60.0   # 15 arcmin fallback when coords present but error is NULL


def _explicit_grb_name(eid: str | None) -> str | None:
    s = normalize_event_id(eid or "")
    if s.startswith("grb") and len(s) >= 9 and s[3:9].isdigit():
        return s
    return None


def angular_separation_deg(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    """Great-circle angular separation in degrees (haversine)."""
    r1, d1 = math.radians(ra1), math.radians(dec1)
    r2, d2 = math.radians(ra2), math.radians(dec2)
    sin_d = math.sin((d2 - d1) / 2.0)
    sin_r = math.sin((r2 - r1) / 2.0)
    a = sin_d * sin_d + math.cos(d1) * math.cos(d2) * sin_r * sin_r
    return math.degrees(2.0 * math.asin(min(1.0, math.sqrt(max(0.0, a)))))


def _json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return [str(x) for x in val if x] if isinstance(val, list) else []
    except Exception:
        return []


def _merge_unique(existing: list[str], incoming: list[str], key_fn=str.lower) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in (*existing, *incoming):
        s = (item or "").strip()
        if not s:
            continue
        k = key_fn(s)
        if k and k not in seen:
            seen.add(k)
            out.append(s)
    return out


class StateStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen_messages (
                source_id TEXT PRIMARY KEY,
                source_type TEXT NOT NULL,
                category TEXT,
                event_id TEXT,
                overall_status TEXT,
                received_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                ra_deg REAL,
                dec_deg REAL,
                error_arcsec REAL,
                overall_status TEXT,
                was_notified INTEGER NOT NULL DEFAULT 0,
                report_file TEXT,
                last_source_id TEXT,
                summary_json TEXT,
                updated_at TEXT NOT NULL,
                event_date TEXT,
                trigger_time_utc TEXT,
                aliases_json TEXT NOT NULL DEFAULT '[]',
                instruments_json TEXT NOT NULL DEFAULT '[]',
                alert_count INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS event_alerts (
                source_id TEXT PRIMARY KEY,
                canonical_event_id TEXT NOT NULL REFERENCES events(event_id) ON DELETE CASCADE,
                raw_event_id TEXT NOT NULL,
                source_type TEXT NOT NULL,
                instrument TEXT,
                title TEXT,
                url TEXT,
                submitter TEXT,
                ra_deg REAL,
                dec_deg REAL,
                error_arcsec REAL,
                trigger_time_utc TEXT,
                received_at TEXT NOT NULL,
                raw_text TEXT,
                report_path TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_event_alerts_canonical ON event_alerts(canonical_event_id);

            CREATE TABLE IF NOT EXISTS event_aliases (
                norm_alias TEXT PRIMARY KEY,
                raw_alias TEXT NOT NULL,
                canonical_event_id TEXT NOT NULL REFERENCES events(event_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_event_aliases_canonical ON event_aliases(canonical_event_id);

            CREATE TABLE IF NOT EXISTS topic_state (
                topic TEXT PRIMARY KEY,
                last_processed_utc TEXT NOT NULL
            );
            """
        )
        # Safe additive migrations for pre-existing DBs
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(events)").fetchall()
        }
        migrations = [
            ("was_notified", "INTEGER NOT NULL DEFAULT 0"),
            ("event_date", "TEXT"),
            ("trigger_time_utc", "TEXT"),
            ("aliases_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("instruments_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("alert_count", "INTEGER NOT NULL DEFAULT 1"),
        ]
        for col_name, col_def in migrations:
            if col_name not in cols:
                self._conn.execute(f"ALTER TABLE events ADD COLUMN {col_name} {col_def}")

        alert_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(event_alerts)").fetchall()
        }
        for col_name, col_def in (("raw_text", "TEXT"), ("report_path", "TEXT")):
            if col_name not in alert_cols:
                self._conn.execute(f"ALTER TABLE event_alerts ADD COLUMN {col_name} {col_def}")

        # Backfill event_date and event_aliases for pre-existing rows
        existing = self._conn.execute(
            "SELECT event_id, event_date, trigger_time_utc, aliases_json FROM events"
        ).fetchall()
        for row in existing:
            eid = row["event_id"]
            ev_date = row["event_date"] or extract_event_date(eid, row["trigger_time_utc"])
            aliases = _merge_unique(_json_list(row["aliases_json"]), [eid], normalize_event_id)
            if ev_date != row["event_date"] or json.dumps(aliases) != row["aliases_json"]:
                self._conn.execute(
                    "UPDATE events SET event_date = ?, aliases_json = ? WHERE event_id = ?",
                    (ev_date, json.dumps(aliases), eid),
                )
            for al in aliases:
                norm = normalize_event_id(al)
                if norm:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO event_aliases (norm_alias, raw_alias, canonical_event_id) VALUES (?, ?, ?)",
                        (norm, al, eid),
                    )
        self._conn.commit()

    def is_seen(self, source_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM seen_messages WHERE source_id = ?", (source_id,)
        ).fetchone()
        return row is not None

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM events WHERE event_id = ?", (event_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_event_alerts(self, canonical_event_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM event_alerts
            WHERE canonical_event_id = ?
            ORDER BY COALESCE(trigger_time_utc, received_at) DESC, received_at DESC
            """,
            (canonical_event_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def resolve_canonical_event(
        self,
        event_id: str,
        *,
        aliases: list[str] | None = None,
        ra_deg: float | None = None,
        dec_deg: float | None = None,
        error_arcsec: float | None = None,
        trigger_time_utc: str | None = None,
    ) -> str:
        """Resolve incoming alert to an existing canonical event_id or return event_id if new.

        Priority:
          1. Normalized event_id match in event_aliases / events.
          2. Subject/alias cross-reference match in event_aliases.
          3. Spatio-temporal match:
             - Either lacks coords: |Δt| <= 120s
             - Both have coords: |Δt| <= 300s and sep <= min(max(r1+r2, 60"), 3.0 deg)
               (15' fallback if error_arcsec is NULL).
        """
        # 1. Normalized primary ID match
        norm_primary = normalize_event_id(event_id)
        if norm_primary:
            row = self._conn.execute(
                "SELECT canonical_event_id FROM event_aliases WHERE norm_alias = ?",
                (norm_primary,),
            ).fetchone()
            if row:
                return str(row["canonical_event_id"])
        if self.get_event(event_id) is not None:
            return event_id

        # 2. Cross-referenced aliases match
        for al in aliases or []:
            norm = normalize_event_id(al)
            if not norm or norm == norm_primary:
                continue
            row = self._conn.execute(
                "SELECT canonical_event_id FROM event_aliases WHERE norm_alias = ?",
                (norm,),
            ).fetchone()
            if row:
                return str(row["canonical_event_id"])

        # 3. Spatio-temporal match
        inc_dt = parse_utc_timestamp(trigger_time_utc)
        if inc_dt is not None:
            has_inc_coords = ra_deg is not None and dec_deg is not None
            r1_deg = (
                (error_arcsec if error_arcsec is not None else FALLBACK_ERROR_ARCSEC) / 3600.0
                if has_inc_coords
                else 0.0
            )
            candidates = self._conn.execute(
                """
                SELECT event_id, ra_deg, dec_deg, error_arcsec, trigger_time_utc
                FROM events
                WHERE trigger_time_utc IS NOT NULL
                ORDER BY trigger_time_utc DESC
                LIMIT 200
                """
            ).fetchall()

            best_t0_match: tuple[float, str] | None = None
            best_coord_match: tuple[float, float, str] | None = None
            best_time_match: tuple[float, str] | None = None
            inc_grb = _explicit_grb_name(event_id)
            for cand in candidates:
                cand_dt = parse_utc_timestamp(cand["trigger_time_utc"])
                if cand_dt is None:
                    continue
                dt_sec = abs((inc_dt - cand_dt).total_seconds())
                cand_id = str(cand["event_id"])
                cand_grb = _explicit_grb_name(cand_id)

                # Burst T0 match within ±30s (unless two distinct named GRBs)
                if dt_sec <= T0_MATCH_WINDOW_SEC and not (inc_grb and cand_grb and inc_grb != cand_grb):
                    score_t0 = (dt_sec, cand_id)
                    if best_t0_match is None or score_t0 < best_t0_match:
                        best_t0_match = score_t0

                has_cand_coords = cand["ra_deg"] is not None and cand["dec_deg"] is not None

                if has_inc_coords and has_cand_coords:
                    if dt_sec > COORD_WINDOW_SEC:
                        continue
                    r2_deg = (
                        cand["error_arcsec"]
                        if cand["error_arcsec"] is not None
                        else FALLBACK_ERROR_ARCSEC
                    ) / 3600.0
                    thresh_deg = min(max(r1_deg + r2_deg, MIN_MATCH_RADIUS_DEG), MAX_MATCH_RADIUS_DEG)
                    sep_deg = angular_separation_deg(
                        ra_deg, dec_deg, float(cand["ra_deg"]), float(cand["dec_deg"])
                    )
                    if sep_deg <= thresh_deg:
                        score = (sep_deg, dt_sec, cand_id)
                        if best_coord_match is None or score < best_coord_match:
                            best_coord_match = score
                else:
                    if dt_sec <= NO_COORD_WINDOW_SEC:
                        score_t = (dt_sec, cand_id)
                        if best_time_match is None or score_t < best_time_match:
                            best_time_match = score_t

            if best_t0_match is not None:
                return best_t0_match[1]
            if best_coord_match is not None:
                return best_coord_match[2]
            if best_time_match is not None:
                return best_time_match[1]

        return event_id

    def should_notify_update(
        self,
        event_id: str,
        new_status: str,
        new_error_arcsec: float | None,
        min_error_shrink_fraction: float = 0.30,
    ) -> tuple[bool, str]:
        """Anti-spam guard: alert once per event, re-alert only on >=30% error shrink or status upgrade."""
        prev = self.get_event(event_id)
        if prev is None or not prev.get("was_notified"):
            return True, "new_event"

        prev_rank = STATUS_RANK.get(prev.get("overall_status") or "", -1)
        new_rank = STATUS_RANK.get(new_status, -1)
        if new_rank > prev_rank:
            return True, "status_upgraded"

        prev_err = prev.get("error_arcsec")
        if new_error_arcsec is not None and new_error_arcsec > 0:
            if prev_err is None:
                return True, f"error_added ({new_error_arcsec:.1f}\")"
            if prev_err > 0:
                shrink = (prev_err - new_error_arcsec) / prev_err
                if shrink >= min_error_shrink_fraction:
                    return True, f"error_refined ({prev_err:.1f}\" -> {new_error_arcsec:.1f}\", -{shrink*100:.0f}%)"

        return False, "duplicate_or_no_improvement"

    def record_message(
        self,
        source_id: str,
        source_type: str,
        category: str | None,
        event_id: str | None,
        overall_status: str | None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            """
            INSERT OR REPLACE INTO seen_messages
            (source_id, source_type, category, event_id, overall_status, received_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (source_id, source_type, category, event_id, overall_status, now),
        )
        self._conn.commit()

    def link_alert(
        self,
        *,
        canonical_event_id: str,
        source_id: str,
        raw_event_id: str,
        source_type: str,
        instrument: str | None = None,
        title: str | None = None,
        url: str | None = None,
        submitter: str | None = None,
        ra_deg: float | None = None,
        dec_deg: float | None = None,
        error_arcsec: float | None = None,
        trigger_time_utc: str | None = None,
        aliases: list[str] | None = None,
        raw_text: str | None = None,
        report_path: str | None = None,
    ) -> int:
        """Record a linked circular/notice under canonical_event_id and register aliases."""
        now = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            """
            INSERT OR REPLACE INTO event_alerts
            (source_id, canonical_event_id, raw_event_id, source_type, instrument,
             title, url, submitter, ra_deg, dec_deg, error_arcsec, trigger_time_utc,
             received_at, raw_text, report_path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source_id,
                canonical_event_id,
                raw_event_id,
                source_type,
                instrument,
                title,
                url,
                submitter,
                ra_deg,
                dec_deg,
                error_arcsec,
                trigger_time_utc,
                now,
                raw_text,
                report_path,
            ),
        )
        for al in _merge_unique([canonical_event_id, raw_event_id], aliases or [], normalize_event_id):
            norm = normalize_event_id(al)
            if norm:
                self._conn.execute(
                    "INSERT OR IGNORE INTO event_aliases (norm_alias, raw_alias, canonical_event_id) VALUES (?, ?, ?)",
                    (norm, al, canonical_event_id),
                )
        cnt = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM event_alerts WHERE canonical_event_id = ?",
                (canonical_event_id,),
            ).fetchone()[0]
        )
        self._conn.execute(
            "UPDATE events SET alert_count = ? WHERE event_id = ?",
            (cnt, canonical_event_id),
        )
        self._conn.commit()
        return cnt

    def upsert_event(
        self,
        event_id: str,
        category: str,
        ra_deg: float | None,
        dec_deg: float | None,
        error_arcsec: float | None,
        overall_status: str,
        report_file: str | None,
        source_id: str,
        was_notified: bool = False,
        summary: dict[str, Any] | None = None,
        *,
        event_date: str | None = None,
        trigger_time_utc: str | None = None,
        aliases: list[str] | None = None,
        instrument: str | None = None,
        is_human_refined: bool = False,
    ) -> dict[str, Any]:
        """Upsert canonical event, promoting tightest localization (or HITL refinement at same tier)."""
        prev = self.get_event(event_id)

        # Promote tightest localization (new coords replacing None, strictly smaller error, or HITL at same tier)
        best_ra, best_dec, best_err = ra_deg, dec_deg, error_arcsec
        if prev is not None and prev.get("ra_deg") is not None and prev.get("dec_deg") is not None:
            prev_err = prev.get("error_arcsec")
            incoming_has_coords = ra_deg is not None and dec_deg is not None
            promote = False
            if incoming_has_coords:
                if error_arcsec is not None and (
                    prev_err is None
                    or error_arcsec < prev_err
                    or (is_human_refined and error_arcsec <= prev_err)
                ):
                    promote = True
            if not promote:
                best_ra = prev["ra_deg"]
                best_dec = prev["dec_deg"]
                best_err = prev_err

        # Preserve existing real observability status/report if incoming is NO_COORDS / ERR_TOO_LARGE
        final_status = overall_status
        final_report = report_file
        final_summary_json = json.dumps(summary or {})
        if prev is not None:
            if overall_status in ("NO_COORDS", "ERR_TOO_LARGE") and prev.get("overall_status") in STATUS_RANK:
                final_status = prev["overall_status"]
                final_report = prev.get("report_file") or report_file
                if not summary and prev.get("summary_json"):
                    final_summary_json = prev["summary_json"]
            elif final_report is None:
                final_report = prev.get("report_file")

        # Keep earliest trigger_time_utc & canonical event_date (never updated_at)
        best_trig = trigger_time_utc
        if prev is not None and prev.get("trigger_time_utc"):
            prev_dt = parse_utc_timestamp(prev["trigger_time_utc"])
            new_dt = parse_utc_timestamp(trigger_time_utc)
            if prev_dt is not None and (new_dt is None or prev_dt <= new_dt):
                best_trig = prev["trigger_time_utc"]
            elif best_trig is None:
                best_trig = prev["trigger_time_utc"]

        best_date = (
            (prev.get("event_date") if prev else None)
            or event_date
            or extract_event_date(event_id, best_trig)
        )

        merged_aliases = _merge_unique(
            _json_list(prev.get("aliases_json")) if prev else [],
            [event_id, *(aliases or [])],
            normalize_event_id,
        )
        merged_instruments = _merge_unique(
            _json_list(prev.get("instruments_json")) if prev else [],
            [instrument] if instrument else [],
            str.lower,
        )
        notified_flag = 1 if (was_notified or (prev and prev.get("was_notified"))) else 0
        alert_count = int(prev.get("alert_count") or 1) if prev else 1
        now = datetime.now(timezone.utc).isoformat()

        if prev is None:
            self._conn.execute(
                """
                INSERT INTO events
                (event_id, category, ra_deg, dec_deg, error_arcsec, overall_status,
                 was_notified, report_file, last_source_id, summary_json, updated_at,
                 event_date, trigger_time_utc, aliases_json, instruments_json, alert_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    category,
                    best_ra,
                    best_dec,
                    best_err,
                    final_status,
                    notified_flag,
                    final_report,
                    source_id,
                    final_summary_json,
                    now,
                    best_date,
                    best_trig,
                    json.dumps(merged_aliases),
                    json.dumps(merged_instruments),
                    alert_count,
                ),
            )
        else:
            self._conn.execute(
                """
                UPDATE events
                SET category = ?, ra_deg = ?, dec_deg = ?, error_arcsec = ?,
                    overall_status = ?, was_notified = ?, report_file = ?,
                    last_source_id = ?, summary_json = ?, updated_at = ?,
                    event_date = ?, trigger_time_utc = ?, aliases_json = ?,
                    instruments_json = ?, alert_count = ?
                WHERE event_id = ?
                """,
                (
                    category,
                    best_ra,
                    best_dec,
                    best_err,
                    final_status,
                    notified_flag,
                    final_report,
                    source_id,
                    final_summary_json,
                    now,
                    best_date,
                    best_trig,
                    json.dumps(merged_aliases),
                    json.dumps(merged_instruments),
                    alert_count,
                    event_id,
                ),
            )

        for al in merged_aliases:
            norm = normalize_event_id(al)
            if norm:
                self._conn.execute(
                    "INSERT OR IGNORE INTO event_aliases (norm_alias, raw_alias, canonical_event_id) VALUES (?, ?, ?)",
                    (norm, al, event_id),
                )
        self._conn.commit()
        return self.get_event(event_id) or {}

    def recent_events(self, limit: int = 50, *, include_alerts: bool = False) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM events
            ORDER BY COALESCE(event_date, '') DESC,
                     COALESCE(trigger_time_utc, '') DESC,
                     updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        events = [dict(r) for r in rows]
        if include_alerts and events:
            ids = [ev["event_id"] for ev in events]
            placeholders = ",".join("?" for _ in ids)
            alert_rows = self._conn.execute(
                f"""
                SELECT * FROM event_alerts
                WHERE canonical_event_id IN ({placeholders})
                ORDER BY COALESCE(trigger_time_utc, received_at) DESC, received_at DESC
                """,
                ids,
            ).fetchall()
            by_ev: dict[str, list[dict[str, Any]]] = {}
            for ar in alert_rows:
                d = dict(ar)
                by_ev.setdefault(d["canonical_event_id"], []).append(d)
            for ev in events:
                ev["linked_alerts"] = by_ev.get(ev["event_id"], [])
        return events

    def record_topic_processed(self, topic: str, processed_utc: str | None = None) -> None:
        ts = processed_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            """
            INSERT INTO topic_state (topic, last_processed_utc)
            VALUES (?, ?)
            ON CONFLICT(topic) DO UPDATE SET last_processed_utc = excluded.last_processed_utc
            """,
            (topic, ts),
        )
        self._conn.commit()

    def get_topic_last_processed(self, topic: str) -> str | None:
        row = self._conn.execute(
            "SELECT last_processed_utc FROM topic_state WHERE topic = ?",
            (topic,),
        ).fetchone()
        return str(row["last_processed_utc"]) if row else None

    def update_event_visibility(
        self,
        event_id: str,
        overall_status: str,
        summary: dict[str, Any],
    ) -> None:
        """Refresh computed observability status & summary for periodic dashboard updates."""
        self._conn.execute(
            "UPDATE events SET overall_status = ?, summary_json = ? WHERE event_id = ?",
            (overall_status, json.dumps(summary), event_id),
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()
