"""Self-contained HTML report generator for DOT & DFOT alerts and dashboard index."""

from __future__ import annotations

import base64
import html
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .observability import SiteObservability, TelescopeReport
from .parser import ParsedAlert, extract_event_date, parse_utc_timestamp

STATUS_COLORS = {
    "OBSERVABLE_NOW": ("rgba(52,211,153,0.11)", "#34d399", "rgba(52,211,153,0.30)", "OBSERVABLE NOW", "Obs Now"),
    "OBSERVABLE_TONIGHT": ("rgba(90,185,252,0.12)", "#5ab9fc", "rgba(90,185,252,0.32)", "OBSERVABLE TONIGHT", "Obs"),
    "MARGINAL": ("rgba(245,184,81,0.11)", "#f5b851", "rgba(245,184,81,0.30)", "MARGINAL", "Marg"),
    "NOT_OBSERVABLE": ("rgba(240,113,120,0.10)", "#f07178", "rgba(240,113,120,0.28)", "NOT OBSERVABLE", "No"),
    "ERR_TOO_LARGE": ("rgba(245,184,81,0.10)", "#f5b851", "rgba(245,184,81,0.28)", "Large Error (>25')", "Large Error (>25')"),
    "NO_COORDS": ("rgba(136,145,161,0.12)", "#8b93a3", "rgba(136,145,161,0.26)", "NO LOCALIZATION", "No Loc"),
}

_ICON_REPORT = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9.5 1.5H4a1 1 0 0 0-1 1v11a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1V5L9.5 1.5z"/><polyline points="9.5 1.5 9.5 5 13 5"/><line x1="5.5" y1="8.5" x2="10.5" y2="8.5"/><line x1="5.5" y1="11" x2="8.5" y2="11"/></svg>'
_ICON_PLANNER = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="6"/><polygon points="10.6 5.4 9.1 9.1 5.4 10.6 6.9 6.9 10.6 5.4"/></svg>'
_ICON_GCN = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 8.8v3.7a1 1 0 0 1-1 1H3.5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h3.7"/><polyline points="9.5 2.5 13.5 2.5 13.5 6.5"/><line x1="7" y1="9" x2="13.5" y2="2.5"/></svg>'

VERDICT_STYLES = {
    "SINGLE_POINTING": ("rgba(52,211,153,0.11)", "#34d399", "rgba(52,211,153,0.28)"),
    "TIGHT_FIT": ("rgba(90,185,252,0.12)", "#5ab9fc", "rgba(90,185,252,0.30)"),
    "MOSAIC_SMALL": ("rgba(245,184,81,0.11)", "#f5b851", "rgba(245,184,81,0.28)"),
    "NEEDS_OPTICAL_ID": ("rgba(233,237,243,0.08)", "#b4bccb", "rgba(233,237,243,0.18)"),
    "TOO_LARGE": ("rgba(240,113,120,0.10)", "#f07178", "rgba(240,113,120,0.28)"),
    "UNKNOWN": ("rgba(136,145,161,0.12)", "#8891a1", "rgba(136,145,161,0.24)"),
}

_FONT_LINKS = """<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans:wght@400;500;600&display=swap" rel="stylesheet">"""


def safe_slug(event_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", event_id)


def alert_report_filename(canonical_event_id: str, source_id: str) -> str:
    return f"{safe_slug(canonical_event_id)}__{safe_slug(source_id)[:64]}.html"


def _planner_url(ra_deg: float, dec_deg: float, event_id: str) -> str:
    return f"planner/?ra={ra_deg:.6f}&dec={dec_deg:.6f}&name={quote(event_id, safe='')}"


def _format_source_display(source_id: str) -> tuple[str, str | None]:
    """Format internal source_id into (concise_label, optional_subline) for display."""
    raw = (source_id or "").strip()
    if not raw:
        return "—", None
    if raw.startswith("circular:"):
        cid = raw.split(":", 1)[1].strip()
        return (f"GCN {cid}" if cid else "GCN Circular"), None
    if raw.startswith("manual:"):
        name = raw.split(":", 1)[1].strip()
        return (f"Manual · {name}" if name else "Manual"), None
    if raw.startswith("notice:"):
        parts = raw.split(":")
        topic = parts[1].strip() if len(parts) > 1 else ""
        ident = parts[2].strip() if len(parts) > 2 else ""
        t_segs = [s for s in topic.split(".") if s]
        if len(t_segs) >= 2 and t_segs[-1].lower() in ("alert", "frb"):
            short_topic = f"{t_segs[-2].upper()}_{t_segs[-1].upper()}"
        elif t_segs:
            short_topic = t_segs[-1]
        else:
            short_topic = "Notice"
        label = f"Notice · {short_topic}"
        sub = f"#{ident}" if ident else None
        return label, sub
    return raw, None


def _parse_event_date(
    event_id: str,
    trigger_time_utc: str | None = None,
    event_date: str | None = None,
) -> date | None:
    if event_date:
        try:
            return date.fromisoformat(str(event_date)[:10])
        except ValueError:
            pass
    iso = extract_event_date(event_id, trigger_time_utc)
    if iso:
        try:
            return date.fromisoformat(iso)
        except ValueError:
            pass
    return None


def _parse_json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
            return [str(x) for x in val if x] if isinstance(val, list) else []
        except Exception:
            return []
    return []


def _status_badge(status: str, *, compact: bool = False) -> str:
    bg, fg, bd, full_label, short_label = STATUS_COLORS.get(
        status, ("rgba(136,145,161,0.12)", "#b4bccb", "rgba(136,145,161,0.25)", status, status)
    )
    label = short_label if compact else full_label
    cls = "badge badge-compact" if compact else "badge"
    return (
        f'<span class="{cls}" title="{html.escape(full_label)}" style="background:{bg};color:{fg};border:1px solid {bd};">'
        f'<span class="dot" style="background:{fg};"></span>{html.escape(label)}</span>'
    )


def _sort_alerts_priority(alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort strictly by error_arcsec ascending (None last), then timestamp descending."""
    def _ts_epoch(a: dict[str, Any]) -> float:
        dt = parse_utc_timestamp(a.get("trigger_time_utc") or a.get("received_at"))
        return dt.timestamp() if dt is not None else 0.0

    return sorted(
        alerts,
        key=lambda a: (
            0 if a.get("error_arcsec") is not None else 1,
            float(a["error_arcsec"]) if a.get("error_arcsec") is not None else float("inf"),
            -_ts_epoch(a),
        ),
    )


def _telescope_card(rep: TelescopeReport) -> str:
    win_str = (
        f"{rep.obs_start_ist} – {rep.obs_end_ist} IST "
        f"({rep.obs_start_utc} – {rep.obs_end_utc} UTC)"
        if rep.obs_start_ist and rep.obs_end_ist
        else "None"
    )
    dur_str = (
        f"{rep.obs_duration_hours:.2f} h (≥{rep.min_alt_deg:.0f}°)"
        if rep.obs_duration_hours > 0
        else f"{rep.marginal_duration_hours:.2f} h (≥{rep.marginal_alt_deg:.0f}°)"
    )
    now_am = f"{rep.now_airmass:.2f}" if rep.now_airmass is not None else "—"
    tr_am = f"{rep.transit_airmass:.2f}" if rep.transit_airmass is not None else "—"
    moon_sep = f"{rep.min_moon_sep_deg:.1f}°" if rep.min_moon_sep_deg is not None else "—"

    warnings_html = ""
    if rep.zenith_keyhole:
        kh = rep.zenith_keyhole
        warnings_html += (
            f'<div class="warn-box">⚠️ <strong>Zenith Keyhole (&gt;{kh.max_alt_deg:.0f}°):</strong> '
            f'Pause tracking <strong>{kh.start_ist}–{kh.end_ist} IST</strong> '
            f'(~{int(kh.duration_min)} min, peak {kh.peak_alt_deg:.1f}°). Target remains observable before/after transit.</div>'
        )
    if rep.moon_warning:
        warnings_html += (
            f'<div class="warn-box">🌙 <strong>Moon Proximity Warning:</strong> '
            f'Min separation {moon_sep} while Moon is above horizon.</div>'
        )
    for note in rep.notes:
        if "Zenith keyhole" in note or "Moon proximity" in note:
            continue
        warnings_html += f'<div class="note-line">• {html.escape(note)}</div>'

    inst_rows = ""
    for inst in rep.instruments:
        v_bg, v_fg, v_bd = VERDICT_STYLES.get(
            inst.verdict, ("rgba(136,145,161,0.12)", "#b4bccb", "rgba(136,145,161,0.24)")
        )
        inst_rows += (
            f"<tr>"
            f"<td><strong>{html.escape(inst.name)}</strong></td>"
            f'<td class="mono">{inst.fov_arcmin:.1f}\'</td>'
            f'<td><span class="pill" style="background:{v_bg};color:{v_fg};border:1px solid {v_bd};">{html.escape(inst.verdict.replace("_", " "))}</span></td>'
            f'<td class="muted">{html.escape(inst.note)}</td>'
            f"</tr>"
        )

    is_dfot = "DFOT" in rep.display_name.upper()
    card_cls = "card card-dfot" if is_dfot else "card card-dot"
    wx_station_key = "dfot" if is_dfot else "dot"
    return f"""
    <section class="{card_cls}">
      <div class="card-head">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <h2>{html.escape(rep.display_name)}</h2>
          <span class="wx-card-badge" data-wx-station="{wx_station_key}" hidden></span>
        </div>
        {_status_badge(rep.status)}
      </div>
      <div class="metrics">
        <div><span class="lbl">Window</span><span class="val">{html.escape(win_str)}</span></div>
        <div><span class="lbl">Duration</span><span class="val">{html.escape(dur_str)}</span></div>
        <div><span class="lbl">Now</span><span class="val">Alt {rep.now_alt_deg:.1f}° (AM {now_am})</span></div>
        <div><span class="lbl">Transit</span><span class="val">{rep.transit_ist} IST (Alt {rep.transit_alt_deg:.1f}°, AM {tr_am})</span></div>
        <div><span class="lbl">Peak Dark Alt</span><span class="val">{rep.max_alt_dark:.1f}°</span></div>
        <div><span class="lbl">Min Moon Sep</span><span class="val">{moon_sep}</span></div>
      </div>
      {warnings_html}
      <h3>Instrument FOV Triage</h3>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Instrument</th><th>FoV</th><th>Fit</th><th>Assessment</th></tr></thead>
          <tbody>{inst_rows}</tbody>
        </table>
      </div>
    </section>
    """


def generate_html_report(
    alert: ParsedAlert,
    obs: SiteObservability,
    reports_dir: Path,
    plot_path: Path | None = None,
    *,
    canonical_event: dict[str, Any] | None = None,
    linked_alerts: list[dict[str, Any]] | None = None,
    output_filename: str | None = None,
    master_event_href: str | None = None,
) -> Path:
    """Write self-contained reports/<event_id>.html (or individual alert report) and return its path."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    slug = safe_slug(alert.event_id)
    out_file = reports_dir / (output_filename or f"{slug}.html")

    plot_html = ""
    if plot_path and plot_path.is_file():
        b64 = base64.b64encode(plot_path.read_bytes()).decode("ascii")
        plot_html = f'<section class="card card-plot"><div class="card-head"><h2>Visibility Curve (Devasthal)</h2></div><img class="plot" src="data:image/png;base64,{b64}" alt="Visibility plot"></section>'

    err_str = (
        f'{alert.error_arcsec:.1f}" ({alert.error_arcmin:.2f}\')'
        if alert.error_arcsec is not None and alert.error_arcmin is not None
        else "Not reported"
    )
    active_src_id = alert.source_id
    active_src_url = alert.url
    sorted_linked = _sort_alerts_priority(linked_alerts) if linked_alerts else []
    best_coord_la: dict[str, Any] | None = None
    if sorted_linked:
        for la in sorted_linked:
            if la.get("ra_deg") is not None and la.get("dec_deg") is not None:
                if best_coord_la is None:
                    best_coord_la = la
                else:
                    la_err = la.get("error_arcsec")
                    b_err = best_coord_la.get("error_arcsec")
                    if la_err is not None and (b_err is None or float(la_err) < float(b_err)):
                        best_coord_la = la
        if best_coord_la is not None:
            active_src_id = str(best_coord_la.get("source_id") or active_src_id)
            active_src_url = str(best_coord_la.get("url") or active_src_url)

    active_lbl, active_sub = _format_source_display(active_src_id)
    active_disp = f"{active_lbl} ({active_sub})" if active_sub else active_lbl
    src_link = (
        f'<a href="{html.escape(active_src_url)}" target="_blank" rel="noopener" title="{html.escape(active_src_id)}">{html.escape(active_disp)}</a>'
        if active_src_url
        else f'<span title="{html.escape(active_src_id)}">{html.escape(active_disp)}</span>'
    )
    if sorted_linked and len(sorted_linked) > 1:
        src_link += f' <span class="muted">({len(sorted_linked)} alerts)</span>'

    ra_q = f"{obs.ra_deg:.6f}"
    dec_q = f"{obs.dec_deg:.6f}"
    planner_href = html.escape(_planner_url(obs.ra_deg, obs.dec_deg, alert.event_id))
    ext_links = (
        f'<a class="btn btn-primary" target="_blank" rel="noopener" href="{planner_href}">Open in Visibility Planner ↗</a>'
        f'<a class="btn" target="_blank" rel="noopener" href="https://aladin.cds.unistra.fr/AladinLite/?target={ra_q}%20{dec_q}&fov=0.25">Aladin Lite ↗</a>'
        f'<a class="btn" target="_blank" rel="noopener" href="https://www.legacysurvey.org/viewer?ra={ra_q}&dec={dec_q}&zoom=13">Legacy Survey ↗</a>'
        f'<a class="btn" target="_blank" rel="noopener" href="https://ps1images.stsci.edu/cgi-bin/ps1cutouts?pos={ra_q}+{dec_q}&filter=color&size=360&output_size=512">Pan-STARRS1 ↗</a>'
        f'<a class="btn" target="_blank" rel="noopener" href="https://simbad.u-strasbg.fr/simbad/sim-coo?Coord={ra_q}+{dec_q}&Radius=3&Radius.unit=arcmin">SIMBAD ↗</a>'
        f'<a class="btn" target="_blank" rel="noopener" href="https://ned.ipac.caltech.edu/conesearch?search_type=Near+Position+Search&RA={ra_q}&DEC={dec_q}&SR=0.05">NED ↗</a>'
    )

    cards_html = "\n".join(_telescope_card(rep) for rep in obs.telescopes.values())

    aliases = _parse_json_list((canonical_event or {}).get("aliases_json")) or list(alert.aliases or [])
    other_aliases = [a for a in aliases if a.lower() != alert.event_id.lower()]
    instruments = _parse_json_list((canonical_event or {}).get("instruments_json"))
    if not instruments and alert.instrument:
        instruments = [alert.instrument]
    meta_badges = ""
    if instruments:
        meta_badges += "".join(
            f'<span class="inst-tag">{html.escape(inst)}</span>' for inst in instruments
        )
    if other_aliases:
        meta_badges += (
            f'<span class="alias-line">aka {html.escape(", ".join(other_aliases))}</span>'
        )

    linked_html = ""
    if sorted_linked:
        l_rows = ""
        for la in sorted_linked:
            raw_src = str(la.get("source_id") or "")
            src_lbl, src_sub = _format_source_display(raw_src)
            la_url = str(la.get("url") or "")
            src_primary = (
                f'<a href="{html.escape(la_url)}" target="_blank" rel="noopener">{html.escape(src_lbl)}</a>'
                if la_url
                else html.escape(src_lbl)
            )
            src_sub_html = f'<span class="src-sub">{html.escape(src_sub)}</span>' if src_sub else ""
            src_cell = f"{src_primary}{src_sub_html}"
            la_inst = html.escape(str(la.get("instrument") or "—"))
            la_coords = (
                f"{float(la['ra_deg']):.4f}, {float(la['dec_deg']):+.4f}"
                if la.get("ra_deg") is not None and la.get("dec_deg") is not None
                else "—"
            )
            la_err = f"{float(la['error_arcsec']):.1f}\"" if la.get("error_arcsec") is not None else "—"
            la_time = html.escape(str(la.get("trigger_time_utc") or la.get("received_at") or "")[:19].replace("T", " "))
            la_title = html.escape(str(la.get("title") or la.get("raw_event_id") or ""))
            la_rep = str(la.get("report_path") or "").strip()
            title_cell = (
                f'<a href="{html.escape(la_rep)}">{la_title}</a>'
                if la_rep
                else la_title
            )
            is_best = best_coord_la is not None and la.get("source_id") == best_coord_la.get("source_id")
            best_pill = ' <span class="best-tag">Best Loc</span>' if is_best else ""
            l_rows += (
                f"<tr>"
                f'<td class="src-col" title="{html.escape(raw_src)}">{src_cell}</td>'
                f'<td class="nowrap"><span class="inst-tag">{la_inst}</span>{best_pill}</td>'
                f'<td class="title-col">{title_cell}</td>'
                f'<td class="mono nowrap">{la_coords}</td>'
                f'<td class="mono muted nowrap">{la_err}</td>'
                f'<td class="mono muted nowrap">{la_time}</td>'
                f"</tr>"
            )
        linked_html = f"""
  <section class="card">
    <div class="card-head">
      <h2>Linked Circulars &amp; Notices ({len(sorted_linked)})</h2>
    </div>
    <div class="table-wrap">
      <table class="linked-table">
        <thead><tr><th>Source</th><th>Instrument</th><th>Title</th><th>RA, Dec (°)</th><th>Err</th><th>UTC</th></tr></thead>
        <tbody>{l_rows}</tbody>
      </table>
    </div>
  </section>"""

    if sorted_linked:
        blocks: list[str] = []
        for idx_la, la in enumerate(sorted_linked):
            is_best = best_coord_la is not None and la.get("source_id") == best_coord_la.get("source_id")
            is_open = idx_la == 0
            la_time = html.escape(
                str(la.get("trigger_time_utc") or la.get("received_at") or "")[:19].replace("T", " ")
            )
            la_inst = str(la.get("instrument") or "").strip()
            inst_chip = f'<span class="inst-tag">{html.escape(la_inst)}</span> ' if la_inst else ""
            best_chip = '<span class="best-tag">Best Loc</span> ' if is_best else ""
            err_chip = (
                f'<span class="inst-tag">±{float(la["error_arcsec"]):.1f}"</span> '
                if la.get("error_arcsec") is not None
                else ""
            )
            raw_src = str(la.get("source_id") or "")
            raw_lbl, raw_sub = _format_source_display(raw_src)
            la_src_disp = html.escape(f"{raw_lbl} ({raw_sub})" if raw_sub else raw_lbl)
            la_title = html.escape(str(la.get("title") or la.get("raw_event_id") or ""))
            la_sub = str(la.get("submitter") or "").strip()
            sub_str = f" · {html.escape(la_sub)}" if la_sub else ""
            la_raw = str(la.get("raw_text") or "").strip() or "(raw text not stored)"
            open_attr = " open" if is_open else ""
            blocks.append(
                f'<details class="raw-item"{open_attr}>'
                f'<summary>{best_chip}{err_chip}<span class="mono muted">{la_time} UTC</span> {inst_chip}'
                f'<span class="mono" title="{html.escape(raw_src)}">{la_src_disp}</span> — {la_title}<span class="muted">{sub_str}</span></summary>'
                f"<pre>{html.escape(la_raw)}</pre>"
                f"</details>"
            )
        raw_section_html = f"""  <section class="card card-raw">
    <div class="card-head">
      <h2>Raw GCN Circular / Notice Text ({len(sorted_linked)})</h2>
    </div>
    {"".join(blocks)}
  </section>"""
    else:
        raw_section_html = f"""  <section class="card card-raw">
    <details open>
      <summary style="cursor:pointer;font-weight:600;">Raw GCN Circular / Notice Text</summary>
      <pre>{html.escape(alert.raw_text)}</pre>
    </details>
  </section>"""

    topbar_nav = '<a class="btn" href="index.html">← All Recent Alerts</a>'
    if master_event_href:
        topbar_nav = (
            f'<div style="display:flex;gap:8px;flex-wrap:wrap;">'
            f'<a class="btn" href="{html.escape(master_event_href)}">← Master Event</a>'
            f'<a class="btn" href="index.html">← All Recent Alerts</a>'
            f"</div>"
        )

    doc = f"""<!DOCTYPE html>
<html lang="en" data-radius="sharp">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(alert.event_id)} — Devasthal DOT/DFOT Alert Report</title>
{_FONT_LINKS}
<style>
  :root {{
    color-scheme: dark;
    --bg: #090a0d;
    --surface: #14161c;
    --surface-head: #1b1e26;
    --surface-2: #1e222c;
    --inset: #0b0d12;
    --line: rgba(255, 255, 255, 0.11);
    --line-hi: rgba(255, 255, 255, 0.22);
    --ink: #eef1f6;
    --ink-2: #bcc3d0;
    --muted: #8b93a3;
    --accent: #5ab9fc;
    --accent-teal: #2dd4bf;
    --accent-amber: #e5a93c;
    --accent-ink: #090a0d;
    --shadow: 0 8px 24px rgba(0, 0, 0, 0.48), inset 0 1px 0 rgba(255, 255, 255, 0.05);
    --font-sans: "IBM Plex Sans", system-ui, -apple-system, Segoe UI, sans-serif;
    --font-mono: "IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }}
  *, *::before, *::after {{ box-sizing: border-box; }}
  html, body {{ margin:0; padding:0; max-width:100%; overflow-x:hidden; font-family:var(--font-sans); background:var(--bg); color:var(--ink); line-height:1.5; -webkit-font-smoothing:antialiased; }}
  .topbar {{ background:#12141a; border-bottom:1px solid var(--line); box-shadow:0 4px 18px rgba(0, 0, 0, 0.45); }}
  .topbar-inner {{ max-width:1040px; margin:0 auto; padding:12px 16px; display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }}
  .brand {{ display:inline-flex; align-items:center; gap:10px; color:var(--ink); font-weight:500; font-size:0.9rem; letter-spacing:-0.015em; }}
  .brand-tag {{ background:var(--accent); color:var(--accent-ink); font-family:var(--font-mono); font-size:0.72rem; font-weight:500; padding:2px 7px; border-radius:4px; letter-spacing:0.04em; }}
  .wrap {{ max-width:1040px; width:100%; margin:0 auto; padding:20px 16px 48px; }}
  header {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:flex-start; gap:12px; border-bottom:1px solid var(--line); padding-bottom:16px; margin-bottom:16px; }}
  header > div {{ min-width:0; flex:1 1 240px; }}
  h1 {{ margin:0; font-size:clamp(1.25rem, 4vw, 1.6rem); font-weight:500; letter-spacing:-0.025em; color:var(--ink); overflow-wrap:anywhere; }}
  h2 {{ margin:0 0 12px; font-size:1rem; font-weight:500; letter-spacing:-0.015em; color:var(--ink); }}
  h3 {{ margin:16px 0 8px; font-size:0.78rem; font-weight:500; text-transform:uppercase; letter-spacing:0.06em; color:var(--muted); }}
  a {{ color:var(--accent); text-decoration:none; overflow-wrap:anywhere; }}
  a:hover {{ text-decoration:underline; }}
  .mono {{ font-family:var(--font-mono); font-variant-numeric:tabular-nums; }}
  .cat-tag {{ font-family:var(--font-mono); font-size:0.75rem; color:var(--muted); background:var(--inset); border:1px solid var(--line); padding:2px 6px; border-radius:4px; vertical-align:middle; margin-left:6px; }}
  .inst-tag {{ font-family:var(--font-mono); font-size:0.7rem; color:#5ab9fc; background:rgba(90,185,252,0.10); border:1px solid rgba(90,185,252,0.26); padding:2px 6px; border-radius:4px; margin-right:5px; display:inline-block; }}
  .best-tag {{ font-family:var(--font-mono); font-size:0.66rem; color:#34d399; background:rgba(52,211,153,0.10); border:1px solid rgba(52,211,153,0.30); padding:1px 6px; border-radius:4px; display:inline-block; vertical-align:middle; }}
  .nowrap {{ white-space:nowrap; }}
  .alias-line {{ font-family:var(--font-mono); font-size:0.75rem; color:var(--muted); margin-left:4px; }}
  .badge {{ display:inline-flex; align-items:center; gap:6px; padding:4px 10px; border-radius:4px; font-family:var(--font-mono); font-weight:500; font-size:0.72rem; letter-spacing:0.04em; white-space:nowrap; }}
  .wx-card-badge {{ display:inline-flex; align-items:center; gap:5px; padding:2px 8px; border-radius:4px; border:1px solid var(--line); background:var(--inset); font-family:var(--font-mono); font-size:0.7rem; color:var(--ink-2); white-space:nowrap; }}
  .wx-card-badge[hidden] {{ display:none; }}
  .wx-dot {{ width:6px; height:6px; border-radius:50%; flex-shrink:0; }}
  .dot {{ width:6px; height:6px; border-radius:50%; flex-shrink:0; }}
  .pill {{ display:inline-block; padding:2px 7px; border-radius:4px; font-family:var(--font-mono); font-weight:500; font-size:0.7rem; letter-spacing:0.03em; white-space:nowrap; }}
  .card {{ background:var(--surface); border:1px solid var(--line); border-radius:6px; padding:18px; margin-bottom:20px; max-width:100%; overflow:hidden; box-shadow:var(--shadow); transition:border-color 0.15s ease; }}
  .card:hover {{ border-color:var(--line-hi); }}
  .card-meta {{ border-top:2px solid var(--accent-amber); }}
  .card-plot {{ background:#10141d; border-top:2px solid var(--accent); }}
  .card-plot .card-head {{ background:#161c28; }}
  .card-dot {{ background:#11151f; border-top:2px solid var(--accent); }}
  .card-dot .card-head {{ background:#171e2d; }}
  .card-dfot {{ background:#10181b; border-top:2px solid var(--accent-teal); }}
  .card-dfot .card-head {{ background:#142126; }}
  .card-raw {{ background:#101218; border-color:rgba(255,255,255,0.08); }}
  .card-head {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:8px; margin:-18px -18px 16px; padding:12px 18px; background:var(--surface-head); border-bottom:1px solid var(--line); }}
  .card-head h2 {{ margin:0; }}
  .metrics {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(160px, 1fr)); gap:12px; }}
  .metrics > div {{ min-width:0; background:var(--inset); border:1px solid var(--line); border-radius:4px; padding:10px 12px; }}
  .lbl {{ display:block; font-size:0.68rem; color:var(--muted); text-transform:uppercase; letter-spacing:0.06em; margin-bottom:3px; }}
  .val {{ display:block; font-family:var(--font-mono); font-variant-numeric:tabular-nums; font-size:0.86rem; font-weight:500; color:var(--ink); overflow-wrap:anywhere; }}
  .warn-box {{ margin-top:12px; padding:10px 12px; border-radius:4px; background:rgba(245,184,81,0.08); border:1px solid rgba(245,184,81,0.28); color:#f5d08a; font-size:0.85rem; overflow-wrap:anywhere; }}
  .note-line {{ margin-top:6px; font-size:0.84rem; color:var(--ink-2); overflow-wrap:anywhere; }}
  .table-wrap {{ width:100%; overflow-x:auto; -webkit-overflow-scrolling:touch; border:1px solid var(--line); border-radius:4px; background:var(--inset); }}
  table {{ width:100%; border-collapse:collapse; font-size:0.84rem; }}
  th, td {{ text-align:left; padding:9px 12px; border-bottom:1px solid var(--line); vertical-align:middle; }}
  tr:last-child td {{ border-bottom:none; }}
  th {{ color:var(--ink-2); background:var(--surface-head); font-size:0.72rem; font-weight:500; text-transform:uppercase; letter-spacing:0.05em; white-space:nowrap; }}
  td {{ overflow-wrap:anywhere; }}
  .linked-table td.src-col {{ white-space:normal; overflow-wrap:anywhere; word-break:break-word; max-width:190px; width:190px; font-family:var(--font-mono); font-size:0.78rem; line-height:1.35; }}
  .linked-table .src-sub {{ display:block; font-size:0.72rem; color:var(--muted); margin-top:2px; }}
  .linked-table td.title-col {{ min-width:240px; white-space:normal; overflow-wrap:break-word; word-break:normal; }}
  .linked-table td.title-col a {{ overflow-wrap:break-word; word-break:normal; }}
  .muted {{ color:var(--muted); overflow-wrap:anywhere; }}
  .plot {{ width:100%; max-width:100%; height:auto; border-radius:4px; border:1px solid var(--line); display:block; }}
  .links {{ display:flex; flex-wrap:wrap; gap:8px; margin-top:14px; }}
  .btn {{ display:inline-flex; align-items:center; gap:5px; background:transparent; border:1px solid var(--line-hi); padding:7px 12px; border-radius:4px; font-size:0.8rem; font-weight:500; color:var(--ink-2); transition:transform 0.14s ease, background 0.14s ease, border-color 0.14s ease, color 0.14s ease; }}
  .btn:hover {{ background:var(--surface-2); border-color:rgba(233,237,243,0.28); color:var(--ink); text-decoration:none; transform:translateY(-1px); }}
  .btn:active {{ transform:translateY(0); }}
  .btn-primary {{ background:var(--accent); border-color:var(--accent); color:var(--accent-ink); }}
  .btn-primary:hover {{ background:#79c8fd; border-color:#79c8fd; color:var(--accent-ink); }}
  pre {{ background:var(--inset); border:1px solid var(--line); padding:14px; border-radius:4px; overflow-x:auto; max-width:100%; font-family:var(--font-mono); font-size:0.78rem; color:var(--ink-2); white-space:pre-wrap; overflow-wrap:anywhere; word-break:break-word; }}
  .raw-item {{ border:1px solid var(--line); border-radius:4px; background:var(--inset); margin-bottom:10px; padding:10px 12px; }}
  .raw-item:last-child {{ margin-bottom:0; }}
  .raw-item > summary {{ cursor:pointer; font-size:0.82rem; color:var(--ink); line-height:1.45; }}
  .raw-item > pre {{ margin:10px 0 0; border-color:rgba(255,255,255,0.06); }}
  .top-nav {{ font-size:0.82rem; color:var(--muted); }}
  @media (max-width: 600px) {{
    .wrap {{ padding:14px 12px 36px; }}
    .card {{ padding:14px; }}
    table {{ font-size:0.78rem; }}
    th, td {{ padding:7px 8px; }}
    th:nth-child(4), td:nth-child(4) {{ min-width:140px; }}
  }}
</style>
</head>
<body>
<nav class="topbar">
  <div class="topbar-inner">
    <a class="brand" href="index.html"><span class="brand-tag">DOT / DFOT</span>Devasthal GCN Alert Monitor</a>
    {topbar_nav}
  </div>
</nav>
<div class="wrap">
  <header>
    <div>
      <h1>{html.escape(alert.event_id)}<span class="cat-tag">{html.escape(alert.category)}</span></h1>
      <div class="muted" style="margin-top:4px;font-size:0.88rem;">{html.escape(alert.title)}</div>
      {f'<div style="margin-top:6px;">{meta_badges}</div>' if meta_badges else ''}
    </div>
    {_status_badge("ERR_TOO_LARGE" if (canonical_event or {}).get("overall_status") == "ERR_TOO_LARGE" else obs.overall_status)}
  </header>

  <section class="card card-meta">
    <div class="metrics">
      <div><span class="lbl">RA / Dec (J2000)</span><span class="val">{html.escape(obs.ra_hms)} {html.escape(obs.dec_dms)}</span></div>
      <div><span class="lbl">Decimal (deg)</span><span class="val">{obs.ra_deg:.5f}, {obs.dec_deg:+.5f}</span></div>
      <div><span class="lbl">Error Radius</span><span class="val">{html.escape(err_str)}</span></div>
      <div><span class="lbl">Source</span><span class="val">{src_link}</span></div>
      <div><span class="lbl">Dark Window (IST)</span><span class="val">{obs.night_start_ist} – {obs.night_end_ist} IST</span></div>
      <div><span class="lbl">Moon Illumination</span><span class="val">{obs.moon_illum_pct:.1f}%</span></div>
      <div><span class="lbl">Evaluated</span><span class="val">{html.escape(obs.eval_time_ist)}</span></div>
    </div>
    <div class="links">{ext_links}</div>
  </section>

  {plot_html}
  {cards_html}
  {linked_html}

{raw_section_html}
</div>
<script>
(function () {{
  fetch("/api/weather", {{ cache: "no-store" }}).then(function (r) {{ return r.ok ? r.json() : null; }}).then(function (d) {{
    if (!d) return;
    var col = {{ safe: "#34d399", warning: "#f5b851", no_obs: "#f07178", unknown: "#8b93a3" }};
    document.querySelectorAll("[data-wx-station]").forEach(function (el) {{
      var k = el.getAttribute("data-wx-station");
      var st = d[k];
      if (!st || st.status === "offline") return;
      var c = col[st.observing_status] || col.unknown;
      var t = k === "dot" ? st.air_temp : st.outside_temp;
      var h = st.humidity;
      var w = st.wind_speed;
      var parts = [];
      if (t !== null && t !== undefined) parts.push(Number(t).toFixed(1) + "°C");
      if (h !== null && h !== undefined) parts.push(Math.round(h) + "% RH");
      if (w !== null && w !== undefined) parts.push(Number(w).toFixed(1) + " m/s");
      el.innerHTML = '<span class="wx-dot" style="background:' + c + ';"></span>' + parts.join(" · ");
      el.title = "Live " + k.toUpperCase() + " weather (" + st.observing_status + (st.status === "stale" ? ", stale" : "") + ")";
      el.hidden = false;
    }});
  }}).catch(function () {{}});
}})();
</script>
</body>
</html>
"""
    out_file.write_text(doc, encoding="utf-8")
    return out_file


def generate_index_html(
    events: list[dict[str, Any]],
    reports_dir: Path,
    *,
    max_age_days: int | None = 14,
    reference_date: date | None = None,
    alerts_by_event: dict[str, list[dict[str, Any]]] | None = None,
    output_filename: str = "index.html",
) -> Path:
    """Write reports/index.html listing recent non-manual alerts sorted by event date desc."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    today = reference_date or datetime.now(timezone.utc).date()

    filtered: list[tuple[date | None, dict[str, Any]]] = []
    for ev in events:
        if ev.get("category") == "MANUAL" or str(ev.get("last_source_id") or "").startswith("manual:"):
            continue
        if not ev.get("report_file"):
            continue
        ev_date = _parse_event_date(
            str(ev.get("event_id", "")),
            ev.get("trigger_time_utc"),
            ev.get("event_date"),
        )
        if max_age_days is not None and ev_date is not None and (today - ev_date).days > max_age_days:
            continue
        filtered.append((ev_date, ev))

    filtered.sort(
        key=lambda item: (
            item[0].isoformat() if item[0] is not None else "",
            str(item[1].get("trigger_time_utc") or ""),
        ),
        reverse=True,
    )

    rows = ""
    for idx, (ev_date, ev) in enumerate(filtered):
        status = ev.get("overall_status") or "UNKNOWN"
        rep_file = ev["report_file"]
        err = f"{ev['error_arcsec']:.1f}\"" if ev.get("error_arcsec") is not None else "—"
        has_coords = ev.get("ra_deg") is not None and ev.get("dec_deg") is not None
        coords = f"{ev['ra_deg']:.3f}, {ev['dec_deg']:+.3f}" if has_coords else "—"
        planner_cell = (
            f'<a class="icon-btn icon-planner" target="_blank" rel="noopener" '
            f'title="Open {html.escape(ev["event_id"])} in Visibility Planner" '
            f'href="{html.escape(_planner_url(ev["ra_deg"], ev["dec_deg"], ev["event_id"]))}">{_ICON_PLANNER}</a>'
            if has_coords
            else '<span class="muted">—</span>'
        )
        date_str = ev_date.isoformat() if ev_date is not None else "—"
        aliases = _parse_json_list(ev.get("aliases_json"))
        other_aliases = [a for a in aliases if a.lower() != str(ev["event_id"]).lower()]
        instruments = _parse_json_list(ev.get("instruments_json"))
        raw_linked = (
            ev.get("linked_alerts")
            if isinstance(ev.get("linked_alerts"), list)
            else (alerts_by_event or {}).get(ev["event_id"], [])
        )
        linked = _sort_alerts_priority(raw_linked) if raw_linked else []
        sub_id = f"sub-ev-{idx}"
        row_cls = "ev-row ev-row-alt" if idx % 2 == 1 else "ev-row"

        sub_parts: list[str] = []
        if len(linked) > 1:
            # Grouped event: decluttered parent row (toggle + muted aliases; instruments live in sub-rows)
            sub_parts.append(
                f'<button type="button" class="alerts-toggle" data-target="{sub_id}" aria-expanded="false">'
                f'<span class="chev">▸</span> {len(linked)} alerts</button>'
            )
            if other_aliases:
                sub_parts.append(
                    f'<span class="alias-sub">aka {html.escape(", ".join(other_aliases[:4]))}</span>'
                )
        else:
            # Single-alert event: show SOURCE / INST directly on main row
            if linked:
                s_type = str(linked[0].get("source_type") or "alert").upper()
                s_inst = str(linked[0].get("instrument") or "").strip()
            else:
                last_src = str(ev.get("last_source_id") or "")
                s_type = last_src.split(":", 1)[0].upper() if ":" in last_src else ""
                s_inst = instruments[0] if instruments else ""
            if s_type:
                sub_parts.append(f'<span class="src-tag">{html.escape(s_type)}</span>')
            if s_inst:
                sub_parts.append(f'<span class="inst-tag">{html.escape(s_inst)}</span>')
            if other_aliases:
                sub_parts.append(
                    f'<span class="alias-sub">aka {html.escape(", ".join(other_aliases[:3]))}</span>'
                )
        ev_sub_html = f'<div class="ev-sub">{"".join(sub_parts)}</div>' if sub_parts else ""

        upd_full = str(ev.get("updated_at", ""))[:19].replace("T", " ")
        upd_short = upd_full[5:16] if len(upd_full) >= 16 else upd_full

        rows += (
            f'<tr class="{row_cls}">'
            f'<td><a class="ev-link" href="{html.escape(rep_file)}">{html.escape(ev["event_id"])}</a>{ev_sub_html}</td>'
            f'<td class="mono muted">{date_str}</td>'
            f'<td><span class="cat-tag">{html.escape(ev.get("category", ""))}</span></td>'
            f"<td>{_status_badge(status, compact=True)}</td>"
            f'<td class="mono">{coords}</td>'
            f'<td class="mono muted">{err}</td>'
            f"<td>{planner_cell}</td>"
            f'<td class="mono muted" title="{html.escape(upd_full)} UTC">{html.escape(upd_short)} UTC</td>'
            f"</tr>"
        )

        if len(linked) > 1:
            sub_rows = ""
            for la in linked:
                la_time_full = str(la.get("trigger_time_utc") or la.get("received_at") or "")[:19].replace("T", " ")
                la_time = html.escape(la_time_full[5:16] if len(la_time_full) >= 16 else la_time_full)
                la_type = html.escape(str(la.get("source_type") or "alert").upper())
                la_inst = str(la.get("instrument") or "").strip()
                inst_pill = (
                    f'<span class="inst-tag">{html.escape(la_inst)}</span>' if la_inst else ""
                )
                la_title = html.escape(str(la.get("title") or la.get("raw_event_id") or ""))
                la_rep = str(la.get("report_path") or "").strip()
                title_html = (
                    f'<a class="sub-title-link" href="{html.escape(la_rep)}">{la_title}</a>'
                    if la_rep
                    else la_title
                )
                la_sub = str(la.get("submitter") or "").strip()
                sub_line = f'<div class="sub-submitter">{html.escape(la_sub)}</div>' if la_sub else ""
                la_has_coords = la.get("ra_deg") is not None and la.get("dec_deg") is not None
                la_coords = (
                    f"{float(la['ra_deg']):.4f}, {float(la['dec_deg']):+.4f}"
                    if la_has_coords
                    else "—"
                )
                la_err = (
                    f"{float(la['error_arcsec']):.1f}\""
                    if la.get("error_arcsec") is not None
                    else "—"
                )
                la_url = str(la.get("url") or "").strip()
                act_parts: list[str] = []
                if la_rep:
                    act_parts.append(
                        f'<a class="icon-btn icon-report" href="{html.escape(la_rep)}" title="Open Alert Report">{_ICON_REPORT}</a>'
                    )
                if la_has_coords:
                    p_label = f"{ev['event_id']} ({la_inst})" if la_inst else str(ev["event_id"])
                    p_href = _planner_url(float(la["ra_deg"]), float(la["dec_deg"]), p_label)
                    act_parts.append(
                        f'<a class="icon-btn icon-planner" href="{html.escape(p_href)}" target="_blank" rel="noopener" title="Open {html.escape(p_label)} in Visibility Planner">{_ICON_PLANNER}</a>'
                    )
                else:
                    act_parts.append('<span class="icon-placeholder" title="No coordinates">—</span>')
                if la_url:
                    act_parts.append(
                        f'<a class="icon-btn icon-gcn" href="{html.escape(la_url)}" target="_blank" rel="noopener" title="Open GCN Source">{_ICON_GCN}</a>'
                    )
                actions_cell = f'<div class="sub-actions">{"".join(act_parts)}</div>'
                sub_rows += (
                    f"<tr>"
                    f'<td class="mono muted" title="{html.escape(la_time_full)} UTC">{la_time} UTC</td>'
                    f'<td><span class="src-tag">{la_type}</span>{inst_pill}</td>'
                    f'<td class="sub-title">{title_html}{sub_line}</td>'
                    f'<td class="mono">{la_coords}</td>'
                    f'<td class="mono muted">{la_err}</td>'
                    f"<td>{actions_cell}</td>"
                    f"</tr>"
                )
            panel_links = [
                f'<a class="sub-act" href="./{html.escape(rep_file)}">Open Alert Page ↗</a>'
            ]
            if has_coords:
                ev_planner_href = html.escape(_planner_url(ev["ra_deg"], ev["dec_deg"], ev["event_id"]))
                panel_links.append(
                    f'<a class="sub-act sub-act-planner" href="{ev_planner_href}" target="_blank" rel="noopener">Open in Visibility Planner ↗</a>'
                )
            rows += (
                f'<tr class="sub-row" id="{sub_id}" hidden>'
                f'<td colspan="8">'
                f'<div class="sub-panel">'
                f'<div class="sub-panel-bar">{"".join(panel_links)}</div>'
                f'<table class="sub-table">'
                f'<thead><tr><th>UTC</th><th>Source / Inst</th><th>Title / Submitter</th><th>RA, Dec (°)</th><th>Err</th><th>Actions</th></tr></thead>'
                f"<tbody>{sub_rows}</tbody>"
                f"</table>"
                f"</div>"
                f"</td>"
                f"</tr>"
            )

    if not rows:
        rows = '<tr><td colspan="8" class="muted" style="text-align:center;padding:24px;">No recent alerts yet.</td></tr>'

    doc = f"""<!DOCTYPE html>
<html lang="en" data-radius="sharp">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Devasthal DOT / DFOT — Recent GCN Alerts</title>
{_FONT_LINKS}
<style>
  :root {{
    color-scheme: dark;
    --bg: #090a0d;
    --surface: #14161c;
    --surface-head: #1b1e26;
    --surface-2: #1e222c;
    --inset: #0b0d12;
    --line: rgba(255, 255, 255, 0.11);
    --line-hi: rgba(255, 255, 255, 0.22);
    --ink: #eef1f6;
    --ink-2: #bcc3d0;
    --muted: #8b93a3;
    --accent: #5ab9fc;
    --accent-ink: #090a0d;
    --shadow: 0 8px 24px rgba(0, 0, 0, 0.48), inset 0 1px 0 rgba(255, 255, 255, 0.05);
    --font-sans: "IBM Plex Sans", system-ui, -apple-system, Segoe UI, sans-serif;
    --font-mono: "IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }}
  *, *::before, *::after {{ box-sizing: border-box; }}
  html, body {{ margin:0; padding:0; max-width:100%; overflow-x:hidden; font-family:var(--font-sans); background:var(--bg); color:var(--ink); -webkit-font-smoothing:antialiased; }}
  .topbar {{ background:#12141a; border-bottom:1px solid var(--line); box-shadow:0 4px 18px rgba(0, 0, 0, 0.45); }}
  .topbar-inner {{ max-width:1180px; margin:0 auto; padding:12px 16px; display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }}
  .brand {{ display:inline-flex; align-items:center; gap:10px; }}
  .brand-tag {{ background:var(--accent); color:var(--accent-ink); font-family:var(--font-mono); font-size:0.72rem; font-weight:500; padding:2px 7px; border-radius:4px; letter-spacing:0.04em; }}
  h1 {{ font-size:clamp(1rem, 3.2vw, 1.15rem); font-weight:500; letter-spacing:-0.02em; margin:0; color:var(--ink); }}
  .sub {{ font-size:0.78rem; color:var(--muted); margin-top:2px; }}
  .wrap {{ max-width:1180px; width:100%; margin:0 auto; padding:20px 16px 40px; }}
  a {{ color:var(--accent); text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
  .btn-primary {{ display:inline-flex; align-items:center; gap:6px; background:var(--accent); border:1px solid var(--accent); color:var(--accent-ink); padding:7px 13px; border-radius:4px; font-size:0.82rem; font-weight:500; transition:transform 0.14s ease, background 0.14s ease; }}
  .btn-primary:hover {{ background:#79c8fd; border-color:#79c8fd; text-decoration:none; transform:translateY(-1px); }}
  .btn-primary:active {{ transform:translateY(0); }}
  .topbar-right {{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; }}
  .wx-pill {{ display:inline-flex; align-items:center; gap:7px; padding:5px 10px; border-radius:4px; border:1px solid var(--line); background:var(--inset); font-family:var(--font-mono); font-size:0.74rem; color:var(--ink-2); white-space:nowrap; transition:border-color 0.14s ease, background 0.14s ease; }}
  .wx-pill:hover {{ border-color:var(--line-hi); background:var(--surface-2); color:var(--ink); text-decoration:none; }}
  .wx-dot {{ width:6px; height:6px; border-radius:50%; display:inline-block; vertical-align:middle; margin:0 3px 0 4px; }}
  .mono {{ font-family:var(--font-mono); font-variant-numeric:tabular-nums; font-size:0.82rem; }}
  .ev-link {{ font-family:var(--font-mono); font-weight:500; color:var(--ink); }}
  .ev-link:hover {{ color:var(--accent); }}
  .cat-tag {{ font-family:var(--font-mono); font-size:0.72rem; color:var(--ink-2); background:var(--inset); border:1px solid var(--line); padding:2px 6px; border-radius:4px; }}
  .ev-sub {{ display:flex; flex-wrap:wrap; align-items:center; gap:5px; margin-top:5px; white-space:normal; }}
  .inst-tag {{ font-family:var(--font-mono); font-size:0.66rem; color:#5ab9fc; background:rgba(90,185,252,0.10); border:1px solid rgba(90,185,252,0.24); padding:1px 5px; border-radius:4px; }}
  .src-tag {{ font-family:var(--font-mono); font-size:0.64rem; color:var(--ink-2); background:rgba(255,255,255,0.05); border:1px solid var(--line); padding:1px 5px; border-radius:4px; margin-right:5px; }}
  .alias-sub {{ font-family:var(--font-mono); font-size:0.68rem; color:var(--muted); }}
  .alerts-toggle {{ display:inline-flex; align-items:center; gap:4px; background:rgba(229,169,60,0.10); border:1px solid rgba(229,169,60,0.32); color:#e5a93c; padding:1px 6px; border-radius:4px; font-family:var(--font-mono); font-size:0.68rem; font-weight:500; cursor:pointer; transition:background 0.14s ease, border-color 0.14s ease; }}
  .alerts-toggle:hover {{ background:rgba(229,169,60,0.18); border-color:rgba(229,169,60,0.52); }}
  .alerts-toggle .chev {{ display:inline-block; transition:transform 0.14s ease; }}
  .alerts-toggle[aria-expanded="true"] .chev {{ transform:rotate(90deg); }}
  .badge {{ display:inline-flex; align-items:center; gap:5px; padding:3px 7px; border-radius:4px; font-family:var(--font-mono); font-weight:500; font-size:0.7rem; letter-spacing:0.02em; white-space:nowrap; }}
  .dot {{ width:6px; height:6px; border-radius:50%; flex-shrink:0; }}
  .icon-btn {{ display:inline-flex; align-items:center; justify-content:center; width:26px; height:26px; border-radius:4px; border:1px solid var(--line); background:rgba(255,255,255,0.03); color:var(--ink-2); transition:background 0.14s ease, border-color 0.14s ease, color 0.14s ease, transform 0.14s ease; }}
  .icon-btn:hover {{ transform:translateY(-1px); text-decoration:none; }}
  .icon-planner {{ color:#5ab9fc; border-color:rgba(90,185,252,0.32); background:rgba(90,185,252,0.10); }}
  .icon-planner:hover {{ background:rgba(90,185,252,0.20); border-color:rgba(90,185,252,0.55); color:#79c8fd; }}
  .icon-report {{ color:#e5a93c; border-color:rgba(229,169,60,0.32); background:rgba(229,169,60,0.10); }}
  .icon-report:hover {{ background:rgba(229,169,60,0.20); border-color:rgba(229,169,60,0.55); color:#f5c56b; }}
  .icon-gcn {{ color:#2dd4bf; border-color:rgba(45,212,191,0.30); background:rgba(45,212,191,0.10); }}
  .icon-gcn:hover {{ background:rgba(45,212,191,0.20); border-color:rgba(45,212,191,0.55); color:#5eead4; }}
  .icon-placeholder {{ display:inline-flex; align-items:center; justify-content:center; width:26px; height:26px; font-family:var(--font-mono); font-size:0.75rem; color:var(--muted); }}
  .table-wrap {{ width:100%; overflow-x:auto; -webkit-overflow-scrolling:touch; border:1px solid var(--line); border-top:2px solid var(--accent); border-radius:6px; background:var(--surface); box-shadow:var(--shadow); }}
  table {{ width:100%; border-collapse:collapse; font-size:0.84rem; }}
  th, td {{ text-align:left; padding:10px 10px; border-bottom:1px solid var(--line); white-space:nowrap; vertical-align:middle; }}
  tbody tr.ev-row {{ transition:background 0.12s ease; }}
  tbody tr.ev-row-alt {{ background:rgba(255,255,255,0.02); }}
  tbody tr.ev-row:hover {{ background:var(--surface-2); }}
  tbody tr:last-child td {{ border-bottom:none; }}
  th {{ color:var(--ink-2); background:var(--surface-head); font-size:0.72rem; font-weight:500; text-transform:uppercase; letter-spacing:0.05em; }}
  tr.sub-row > td {{ padding:0; background:rgba(9,10,13,0.68); border-bottom:1px solid var(--line); white-space:normal; }}
  .sub-panel {{ padding:10px 14px 12px 20px; border-left:2px solid rgba(229,169,60,0.45); }}
  .sub-panel-bar {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:8px; }}
  .sub-table {{ width:100%; min-width:600px; border-collapse:collapse; font-size:0.78rem; background:var(--inset); border:1px solid var(--line); border-radius:4px; overflow:hidden; }}
  .sub-table th {{ background:#13161e; color:var(--muted); font-size:0.66rem; padding:7px 10px; }}
  .sub-table td {{ padding:8px 10px; border-bottom:1px solid rgba(255,255,255,0.06); vertical-align:top; }}
  .sub-table tbody tr:last-child td {{ border-bottom:none; }}
  .sub-table tbody tr:hover {{ background:rgba(255,255,255,0.03); }}
  .sub-title {{ white-space:normal; min-width:220px; color:var(--ink); }}
  .sub-title-link {{ color:var(--ink); font-weight:500; }}
  .sub-title-link:hover {{ color:var(--accent); }}
  .sub-submitter {{ font-size:0.7rem; color:var(--muted); margin-top:2px; }}
  .sub-actions {{ display:inline-flex; align-items:center; gap:5px; flex-wrap:nowrap; }}
  .sub-act {{ display:inline-flex; align-items:center; padding:2px 6px; border-radius:4px; border:1px solid var(--line); background:rgba(255,255,255,0.03); font-family:var(--font-mono); font-size:0.68rem; color:var(--ink-2); white-space:nowrap; }}
  .sub-act:hover {{ border-color:var(--line-hi); color:var(--ink); text-decoration:none; background:rgba(255,255,255,0.07); }}
  .sub-act-planner {{ color:var(--accent); border-color:rgba(90,185,252,0.28); background:rgba(90,185,252,0.08); }}
  .sub-act-planner:hover {{ border-color:rgba(90,185,252,0.5); background:rgba(90,185,252,0.16); color:var(--accent); }}
  .muted {{ color:var(--muted); }}
  footer {{ margin-top:14px; font-size:0.76rem; color:var(--muted); display:flex; justify-content:space-between; flex-wrap:wrap; gap:8px; }}
</style>
</head>
<body>
<nav class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <span class="brand-tag">DOT / DFOT</span>
      <div>
        <h1>Devasthal GCN Alert Monitor</h1>
        <div class="sub">3.6m DOT &amp; 1.3m DFOT · ARIES Devasthal Observatory</div>
      </div>
    </div>
    <div class="topbar-right">
      <a class="wx-pill" id="idxWeatherPill" href="planner/" title="Live Devasthal Weather — click to open Visibility Planner">
        <span>DOT<span class="wx-dot" id="idxDotDot" style="background:#8b93a3;"></span><span id="idxDotVal">--%</span></span>
        <span class="muted">|</span>
        <span>DFOT<span class="wx-dot" id="idxDfotDot" style="background:#8b93a3;"></span><span id="idxDfotVal">--%</span></span>
      </a>
      <a class="btn-primary" href="planner/">Visibility Planner ↗</a>
    </div>
  </div>
</nav>
<div class="wrap">
  <div class="table-wrap">
    <table>
      <thead><tr><th>Event</th><th>Date</th><th>Type</th><th>Status</th><th>RA, Dec (°)</th><th>Err</th><th>Planner</th><th>Updated</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>
  <footer>
    <span>Showing recent alerts (≤14 days) sorted newest first</span>
    <span>Devasthal, Nainital · 2450 m</span>
  </footer>
</div>
<script>
document.addEventListener("click", function (ev) {{
  var btn = ev.target.closest(".alerts-toggle");
  if (!btn) return;
  var row = document.getElementById(btn.getAttribute("data-target"));
  if (!row) return;
  var open = row.hidden;
  row.hidden = !open;
  btn.setAttribute("aria-expanded", open ? "true" : "false");
}});
(function () {{
  function loadWx() {{
    fetch("/api/weather", {{ cache: "no-store" }}).then(function (r) {{ return r.ok ? r.json() : null; }}).then(function (d) {{
      if (!d) return;
      var col = {{ safe: "#34d399", warning: "#f5b851", no_obs: "#f07178", unknown: "#8b93a3" }};
      var dot = d.dot || {{}}, dfot = d.dfot || {{}};
      var dDot = document.getElementById("idxDotDot"), dVal = document.getElementById("idxDotVal");
      var fDot = document.getElementById("idxDfotDot"), fVal = document.getElementById("idxDfotVal");
      var pill = document.getElementById("idxWeatherPill");
      if (dDot) dDot.style.background = dot.status === "offline" ? col.unknown : (col[dot.observing_status] || col.unknown);
      if (dVal) dVal.textContent = dot.status === "offline" ? "off" : (Math.round(dot.humidity || 0) + "% " + Number(dot.wind_speed || 0).toFixed(1) + "m/s");
      if (fDot) fDot.style.background = dfot.status === "offline" ? col.unknown : (col[dfot.observing_status] || col.unknown);
      if (fVal) fVal.textContent = dfot.status === "offline" ? "off" : (Math.round(dfot.humidity || 0) + "% " + Number(dfot.wind_speed || 0).toFixed(1) + "m/s");
      if (pill) {{
        pill.title = "DOT: " + (dot.status === "offline" ? "offline" : (dot.air_temp + "°C, " + dot.humidity + "% RH, ΔT " + dot.dew_spread_c + "°C, " + dot.wind_speed + " m/s"))
          + " | DFOT: " + (dfot.status === "offline" ? "offline" : (dfot.outside_temp + "°C, " + dfot.humidity + "% RH, ΔT " + dfot.dew_spread_c + "°C, " + dfot.wind_speed + " m/s"));
      }}
    }}).catch(function () {{}});
  }}
  loadWx();
  setInterval(loadWx, 30000);
}})();
</script>
</body>
</html>
"""
    out = reports_dir / output_filename
    out.write_text(doc, encoding="utf-8")
    return out
