"""CLI and daemon entrypoint for the DOT & DFOT GCN Alert Monitor."""

from __future__ import annotations

import argparse
import logging
import sys
import threading
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from astropy import units as u
from astropy.coordinates import SkyCoord

from .config import AppConfig, load_config
from .gcn_stream import (
    WatchdogTimeoutError,
    fetch_circular_rest,
    replay_kafka_notices,
    run_kafka_consumer,
    search_circulars_for_event,
)
from .notifier import (
    format_telegram_html,
    send_admin_health_notice,
    send_telegram_alert,
    send_telegram_text,
)
from .observability import ObservabilityEngine
from .parser import (
    ParsedAlert,
    detect_instrument,
    extract_aliases,
    extract_event_date,
    normalize_event_id,
    parse_circular,
    parse_utc_timestamp,
    to_utc_iso,
)
from .plotter import render_visibility_plot
from .report import alert_report_filename, generate_html_report, generate_index_html, safe_slug
from .storage import StateStore
from .web_server import serve_reports

logger = logging.getLogger("dot_monitor")


class AlertPipeline:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.store = StateStore(cfg.db_path)
        self.engine = ObservabilityEngine(cfg)

    def process_alert(
        self,
        alert: ParsedAlert,
        *,
        dry_run: bool = False,
        force: bool = False,
        notify: bool = True,
    ) -> dict:
        if not force and self.store.is_seen(alert.source_id):
            logger.debug("Already processed %s; skipping.", alert.source_id)
            return {"skipped": True, "reason": "already_seen"}

        # Age filter evaluated ONLY on message publication timestamp (createdOn / published_at_utc)
        max_age_h = self.cfg.max_alert_age_hours
        if not force and max_age_h is not None and alert.published_at_utc:
            pub_dt = parse_utc_timestamp(alert.published_at_utc)
            if pub_dt is not None:
                age_h = (datetime.now(timezone.utc) - pub_dt).total_seconds() / 3600.0
                if age_h > max_age_h:
                    logger.info(
                        "Skipping stale replay %s (%s): published %.1fh ago (> %.1fh).",
                        alert.event_id,
                        alert.source_id,
                        age_h,
                        max_age_h,
                    )
                    if not dry_run:
                        self.store.record_message(
                            alert.source_id, alert.source_type, alert.category, alert.event_id, "STALE_REPLAY"
                        )
                    return {
                        "skipped": True,
                        "reason": f"stale_replay ({age_h:.1f}h > {max_age_h:.1f}h)",
                    }

        canonical_id = (
            alert.event_id
            if alert.category == "MANUAL"
            else self.store.resolve_canonical_event(
                alert.event_id,
                aliases=alert.aliases,
                ra_deg=alert.ra_deg,
                dec_deg=alert.dec_deg,
                error_arcsec=alert.error_arcsec,
                trigger_time_utc=alert.trigger_time_utc,
            )
        )

        if not alert.has_coords:
            logger.info("Matched %s -> %s (%s) but no coordinates found.", alert.event_id, canonical_id, alert.source_id)
            if not dry_run:
                self.store.record_message(
                    alert.source_id, alert.source_type, alert.category, canonical_id, "NO_COORDS"
                )
                if alert.category != "MANUAL":
                    self.store.upsert_event(
                        event_id=canonical_id,
                        category=alert.category,
                        ra_deg=None,
                        dec_deg=None,
                        error_arcsec=None,
                        overall_status="NO_COORDS",
                        report_file=None,
                        source_id=alert.source_id,
                        was_notified=False,
                        event_date=alert.event_date,
                        trigger_time_utc=alert.trigger_time_utc,
                        aliases=alert.aliases,
                        instrument=alert.instrument,
                    )
                    self.store.link_alert(
                        canonical_event_id=canonical_id,
                        source_id=alert.source_id,
                        raw_event_id=alert.event_id,
                        source_type=alert.source_type,
                        instrument=alert.instrument,
                        title=alert.title,
                        url=alert.url,
                        submitter=alert.submitter,
                        ra_deg=None,
                        dec_deg=None,
                        error_arcsec=None,
                        trigger_time_utc=alert.trigger_time_utc,
                        aliases=alert.aliases,
                        raw_text=alert.raw_text,
                        report_path=None,
                    )
                    self._regenerate_canonical_report(canonical_id)
                    generate_index_html(
                        self.store.recent_events(limit=100, include_alerts=True),
                        self.cfg.reports_dir,
                    )
            return {"skipped": True, "reason": "no_coords", "canonical_event_id": canonical_id}

        # Use tightest localization (or newer HITL refinement at same tier) for evaluation & canonical report
        prev = self.store.get_event(canonical_id)
        eval_ra, eval_dec, eval_err = alert.ra_deg, alert.dec_deg, alert.error_arcsec
        if prev is not None and prev.get("ra_deg") is not None and prev.get("dec_deg") is not None:
            prev_err = prev.get("error_arcsec")
            incoming_tighter = alert.error_arcsec is not None and (
                prev_err is None
                or alert.error_arcsec < prev_err
                or (alert.is_human_refined and alert.error_arcsec <= prev_err)
            )
            if not incoming_tighter:
                eval_ra = float(prev["ra_deg"])
                eval_dec = float(prev["dec_deg"])
                eval_err = prev_err

        # Anti-spam: mute Telegram when error radius > max_error_arcmin, but still generate HTML report & index entry
        max_err_arcmin = self.cfg.max_error_arcmin
        eval_err_arcmin = (eval_err / 60.0) if eval_err is not None else None
        is_err_too_large = (
            alert.category != "MANUAL"
            and max_err_arcmin is not None
            and eval_err_arcmin is not None
            and eval_err_arcmin > max_err_arcmin
        )
        if is_err_too_large:
            logger.info(
                "Muting Telegram for %s: error radius %.2f' exceeds max_error_arcmin %.1f' (generating report only)",
                canonical_id,
                eval_err_arcmin,
                max_err_arcmin,
            )

        obs = self.engine.evaluate(
            ra_deg=eval_ra,
            dec_deg=eval_dec,
            error_arcsec=eval_err,
        )
        effective_status = "ERR_TOO_LARGE" if is_err_too_large else obs.overall_status

        notify_statuses = set(
            self.cfg.alerts.get(
                "notify_statuses", ["OBSERVABLE_NOW", "OBSERVABLE_TONIGHT"]
            )
        )
        if bool(self.cfg.alerts.get("notify_marginal", False)):
            notify_statuses.add("MARGINAL")
        min_shrink = float(self.cfg.alerts.get("min_error_shrink_fraction", 0.30))

        # Telegram recency gate: during automatic catch-up, still ingest & update reports, but mute old alerts
        tg_max_age_h = self.cfg.telegram_max_alert_age_hours
        alert_ref_dt = parse_utc_timestamp(alert.published_at_utc or alert.trigger_time_utc)
        is_too_old_for_telegram = False
        alert_age_h: float | None = None
        if (
            not force
            and alert.category != "MANUAL"
            and tg_max_age_h is not None
            and alert_ref_dt is not None
        ):
            alert_age_h = (datetime.now(timezone.utc) - alert_ref_dt).total_seconds() / 3600.0
            if alert_age_h > tg_max_age_h:
                is_too_old_for_telegram = True
                logger.info(
                    "Muting Telegram for %s: alert age %.1fh exceeds telegram.max_alert_age_hours %.1fh (updating state & reports only)",
                    canonical_id,
                    alert_age_h,
                    tg_max_age_h,
                )

        if is_err_too_large:
            should_update, reason = False, f"error_too_large ({eval_err_arcmin:.2f}' > {max_err_arcmin:.1f}')"
        elif is_too_old_for_telegram and alert_age_h is not None and tg_max_age_h is not None:
            should_update, reason = False, f"catchup_too_old ({alert_age_h:.1f}h > {tg_max_age_h:.1f}h)"
        else:
            should_update, reason = (
                (True, "forced")
                if force
                else self.store.should_notify_update(
                    canonical_id, effective_status, alert.error_arcsec, min_shrink
                )
            )
        should_notify = (
            (not is_err_too_large)
            and (not is_too_old_for_telegram)
            and (effective_status in notify_statuses)
            and should_update
        )

        slug = safe_slug(canonical_id)
        dot_cfg = self.cfg.telescopes.get("DOT_3.6m")
        plot_path = self.cfg.reports_dir / f"{slug}.png"
        render_visibility_plot(
            event_id=canonical_id,
            obs=obs,
            out_path=plot_path,
            dot_max_alt_deg=dot_cfg.max_alt_deg if dot_cfg else 86.0,
        )

        canonical_alert = replace(
            alert,
            event_id=canonical_id,
            ra_deg=eval_ra,
            dec_deg=eval_dec,
            error_arcsec=eval_err,
        )

        sent = False
        if should_notify and notify and not dry_run:
            sent = send_telegram_alert(
                self.cfg, canonical_alert, obs, plot_path=plot_path, reason=reason
            )

        # Render individual alert report using this specific alert's coords/error/raw_text
        indiv_filename = alert_report_filename(canonical_id, alert.source_id)
        same_as_master = (
            eval_ra == alert.ra_deg
            and eval_dec == alert.dec_deg
            and eval_err == alert.error_arcsec
        )
        if same_as_master:
            indiv_obs = obs
            indiv_plot = plot_path
        else:
            indiv_obs = self.engine.evaluate(
                ra_deg=alert.ra_deg,
                dec_deg=alert.dec_deg,
                error_arcsec=alert.error_arcsec,
            )
            indiv_plot = self.cfg.reports_dir / f"{indiv_filename[:-5]}.png"
            render_visibility_plot(
                event_id=alert.event_id,
                obs=indiv_obs,
                out_path=indiv_plot,
                dot_max_alt_deg=dot_cfg.max_alt_deg if dot_cfg else 86.0,
            )
        generate_html_report(
            alert=alert,
            obs=indiv_obs,
            reports_dir=self.cfg.reports_dir,
            plot_path=indiv_plot,
            output_filename=indiv_filename,
            master_event_href=f"{slug}.html",
        )

        canonical_row: dict | None = None
        linked_alerts: list[dict] = []
        if not dry_run:
            self.store.record_message(
                alert.source_id, alert.source_type, alert.category, canonical_id, effective_status
            )
            canonical_row = self.store.upsert_event(
                event_id=canonical_id,
                category=alert.category,
                ra_deg=alert.ra_deg,
                dec_deg=alert.dec_deg,
                error_arcsec=alert.error_arcsec,
                overall_status=effective_status,
                report_file=f"{slug}.html",
                source_id=alert.source_id,
                was_notified=sent,
                summary={
                    t_key: {
                        "status": rep.status,
                        "window_ist": f"{rep.obs_start_ist}-{rep.obs_end_ist}" if rep.obs_start_ist else None,
                        "duration_h": rep.obs_duration_hours,
                    }
                    for t_key, rep in obs.telescopes.items()
                },
                event_date=alert.event_date,
                trigger_time_utc=alert.trigger_time_utc,
                aliases=alert.aliases,
                instrument=alert.instrument,
                is_human_refined=alert.is_human_refined,
            )
            self.store.link_alert(
                canonical_event_id=canonical_id,
                source_id=alert.source_id,
                raw_event_id=alert.event_id,
                source_type=alert.source_type,
                instrument=alert.instrument,
                title=alert.title,
                url=alert.url,
                submitter=alert.submitter,
                ra_deg=alert.ra_deg,
                dec_deg=alert.dec_deg,
                error_arcsec=alert.error_arcsec,
                trigger_time_utc=alert.trigger_time_utc,
                aliases=alert.aliases,
                raw_text=alert.raw_text,
                report_path=indiv_filename,
            )
            canonical_row = self.store.get_event(canonical_id)
            linked_alerts = self.store.get_event_alerts(canonical_id)

        html_path = generate_html_report(
            alert=canonical_alert,
            obs=obs,
            reports_dir=self.cfg.reports_dir,
            plot_path=plot_path,
            canonical_event=canonical_row,
            linked_alerts=linked_alerts,
        )
        if not dry_run:
            generate_index_html(
                self.store.recent_events(limit=100, include_alerts=True),
                self.cfg.reports_dir,
            )

        return {
            "event_id": canonical_id,
            "category": alert.category,
            "overall_status": effective_status,
            "html_path": str(html_path),
            "plot_path": str(plot_path),
            "should_notify": should_notify,
            "telegram_sent": sent,
            "reason": reason,
            "telegram_preview": format_telegram_html(canonical_alert, obs, reason=reason),
            "obs": obs,
        }

    def _regenerate_canonical_report(self, canonical_id: str) -> Path | None:
        """Regenerate <canonical_id>.html with all currently linked alerts when coords exist."""
        canonical_row = self.store.get_event(canonical_id)
        if not canonical_row or canonical_row.get("ra_deg") is None or canonical_row.get("dec_deg") is None:
            return None
        ra_deg = float(canonical_row["ra_deg"])
        dec_deg = float(canonical_row["dec_deg"])
        err_arcsec = canonical_row.get("error_arcsec")
        obs = self.engine.evaluate(ra_deg=ra_deg, dec_deg=dec_deg, error_arcsec=err_arcsec)
        slug = safe_slug(canonical_id)
        dot_cfg = self.cfg.telescopes.get("DOT_3.6m")
        plot_path = self.cfg.reports_dir / f"{slug}.png"
        if not plot_path.is_file():
            render_visibility_plot(
                event_id=canonical_id,
                obs=obs,
                out_path=plot_path,
                dot_max_alt_deg=dot_cfg.max_alt_deg if dot_cfg else 86.0,
            )
        linked_alerts = self.store.get_event_alerts(canonical_id)
        canonical_alert = ParsedAlert(
            source_id=str(canonical_row.get("last_source_id") or canonical_id),
            source_type="circular",
            category=str(canonical_row.get("category") or "GRB"),
            event_id=canonical_id,
            title=canonical_id,
            url="",
            ra_deg=ra_deg,
            dec_deg=dec_deg,
            error_arcsec=err_arcsec,
            trigger_time_utc=canonical_row.get("trigger_time_utc"),
            submitter="",
            raw_text="",
            event_date=canonical_row.get("event_date"),
        )
        return generate_html_report(
            alert=canonical_alert,
            obs=obs,
            reports_dir=self.cfg.reports_dir,
            plot_path=plot_path,
            canonical_event=canonical_row,
            linked_alerts=linked_alerts,
        )

    def backfill_event(self, event_id: str, *, force: bool = True) -> dict:
        """Fetch and attach all GCN Circulars for event_id from NASA GCN without Telegram spam."""
        canonical_id = self.store.resolve_canonical_event(event_id)
        norm_target = normalize_event_id(canonical_id)
        existing = self.store.get_event(canonical_id)
        default_cat = str(existing.get("category") or "GRB") if existing else "GRB"

        circ_ids = search_circulars_for_event(event_id, self.cfg)
        ingested: list[int] = []
        errors: list[str] = []
        for cid in circ_ids:
            try:
                payload = fetch_circular_rest(cid, self.cfg)
                alert = parse_circular(
                    payload, self.cfg.filter_patterns, enabled_categories=self.cfg.enabled_categories
                )
                if alert is None:
                    subj = str(payload.get("subject") or "")
                    body = str(payload.get("body") or "")
                    if norm_target and norm_target in normalize_event_id(f"{subj} {body}"):
                        pub_iso = to_utc_iso(payload.get("createdOn"))
                        alert = ParsedAlert(
                            source_id=f"circular:{cid}",
                            source_type="circular",
                            category=default_cat,
                            event_id=canonical_id,
                            title=subj or f"GCN Circular {cid}",
                            url=f"https://gcn.nasa.gov/circulars/{cid}",
                            ra_deg=None,
                            dec_deg=None,
                            error_arcsec=None,
                            trigger_time_utc=pub_iso,
                            submitter=str(payload.get("submitter") or ""),
                            raw_text=body,
                            published_at_utc=pub_iso,
                            event_date=extract_event_date(canonical_id, pub_iso),
                            aliases=extract_aliases(f"{subj}\n{body[:500]}", primary_id=canonical_id),
                            instrument=detect_instrument(f"{subj}\n{payload.get('submitter', '')}"),
                        )
                if alert is not None:
                    self.process_alert(alert, dry_run=False, force=force, notify=False)
                    ingested.append(cid)
            except Exception as exc:
                logger.warning("Backfill failed for circular %s: %s", cid, exc)
                errors.append(f"{cid}: {exc}")

        html_path = self._regenerate_canonical_report(canonical_id)
        generate_index_html(
            self.store.recent_events(limit=100, include_alerts=True),
            self.cfg.reports_dir,
        )
        return {
            "canonical_event_id": canonical_id,
            "found": len(circ_ids),
            "ingested": ingested,
            "errors": errors,
            "html_path": str(html_path) if html_path else None,
        }

    def refresh_dashboard(self) -> Path:
        """Re-evaluate visibility badges for recent active events and regenerate index.html."""
        events = self.store.recent_events(limit=100, include_alerts=True)
        now_date = datetime.now(timezone.utc).date()
        for ev in events:
            if ev.get("category") == "MANUAL" or ev.get("overall_status") == "ERR_TOO_LARGE":
                continue
            if ev.get("ra_deg") is None or ev.get("dec_deg") is None:
                continue
            ev_date_str = ev.get("event_date")
            if ev_date_str:
                try:
                    if (now_date - datetime.strptime(ev_date_str, "%Y-%m-%d").date()).days > 14:
                        continue
                except ValueError:
                    pass
            try:
                obs = self.engine.evaluate(
                    ra_deg=float(ev["ra_deg"]),
                    dec_deg=float(ev["dec_deg"]),
                    error_arcsec=ev.get("error_arcsec"),
                )
                summary = {
                    t_key: {
                        "status": rep.status,
                        "window_ist": f"{rep.obs_start_ist}-{rep.obs_end_ist}" if rep.obs_start_ist else None,
                        "duration_h": rep.obs_duration_hours,
                    }
                    for t_key, rep in obs.telescopes.items()
                }
                self.store.update_event_visibility(ev["event_id"], obs.overall_status, summary)
            except Exception:
                logger.debug("Dashboard refresh skipped %s", ev.get("event_id"), exc_info=True)
        return generate_index_html(
            self.store.recent_events(limit=100, include_alerts=True),
            self.cfg.reports_dir,
        )


def _parse_coord_arg(ra_str: str, dec_str: str) -> tuple[float, float]:
    try:
        return float(ra_str), float(dec_str)
    except ValueError:
        c = SkyCoord(ra_str, dec_str, unit=(u.hourangle, u.deg))
        return float(c.ra.deg), float(c.dec.deg)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="dot-monitor",
        description="Real-time NASA GCN Alert & Observability Monitor for 3.6m DOT & 1.3m DFOT",
    )
    ap.add_argument("--config", type=Path, default=None, help="Path to config.yaml")
    ap.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")

    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--daemon", action="store_true", help="Run live GCN Kafka monitor daemon")
    mode.add_argument("--serve", action="store_true", help="Run local HTTP server for HTML reports")
    mode.add_argument("--test-circular", type=int, metavar="ID", help="Fetch & evaluate a GCN Circular by ID")
    mode.add_argument("--backfill", type=str, metavar="EVENT_ID", help="Backfill all GCN Circulars for an event")
    mode.add_argument(
        "--replay-notices-hours",
        type=float,
        metavar="HOURS",
        help="Replay historical Kafka notices from the last N hours (Telegram muted)",
    )
    mode.add_argument(
        "--check-coord",
        nargs=2,
        metavar=("RA", "DEC"),
        help="Manual DOT/DFOT observability check (decimal deg or HMS DMS)",
    )
    mode.add_argument("--send-test-telegram", action="store_true", help="Send a test Telegram message")

    ap.add_argument(
        "--topic",
        action="append",
        default=None,
        help="Optional Kafka topic(s) for --replay-notices-hours (repeatable)",
    )

    ap.add_argument("--name", default="MANUAL_TARGET", help="Event name for --check-coord")
    ap.add_argument("--err-arcsec", type=float, default=None, help="Error radius in arcsec for --check-coord")
    ap.add_argument("--send", action="store_true", help="Actually send Telegram alert in --test-circular/--check-coord")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    cfg = load_config(args.config)

    if args.serve:
        serve_reports(
            reports_dir=cfg.reports_dir,
            host=cfg.web.get("host", "127.0.0.1"),
            port=int(cfg.web.get("port", 8765)),
        )
        return 0

    if args.send_test_telegram:
        ok = send_telegram_text(
            cfg,
            "🔭 <b>DOT/DFOT Alert Monitor</b> — Telegram test message OK.\n"
            f"Reports URL: {cfg.public_base_url or '(public_base_url not set)'}",
        )
        print("Telegram test sent:" , ok)
        return 0 if ok else 1

    pipeline = AlertPipeline(cfg)

    if args.check_coord:
        ra_deg, dec_deg = _parse_coord_arg(args.check_coord[0], args.check_coord[1])
        alert = ParsedAlert(
            source_id=f"manual:{args.name}",
            source_type="manual",
            category="MANUAL",
            event_id=args.name,
            title=f"Manual Observability Check: {args.name}",
            url="",
            ra_deg=ra_deg,
            dec_deg=dec_deg,
            error_arcsec=args.err_arcsec,
            trigger_time_utc=None,
            submitter="CLI",
            raw_text=f"Manual check RA={ra_deg:.6f}, Dec={dec_deg:+.6f}, err={args.err_arcsec}\"",
        )
        res = pipeline.process_alert(alert, dry_run=not args.send, force=True)
        print(res["telegram_preview"])
        print(f"\nHTML report: {res['html_path']}")
        print(f"Plot PNG:    {res['plot_path']}")
        return 0

    if args.backfill:
        res = pipeline.backfill_event(args.backfill, force=True)
        print(
            f"Backfill {res['canonical_event_id']}: found {res['found']}, "
            f"ingested {len(res['ingested'])} ({res['ingested']})"
        )
        if res["errors"]:
            print("Errors:", res["errors"])
        if res["html_path"]:
            print(f"HTML report: {res['html_path']}")
        return 0

    if args.replay_notices_hours is not None:
        summary = replay_kafka_notices(
            cfg,
            hours=args.replay_notices_hours,
            on_alert=lambda a: pipeline.process_alert(a, dry_run=False, force=False, notify=False),
            topics=args.topic,
        )
        print(
            f"Replay complete ({args.replay_notices_hours:g}h, topics={summary['topics']}): "
            f"read={summary['messages_read']}, parsed={summary['alerts_parsed']}, "
            f"processed={summary['alerts_processed']}"
        )
        return 0

    if args.test_circular is not None:
        payload = fetch_circular_rest(args.test_circular, cfg)
        alert = parse_circular(
            payload, cfg.filter_patterns, enabled_categories=cfg.enabled_categories
        )
        if alert is None:
            print(f"GCN Circular #{args.test_circular} did not match enabled EP/GRB/FRB filters.")
            return 0
        res = pipeline.process_alert(alert, dry_run=not args.send, force=True)
        if res.get("skipped"):
            print(f"Skipped: {res['reason']}")
        else:
            print(res["telegram_preview"])
            print(f"\nHTML report: {res['html_path']}")
        return 0

    if args.daemon:
        logger.info("Starting DOT/DFOT GCN Alert Monitor daemon...")
        stop_refresh = threading.Event()
        refresh_interval_sec = 20 * 60

        def _periodic_refresh() -> None:
            while not stop_refresh.wait(refresh_interval_sec):
                try:
                    pipeline.refresh_dashboard()
                    logger.info("Periodic dashboard refresh completed (index.html updated).")
                except Exception:
                    logger.exception("Periodic dashboard refresh failed")

        refresh_thread = threading.Thread(
            target=_periodic_refresh, name="dashboard-refresh", daemon=True
        )
        refresh_thread.start()

        def _on_watchdog(reason: str) -> None:
            send_admin_health_notice(
                cfg,
                f"⚠️ <b>DOT Alert Monitor watchdog triggered</b>\n{reason}",
            )

        try:
            run_kafka_consumer(
                cfg,
                lambda a: pipeline.process_alert(a),
                store=pipeline.store,
                on_watchdog_timeout=_on_watchdog,
            )
            return 0
        except WatchdogTimeoutError:
            return 1
        finally:
            stop_refresh.set()

    return 0


if __name__ == "__main__":
    sys.exit(main())
