"""Unit & integration tests for DOT/DFOT GCN Alert Monitor (EP, GRB, FRB + anti-spam)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from astropy.time import Time

from dot_monitor.config import load_config
from dot_monitor.main import AlertPipeline
from dot_monitor.notifier import build_reply_markup, format_telegram_html
from dot_monitor.observability import ObservabilityEngine
from dot_monitor.parser import (
    ParsedAlert,
    parse_circular,
    parse_classic_text_notice,
    parse_notice,
    parse_voevent_xml,
)
from dot_monitor.storage import StateStore


class TestParser(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config()

    def test_ep_fxt_sexagesimal_circular(self) -> None:
        payload = {
            "circularId": 39124,
            "subject": "EP261205a: Einstein Probe FXT follow-up observation",
            "submitter": "EP Team",
            "body": (
                "We observed EP261205a with EP-FXT.\n"
                "R.A. (J2000) = 05:24:12.40\n"
                "Dec. (J2000) = +29:21:39.0\n"
                "with a 90% error radius of 10 arcsec."
            ),
        }
        alert = parse_circular(payload, self.cfg.filter_patterns, self.cfg.enabled_categories)
        self.assertIsNotNone(alert)
        assert alert is not None
        self.assertEqual(alert.category, "EP")
        self.assertEqual(alert.event_id, "EP261205a")
        self.assertAlmostEqual(alert.ra_deg, 81.051667, places=3)
        self.assertAlmostEqual(alert.dec_deg, 29.360833, places=3)
        self.assertAlmostEqual(alert.error_arcsec, 10.0, places=2)

    def test_grb_circular_and_frb_toggle(self) -> None:
        grb_payload = {
            "circularId": 39300,
            "subject": "GRB 261205A: Swift-BAT refined analysis",
            "body": "RA = 05:10:00.0, Dec = +20:15:30, error radius 1.8 arcmin.",
        }
        alert = parse_circular(grb_payload, self.cfg.filter_patterns, self.cfg.enabled_categories)
        self.assertIsNotNone(alert)
        assert alert is not None
        self.assertEqual(alert.category, "GRB")
        self.assertEqual(alert.event_id, "GRB261205A")
        self.assertAlmostEqual(alert.error_arcsec, 108.0, places=1)

        # Toggle FRB off -> FRB circular ignored
        frb_payload = {
            "circularId": 39200,
            "subject": "FRB 20261205A: CHIME/FRB real-time detection",
            "body": "RA = 06h12m30.0s, Dec = +15d20m10s, uncertainty +/- 1.5 arcmin.",
        }
        self.assertIsNotNone(
            parse_circular(frb_payload, self.cfg.filter_patterns, {"EP", "GRB", "FRB"})
        )
        self.assertIsNone(
            parse_circular(frb_payload, self.cfg.filter_patterns, {"EP", "GRB"})
        )

    def test_unrelated_circular_ignored(self) -> None:
        payload = {
            "circularId": 39001,
            "subject": "IceCube-261201A: High-energy neutrino candidate",
            "body": "RA = 10:00:00, Dec = +10:00:00",
        }
        self.assertIsNone(
            parse_circular(payload, self.cfg.filter_patterns, self.cfg.enabled_categories)
        )

    def test_swift_classic_text_notices(self) -> None:
        bat_raw = (
            "TITLE:           GCN/SWIFT NOTICE\n"
            "NOTICE_DATE:     Sat 05 Dec 26 15:10:02 UT\n"
            "NOTICE_TYPE:     Swift-BAT GRB Position\n"
            "TRIGGER_NUM:     1234567,   Seg_Num: 0\n"
            "GRB_RA:          81.0520d {+05h 24m 12s} (J2000),\n"
            "GRB_DEC:         +29.3610d {+29d 21' 40\"} (J2000),\n"
            "GRB_ERROR:       3.00 [arcmin radius, statistical+systematic, 90% containment]\n"
            "GRB_DATE:        21000 TJD;   339 DOY;   26/12/05\n"
            "GRB_TIME:        54600.00 SOD {15:10:00.00} UT\n"
        ).encode("utf-8")
        bat = parse_classic_text_notice("gcn.classic.text.SWIFT_BAT_GRB_POS_ACK", bat_raw)
        self.assertIsNotNone(bat)
        assert bat is not None
        self.assertEqual(bat.category, "GRB")
        self.assertEqual(bat.event_id, "SWIFT_1234567")
        self.assertAlmostEqual(bat.ra_deg, 81.052, places=3)
        self.assertAlmostEqual(bat.dec_deg, 29.361, places=3)
        self.assertAlmostEqual(bat.error_arcsec, 180.0, places=1)

        xrt_raw = (
            "NOTICE_TYPE:     Swift-XRT Position\n"
            "TRIGGER_NUM:     1234567,   Seg_Num: 0\n"
            "GRB_RA:          81.0525d {+05h 24m 13s} (J2000),\n"
            "GRB_DEC:         +29.3612d {+29d 21' 40\"} (J2000),\n"
            "GRB_ERROR:       2.1 [arcsec radius, 90% containment]\n"
        ).encode("utf-8")
        xrt = parse_notice("gcn.classic.text.SWIFT_XRT_POSITION", xrt_raw)
        self.assertIsNotNone(xrt)
        assert xrt is not None
        # Same event_id so XRT refines BAT
        self.assertEqual(xrt.event_id, "SWIFT_1234567")
        self.assertAlmostEqual(xrt.error_arcsec, 2.1, places=2)

    def test_fermi_lat_classic_text_notice(self) -> None:
        lat_raw = (
            "NOTICE_TYPE:     Fermi-LAT Position Update\n"
            "TRIGGER_NUM:     789012345\n"
            "GRB_RA:          75.500d (J2000)\n"
            "GRB_DEC:         +18.250d (J2000)\n"
            "GRB_ERROR:       0.12 [deg radius, 90% containment]\n"
        ).encode("utf-8")
        lat = parse_notice("gcn.classic.text.FERMI_LAT_POS_UPD", lat_raw)
        self.assertIsNotNone(lat)
        assert lat is not None
        self.assertEqual(lat.event_id, "FERMI_LAT_789012345")
        self.assertAlmostEqual(lat.error_arcsec, 432.0, places=1)

    def test_svom_voevent_xml_notice(self) -> None:
        xml_raw = b"""<?xml version="1.0" encoding="UTF-8"?>
        <voe:VOEvent xmlns:voe="http://www.ivoa.net/xml/VOEvent/v2.0" ivorn="ivo://org.svom/fsc#sb26120501-mxt">
          <What>
            <Param name="Burst_Id" value="sb26120501"/>
          </What>
          <WhereWhen>
            <ObsDataLocation>
              <ObservationLocation>
                <AstroCoords coord_system_id="UTC-FK5-GEO">
                  <Time><TimeInstant><ISOTime>2026-12-05T15:30:00Z</ISOTime></TimeInstant></Time>
                  <Position2D unit="deg">
                    <Value2><C1>78.125</C1><C2>22.450</C2></Value2>
                    <Error2Radius unit="deg">0.008333</Error2Radius>
                  </Position2D>
                </AstroCoords>
              </ObservationLocation>
            </ObsDataLocation>
          </WhereWhen>
        </voe:VOEvent>
        """
        alert = parse_voevent_xml("gcn.notices.svom.voevent.mxt", xml_raw)
        self.assertIsNotNone(alert)
        assert alert is not None
        self.assertEqual(alert.category, "GRB")
        self.assertEqual(alert.event_id, "SVOM_sb26120501")
        self.assertAlmostEqual(alert.ra_deg, 78.125, places=3)
        self.assertAlmostEqual(alert.dec_deg, 22.450, places=3)
        self.assertAlmostEqual(alert.error_arcsec, 30.0, places=0)
        self.assertEqual(alert.trigger_time_utc, "2026-12-05T15:30:00Z")

    def test_ep_wxt_json_notice(self) -> None:
        raw = json.dumps(
            {
                "id": ["EP261205b"],
                "ra": 82.5,
                "dec": 18.2,
                "ra_dec_error": 0.05,
                "trigger_time": "2026-12-05T14:00:00Z",
            }
        ).encode("utf-8")
        alert = parse_notice("gcn.notices.einstein_probe.wxt.alert", raw)
        self.assertIsNotNone(alert)
        assert alert is not None
        self.assertEqual(alert.category, "EP")
        self.assertEqual(alert.event_id, "EP261205b")
        self.assertAlmostEqual(alert.error_arcsec, 180.0, places=1)


class TestObservability(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config()
        self.engine = ObservabilityEngine(self.cfg)
        self.night_time = Time("2026-12-05 18:00:00")

    def test_dot_zenith_keyhole_is_soft_warning_and_dfot_has_none(self) -> None:
        obs = self.engine.evaluate(ra_deg=75.0, dec_deg=29.36, error_arcsec=10.0, eval_time=self.night_time)
        dot = obs.telescopes["DOT_3.6m"]
        dfot = obs.telescopes["DFOT_1.3m"]

        self.assertIn(dot.status, ("OBSERVABLE_NOW", "OBSERVABLE_TONIGHT"))
        self.assertIsNotNone(dot.zenith_keyhole)
        assert dot.zenith_keyhole is not None
        self.assertGreater(dot.zenith_keyhole.peak_alt_deg, 86.0)

        self.assertIn(dfot.status, ("OBSERVABLE_NOW", "OBSERVABLE_TONIGHT"))
        self.assertIsNone(dfot.zenith_keyhole)

    def test_dfot_northern_dec_limit(self) -> None:
        obs = self.engine.evaluate(ra_deg=75.0, dec_deg=80.0, error_arcsec=15.0, eval_time=self.night_time)
        self.assertEqual(obs.telescopes["DFOT_1.3m"].status, "NOT_OBSERVABLE")
        self.assertIn(obs.telescopes["DOT_3.6m"].status, ("OBSERVABLE_NOW", "OBSERVABLE_TONIGHT", "MARGINAL"))

    def test_marginal_altitude_band(self) -> None:
        # Dec -35° peaks at ~25.6°: observable for 3.6m DOT (>=20°), marginal for 1.3m DFOT (20–30°)
        obs = self.engine.evaluate(ra_deg=75.0, dec_deg=-35.0, error_arcsec=30.0, eval_time=self.night_time)
        self.assertIn(obs.telescopes["DOT_3.6m"].status, ("OBSERVABLE_NOW", "OBSERVABLE_TONIGHT"))
        self.assertEqual(obs.telescopes["DFOT_1.3m"].status, "MARGINAL")
        # Dec -42° peaks at ~18.6°: marginal for 3.6m DOT (15–20°)
        obs_low = self.engine.evaluate(ra_deg=75.0, dec_deg=-42.0, error_arcsec=30.0, eval_time=self.night_time)
        self.assertEqual(obs_low.telescopes["DOT_3.6m"].status, "MARGINAL")

    def test_fov_triage_wxt_vs_fxt(self) -> None:
        obs_wxt = self.engine.evaluate(ra_deg=75.0, dec_deg=20.0, error_arcsec=180.0, eval_time=self.night_time)
        dot_inst = {i.key: i.verdict for i in obs_wxt.telescopes["DOT_3.6m"].instruments}
        dfot_inst = {i.key: i.verdict for i in obs_wxt.telescopes["DFOT_1.3m"].instruments}
        self.assertEqual(dot_inst["ADFOSC"], "SINGLE_POINTING")
        self.assertEqual(dot_inst["IMAGER"], "TIGHT_FIT")
        self.assertEqual(dot_inst["TANSPEC"], "NEEDS_OPTICAL_ID")
        self.assertEqual(dfot_inst["CCD_2K"], "SINGLE_POINTING")


class TestAntiSpamAndPipeline(unittest.TestCase):
    def test_30pct_shrink_guard_and_max_error_arcmin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = load_config()
            cfg.storage["db_path"] = str(tmp_path / "state.db")
            cfg.web["reports_dir"] = str(tmp_path / "reports")

            store = StateStore(cfg.db_path)
            # Initial BAT trigger (180" = 3') -> notify
            ok, reason = store.should_notify_update("SWIFT_1234567", "OBSERVABLE_TONIGHT", 180.0, 0.30)
            self.assertTrue(ok)
            self.assertEqual(reason, "new_event")
            store.upsert_event(
                "SWIFT_1234567", "GRB", 75.0, 29.36, 180.0, "OBSERVABLE_TONIGHT",
                "SWIFT_1234567.html", "notice:bat", was_notified=True,
            )

            # Follow-up circular with only 17% shrink (180" -> 150") -> BLOCKED
            ok_small, _ = store.should_notify_update("SWIFT_1234567", "OBSERVABLE_TONIGHT", 150.0, 0.30)
            self.assertFalse(ok_small)

            # Routine follow-up circular with no error radius (e.g. optical upper limit) -> BLOCKED
            ok_none, _ = store.should_notify_update("SWIFT_1234567", "OBSERVABLE_TONIGHT", None, 0.30)
            self.assertFalse(ok_none)

            # Swift-XRT refinement (180" -> 2.1", -99%) -> RE-ALERT
            ok_xrt, reason_xrt = store.should_notify_update("SWIFT_1234567", "OBSERVABLE_TONIGHT", 2.1, 0.30)
            self.assertTrue(ok_xrt)
            self.assertIn("error_refined", reason_xrt)
            store.close()

            # Pipeline max_error_arcmin (15.0') blocks degree-scale GBM-like localization
            pipe = AlertPipeline(cfg)
            huge_err_alert = ParsedAlert(
                source_id="circular:99999",
                source_type="circular",
                category="GRB",
                event_id="GRB261205Z",
                title="GRB 261205Z: Fermi-GBM coarse position",
                url="https://gcn.nasa.gov/circulars/99999",
                ra_deg=75.0,
                dec_deg=20.0,
                error_arcsec=7200.0,  # 2 deg = 120 arcmin > 15 arcmin
                trigger_time_utc=None,
                submitter="GBM",
                raw_text="Error radius 2.0 deg",
            )
            res_big = pipe.process_alert(huge_err_alert, dry_run=False, force=False)
            self.assertEqual(res_big.get("overall_status"), "ERR_TOO_LARGE")
            self.assertFalse(res_big.get("should_notify"))
            self.assertFalse(res_big.get("telegram_sent"))
            self.assertIn("error_too_large", res_big["reason"])
            self.assertTrue(Path(res_big["html_path"]).is_file())
            # Confirm logged in SQLite with was_notified = 0 and report_file populated
            ev = pipe.store.get_event("GRB261205Z")
            self.assertIsNotNone(ev)
            assert ev is not None
            self.assertEqual(ev["was_notified"], 0)
            self.assertEqual(ev["overall_status"], "ERR_TOO_LARGE")
            self.assertEqual(ev["report_file"], "GRB261205Z.html")

            # MARGINAL alert does NOT notify when notify_marginal=False (default)
            marginal_alert = ParsedAlert(
                source_id="circular:99998",
                source_type="circular",
                category="GRB",
                event_id="GRB261205M",
                title="GRB 261205M: Southern marginal target",
                url="https://gcn.nasa.gov/circulars/99998",
                ra_deg=75.0,
                dec_deg=-42.0,
                error_arcsec=10.0,
                trigger_time_utc=None,
                submitter="Swift",
                raw_text="Test marginal",
            )
            res_marg = pipe.process_alert(marginal_alert, dry_run=True, force=False)
            self.assertEqual(res_marg["overall_status"], "MARGINAL")
            self.assertFalse(res_marg["should_notify"])

            # Inline button URL check (driven by PUBLIC_BASE_URL / web.public_base_url)
            import os
            from unittest.mock import patch
            with patch.dict(os.environ, {"PUBLIC_BASE_URL": "", "DOT_PUBLIC_BASE_URL": ""}):
                cfg.web["public_base_url"] = "https://alerts.example.org"
                markup = build_reply_markup(marginal_alert, cfg)
                self.assertIsNotNone(markup)
                assert markup is not None
                self.assertEqual(
                    markup["inline_keyboard"][0][0]["url"],
                    "https://alerts.example.org/GRB261205M.html",
                )
                # Empty PUBLIC_BASE_URL omits report button cleanly
                cfg.web["public_base_url"] = ""
                markup_no_url = build_reply_markup(marginal_alert, cfg)
                self.assertIsNotNone(markup_no_url)
                assert markup_no_url is not None
                self.assertEqual(len(markup_no_url["inline_keyboard"][0]), 1)
                self.assertEqual(markup_no_url["inline_keyboard"][0][0]["url"], marginal_alert.url)
            msg = format_telegram_html(marginal_alert, res_marg["obs"])
            self.assertIn("GRB261205M", msg)
            pipe.store.close()

    def test_index_filters_manual_stale_sorts_desc_and_links_planner(self) -> None:
        from datetime import date
        from dot_monitor.report import generate_index_html

        with tempfile.TemporaryDirectory() as tmp:
            reports_dir = Path(tmp)
            events = [
                {
                    "event_id": "GRB261204C",
                    "category": "GRB",
                    "ra_deg": 266.29,
                    "dec_deg": 40.6,
                    "error_arcsec": None,
                    "overall_status": "NOT_OBSERVABLE",
                    "report_file": "GRB261204C.html",
                    "last_source_id": "circular:46418",
                    "updated_at": "2026-12-07T01:53:29+00:00",
                },
                {
                    "event_id": "GRB261205A",
                    "category": "GRB",
                    "ra_deg": 98.60707,
                    "dec_deg": -29.54531,
                    "error_arcsec": 936.0,
                    "overall_status": "OBSERVABLE_TONIGHT",
                    "report_file": "GRB261205A.html",
                    "last_source_id": "circular:46414",
                    "updated_at": "2026-12-06T11:03:30+00:00",
                },
                {
                    "event_id": "EP261205_TEST",
                    "category": "MANUAL",
                    "ra_deg": 81.05,
                    "dec_deg": 29.36,
                    "error_arcsec": 12.0,
                    "overall_status": "OBSERVABLE_TONIGHT",
                    "report_file": "EP261205_TEST.html",
                    "last_source_id": "manual:EP261205_TEST",
                    "updated_at": "2026-12-05T08:20:00+00:00",
                },
                {
                    "event_id": "GRB241209A",
                    "category": "GRB",
                    "ra_deg": 155.39,
                    "dec_deg": 6.33,
                    "error_arcsec": 0.5,
                    "overall_status": "OBSERVABLE_TONIGHT",
                    "report_file": "GRB241209A.html",
                    "last_source_id": "circular:38506",
                    "updated_at": "2026-12-05T07:33:22+00:00",
                },
                {
                    "event_id": "GRB261121A",
                    "category": "GRB",
                    "ra_deg": 254.7,
                    "dec_deg": 14.7,
                    "error_arcsec": 21600.0,
                    "overall_status": "ERR_TOO_LARGE",
                    "report_file": None,
                    "last_source_id": "circular:46333",
                    "updated_at": "2026-12-06T20:19:03+00:00",
                },
            ]
            out = generate_index_html(events, reports_dir, max_age_days=14, reference_date=date(2026, 12, 7))
            html_text = out.read_text(encoding="utf-8")

            self.assertNotIn("EP261205_TEST", html_text)
            self.assertNotIn("GRB241209A", html_text)
            self.assertNotIn("GRB261121A", html_text)
            self.assertIn("planner/?ra=98.607070&amp;dec=-29.545310&amp;name=GRB261205A", html_text)
            self.assertIn("planner/?ra=266.290000&amp;dec=40.600000&amp;name=GRB261204C", html_text)
            # GRB261205A (2026-12-05) must appear before GRB261204C (2026-12-04)
            self.assertLess(html_text.index("GRB261205A"), html_text.index("GRB261204C"))

    def test_subject_first_ignores_icecube_and_prefix_agnostic_dates(self) -> None:
        from dot_monitor.parser import extract_event_date

        cfg = load_config()
        # IceCube subject with Swift/Fermi-LAT/GRB mentioned in body -> must NOT match GRB
        icecube_payload = {
            "circularId": 46345,
            "subject": "IceCube-261123A - IceCube observation of a high-energy neutrino candidate",
            "body": "RA = 320.45, Dec = +24.58. No Swift-BAT or Fermi-LAT GRB counterpart detected.",
        }
        self.assertIsNone(parse_circular(icecube_payload, cfg.filter_patterns, cfg.enabled_categories))

        # Prefix-agnostic date extraction across transient formats
        self.assertEqual(extract_event_date("GRB261205A"), "2026-12-05")
        self.assertEqual(extract_event_date("EP261126a"), "2026-11-26")
        self.assertEqual(extract_event_date("SVOM_sb26120501"), "2026-12-05")
        self.assertEqual(extract_event_date("IceCube-261123A"), "2026-11-23")
        self.assertEqual(extract_event_date("S261205a"), "2026-12-05")
        self.assertEqual(extract_event_date("GW261205"), "2026-12-05")
        self.assertEqual(extract_event_date("FRB20261205A"), "2026-12-05")
        self.assertEqual(extract_event_date("SWIFT_1234567", "2026-12-05T15:10:00Z"), "2026-12-05")
        self.assertEqual(extract_event_date("AT2026xyz", "2026-12-06T01:02:03Z"), "2026-12-06")

    def test_age_filter_created_on_and_canonical_grouping(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = load_config()
            cfg.storage["db_path"] = str(tmp_path / "state.db")
            cfg.web["reports_dir"] = str(tmp_path / "reports")
            cfg.alerts["notify_statuses"] = []  # avoid live Telegram calls in test

            pipe = AlertPipeline(cfg)
            now = datetime.now(timezone.utc)

            # 1. Stale Kafka replay (published 10 days ago) -> skipped & recorded as STALE_REPLAY
            old_ms = int((now - timedelta(days=10)).timestamp() * 1000)
            old_alert = parse_circular(
                {
                    "circularId": 46373,
                    "subject": "GRB 261126A: SVOM detection",
                    "body": "RA = 27.312, Dec = +9.706, error radius 145 arcsec.",
                    "createdOn": old_ms,
                },
                cfg.filter_patterns,
                cfg.enabled_categories,
            )
            assert old_alert is not None
            res_old = pipe.process_alert(old_alert, dry_run=False, force=False)
            self.assertTrue(res_old.get("skipped"))
            self.assertIn("stale_replay", res_old["reason"])
            self.assertTrue(pipe.store.is_seen("circular:46373"))
            self.assertIsNone(pipe.store.get_event("GRB261126A"))

            # 2. Fresh late-time follow-up (published 1h ago, event triggered 6 days ago) -> NOT skipped
            fresh_pub = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            old_trig = (now - timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
            late_followup = ParsedAlert(
                source_id="circular:47001",
                source_type="circular",
                category="GRB",
                event_id="GRB261201A",
                title="GRB 261201A: Late-time DOT optical observation",
                url="https://gcn.nasa.gov/circulars/47001",
                ra_deg=80.0,
                dec_deg=20.0,
                error_arcsec=5.0,
                trigger_time_utc=old_trig,
                published_at_utc=fresh_pub,
                event_date="2026-12-01",
                submitter="DOT Team",
                raw_text="Late follow-up",
                aliases=["GRB261201A"],
                instrument="DOT",
            )
            res_late = pipe.process_alert(late_followup, dry_run=False, force=False)
            self.assertFalse(res_late.get("skipped", False))

            # 3. Cross-circular & spatio-temporal grouping + coordinate promotion
            t0 = now - timedelta(minutes=10)
            t0_iso = t0.strftime("%Y-%m-%dT%H:%M:%SZ")
            t1_iso = (t0 + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
            t2_iso = (t0 + timedelta(seconds=180)).strftime("%Y-%m-%dT%H:%M:%SZ")

            # (a) Coordinate-less Fermi trigger
            a1 = ParsedAlert(
                source_id="circular:47100",
                source_type="circular",
                category="GRB",
                event_id="FERMI_777001",
                title="Fermi trigger 777001",
                url="https://gcn.nasa.gov/circulars/47100",
                ra_deg=None,
                dec_deg=None,
                error_arcsec=None,
                trigger_time_utc=t0_iso,
                published_at_utc=t0_iso,
                event_date=t0.date().isoformat(),
                submitter="Fermi",
                raw_text="Trigger without coords",
                aliases=["FERMI_777001"],
                instrument="Fermi",
            )
            pipe.process_alert(a1, dry_run=False, force=False)

            # (b) Localized Swift alert 60s later -> links via |Δt|<=120s and promotes coords
            a2 = ParsedAlert(
                source_id="notice:swift:777001",
                source_type="notice",
                category="GRB",
                event_id="GRB261207A",
                title="Swift-BAT GRB 261207A",
                url="https://gcn.nasa.gov/notices",
                ra_deg=85.10,
                dec_deg=22.40,
                error_arcsec=180.0,
                trigger_time_utc=t1_iso,
                published_at_utc=t1_iso,
                event_date="2026-12-07",
                submitter="Swift",
                raw_text="BAT position",
                aliases=["GRB261207A"],
                instrument="Swift",
            )
            res2 = pipe.process_alert(a2, dry_run=False, force=False)
            self.assertEqual(res2["event_id"], "FERMI_777001")

            # (c) Cross-instrument EP circular referencing GRB 261207A with tighter 10" error
            a3 = ParsedAlert(
                source_id="circular:47105",
                source_type="circular",
                category="EP",
                event_id="EP261207a",
                title="EP261207a / GRB 261207A: EP-FXT refined position",
                url="https://gcn.nasa.gov/circulars/47105",
                ra_deg=85.102,
                dec_deg=22.401,
                error_arcsec=10.0,
                trigger_time_utc=t2_iso,
                published_at_utc=t2_iso,
                event_date="2026-12-07",
                submitter="EP Team",
                raw_text="FXT position",
                aliases=["EP261207a", "GRB261207A"],
                instrument="EP",
            )
            res3 = pipe.process_alert(a3, dry_run=False, force=False)
            self.assertEqual(res3["event_id"], "FERMI_777001")

            ev = pipe.store.get_event("FERMI_777001")
            assert ev is not None
            self.assertAlmostEqual(ev["ra_deg"], 85.102, places=3)
            self.assertAlmostEqual(ev["error_arcsec"], 10.0, places=1)
            self.assertEqual(ev["alert_count"], 3)
            self.assertIn("EP261207a", ev["aliases_json"])
            self.assertIn("GRB261207A", ev["aliases_json"])
            for inst in ("Fermi", "Swift", "EP"):
                self.assertIn(inst, ev["instruments_json"])

            # (d) Unrelated alert 10 deg away at same time must NOT merge (3 deg cap)
            a4 = ParsedAlert(
                source_id="circular:47109",
                source_type="circular",
                category="GRB",
                event_id="GRB261207B",
                title="GRB 261207B: Unrelated burst",
                url="https://gcn.nasa.gov/circulars/47109",
                ra_deg=95.5,
                dec_deg=22.4,
                error_arcsec=120.0,
                trigger_time_utc=t2_iso,
                published_at_utc=t2_iso,
                event_date="2026-12-07",
                submitter="SVOM",
                raw_text="Unrelated",
                aliases=["GRB261207B"],
                instrument="SVOM",
            )
            res4 = pipe.process_alert(a4, dry_run=False, force=False)
            self.assertEqual(res4["event_id"], "GRB261207B")

            # Verify ON DELETE CASCADE with PRAGMA foreign_keys = ON
            pipe.store._conn.execute("DELETE FROM events WHERE event_id = ?", ("FERMI_777001",))
            pipe.store._conn.commit()
            self.assertEqual(len(pipe.store.get_event_alerts("FERMI_777001")), 0)
            pipe.store.close()

    def test_index_inline_expandable_grouped_subrow(self) -> None:
        from datetime import date
        from dot_monitor.report import generate_index_html

        with tempfile.TemporaryDirectory() as tmp:
            reports_dir = Path(tmp)
            events = [
                {
                    "event_id": "GRB261207A",
                    "category": "GRB",
                    "event_date": "2026-12-07",
                    "trigger_time_utc": "2026-12-07T06:10:00Z",
                    "ra_deg": 85.102,
                    "dec_deg": 22.401,
                    "error_arcsec": 2.5,
                    "overall_status": "OBSERVABLE_TONIGHT",
                    "report_file": "GRB261207A.html",
                    "last_source_id": "circular:47110",
                    "updated_at": "2026-12-07T06:25:00+00:00",
                    "aliases_json": json.dumps(["GRB261207A", "EP261207a", "FERMI_777001"]),
                    "instruments_json": json.dumps(["Fermi", "EP", "Swift", "DOT"]),
                    "alert_count": 4,
                    "linked_alerts": [
                        {
                            "source_id": "notice:fermi:777001",
                            "source_type": "notice",
                            "instrument": "Fermi",
                            "title": "Fermi Trigger 777001",
                            "submitter": "Fermi Team",
                            "ra_deg": None,
                            "dec_deg": None,
                            "error_arcsec": None,
                            "trigger_time_utc": "2026-12-07T06:10:00Z",
                            "url": "https://gcn.nasa.gov/notices",
                        },
                        {
                            "source_id": "notice:ep:EP261207a",
                            "source_type": "notice",
                            "instrument": "EP",
                            "title": "EP-WXT Alert EP261207a",
                            "submitter": "EP Team",
                            "ra_deg": 85.100,
                            "dec_deg": 22.405,
                            "error_arcsec": 180.0,
                            "trigger_time_utc": "2026-12-07T06:11:15Z",
                            "url": "https://gcn.nasa.gov/notices",
                        },
                        {
                            "source_id": "notice:swift:xrt:777001",
                            "source_type": "notice",
                            "instrument": "Swift",
                            "title": "Swift-XRT Position",
                            "submitter": "Swift-XRT",
                            "ra_deg": 85.102,
                            "dec_deg": 22.401,
                            "error_arcsec": 2.5,
                            "trigger_time_utc": "2026-12-07T06:13:40Z",
                            "url": "https://gcn.nasa.gov/notices",
                        },
                        {
                            "source_id": "circular:47110",
                            "source_type": "circular",
                            "instrument": "DOT",
                            "title": "GRB 261207A / EP261207a: 3.6m DOT optical counterpart",
                            "submitter": "ARIES DOT Team",
                            "ra_deg": 85.1021,
                            "dec_deg": 22.4012,
                            "error_arcsec": 0.5,
                            "trigger_time_utc": "2026-12-07T06:25:00Z",
                            "url": "https://gcn.nasa.gov/circulars/47110",
                        },
                    ],
                }
            ]
            out = generate_index_html(events, reports_dir, reference_date=date(2026, 12, 7))
            html_text = out.read_text(encoding="utf-8")
            self.assertIn("4 alerts", html_text)
            self.assertIn("aka EP261207a, FERMI_777001", html_text)
            self.assertIn('class="sub-row" id="sub-ev-0" hidden', html_text)
            self.assertIn("Swift-XRT Position", html_text)
            self.assertIn("https://gcn.nasa.gov/circulars/47110", html_text)
            self.assertIn("icon-planner", html_text)
            self.assertIn("GRB261207A%20%28EP%29", html_text)
            # Newest-first in dropdown: DOT circular (06:25) appears before Fermi trigger (06:10)
            self.assertLess(
                html_text.index("3.6m DOT optical counterpart"),
                html_text.index("Fermi Trigger 777001"),
            )

    def test_master_promotion_individual_reports_and_collapsible_raw_texts(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = load_config()
            cfg.storage["db_path"] = str(tmp_path / "state.db")
            cfg.web["reports_dir"] = str(tmp_path / "reports")
            cfg.alerts["notify_statuses"] = []

            pipe = AlertPipeline(cfg)
            t0 = datetime.now(timezone.utc) - timedelta(minutes=15)
            iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")

            alerts = [
                ParsedAlert(
                    source_id="notice:fermi:777001",
                    source_type="notice",
                    category="GRB",
                    event_id="GRB261207A",
                    title="Fermi Trigger 777001 (no coords)",
                    url="https://gcn.nasa.gov/notices",
                    ra_deg=None,
                    dec_deg=None,
                    error_arcsec=None,
                    trigger_time_utc=iso(t0),
                    published_at_utc=iso(t0),
                    event_date=t0.date().isoformat(),
                    submitter="Fermi Team",
                    raw_text="RAW_FERMI_TRIGGER_BODY",
                    aliases=["GRB261207A", "FERMI_777001"],
                    instrument="Fermi",
                ),
                ParsedAlert(
                    source_id="notice:ep:EP261207a",
                    source_type="notice",
                    category="EP",
                    event_id="EP261207a",
                    title="EP-WXT Alert EP261207a",
                    url="https://gcn.nasa.gov/notices",
                    ra_deg=85.100,
                    dec_deg=22.405,
                    error_arcsec=180.0,
                    trigger_time_utc=iso(t0 + timedelta(seconds=60)),
                    published_at_utc=iso(t0 + timedelta(seconds=60)),
                    event_date=t0.date().isoformat(),
                    submitter="EP Team",
                    raw_text="RAW_EP_WXT_BODY",
                    aliases=["EP261207a", "GRB261207A"],
                    instrument="EP",
                ),
                ParsedAlert(
                    source_id="notice:swift:xrt:777001",
                    source_type="notice",
                    category="GRB",
                    event_id="GRB261207A",
                    title="Swift-XRT Position",
                    url="https://gcn.nasa.gov/notices",
                    ra_deg=85.102,
                    dec_deg=22.401,
                    error_arcsec=2.5,
                    trigger_time_utc=iso(t0 + timedelta(seconds=180)),
                    published_at_utc=iso(t0 + timedelta(seconds=180)),
                    event_date=t0.date().isoformat(),
                    submitter="Swift-XRT",
                    raw_text="RAW_SWIFT_XRT_BODY",
                    aliases=["GRB261207A"],
                    instrument="Swift",
                ),
                ParsedAlert(
                    source_id="circular:47110",
                    source_type="circular",
                    category="GRB",
                    event_id="GRB261207A",
                    title="GRB 261207A: 3.6m DOT optical afterglow",
                    url="https://gcn.nasa.gov/circulars/47110",
                    ra_deg=85.1021,
                    dec_deg=22.4012,
                    error_arcsec=0.5,
                    trigger_time_utc=iso(t0 + timedelta(seconds=600)),
                    published_at_utc=iso(t0 + timedelta(seconds=600)),
                    event_date=t0.date().isoformat(),
                    submitter="ARIES DOT Team",
                    raw_text="RAW_DOT_CIRCULAR_BODY",
                    aliases=["GRB261207A", "EP261207a"],
                    instrument="DOT",
                ),
            ]
            for a in alerts:
                pipe.process_alert(a, dry_run=False, force=False)

            ev = pipe.store.get_event("GRB261207A")
            assert ev is not None
            # 0.5" DOT circular supersedes 2.5" Swift-XRT notice
            self.assertAlmostEqual(ev["error_arcsec"], 0.5, places=2)
            self.assertAlmostEqual(ev["ra_deg"], 85.1021, places=4)

            linked = pipe.store.get_event_alerts("GRB261207A")
            self.assertEqual(len(linked), 4)
            # Newest-first: index 0 is DOT circular (0.5"), index 3 is Fermi trigger (no coords)
            self.assertEqual(linked[0]["raw_text"], "RAW_DOT_CIRCULAR_BODY")
            self.assertIsNotNone(linked[0]["report_path"])
            self.assertEqual(linked[3]["raw_text"], "RAW_FERMI_TRIGGER_BODY")
            self.assertIsNone(linked[3]["report_path"])
            self.assertTrue((cfg.reports_dir / linked[0]["report_path"]).is_file())
            self.assertTrue((cfg.reports_dir / linked[2]["report_path"]).is_file())

            master_html = (cfg.reports_dir / "GRB261207A.html").read_text(encoding="utf-8")
            self.assertIn('0.5"', master_html)
            self.assertIn("(4 alerts)", master_html)
            self.assertIn("Best Loc", master_html)
            for body_marker in ("RAW_FERMI_TRIGGER_BODY", "RAW_EP_WXT_BODY", "RAW_SWIFT_XRT_BODY", "RAW_DOT_CIRCULAR_BODY"):
                self.assertIn(body_marker, master_html)
            # Best Loc / latest alert expanded by default
            self.assertIn('<details class="raw-item" open>', master_html)

            indiv_html = (cfg.reports_dir / linked[2]["report_path"]).read_text(encoding="utf-8")
            self.assertIn("← Master Event", indiv_html)
            self.assertIn("RAW_EP_WXT_BODY", indiv_html)

            index_html = (cfg.reports_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("icon-report", index_html)
            self.assertIn("icon-planner", index_html)
            self.assertIn("icon-gcn", index_html)
            pipe.store.close()

    def test_fermi_gbm_fin_pos_hitl_refinement_and_t0_matching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = load_config()
            cfg.storage["db_path"] = str(tmp_path / "state.db")
            cfg.web["reports_dir"] = str(tmp_path / "reports")
            # Keep notify_statuses active to verify Telegram stays muted >25' and fires <=25'
            cfg.alerts["notify_statuses"] = ["OBSERVABLE_NOW", "OBSERVABLE_TONIGHT"]

            # Config must subscribe to Fermi-GBM Final Position
            self.assertIn("gcn.classic.text.FERMI_GBM_FIN_POS", cfg.gcn.get("topics", []))

            pipe = AlertPipeline(cfg)

            # 1. Existing GRB261209A from circular (T0 = 2026-12-09T15:03:15Z, no trigger alias yet to test T0 +-30s)
            init_circ = parse_circular(
                {
                    "circularId": 46430,
                    "subject": "GRB 261209A: Fermi GBM Final Real-time Localization",
                    "submitter": "Fermi GBM Team",
                    "body": (
                        "At 15:03:15 UT on 9 Dec 2026, Fermi GBM triggered on GRB 261209A.\n"
                        "RA = 287.1, Dec = -8.9 (J2000), with a statistical uncertainty of 16.0 degrees."
                    ),
                },
                cfg.filter_patterns,
                cfg.enabled_categories,
            )
            assert init_circ is not None
            self.assertEqual(init_circ.trigger_time_utc, "2026-12-09T15:03:15Z")
            res_init = pipe.process_alert(init_circ, dry_run=False, force=True, notify=False)
            self.assertEqual(res_init["event_id"], "GRB261209A")
            self.assertEqual(res_init["overall_status"], "ERR_TOO_LARGE")
            self.assertFalse(res_init["should_notify"])

            # 2. 15:10 UT automated Fermi-GBM Final Position notice (RECORD_NUM: 0, 16.00 deg)
            auto_notice_raw = (
                "TITLE:           GCN/FERMI NOTICE\n"
                "NOTICE_DATE:     Wed 09 Dec 26 15:10:02 UT\n"
                "NOTICE_TYPE:     Fermi-GBM Final Position\n"
                "RECORD_NUM:      0\n"
                "TRIGGER_NUM:     818521400\n"
                "GRB_RA:          287.100d {+19h 08m 24s} (J2000),\n"
                "GRB_DEC:         -8.900d {-08d 54' 00\"} (J2000),\n"
                "GRB_ERROR:       16.00 [deg radius, statistical only, 68% containment]\n"
                "GRB_DATE:        21004 TJD;   343 DOY;   26/12/09\n"
                "GRB_TIME:        54195.00 SOD {15:03:15.00} UT\n"
                "COMMENTS:        Fermi-GBM Final Position.\n"
            ).encode("utf-8")
            auto_alert = parse_notice("gcn.classic.text.FERMI_GBM_FIN_POS", auto_notice_raw)
            assert auto_alert is not None
            self.assertEqual(auto_alert.event_id, "FERMI_GBM_818521400")
            self.assertEqual(auto_alert.trigger_time_utc, "2026-12-09T15:03:15Z")
            self.assertFalse(auto_alert.is_human_refined)
            self.assertAlmostEqual(auto_alert.error_arcsec, 16.0 * 3600.0, places=1)

            res_auto = pipe.process_alert(auto_alert, dry_run=False, force=False, notify=False)
            self.assertFalse(res_auto.get("skipped", False))
            # Linked to GRB261209A via T0 (+-30s)
            self.assertEqual(res_auto["event_id"], "GRB261209A")
            self.assertFalse(res_auto["should_notify"])

            # 3. 17:56 UT human-in-the-loop Fermi-GBM Final Position notice (reuses RECORD_NUM: 0, 10.04 deg)
            hitl_notice_raw = (
                "TITLE:           GCN/FERMI NOTICE\n"
                "NOTICE_DATE:     Wed 09 Dec 26 17:56:12 UT\n"
                "NOTICE_TYPE:     Fermi-GBM Final Position\n"
                "RECORD_NUM:      0\n"
                "TRIGGER_NUM:     818521400\n"
                "GRB_RA:          292.133d {+19h 28m 32s} (J2000),\n"
                "GRB_DEC:         +6.121d {+06d 07' 16\"} (J2000),\n"
                "GRB_ERROR:       10.04 [deg radius, statistical only, 68% containment]\n"
                "GRB_DATE:        21004 TJD;   343 DOY;   26/12/09\n"
                "GRB_TIME:        54195.00 SOD {15:03:15.00} UT\n"
                "COMMENTS:        Fermi-GBM Final Position.\n"
                "COMMENTS:        This is a human-in-the-loop localization.\n"
            ).encode("utf-8")
            hitl_alert = parse_notice("gcn.classic.text.FERMI_GBM_FIN_POS", hitl_notice_raw)
            assert hitl_alert is not None
            self.assertTrue(hitl_alert.is_human_refined)
            self.assertIn("Human-in-the-loop", hitl_alert.title)
            self.assertNotEqual(auto_alert.source_id, hitl_alert.source_id)

            res_hitl = pipe.process_alert(hitl_alert, dry_run=False, force=False, notify=False)
            self.assertFalse(res_hitl.get("skipped", False))
            self.assertEqual(res_hitl["event_id"], "GRB261209A")
            self.assertEqual(res_hitl["overall_status"], "ERR_TOO_LARGE")
            self.assertFalse(res_hitl["should_notify"])
            self.assertFalse(res_hitl["telegram_sent"])

            ev = pipe.store.get_event("GRB261209A")
            assert ev is not None
            self.assertAlmostEqual(ev["ra_deg"], 292.133, places=3)
            self.assertAlmostEqual(ev["dec_deg"], 6.121, places=3)
            self.assertAlmostEqual(ev["error_arcsec"], 10.04 * 3600.0, places=1)
            self.assertEqual(ev["was_notified"], 0)
            self.assertEqual(ev["overall_status"], "ERR_TOO_LARGE")

            linked = pipe.store.get_event_alerts("GRB261209A")
            source_ids = {a["source_id"] for a in linked}
            self.assertIn(auto_alert.source_id, source_ids)
            self.assertIn(hitl_alert.source_id, source_ids)
            self.assertEqual(len(linked), 3)

            master_html = (cfg.reports_dir / "GRB261209A.html").read_text(encoding="utf-8")
            self.assertIn("292.133", master_html)
            self.assertIn("6.121", master_html)
            self.assertIn("Human-in-the-loop", master_html)

            index_html = (cfg.reports_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("292.133", index_html)
            self.assertIn("6.121", index_html)
            pipe.store.close()

    def test_telegram_recency_gate_mutes_old_catchup_but_updates_state_and_reports(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = load_config()
            cfg.storage["db_path"] = str(tmp_path / "state.db")
            cfg.web["reports_dir"] = str(tmp_path / "reports")
            cfg.alerts["notify_statuses"] = ["OBSERVABLE_NOW", "OBSERVABLE_TONIGHT"]
            cfg.telegram["max_alert_age_hours"] = 6.0

            pipe = AlertPipeline(cfg)
            # 10h old (> 6h Telegram recency gate, < 72h replay filter)
            old_pub = (datetime.now(timezone.utc) - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            catchup_alert = ParsedAlert(
                source_id="circular:49001",
                source_type="circular",
                category="GRB",
                event_id="GRB261209C",
                title="GRB 261209C: Swift-XRT catch-up position",
                url="https://gcn.nasa.gov/circulars/49001",
                ra_deg=75.0,
                dec_deg=20.0,
                error_arcsec=5.0,
                trigger_time_utc=old_pub,
                published_at_utc=old_pub,
                event_date="2026-12-09",
                submitter="Swift Team",
                raw_text="Catch-up body",
                aliases=["GRB261209C"],
                instrument="Swift",
            )
            res = pipe.process_alert(catchup_alert, dry_run=False, force=False, notify=False)
            self.assertFalse(res.get("skipped", False))
            self.assertFalse(res["should_notify"])
            self.assertFalse(res["telegram_sent"])
            self.assertIn("catchup_too_old", res["reason"])

            ev = pipe.store.get_event("GRB261209C")
            self.assertIsNotNone(ev)
            assert ev is not None
            self.assertEqual(ev["was_notified"], 0)
            self.assertTrue((cfg.reports_dir / "GRB261209C.html").is_file())
            self.assertIn("GRB261209C", (cfg.reports_dir / "index.html").read_text(encoding="utf-8"))
            pipe.store.close()

    def test_heartbeat_watchdog_and_manual_post_processing_commit(self) -> None:
        from types import SimpleNamespace
        from dot_monitor.gcn_stream import HEARTBEAT_TOPIC, WatchdogTimeoutError, run_kafka_consumer

        class FakeMsg:
            def __init__(self, topic: str, value: bytes, err=None) -> None:
                self._topic = topic
                self._value = value
                self._err = err

            def topic(self) -> str:
                return self._topic

            def value(self) -> bytes:
                return self._value

            def error(self):
                return self._err

        class FakeConsumer:
            def __init__(self, messages: list[FakeMsg | None]) -> None:
                self._messages = list(messages)
                self.subscribed: list[str] = []
                self.commits: list[tuple[str, bool]] = []
                self.closed = False

            def list_topics(self, timeout: int = 20):
                return SimpleNamespace(
                    topics={
                        "gcn.circulars": object(),
                        "gcn.classic.text.FERMI_GBM_FIN_POS": object(),
                        HEARTBEAT_TOPIC: object(),
                    }
                )

            def subscribe(self, topics, on_assign=None) -> None:
                self.subscribed = list(topics)

            def poll(self, timeout: float = 1.0):
                if self._messages:
                    return self._messages.pop(0)
                return None

            def commit(self, message=None, asynchronous: bool = True) -> None:
                self.commits.append((message.topic(), asynchronous))

            def close(self) -> None:
                self.closed = True

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = load_config()
            cfg.storage["db_path"] = str(tmp_path / "state.db")
            cfg.web["reports_dir"] = str(tmp_path / "reports")
            store = StateStore(cfg.db_path)

            # (1) Heartbeat + failing alert (NOT committed) + valid alert (committed synchronously after on_alert)
            valid_notice = (
                "NOTICE_TYPE:     Fermi-GBM Final Position\n"
                "NOTICE_DATE:     Wed 09 Dec 26 17:56:12 UT\n"
                "TRIGGER_NUM:     818521401\n"
                "GRB_RA:          292.133d\n"
                "GRB_DEC:         +6.121d\n"
                "GRB_ERROR:       10.04 deg\n"
            ).encode("utf-8")
            msgs = [
                FakeMsg(HEARTBEAT_TOPIC, b'{"alert_datetime":"2026-12-09T18:00:00Z"}'),
                FakeMsg("gcn.classic.text.FERMI_GBM_FIN_POS", valid_notice),
                FakeMsg("gcn.classic.text.FERMI_GBM_FIN_POS", valid_notice),
            ]
            fake_consumer = FakeConsumer(msgs)
            order: list[str] = []
            calls = {"n": 0}

            def on_alert(alert: ParsedAlert) -> None:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("transient handler failure")
                order.append(f"handled:{alert.event_id}")

            orig_commit = fake_consumer.commit

            def tracked_commit(message=None, asynchronous: bool = True) -> None:
                order.append(f"commit:{message.topic()}:async={asynchronous}")
                orig_commit(message=message, asynchronous=asynchronous)

            fake_consumer.commit = tracked_commit  # type: ignore[method-assign]

            run_kafka_consumer(
                cfg,
                on_alert,
                store=store,
                heartbeat_timeout_sec=30.0,
                consumer_factory=lambda _cfg: fake_consumer,
                max_messages=2,
            )

            self.assertIn(HEARTBEAT_TOPIC, fake_consumer.subscribed)
            # Heartbeat did NOT create any events or topic_state rows
            self.assertEqual(len(store.recent_events()), 0)
            self.assertIsNone(store.get_topic_last_processed(HEARTBEAT_TOPIC))
            # Data topic recorded in topic_state and committed synchronously strictly AFTER handler succeeded
            self.assertIsNotNone(store.get_topic_last_processed("gcn.classic.text.FERMI_GBM_FIN_POS"))
            self.assertEqual(
                order,
                [
                    f"commit:{HEARTBEAT_TOPIC}:async=False",
                    "handled:FERMI_GBM_818521401",
                    "commit:gcn.classic.text.FERMI_GBM_FIN_POS:async=False",
                ],
            )
            self.assertTrue(fake_consumer.closed)

            # (2) Watchdog timeout triggers WatchdogTimeoutError cleanly when no messages arrive
            watchdog_notes: list[str] = []
            silent_consumer = FakeConsumer([])
            with self.assertRaises(WatchdogTimeoutError):
                run_kafka_consumer(
                    cfg,
                    lambda _a: None,
                    store=store,
                    heartbeat_timeout_sec=0.05,
                    on_watchdog_timeout=watchdog_notes.append,
                    consumer_factory=lambda _cfg: silent_consumer,
                )
            self.assertEqual(len(watchdog_notes), 1)
            self.assertTrue(silent_consumer.closed)
            store.close()


if __name__ == "__main__":
    unittest.main()
