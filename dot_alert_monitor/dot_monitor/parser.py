"""Parse GCN Circulars, classic text notices (Swift/Fermi-LAT), SVOM VOEvents, and JSON notices."""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from astropy import units as u
from astropy.coordinates import SkyCoord

# Event ID extractors
_EP_ID_RE = re.compile(r"\b(EP\s?\d{6}[a-z]?)\b", re.IGNORECASE)
_GRB_ID_RE = re.compile(r"\b(GRB\s?\d{6}[A-Z]?)\b", re.IGNORECASE)
_FRB_ID_RE = re.compile(r"\b(FRB\s?\d{6,8}[A-Z]?)\b", re.IGNORECASE)
_SVOM_ID_RE = re.compile(r"\b(sb\d{8}|SVOM[_-]?sb\d{8})\b", re.IGNORECASE)
_ICECUBE_ID_RE = re.compile(r"\b(IceCube[-_\s]?\d{6}[A-Z]?)\b", re.IGNORECASE)
_GW_ID_RE = re.compile(r"\b((?:GW|S)\d{6}[a-z]{0,2})\b")
_AT_SN_ID_RE = re.compile(r"\b((?:AT|SN)\s?20\d{2}[a-z]{1,4})\b", re.IGNORECASE)
_TRIGGER_NUM_RE = re.compile(
    r"\btrigger(?:\s*(?:num(?:ber)?|id))?\s*[:=#]?\s*(\d{6,10})\b",
    re.IGNORECASE,
)
_HITL_RE = re.compile(
    r"\b(?:human[-\s]+in[-\s]+the[-\s]+loop|hitl|manual(?:ly)?\s+(?:refined|updated|localized))\b",
    re.IGNORECASE,
)
_CIRC_T0_HMS_DMY_RE = re.compile(
    r"\b(?:at\s+)?(\d{1,2}:\d{2}:\d{2})(?:\.\d+)?\s*(?:UT|UTC)\s+on\s+(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b",
    re.IGNORECASE,
)
_CIRC_T0_YMD_HMS_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2})[T\s]+(\d{2}:\d{2}:\d{2})(?:\.\d+)?\s*(?:Z|UT|UTC)\b",
    re.IGNORECASE,
)

# Excluded non-target subjects (prevent body mentions like "no Swift/Fermi GRB" from misclassifying)
_EXCLUDED_SUBJECT_RE = re.compile(
    r"\b(?:IceCube|LIGO|Virgo|KAGRA|GW\d{6}|S\d{6}[a-z]{1,2}|HAWC|ANTARES|KM3NeT|Super-?K|SN\s?20\d{2}|AT\s?20\d{2}|ZTF\d{2})\b",
    re.IGNORECASE,
)

# Prefix-agnostic date extractors for transient names (e.g. GRB261205A, EP261126a, IceCube-261123A, SVOM_sb26120501, FRB20261205A, S261205a)
_DATE8_ID_RE = re.compile(
    r"(?:^|[A-Za-z][\s_-]*)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?![0-9])"
)
_DATE6_ID_RE = re.compile(
    r"(?:^|[A-Za-z][\s_-]*)([0-3]\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?=[A-Za-z_.-]|$|\d{2}(?:[^0-9]|$))"
)

_INSTRUMENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("EP", re.compile(r"\b(?:Einstein\s+Probe|EP[-\s]?(?:WXT|FXT)|EP\d{6})\b", re.IGNORECASE)),
    ("Swift", re.compile(r"\bSwift(?:[-\s]?(?:BAT|XRT|UVOT))?\b", re.IGNORECASE)),
    ("SVOM", re.compile(r"\b(?:SVOM|ECLAIRs|MXT|GRM|VT\b.*SVOM|sb\d{8})\b", re.IGNORECASE)),
    ("Fermi", re.compile(r"\bFermi(?:[-\s]?(?:LAT|GBM))?\b", re.IGNORECASE)),
    ("IceCube", re.compile(r"\bIceCube\b", re.IGNORECASE)),
    ("CHIME", re.compile(r"\bCHIME(?:/FRB)?\b", re.IGNORECASE)),
    ("DSA-110", re.compile(r"\bDSA-?110\b", re.IGNORECASE)),
    ("MAXI", re.compile(r"\bMAXI(?:/GSC)?\b", re.IGNORECASE)),
    ("INTEGRAL", re.compile(r"\bINTEGRAL\b", re.IGNORECASE)),
    ("Konus-Wind", re.compile(r"\bKonus[-\s]?Wind\b", re.IGNORECASE)),
    ("GRANDMA", re.compile(r"\bGRANDMA\b", re.IGNORECASE)),
    ("DOT", re.compile(r"\b(?:3\.6\s*m\s*DOT|Devasthal)\b", re.IGNORECASE)),
]

# Sexagesimal coordinate patterns
_RA_SEX_RE = re.compile(
    r"(?:R\.?\s*A\.?|RA)\s*(?:\([^)]*\))?\s*[:=]\s*"
    r"(\d{1,2})\s*[h:\s]\s*(\d{1,2})\s*[m:\s]\s*(\d{1,2}(?:\.\d+)?)\s*s?",
    re.IGNORECASE,
)
_DEC_SEX_RE = re.compile(
    r"(?:Dec\.?|Decl\.?|DEC)\s*(?:\([^)]*\))?\s*[:=]\s*"
    r"([+-]?\s*\d{1,2})\s*[d°:\s]\s*(\d{1,2})\s*[m'′:\s]\s*(\d{1,2}(?:\.\d+)?)\s*(?:s|\"|″)?",
    re.IGNORECASE,
)

# Pair & decimal degree coordinate patterns
_RA_DEC_PAIR_SEX_RE = re.compile(
    r"(?:R\.?\s*A\.?|RA)\s*,?\s*(?:Dec\.?|DEC)\s*(?:\([^)]*\))?\s*[:=]\s*"
    r"(\d{1,2}[:h]\d{2}[:m]\d{2}(?:\.\d+)?s?)\s*[,;\s]+\s*"
    r"([+-]?\d{1,2}[:d°]\d{2}[:m']\d{2}(?:\.\d+)?[\"s]?)",
    re.IGNORECASE,
)
_RA_DEC_PAIR_DEG_RE = re.compile(
    r"(?:R\.?\s*A\.?|RA)\s*,?\s*(?:Dec\.?|DEC)\s*(?:\([^)]*\))?\s*[:=]\s*"
    r"\(?\s*(\d{1,3}\.\d+)\s*(?:deg|°)?\s*[,;\s]+\s*([+-]?\d{1,2}\.\d+)\s*(?:deg|°)?\s*\)?",
    re.IGNORECASE,
)
_RA_DEG_RE = re.compile(
    r"(?:R\.?\s*A\.?|RA)\s*(?:\([^)]*\))?\s*[:=]\s*(\d{1,3}\.\d+)\s*(?:deg|°|d\b)?",
    re.IGNORECASE,
)
_DEC_DEG_RE = re.compile(
    r"(?:Dec\.?|Decl\.?|DEC)\s*(?:\([^)]*\))?\s*[:=]\s*([+-]?\d{1,2}\.\d+)\s*(?:deg|°|d\b)?",
    re.IGNORECASE,
)

# Error radius patterns -> converted to arcsec
_ERR_PATTERNS = [
    re.compile(
        r"(?:error\s*(?:radius|circle|box)|uncertainty|90%\s*(?:c\.?l\.?|confidence|containment)?\s*radius|"
        r"pos(?:ition)?\s*error|statistical\s*error)[^0-9\n]{0,30}"
        r"(\d+(?:\.\d+)?)\s*(arcsec(?:onds?)?|arcmin(?:utes?)?|deg(?:rees?)?|\"|″|'|′|°)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:±|\+/-)\s*(\d+(?:\.\d+)?)\s*(arcsec(?:onds?)?|arcmin(?:utes?)?|deg(?:rees?)?|\"|″|'|′|°)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(\d+(?:\.\d+)?)\s*(arcsec(?:onds?)?|arcmin(?:utes?)?)\s*(?:radius|error|90%|uncertainty)",
        re.IGNORECASE,
    ),
]


@dataclass
class ParsedAlert:
    source_id: str
    source_type: str  # "circular" | "notice" | "manual"
    category: str     # "EP" | "GRB" | "FRB" | "MANUAL"
    event_id: str
    title: str
    url: str
    ra_deg: float | None
    dec_deg: float | None
    error_arcsec: float | None
    trigger_time_utc: str | None
    submitter: str
    raw_text: str
    published_at_utc: str | None = None
    event_date: str | None = None
    aliases: list[str] = field(default_factory=list)
    instrument: str | None = None
    is_human_refined: bool = False

    @property
    def has_coords(self) -> bool:
        return self.ra_deg is not None and self.dec_deg is not None

    @property
    def error_arcmin(self) -> float | None:
        return self.error_arcsec / 60.0 if self.error_arcsec is not None else None


def normalize_event_id(event_id: str) -> str:
    """Case/space/hyphen/underscore-insensitive canonical key for alias matching."""
    return re.sub(r"[^a-z0-9]", "", (event_id or "").lower())


def parse_utc_timestamp(val: Any) -> datetime | None:
    """Parse Unix ms/s, ISO-8601, or classic GCN date string into UTC datetime."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(val).strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return parse_utc_timestamp(float(s))
    # ISO-8601
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    # Classic GCN NOTICE_DATE e.g. "Sat 05 Dec 26 15:10:02 UT"
    m_notice = re.search(
        r"(\d{1,2}\s+[A-Za-z]{3}\s+\d{2,4}\s+\d{2}:\d{2}:\d{2})", s
    )
    if m_notice:
        for fmt in ("%d %b %y %H:%M:%S", "%d %b %Y %H:%M:%S"):
            try:
                return datetime.strptime(m_notice.group(1), fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    # Classic GCN GRB_DATE + GRB_TIME e.g. "21000 TJD; 339 DOY; 26/12/05 54600.00 SOD {15:10:00.00} UT"
    m_date = re.search(r"(\d{2})/(\d{2})/(\d{2})", s)
    if m_date:
        yy, mm, dd = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
        m_hms = re.search(r"\{(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?\}", s)
        hh, mi, ss = (int(m_hms.group(1)), int(m_hms.group(2)), int(m_hms.group(3))) if m_hms else (0, 0, 0)
        try:
            return datetime(2000 + yy, mm, dd, hh, mi, ss, tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def to_utc_iso(val: Any) -> str | None:
    dt = parse_utc_timestamp(val)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def extract_event_date(
    event_id: str | None,
    trigger_time_utc: str | None = None,
    published_at_utc: str | None = None,
) -> str | None:
    """Prefix-agnostic YYYY-MM-DD extractor from transient ID, falling back to trigger/published UTC."""
    text = (event_id or "").strip()
    if text:
        m8 = _DATE8_ID_RE.search(text)
        if m8:
            try:
                return date(int(m8.group(1)), int(m8.group(2)), int(m8.group(3))).isoformat()
            except ValueError:
                pass
        m6 = _DATE6_ID_RE.search(text)
        if m6:
            try:
                return date(2000 + int(m6.group(1)), int(m6.group(2)), int(m6.group(3))).isoformat()
            except ValueError:
                pass
    for ts in (trigger_time_utc, published_at_utc):
        dt = parse_utc_timestamp(ts)
        if dt is not None:
            return dt.date().isoformat()
    return None


def _extract_circular_trigger_time(text: str) -> str | None:
    """Extract burst T0 UTC ISO timestamp from circular opening text when explicitly stated."""
    m = _CIRC_T0_HMS_DMY_RE.search(text or "")
    if m:
        hms, dmy = m.group(1), m.group(2)
        for fmt in ("%d %b %Y %H:%M:%S", "%d %B %Y %H:%M:%S"):
            try:
                dt = datetime.strptime(f"{dmy} {hms}", fmt).replace(tzinfo=timezone.utc)
                return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                continue
    m2 = _CIRC_T0_YMD_HMS_RE.search(text or "")
    if m2:
        try:
            dt = datetime.strptime(f"{m2.group(1)} {m2.group(2)}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    return None


def extract_aliases(text: str, primary_id: str | None = None) -> list[str]:
    """Extract all transient IDs referenced in subject/opening lines for cross-circular grouping."""
    found: list[str] = []
    seen_norm: set[str] = set()

    def _add(raw_id: str) -> None:
        cleaned = re.sub(r"\s+", "", raw_id.strip())
        if not cleaned:
            return
        # Canonicalize EP/GRB/FRB casing
        if cleaned.upper().startswith("EP") and len(cleaned) >= 8 and cleaned[2:8].isdigit():
            cleaned = "EP" + cleaned[2:8] + (cleaned[8:].lower() if len(cleaned) > 8 else "")
        elif cleaned.upper().startswith(("GRB", "FRB")):
            cleaned = cleaned.upper()
        norm = normalize_event_id(cleaned)
        if norm and norm not in seen_norm:
            seen_norm.add(norm)
            found.append(cleaned)

    if primary_id:
        _add(primary_id)

    for pat in (_EP_ID_RE, _GRB_ID_RE, _FRB_ID_RE, _SVOM_ID_RE, _ICECUBE_ID_RE, _GW_ID_RE, _AT_SN_ID_RE):
        for m in pat.finditer(text or ""):
            _add(m.group(1))
    for m in _TRIGGER_NUM_RE.finditer(text or ""):
        _add(f"TRIG_{m.group(1)}")
    return found


def detect_instrument(text: str, topic: str | None = None) -> str | None:
    """Detect primary mission/instrument name from topic, subject, or submitter."""
    t_low = (topic or "").lower()
    if "einstein_probe" in t_low:
        return "EP"
    if "swift" in t_low:
        return "Swift"
    if "fermi" in t_low:
        return "Fermi"
    if "svom" in t_low:
        return "SVOM"
    if "chime" in t_low:
        return "CHIME"
    if "dsa110" in t_low:
        return "DSA-110"
    for name, pat in _INSTRUMENT_PATTERNS:
        if pat.search(text or ""):
            return name
    return None


def classify_text(
    text: str,
    filter_patterns: dict[str, list[str]],
    enabled_categories: set[str] | None = None,
) -> str | None:
    """Return matching enabled category ('EP', 'GRB', or 'FRB') or None."""
    for category, patterns in filter_patterns.items():
        if enabled_categories is not None and category not in enabled_categories:
            continue
        for pat in patterns:
            if re.search(pat, text, re.IGNORECASE):
                return category
    return None


def extract_event_id(text: str, category: str, fallback: str) -> str:
    if category == "EP":
        m = _EP_ID_RE.search(text)
        if m:
            raw = re.sub(r"\s+", "", m.group(1))
            if raw[-1].isalpha():
                return raw[:2].upper() + raw[2:-1] + raw[-1].lower()
            return raw.upper()
    elif category == "GRB":
        m = _GRB_ID_RE.search(text)
        if m:
            return re.sub(r"\s+", "", m.group(1)).upper()
    elif category == "FRB":
        m = _FRB_ID_RE.search(text)
        if m:
            return re.sub(r"\s+", "", m.group(1)).upper()
    return re.sub(r"[^A-Za-z0-9._-]", "_", fallback)


def _unit_to_arcsec(val: float, unit_str: str) -> float:
    u_low = unit_str.lower().strip()
    if u_low.startswith("arcsec") or u_low in ('"', "″", "sec"):
        return val
    if u_low.startswith("arcmin") or u_low in ("'", "′", "min"):
        return val * 60.0
    if u_low.startswith("deg") or u_low == "°":
        return val * 3600.0
    return val


def extract_error_arcsec(text: str) -> float | None:
    for pat in _ERR_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                val = float(m.group(1))
                return _unit_to_arcsec(val, m.group(2))
            except ValueError:
                continue
    return None


def extract_coords(text: str) -> tuple[float | None, float | None]:
    """Extract J2000 (ra_deg, dec_deg) from free-text circular body."""
    m = _RA_DEC_PAIR_SEX_RE.search(text)
    if m:
        try:
            c = SkyCoord(m.group(1), m.group(2), unit=(u.hourangle, u.deg))
            return float(c.ra.deg), float(c.dec.deg)
        except Exception:
            pass

    m_ra = _RA_SEX_RE.search(text)
    m_dec = _DEC_SEX_RE.search(text)
    if m_ra and m_dec:
        try:
            ra_str = f"{m_ra.group(1)}h{m_ra.group(2)}m{m_ra.group(3)}s"
            dec_deg_part = m_dec.group(1).replace(" ", "")
            dec_str = f"{dec_deg_part}d{m_dec.group(2)}m{m_dec.group(3)}s"
            c = SkyCoord(ra_str, dec_str, frame="icrs")
            return float(c.ra.deg), float(c.dec.deg)
        except Exception:
            pass

    m = _RA_DEC_PAIR_DEG_RE.search(text)
    if m:
        ra_v, dec_v = float(m.group(1)), float(m.group(2))
        if 0.0 <= ra_v <= 360.0 and -90.0 <= dec_v <= 90.0:
            return ra_v, dec_v

    m_ra_d = _RA_DEG_RE.search(text)
    m_dec_d = _DEC_DEG_RE.search(text)
    if m_ra_d and m_dec_d:
        ra_v, dec_v = float(m_ra_d.group(1)), float(m_dec_d.group(1))
        if 0.0 <= ra_v <= 360.0 and -90.0 <= dec_v <= 90.0:
            return ra_v, dec_v

    return None, None


def parse_circular(
    payload: dict[str, Any],
    filter_patterns: dict[str, list[str]],
    enabled_categories: set[str] | None = None,
) -> ParsedAlert | None:
    """Parse a GCN Circular JSON object; return None if it doesn't match enabled filters."""
    circ_id = payload.get("circularId")
    subject = str(payload.get("subject", "")).strip()
    body = str(payload.get("body", "")).strip()
    submitter = str(payload.get("submitter", "")).strip()
    combined = f"{subject}\n{body}"

    # Subject-first classification to prevent non-target circulars (e.g. IceCube mentioning Swift/Fermi) from matching
    category = classify_text(subject, filter_patterns, enabled_categories=enabled_categories)
    if category is None:
        if _EXCLUDED_SUBJECT_RE.search(subject):
            return None
        category = classify_text(combined, filter_patterns, enabled_categories=enabled_categories)
    if category is None:
        return None

    fallback_id = str(payload.get("eventId") or f"GCN_{circ_id}")
    event_id = extract_event_id(subject, category, fallback="") or extract_event_id(
        combined, category, fallback=fallback_id
    )
    ra_deg, dec_deg = extract_coords(combined)
    err_arcsec = extract_error_arcsec(combined)

    # Parse aliases & burst T0 from subject + first 3 non-empty lines of body
    opening_lines = [ln.strip() for ln in body.splitlines() if ln.strip()][:3]
    alias_scope = f"{subject}\n" + "\n".join(opening_lines)
    created_on = payload.get("createdOn")
    published_iso = to_utc_iso(created_on)
    burst_t0_iso = _extract_circular_trigger_time(alias_scope)
    trigger_time = burst_t0_iso or published_iso or (str(created_on) if created_on is not None else None)
    ev_date = extract_event_date(event_id, trigger_time, published_iso)
    aliases = extract_aliases(alias_scope, primary_id=event_id)
    instrument = detect_instrument(f"{subject}\n{submitter}")
    url = f"https://gcn.nasa.gov/circulars/{circ_id}" if circ_id else ""

    return ParsedAlert(
        source_id=f"circular:{circ_id}",
        source_type="circular",
        category=category,
        event_id=event_id,
        title=subject or f"GCN Circular {circ_id}",
        url=url,
        ra_deg=ra_deg,
        dec_deg=dec_deg,
        error_arcsec=err_arcsec,
        trigger_time_utc=trigger_time,
        submitter=submitter,
        raw_text=body,
        published_at_utc=published_iso,
        event_date=ev_date,
        aliases=aliases,
        instrument=instrument,
    )


def _extract_leading_float(val: str) -> float | None:
    m = re.search(r"([+-]?\d+(?:\.\d+)?)", val)
    return float(m.group(1)) if m else None


def parse_classic_text_notice(topic: str, raw_bytes: bytes) -> ParsedAlert | None:
    """Parse key:value gcn.classic.text.* notices (Swift BAT/XRT/UVOT, Fermi-LAT)."""
    try:
        text = raw_bytes.decode("utf-8", errors="replace")
    except Exception:
        return None

    kv: dict[str, str] = {}
    comments_lines: list[str] = []
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip().upper()
        if k == "COMMENTS":
            val = v.strip()
            if val:
                comments_lines.append(val)
            continue
        if k and k not in kv:
            kv[k] = v.strip()

    comments_text = "\n".join(comments_lines)
    is_human_refined = bool(_HITL_RE.search(comments_text))

    notice_type = kv.get("NOTICE_TYPE") or topic.split(".")[-1]
    trig_raw = kv.get("TRIGGER_NUM") or kv.get("TRIGGER_ID") or ""
    trig_m = re.search(r"(\d+)", trig_raw)
    trig_num = trig_m.group(1) if trig_m else ""

    ra_deg = _extract_leading_float(kv.get("GRB_RA") or kv.get("SRC_RA") or kv.get("RA") or "")
    dec_deg = _extract_leading_float(kv.get("GRB_DEC") or kv.get("SRC_DEC") or kv.get("DEC") or "")

    err_arcsec: float | None = None
    err_raw = kv.get("GRB_ERROR") or kv.get("SRC_ERROR") or kv.get("ERROR") or ""
    if err_raw:
        err_val = _extract_leading_float(err_raw)
        if err_val is not None:
            u_m = re.search(r"(arcsec|arcmin|deg)", err_raw, re.IGNORECASE)
            unit_str = u_m.group(1) if u_m else "arcmin"
            err_arcsec = _unit_to_arcsec(err_val, unit_str)

    # Group Swift BAT/XRT/UVOT and Fermi notices under consistent prefixes
    topic_up = topic.upper()
    if "SWIFT" in topic_up:
        prefix = "SWIFT"
    elif "FERMI_GBM" in topic_up:
        prefix = "FERMI_GBM"
    elif "FERMI_LAT" in topic_up:
        prefix = "FERMI_LAT"
    else:
        prefix = "GRB"

    fallback_id = f"{prefix}_{trig_num}" if trig_num else f"{prefix}_{topic.split('.')[-1]}"
    event_id = extract_event_id(text, "GRB", fallback=fallback_id)

    date_s = kv.get("GRB_DATE") or kv.get("NOTICE_DATE") or ""
    time_s = kv.get("GRB_TIME") or ""
    raw_trig = f"{date_s} {time_s}".strip()
    trig_iso = to_utc_iso(raw_trig) or to_utc_iso(kv.get("NOTICE_DATE"))
    pub_iso = to_utc_iso(kv.get("NOTICE_DATE")) or trig_iso
    trig_time = trig_iso or raw_trig or None
    ev_date = extract_event_date(event_id, trig_time, pub_iso)
    alias_text = f"{event_id}\n{fallback_id}"
    if trig_num:
        alias_text += f"\ntrigger {trig_num}"
    aliases = extract_aliases(alias_text, primary_id=event_id)
    instrument = detect_instrument(notice_type, topic=topic)
    # Include NOTICE_DATE + coordinate/error fingerprint so HITL updates reusing RECORD_NUM: 0 never collide
    notice_date_raw = kv.get("NOTICE_DATE", "")
    fp_payload = f"{notice_date_raw}|{ra_deg}|{dec_deg}|{err_arcsec}|{int(is_human_refined)}"
    fp = hashlib.sha1(fp_payload.encode("utf-8")).hexdigest()[:8]
    src_id = f"notice:{topic}:{trig_num or event_id}:{notice_date_raw}:{fp}"

    hitl_tag = " [Human-in-the-loop]" if is_human_refined else ""
    title_str = f"{notice_type}{hitl_tag} (Trig {trig_num})" if trig_num else f"{notice_type}{hitl_tag}"

    return ParsedAlert(
        source_id=src_id,
        source_type="notice",
        category="GRB",
        event_id=event_id,
        title=title_str,
        url="https://gcn.nasa.gov/notices",
        ra_deg=ra_deg,
        dec_deg=dec_deg,
        error_arcsec=err_arcsec,
        trigger_time_utc=trig_time,
        submitter=f"{notice_type} (GCN Classic Text)",
        raw_text=text,
        published_at_utc=pub_iso,
        event_date=ev_date,
        aliases=aliases,
        instrument=instrument,
        is_human_refined=is_human_refined,
    )


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def parse_voevent_xml(topic: str, raw_bytes: bytes) -> ParsedAlert | None:
    """Parse VOEvent XML notices (SVOM ECLAIRs/MXT/VT, etc.) using stdlib ElementTree."""
    try:
        text = raw_bytes.decode("utf-8", errors="replace")
        root = ET.fromstring(text)
    except Exception:
        return None

    ivorn = root.attrib.get("ivorn", "")
    params: dict[str, str] = {}
    ra_deg: float | None = None
    dec_deg: float | None = None
    err_arcsec: float | None = None
    iso_time: str | None = None

    for elem in root.iter():
        tag = _strip_ns(elem.tag)
        if tag == "Param":
            name = elem.attrib.get("name", "")
            val = elem.attrib.get("value", "")
            if name and val:
                params[name.lower()] = val
        elif tag == "C1" and elem.text and ra_deg is None:
            try:
                ra_deg = float(elem.text.strip())
            except ValueError:
                pass
        elif tag == "C2" and elem.text and dec_deg is None:
            try:
                dec_deg = float(elem.text.strip())
            except ValueError:
                pass
        elif tag == "Error2Radius" and elem.text and err_arcsec is None:
            try:
                val = float(elem.text.strip())
                unit_attr = elem.attrib.get("unit", "deg")
                err_arcsec = _unit_to_arcsec(val, unit_attr)
            except ValueError:
                pass
        elif tag == "ISOTime" and elem.text and iso_time is None:
            iso_time = elem.text.strip()

    burst_id = (
        params.get("burst_id")
        or params.get("trigid")
        or params.get("trigger_id")
        or (ivorn.split("#")[-1] if "#" in ivorn else "")
        or "SVOM_alert"
    )
    inst_tag = topic.split(".")[-1].upper()
    fallback_id = f"SVOM_{burst_id}" if "svom" in topic.lower() and not burst_id.upper().startswith(("GRB", "SVOM")) else burst_id
    event_id = extract_event_id(f"{burst_id} {ivorn}", "GRB", fallback=fallback_id)
    src_id = f"notice:{topic}:{ivorn or event_id}:{iso_time or ''}"
    trig_iso = to_utc_iso(iso_time) or iso_time
    ev_date = extract_event_date(event_id, trig_iso, trig_iso)
    aliases = extract_aliases(f"{event_id} {burst_id}", primary_id=event_id)
    instrument = detect_instrument(f"SVOM-{inst_tag}" if "svom" in topic.lower() else ivorn, topic=topic)

    return ParsedAlert(
        source_id=src_id,
        source_type="notice",
        category="GRB",
        event_id=event_id,
        title=f"SVOM-{inst_tag} Alert: {event_id}" if "svom" in topic.lower() else f"VOEvent Alert: {event_id}",
        url="https://gcn.nasa.gov/notices",
        ra_deg=ra_deg,
        dec_deg=dec_deg,
        error_arcsec=err_arcsec,
        trigger_time_utc=trig_iso,
        submitter=f"SVOM-{inst_tag} (VOEvent)" if "svom" in topic.lower() else "GCN VOEvent",
        raw_text=text,
        published_at_utc=trig_iso,
        event_date=ev_date,
        aliases=aliases,
        instrument=instrument,
    )


def parse_notice(
    topic: str,
    raw_bytes: bytes,
    enabled_categories: set[str] | None = None,
) -> ParsedAlert | None:
    """Dispatch GCN Notice bytes by topic/format (classic text, VOEvent XML, or JSON)."""
    topic_low = topic.lower()
    stripped = raw_bytes.lstrip()

    alert: ParsedAlert | None = None
    if topic_low.startswith("gcn.classic.text."):
        alert = parse_classic_text_notice(topic, raw_bytes)
    elif "voevent" in topic_low or stripped.startswith(b"<"):
        alert = parse_voevent_xml(topic, raw_bytes)
    else:
        alert = _parse_json_notice(topic, raw_bytes)

    if alert is None:
        return None
    if enabled_categories is not None and alert.category not in enabled_categories:
        return None
    return alert


def _parse_json_notice(topic: str, raw_bytes: bytes) -> ParsedAlert | None:
    """Parse structured JSON GCN Notices (Einstein Probe WXT, CHIME/DSA-110 FRB, SVOM JSON)."""
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None

    topic_low = topic.lower()
    if "einstein_probe" in topic_low:
        category = "EP"
        raw_id = data.get("id") or data.get("trigger_id") or data.get("alert_id") or "EP_notice"
        if isinstance(raw_id, list):
            raw_id = str(raw_id[0])
        event_id = extract_event_id(str(raw_id), "EP", fallback=f"EP_{raw_id}")
        title = f"Einstein Probe WXT Alert: {event_id}"
        submitter = "Einstein Probe WXT (GCN Notice)"
    elif "svom" in topic_low:
        category = "GRB"
        raw_id = data.get("id") or data.get("burst_id") or data.get("trigger_id") or "SVOM_notice"
        if isinstance(raw_id, list):
            raw_id = str(raw_id[0])
        event_id = extract_event_id(str(raw_id), "GRB", fallback=f"SVOM_{raw_id}")
        title = f"SVOM Alert: {event_id}"
        submitter = "SVOM (GCN Notice)"
    elif "chime" in topic_low or "dsa110" in topic_low or "frb" in topic_low:
        category = "FRB"
        raw_id = data.get("id") or data.get("event_id") or "FRB_notice"
        if isinstance(raw_id, list):
            raw_id = str(raw_id[0])
        event_id = extract_event_id(str(raw_id), "FRB", fallback=f"FRB_{raw_id}")
        mission = "DSA-110" if "dsa110" in topic_low else "CHIME/FRB"
        title = f"{mission} Alert: {event_id}"
        submitter = f"{mission} (GCN Notice)"
    else:
        return None

    ra_val = data.get("ra")
    dec_val = data.get("dec")
    ra_deg = float(ra_val) if ra_val is not None else None
    dec_deg = float(dec_val) if dec_val is not None else None

    err_arcsec: float | None = None
    if data.get("ra_dec_error") is not None:
        err_val = data["ra_dec_error"]
        if isinstance(err_val, list) and err_val:
            err_val = max(float(x) for x in err_val)
        err_arcsec = float(err_val) * 3600.0
    elif data.get("error_radius") is not None:
        err_arcsec = float(data["error_radius"]) * 3600.0

    trig_time = data.get("trigger_time") or data.get("alert_datetime")
    pub_time = data.get("alert_datetime") or trig_time
    trig_iso = to_utc_iso(trig_time) or (str(trig_time) if trig_time else None)
    pub_iso = to_utc_iso(pub_time) or trig_iso
    ev_date = extract_event_date(event_id, trig_iso, pub_iso)
    aliases = extract_aliases(f"{event_id} {raw_id}", primary_id=event_id)
    instrument = detect_instrument(title, topic=topic)
    src_id = f"notice:{topic}:{event_id}:{trig_time or ''}"

    return ParsedAlert(
        source_id=src_id,
        source_type="notice",
        category=category,
        event_id=event_id,
        title=title,
        url="https://gcn.nasa.gov/notices",
        ra_deg=ra_deg,
        dec_deg=dec_deg,
        error_arcsec=err_arcsec,
        trigger_time_utc=trig_iso,
        submitter=submitter,
        raw_text=json.dumps(data, indent=2),
        published_at_utc=pub_iso,
        event_date=ev_date,
        aliases=aliases,
        instrument=instrument,
    )
