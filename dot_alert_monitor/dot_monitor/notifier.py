"""Telegram Bot API notifier with visibility plot attachment and optional web report buttons."""

from __future__ import annotations

import html
import json
import logging
import time
from pathlib import Path

import requests

from .config import AppConfig
from .observability import SiteObservability, TelescopeReport
from .parser import ParsedAlert
from .report import safe_slug

logger = logging.getLogger(__name__)

STATUS_EMOJI = {
    "OBSERVABLE_NOW": "🟢",
    "OBSERVABLE_TONIGHT": "🔵",
    "MARGINAL": "🟡",
    "NOT_OBSERVABLE": "🔴",
}


def _short_fov_line(rep: TelescopeReport) -> str:
    good = [i.name for i in rep.instruments if i.verdict in ("SINGLE_POINTING", "TIGHT_FIT")]
    mosaic = [i.name for i in rep.instruments if i.verdict == "MOSAIC_SMALL"]
    parts = []
    if good:
        parts.append("Fit: " + ", ".join(good))
    if mosaic:
        parts.append("Tile: " + ", ".join(mosaic))
    return " | ".join(parts) if parts else "FoV: check report"


def format_telegram_html(
    alert: ParsedAlert,
    obs: SiteObservability,
    reason: str = "new_event",
) -> str:
    emoji = STATUS_EMOJI.get(obs.overall_status, "⚪")
    tag = " [UPDATE]" if reason != "new_event" else ""
    err_str = (
        f'{alert.error_arcsec:.1f}" ({alert.error_arcmin:.2f}\')'
        if alert.error_arcsec is not None and alert.error_arcmin is not None
        else "N/A"
    )

    lines = [
        f"{emoji} <b>{html.escape(obs.overall_status.replace('_', ' '))}{tag} — {html.escape(alert.event_id)}</b> ({html.escape(alert.category)})",
        f"<b>RA/Dec:</b> <code>{html.escape(obs.ra_hms)} {html.escape(obs.dec_dms)}</code> | <b>Err:</b> {html.escape(err_str)}",
    ]

    for rep in obs.telescopes.values():
        t_emoji = STATUS_EMOJI.get(rep.status, "⚪")
        win = (
            f"{rep.obs_start_ist}–{rep.obs_end_ist} IST ({rep.obs_duration_hours:.1f}h)"
            if rep.obs_start_ist and rep.obs_end_ist
            else "No dark window"
        )
        tr_am = f"{rep.transit_airmass:.2f}" if rep.transit_airmass is not None else "—"
        lines.append(
            f"{t_emoji} <b>{html.escape(rep.display_name)}:</b> {html.escape(win)} | "
            f"Tr {rep.transit_ist} IST (AM {tr_am}) | {html.escape(_short_fov_line(rep))}"
        )
        if rep.zenith_keyhole:
            kh = rep.zenith_keyhole
            lines.append(
                f"   ⚠️ <i>DOT zenith keyhole (&gt;{kh.max_alt_deg:.0f}°): pause {kh.start_ist}–{kh.end_ist} IST (~{int(kh.duration_min)}m)</i>"
            )
        if rep.moon_warning and rep.min_moon_sep_deg is not None:
            lines.append(
                f"   🌙 <i>Moon warning: {obs.moon_illum_pct:.0f}% illum, min sep {rep.min_moon_sep_deg:.1f}°</i>"
            )

    lines.append(
        f"<b>Moon:</b> {obs.moon_illum_pct:.0f}% | <b>Dark:</b> {obs.night_start_ist}–{obs.night_end_ist} IST"
    )
    if reason != "new_event":
        lines.append(f"<i>Trigger: {html.escape(reason)}</i>")

    msg = "\n".join(lines)
    # Telegram photo caption limit is 1024 chars
    return msg[:1020] + "…" if len(msg) > 1024 else msg


def build_reply_markup(alert: ParsedAlert, cfg: AppConfig) -> dict | None:
    buttons: list[dict[str, str]] = []
    if cfg.public_base_url:
        report_url = f"{cfg.public_base_url}/{safe_slug(alert.event_id)}.html"
        buttons.append({"text": "📊 Full DOT/DFOT Report", "url": report_url})
    if alert.url and alert.url.startswith("http"):
        buttons.append({"text": "🔗 GCN Source", "url": alert.url})
    if not buttons:
        return None
    return {"inline_keyboard": [buttons]}


def send_telegram_alert(
    cfg: AppConfig,
    alert: ParsedAlert,
    obs: SiteObservability,
    plot_path: Path | None = None,
    reason: str = "new_event",
) -> bool:
    token = cfg.telegram_bot_token
    chat_ids = cfg.telegram_chat_ids
    if not token or not chat_ids:
        logger.warning("Telegram credentials not configured; skipping notification for %s", alert.event_id)
        return False

    caption = format_telegram_html(alert, obs, reason=reason)
    reply_markup = build_reply_markup(alert, cfg)
    attach_plot = bool(cfg.alerts.get("attach_plot", True))
    plot_bytes = plot_path.read_bytes() if (attach_plot and plot_path and plot_path.is_file()) else None
    plot_name = plot_path.name if plot_path else "visibility.png"

    any_sent = False
    for chat_id in chat_ids:
        try:
            if plot_bytes is not None:
                url = f"https://api.telegram.org/bot{token}/sendPhoto"
                data = {
                    "chat_id": chat_id,
                    "caption": caption,
                    "parse_mode": "HTML",
                }
                if reply_markup:
                    data["reply_markup"] = json.dumps(reply_markup)
                resp = requests.post(
                    url,
                    data=data,
                    files={"photo": (plot_name, plot_bytes, "image/png")},
                    timeout=20,
                )
            else:
                url = f"https://api.telegram.org/bot{token}/sendMessage"
                payload = {
                    "chat_id": chat_id,
                    "text": caption,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
                if reply_markup:
                    payload["reply_markup"] = reply_markup
                resp = requests.post(url, json=payload, timeout=15)

            resp.raise_for_status()
            logger.info("Sent Telegram alert for %s (%s) to %s", alert.event_id, obs.overall_status, chat_id)
            any_sent = True
        except Exception:
            logger.exception("Failed to send Telegram alert for %s to %s", alert.event_id, chat_id)
    return any_sent


def send_telegram_text(cfg: AppConfig, text: str) -> bool:
    token = cfg.telegram_bot_token
    chat_ids = cfg.telegram_chat_ids
    if not token or not chat_ids:
        logger.warning("Telegram credentials not configured.")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    any_sent = False
    for chat_id in chat_ids:
        resp = requests.post(
            url,
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
        resp.raise_for_status()
        any_sent = True
    return any_sent


_last_admin_notice_mono: float = 0.0


def send_admin_health_notice(
    cfg: AppConfig,
    text: str,
    *,
    min_interval_sec: float = 1800.0,
) -> bool:
    """Send a throttled health notice ONLY to personal/admin chat IDs (never public @channels)."""
    global _last_admin_notice_mono
    now_mono = time.monotonic()
    if _last_admin_notice_mono and (now_mono - _last_admin_notice_mono) < min_interval_sec:
        logger.debug("Skipping throttled admin health notice.")
        return False
    token = cfg.telegram_bot_token
    admin_ids = cfg.admin_chat_ids
    if not token or not admin_ids:
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    any_sent = False
    for chat_id in admin_ids:
        try:
            resp = requests.post(
                url,
                json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
                timeout=15,
            )
            resp.raise_for_status()
            any_sent = True
        except Exception:
            logger.warning("Failed to send admin health notice to %s", chat_id, exc_info=True)
    if any_sent:
        _last_admin_notice_mono = now_mono
    return any_sent
