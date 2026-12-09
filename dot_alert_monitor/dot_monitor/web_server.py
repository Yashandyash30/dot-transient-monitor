"""Lightweight local HTTP server serving reports/ + cached /api/weather & /api/allsky proxies."""

from __future__ import annotations

import concurrent.futures
import functools
import html as html_lib
import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import load_config

logger = logging.getLogger(__name__)

DOT_WEATHER_URL = "http://117.240.206.212:4444/api/live-weather/"
DOT_ALLSKY_DAY_URL = "http://117.240.206.212:4444/static/images/day_allsky_latest.jpg"
DOT_ALLSKY_NIGHT_URL = "http://117.240.206.212:4444/static/images/dot_allsky_05.jpg"
DFOT_WEATHER_URL = "http://172.20.2.44/weewx/ws.php"
# Live JPEG feed backing http://172.20.2.67/live.html (Starlight Xpress Oculus)
DFOT_ALLSKY_URL = "http://172.20.2.67:8080/image/current"

WEATHER_CACHE_TTL_SEC = 60.0
STALE_AFTER_SEC = 300.0
ALLSKY_CACHE_TTL_SEC = 60.0
STATION_TIMEOUT_SEC = 4.0
ALLSKY_TIMEOUT_SEC = 5.0

_CARDINALS = (
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
)

_direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_weather_lock = threading.Lock()
_weather_fetch_lock = threading.Lock()
_weather_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_last_good_station: dict[str, dict[str, Any]] = {}
_last_good_ts: dict[str, float] = {}

_allsky_lock = threading.Lock()
_allsky_fetch_lock = threading.Lock()
_allsky_cache: dict[str, dict[str, Any]] = {}


def _is_devasthal_daytime() -> bool:
    """Quick solar altitude check at Devasthal (29.3609N, 79.6843E); True if Sun >= -2 deg."""
    now = datetime.now(timezone.utc)
    doy = now.timetuple().tm_yday
    ut_h = now.hour + now.minute / 60.0 + now.second / 3600.0
    decl = math.radians(23.44 * math.sin(math.radians(360.0 * (284 + doy) / 365.0)))
    lat = math.radians(29.3609444)
    lst_h = (ut_h + 79.6843333 / 15.0) % 24.0
    ha = math.radians((lst_h - 12.0) * 15.0)
    sin_alt = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(ha)
    alt_deg = math.degrees(math.asin(max(-1.0, min(1.0, sin_alt))))
    return alt_deg >= -2.0


def _probe_image_url(url: str, timeout: float = 3.0) -> bool:
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "DOT-Monitor/1.0"})
        resp = _direct_opener.open(req, timeout=timeout)
        ctype = (resp.headers.get("Content-Type") or "").lower()
        return resp.status == 200 and ctype.startswith("image/")
    except Exception:
        return False


def _deg_to_cardinal(deg: float | None) -> str | None:
    if deg is None:
        return None
    idx = int(((deg % 360.0) + 11.25) // 22.5) % 16
    return _CARDINALS[idx]


def _compute_observing_status(
    *,
    humidity: float | None,
    dew_spread_c: float | None,
    wind_speed: float | None,
    rain_rate: float | None = None,
) -> str:
    """Apply DOT DWS gauge thresholds: Red (no_obs) > Orange (warning) > Green (safe)."""
    if rain_rate is not None and rain_rate > 0.0:
        return "no_obs"
    if humidity is not None and humidity > 80.0:
        return "no_obs"
    if dew_spread_c is not None and dew_spread_c <= 1.0:
        return "no_obs"
    if wind_speed is not None and wind_speed >= 15.0:
        return "no_obs"
    if humidity is not None and humidity > 60.0:
        return "warning"
    if dew_spread_c is not None and dew_spread_c <= 3.0:
        return "warning"
    if wind_speed is not None and wind_speed >= 10.0:
        return "warning"
    return "safe"


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _fetch_dot_weather(timeout: float = STATION_TIMEOUT_SEC) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        req = urllib.request.Request(DOT_WEATHER_URL, headers={"User-Agent": "DOT-Monitor/1.0"})
        raw = _direct_opener.open(req, timeout=timeout).read().decode("utf-8", "replace")
        d = json.loads(raw)
        air_temp = _to_float(d.get("air_temp"))
        humidity = _to_float(d.get("humidity"))
        dew_point = _to_float(d.get("dew_point_temp"))
        wind_speed = _to_float(d.get("wind_speed"))
        wind_dir = _to_float(d.get("wind_direction"))
        dew_spread = (
            round(air_temp - dew_point, 2)
            if air_temp is not None and dew_point is not None
            else None
        )
        res = {
            "status": "ok",
            "observing_status": _compute_observing_status(
                humidity=humidity, dew_spread_c=dew_spread, wind_speed=wind_speed
            ),
            "air_temp": air_temp,
            "humidity": humidity,
            "dew_point_temp": dew_point,
            "dew_spread_c": dew_spread,
            "wind_speed": wind_speed,
            "wind_direction": wind_dir,
            "wind_cardinal": _deg_to_cardinal(wind_dir),
            "fetched_at_utc": now_iso,
        }
        _last_good_station["dot"] = dict(res)
        _last_good_ts["dot"] = time.monotonic()
        return res
    except Exception as exc:
        logger.warning("DOT weather fetch failed: %s", exc)
        prev = _last_good_station.get("dot")
        if prev is not None:
            fallback = dict(prev)
            age_s = time.monotonic() - _last_good_ts.get("dot", 0.0)
            fallback["status"] = "stale" if age_s > STALE_AFTER_SEC else "ok"
            return fallback
        return {
            "status": "offline",
            "observing_status": "unknown",
            "air_temp": None,
            "humidity": None,
            "dew_point_temp": None,
            "dew_spread_c": None,
            "wind_speed": None,
            "wind_direction": None,
            "wind_cardinal": None,
            "fetched_at_utc": now_iso,
        }


def _parse_dfot_html(html_text: str) -> dict[str, Any]:
    clean = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_text, flags=re.S | re.I)
    text = html_lib.unescape(re.sub(r"<[^>]+>", "\n", clean))
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]

    ts_match = re.search(
        r"(\d{1,2}\s+[A-Za-z]{3},?\s+\d{4},?\s+\d{1,2}:\d{2})", text
    )
    timestamp = ts_match.group(1) if ts_match else None

    def _after_label(label: str) -> str | None:
        low = label.lower()
        for i, ln in enumerate(lines):
            if ln.lower() == low and i + 1 < len(lines):
                return lines[i + 1]
        return None

    def _num(s: str | None) -> float | None:
        if not s or s.upper() == "N/A":
            return None
        m = re.search(r"([+-]?\d+(?:\.\d+)?)", s)
        return float(m.group(1)) if m else None

    outside_temp = _num(_after_label("Outside Temperature"))
    dewpoint = _num(_after_label("Dewpoint"))
    humidity = _num(_after_label("Humidity"))
    barometer = _num(_after_label("Barometer"))
    barometer_trend = _num(_after_label("Barometer Trend (3 hrs)"))
    rain_raw = _after_label("Rain Rate")
    rain_rate = _num(rain_raw)

    wind_raw = _after_label("Wind") or ""
    wind_speed = _num(wind_raw)
    wind_dir: float | None = None
    m_dir = re.search(r"from\s+(\d+(?:\.\d+)?)\s*°?", wind_raw, re.I)
    if m_dir:
        wind_dir = float(m_dir.group(1))

    dew_spread = (
        round(outside_temp - dewpoint, 2)
        if outside_temp is not None and dewpoint is not None
        else None
    )
    return {
        "timestamp": timestamp,
        "outside_temp": outside_temp,
        "dewpoint": dewpoint,
        "dew_spread_c": dew_spread,
        "humidity": humidity,
        "wind_speed": wind_speed,
        "wind_dir": wind_dir,
        "wind_cardinal": _deg_to_cardinal(wind_dir),
        "rain_rate": rain_rate,
        "barometer": barometer,
        "barometer_trend_3h": barometer_trend,
        "observing_status": _compute_observing_status(
            humidity=humidity,
            dew_spread_c=dew_spread,
            wind_speed=wind_speed,
            rain_rate=rain_rate,
        ),
    }


def _fetch_dfot_weather(timeout: float = STATION_TIMEOUT_SEC) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        req = urllib.request.Request(DFOT_WEATHER_URL, headers={"User-Agent": "DOT-Monitor/1.0"})
        raw = _direct_opener.open(req, timeout=timeout).read().decode("utf-8", "replace")
        parsed = _parse_dfot_html(raw)
        res = {"status": "ok", **parsed, "fetched_at_utc": now_iso}
        _last_good_station["dfot"] = dict(res)
        _last_good_ts["dfot"] = time.monotonic()
        return res
    except Exception as exc:
        logger.warning("DFOT weather fetch failed: %s", exc)
        prev = _last_good_station.get("dfot")
        if prev is not None:
            fallback = dict(prev)
            age_s = time.monotonic() - _last_good_ts.get("dfot", 0.0)
            fallback["status"] = "stale" if age_s > STALE_AFTER_SEC else "ok"
            return fallback
        return {
            "status": "offline",
            "observing_status": "unknown",
            "timestamp": None,
            "outside_temp": None,
            "dewpoint": None,
            "dew_spread_c": None,
            "humidity": None,
            "wind_speed": None,
            "wind_dir": None,
            "wind_cardinal": None,
            "rain_rate": None,
            "barometer": None,
            "barometer_trend_3h": None,
            "fetched_at_utc": now_iso,
        }


def get_weather_snapshot(*, force_refresh: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    with _weather_lock:
        if (
            not force_refresh
            and _weather_cache["data"] is not None
            and (now - _weather_cache["ts"]) < WEATHER_CACHE_TTL_SEC
        ):
            return _weather_cache["data"]

    with _weather_fetch_lock:
        now = time.monotonic()
        with _weather_lock:
            if (
                not force_refresh
                and _weather_cache["data"] is not None
                and (now - _weather_cache["ts"]) < WEATHER_CACHE_TTL_SEC
            ):
                return _weather_cache["data"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            f_dot = pool.submit(_fetch_dot_weather)
            f_dfot = pool.submit(_fetch_dfot_weather)
            dot_allsky_primary = DOT_ALLSKY_DAY_URL if _is_devasthal_daytime() else DOT_ALLSKY_NIGHT_URL
            f_dot_cam = pool.submit(_probe_image_url, dot_allsky_primary)
            f_dfot_cam = pool.submit(_probe_image_url, DFOT_ALLSKY_URL)
            dot_data = f_dot.result()
            dfot_data = f_dfot.result()
            dot_cam_ok = f_dot_cam.result()
            dfot_cam_ok = f_dfot_cam.result()

        payload = {
            "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "dot": dot_data,
            "dfot": dfot_data,
            "allsky_available": {"dot": dot_cam_ok, "dfot": dfot_cam_ok},
        }
        with _weather_lock:
            _weather_cache["ts"] = time.monotonic()
            _weather_cache["data"] = payload
        return payload


def get_allsky_image(station: str = "dot", *, force_refresh: bool = False) -> tuple[bytes | None, str]:
    st = "dfot" if station.lower() == "dfot" else "dot"
    now = time.monotonic()
    with _allsky_lock:
        entry = _allsky_cache.get(st)
        if (
            not force_refresh
            and entry is not None
            and entry.get("bytes") is not None
            and (now - entry["ts"]) < ALLSKY_CACHE_TTL_SEC
        ):
            return entry["bytes"], entry["content_type"]

    with _allsky_fetch_lock:
        now = time.monotonic()
        with _allsky_lock:
            entry = _allsky_cache.get(st)
            if (
                not force_refresh
                and entry is not None
                and entry.get("bytes") is not None
                and (now - entry["ts"]) < ALLSKY_CACHE_TTL_SEC
            ):
                return entry["bytes"], entry["content_type"]

        if st == "dfot":
            urls = (DFOT_ALLSKY_URL,)
        else:
            urls = (
                (DOT_ALLSKY_DAY_URL, DOT_ALLSKY_NIGHT_URL)
                if _is_devasthal_daytime()
                else (DOT_ALLSKY_NIGHT_URL, DOT_ALLSKY_DAY_URL)
            )

        bust = int(time.time())
        for url in urls:
            try:
                req = urllib.request.Request(
                    f"{url}?t={bust}",
                    headers={"User-Agent": "DOT-Monitor/1.0", "Cache-Control": "no-cache"},
                )
                resp = _direct_opener.open(req, timeout=ALLSKY_TIMEOUT_SEC)
                data = resp.read()
                ctype = resp.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
                if data and ctype.lower().startswith("image/"):
                    with _allsky_lock:
                        _allsky_cache[st] = {
                            "ts": time.monotonic(),
                            "bytes": data,
                            "content_type": ctype or "image/jpeg",
                        }
                    return data, ctype or "image/jpeg"
            except Exception as exc:
                logger.warning("All-sky (%s) fetch failed for %s: %s", st, url, exc)

        with _allsky_lock:
            entry = _allsky_cache.get(st) or {}
            return entry.get("bytes"), entry.get("content_type", "image/jpeg")


_BLOCKED_NAMES = {"config.yaml", "config.example.yaml", "state.db", "requirements.txt"}


def _is_forbidden_request_path(raw_path: str) -> bool:
    """Block path traversal, dotfiles (.env, .git, .gitignore), and sensitive filenames."""
    decoded = urllib.parse.unquote(urllib.parse.urlsplit(raw_path).path)
    if "\\" in decoded or "\x00" in decoded:
        return True
    parts = [p for p in decoded.split("/") if p]
    for p in parts:
        if p == ".." or p.startswith(".") or p.lower() in _BLOCKED_NAMES:
            return True
    return False


def resolve_planner_dir(reports_dir: Path) -> Path | None:
    """Resolve /planner/ static directory from PLANNER_DIR env or sibling ../dot_visibility_tool."""
    env_dir = os.environ.get("PLANNER_DIR", "").strip()
    candidates: list[Path] = []
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    candidates.append(Path(__file__).resolve().parent.parent.parent / "dot_visibility_tool")
    candidates.append(reports_dir / "planner")
    for c in candidates:
        if c.is_dir():
            return c.resolve()
    return None


class _NoCacheHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, planner_dir: Path | None = None, **kwargs) -> None:
        self.planner_dir = planner_dir
        super().__init__(*args, **kwargs)

    def _check_access(self) -> bool:
        if _is_forbidden_request_path(self.path):
            self.send_error(403, "Forbidden")
            return False
        return True

    def _maybe_redirect_planner_root(self) -> bool:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/planner":
            loc = "/planner/" + (f"?{parsed.query}" if parsed.query else "")
            self.send_response(301)
            self.send_header("Location", loc)
            self.end_headers()
            return True
        return False

    def translate_path(self, path: str) -> str:
        parsed = urllib.parse.urlsplit(path)
        clean_path = urllib.parse.unquote(parsed.path)
        if self.planner_dir is not None and (clean_path == "/planner" or clean_path.startswith("/planner/")):
            rel = clean_path[len("/planner"):].lstrip("/")
            candidate = (self.planner_dir / rel).resolve()
            try:
                candidate.relative_to(self.planner_dir)
                return str(candidate)
            except ValueError:
                return str(self.planner_dir / "__blocked__")
        return super().translate_path(path)

    def list_directory(self, path: str):
        self.send_error(403, "Directory listing disabled")
        return None

    def do_HEAD(self) -> None:
        if not self._check_access() or self._maybe_redirect_planner_root():
            return
        super().do_HEAD()

    def do_GET(self) -> None:
        if not self._check_access() or self._maybe_redirect_planner_root():
            return
        parsed = urllib.parse.urlsplit(self.path)
        path_only = parsed.path
        if path_only == "/api/weather":
            payload = get_weather_snapshot()
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path_only == "/api/allsky":
            qs = urllib.parse.parse_qs(parsed.query)
            station = (qs.get("station") or ["dot"])[0]
            img_bytes, ctype = get_allsky_image(station=station)
            if not img_bytes:
                msg = b"All-sky camera unavailable"
                self.send_response(503)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(img_bytes)))
            self.end_headers()
            self.wfile.write(img_bytes)
            return
        super().do_GET()

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-cache, must-revalidate")
        super().end_headers()

    def log_message(self, format: str, *args) -> None:
        logger.info("HTTP %s - %s", self.address_string(), format % args)


def serve_reports(
    reports_dir: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    planner_dir: Path | None = None,
) -> None:
    reports_dir.mkdir(parents=True, exist_ok=True)
    resolved_planner = planner_dir.resolve() if planner_dir else resolve_planner_dir(reports_dir)
    handler = functools.partial(_NoCacheHandler, directory=str(reports_dir), planner_dir=resolved_planner)
    server = ThreadingHTTPServer((host, port), handler)
    logger.info("Serving %s (planner=%s) on http://%s:%d", reports_dir, resolved_planner, host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Stopping reports web server.")
    finally:
        server.server_close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()
    serve_reports(
        reports_dir=cfg.reports_dir,
        host=cfg.web.get("host", "127.0.0.1"),
        port=int(cfg.web.get("port", 8765)),
    )
