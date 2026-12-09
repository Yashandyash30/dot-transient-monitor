"""Dual-telescope (3.6m DOT & 1.3m DFOT) observability engine for Devasthal Observatory."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import astropy.units as u
import numpy as np
from astroplan import FixedTarget, Observer
from astropy.coordinates import AltAz, EarthLocation, SkyCoord, get_body
from astropy.time import Time
from astropy.utils.iers import conf as iers_conf

from .config import AppConfig, InstrumentConfig, TelescopeConfig
from .storage import STATUS_RANK

# Keep offline-safe IERS settings matching OBS_Strategy_Host scripts
iers_conf.auto_download = False
iers_conf.auto_max_age = None
iers_conf.iers_degraded_accuracy = "warn"

IST = timezone(timedelta(hours=5, minutes=30))


@dataclass
class InstrumentTriage:
    key: str
    name: str
    fov_arcmin: float
    kind: str
    verdict: str   # SINGLE_POINTING | TIGHT_FIT | MOSAIC_SMALL | TOO_LARGE | NEEDS_OPTICAL_ID | UNKNOWN
    note: str


@dataclass
class ZenithKeyholeInfo:
    max_alt_deg: float
    start_ist: str
    end_ist: str
    duration_min: float
    peak_alt_deg: float


@dataclass
class TelescopeReport:
    key: str
    display_name: str
    status: str  # OBSERVABLE_NOW | OBSERVABLE_TONIGHT | MARGINAL | NOT_OBSERVABLE
    min_alt_deg: float
    marginal_alt_deg: float
    now_alt_deg: float
    now_airmass: float | None
    obs_start_ist: str | None
    obs_end_ist: str | None
    obs_start_utc: str | None
    obs_end_utc: str | None
    obs_duration_hours: float
    marginal_duration_hours: float
    transit_ist: str
    transit_alt_deg: float
    transit_airmass: float | None
    min_airmass_dark: float | None
    max_alt_dark: float
    min_moon_sep_deg: float | None
    moon_warning: bool
    zenith_keyhole: ZenithKeyholeInfo | None
    notes: list[str] = field(default_factory=list)
    instruments: list[InstrumentTriage] = field(default_factory=list)


@dataclass
class SiteObservability:
    ra_deg: float
    dec_deg: float
    ra_hms: str
    dec_dms: str
    eval_time_utc: str
    eval_time_ist: str
    is_dark_now: bool
    night_start_utc: str
    night_end_utc: str
    night_start_ist: str
    night_end_ist: str
    moon_illum_pct: float
    moon_up_any: bool
    overall_status: str
    telescopes: dict[str, TelescopeReport]
    # Curve arrays for dark window (kept for backward compatibility)
    grid_times_utc: list[datetime] = field(default_factory=list)
    grid_target_alt: list[float] = field(default_factory=list)
    grid_moon_alt: list[float] = field(default_factory=list)
    # Full 24h plot arrays (noon-to-noon IST centered on the night) + twilight markers
    plot_times_utc: list[datetime] = field(default_factory=list)
    plot_target_alt: list[float] = field(default_factory=list)
    plot_moon_alt: list[float] = field(default_factory=list)
    plot_moon_sep: list[float] = field(default_factory=list)
    sunset_utc: datetime | None = None
    sunrise_utc: datetime | None = None
    astro_dusk_utc: datetime | None = None
    astro_dawn_utc: datetime | None = None
    moon_sep_warn_deg: float = 25.0


def _airmass_from_alt(alt_deg: float) -> float | None:
    if alt_deg <= 0.0:
        return None
    # Kasten-Young (1989) airmass approximation (accurate near horizon too)
    zd = 90.0 - alt_deg
    denom = np.cos(np.radians(zd)) + 0.50572 * (96.07995 - zd) ** (-1.6364)
    return float(1.0 / denom) if denom > 0 else None


def _fmt_ist(t: Time) -> str:
    return t.to_datetime(timezone=IST).strftime("%H:%M")


def _fmt_utc(t: Time) -> str:
    return t.to_datetime(timezone=timezone.utc).strftime("%H:%M")


def triage_instrument(inst: InstrumentConfig, error_arcsec: float | None) -> InstrumentTriage:
    if error_arcsec is None:
        return InstrumentTriage(
            key=inst.key,
            name=inst.name,
            fov_arcmin=inst.fov_arcmin,
            kind=inst.kind,
            verdict="UNKNOWN",
            note="No localization error radius reported",
        )

    err_arcmin = error_arcsec / 60.0
    diam_arcmin = 2.0 * err_arcmin

    if inst.kind == "nir_spec_imaging" and err_arcmin > 0.5:
        return InstrumentTriage(
            key=inst.key,
            name=inst.name,
            fov_arcmin=inst.fov_arcmin,
            kind=inst.kind,
            verdict="NEEDS_OPTICAL_ID",
            note=f"Error radius {err_arcmin:.2f}' exceeds 1' slit-viewer; trigger after optical counterpart ID",
        )

    if diam_arcmin <= 0.8 * inst.fov_arcmin:
        return InstrumentTriage(
            key=inst.key,
            name=inst.name,
            fov_arcmin=inst.fov_arcmin,
            kind=inst.kind,
            verdict="SINGLE_POINTING",
            note=f"Error diameter {diam_arcmin:.2f}' fits comfortably inside {inst.fov_arcmin:.1f}' FoV",
        )
    if diam_arcmin <= inst.fov_arcmin:
        return InstrumentTriage(
            key=inst.key,
            name=inst.name,
            fov_arcmin=inst.fov_arcmin,
            kind=inst.kind,
            verdict="TIGHT_FIT",
            note=f"Error diameter {diam_arcmin:.2f}' is a tight fit in {inst.fov_arcmin:.1f}' FoV",
        )
    if err_arcmin <= inst.fov_arcmin:
        return InstrumentTriage(
            key=inst.key,
            name=inst.name,
            fov_arcmin=inst.fov_arcmin,
            kind=inst.kind,
            verdict="MOSAIC_SMALL",
            note=f"Error diameter {diam_arcmin:.2f}' needs ~2×2–3×3 tiling ({inst.fov_arcmin:.1f}' FoV)",
        )
    return InstrumentTriage(
        key=inst.key,
        name=inst.name,
        fov_arcmin=inst.fov_arcmin,
        kind=inst.kind,
        verdict="TOO_LARGE",
        note=f"Error diameter {diam_arcmin:.1f}' much larger than {inst.fov_arcmin:.1f}' FoV",
    )


def _find_contiguous_window(
    times: Time, mask: np.ndarray, step_min: float
) -> tuple[Time | None, Time | None, float]:
    """Return (start, end, total_minutes) for True entries in mask."""
    idx = np.where(mask)[0]
    if len(idx) == 0:
        return None, None, 0.0
    total_min = float(len(idx)) * step_min
    return times[idx[0]], times[idx[-1]], total_min


class ObservabilityEngine:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        obs = cfg.observatory
        self.location = EarthLocation(
            lat=float(obs["lat_deg"]) * u.deg,
            lon=float(obs["lon_deg"]) * u.deg,
            height=float(obs["height_m"]) * u.m,
        )
        self.observer = Observer(
            location=self.location,
            name=obs.get("name", "Devasthal"),
            timezone=obs.get("timezone", "Asia/Kolkata"),
        )
        self.twilight_deg = float(obs.get("twilight_deg", -18.0))
        self.grid_step_min = int(obs.get("grid_step_min", 5))
        self.min_duration_min = float(
            cfg.observability_defaults.get("min_duration_min", 30.0)
        )
        self.moon_sep_warn_deg = float(
            cfg.observability_defaults.get("moon_sep_warn_deg", 25.0)
        )

    def _night_bounds(self, now_t: Time) -> tuple[Time, Time, bool]:
        """Return (night_start, night_end, is_dark_now) using configured twilight horizon."""
        horizon = self.twilight_deg * u.deg
        sun_alt_now = self.observer.sun_altaz(now_t).alt.deg
        is_dark_now = bool(sun_alt_now < self.twilight_deg)

        if is_dark_now:
            night_start = self.observer.sun_set_time(now_t, which="previous", horizon=horizon)
            night_end = self.observer.sun_rise_time(now_t, which="next", horizon=horizon)
        else:
            night_start = self.observer.sun_set_time(now_t, which="next", horizon=horizon)
            night_end = self.observer.sun_rise_time(night_start, which="next", horizon=horizon)
        return night_start, night_end, is_dark_now

    def evaluate(
        self,
        ra_deg: float,
        dec_deg: float,
        error_arcsec: float | None = None,
        eval_time: Time | None = None,
    ) -> SiteObservability:
        now_t = eval_time or Time.now()
        coord = SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg, frame="icrs")
        target = FixedTarget(coord=coord, name="Target")

        night_start, night_end, is_dark_now = self._night_bounds(now_t)
        night_span_min = (night_end - night_start).to(u.minute).value
        n_steps = max(2, int(np.ceil(night_span_min / self.grid_step_min)) + 1)
        offsets = np.linspace(0.0, night_span_min, n_steps) * u.minute
        grid_times = night_start + offsets
        step_min = night_span_min / (n_steps - 1)

        # Vectorized AltAz for target and Moon across the dark window
        altaz_frame = AltAz(obstime=grid_times, location=self.location)
        target_altaz = coord.transform_to(altaz_frame)
        target_alts = np.asarray(target_altaz.alt.deg, dtype=float)

        moon_coords = get_body("moon", grid_times, self.location)
        moon_altaz = moon_coords.transform_to(altaz_frame)
        moon_alts = np.asarray(moon_altaz.alt.deg, dtype=float)
        moon_seps = np.asarray(
            coord.separation(SkyCoord(ra=moon_coords.ra, dec=moon_coords.dec)).deg,
            dtype=float,
        )

        # Current altitude and hour angle
        now_alt = float(coord.transform_to(AltAz(obstime=now_t, location=self.location)).alt.deg)
        now_airmass = _airmass_from_alt(now_alt)

        # Local Sidereal Time for optional HA constraint
        lst_grid = grid_times.sidereal_time("apparent", longitude=self.location.lon).hour
        ra_hours = coord.ra.hour
        ha_grid = ((lst_grid - ra_hours + 12.0) % 24.0) - 12.0
        lst_now = now_t.sidereal_time("apparent", longitude=self.location.lon).hour
        ha_now = ((lst_now - ra_hours + 12.0) % 24.0) - 12.0

        # Meridian transit nearest mid-night
        mid_night = night_start + 0.5 * (night_end - night_start)
        transit_t = self.observer.target_meridian_transit_time(mid_night, target, which="nearest")
        transit_alt = float(
            coord.transform_to(AltAz(obstime=transit_t, location=self.location)).alt.deg
        )
        transit_am = _airmass_from_alt(transit_alt)
        moon_illum_pct = float(self.observer.moon_illumination(mid_night) * 100.0)
        moon_up_any = bool(np.any(moon_alts > 0.0))

        # Per-telescope evaluation
        tel_reports: dict[str, TelescopeReport] = {}
        best_status = "NOT_OBSERVABLE"

        for t_key, t_cfg in self.cfg.telescopes.items():
            rep = self._evaluate_telescope(
                t_cfg=t_cfg,
                dec_deg=dec_deg,
                error_arcsec=error_arcsec,
                now_t=now_t,
                is_dark_now=is_dark_now,
                now_alt=now_alt,
                now_airmass=now_airmass,
                ha_now=ha_now,
                grid_times=grid_times,
                step_min=step_min,
                target_alts=target_alts,
                ha_grid=ha_grid,
                moon_alts=moon_alts,
                moon_seps=moon_seps,
                transit_t=transit_t,
                transit_alt=transit_alt,
                transit_am=transit_am,
            )
            tel_reports[t_key] = rep
            if STATUS_RANK[rep.status] > STATUS_RANK[best_status]:
                best_status = rep.status

        # Full 24-hour curve centered on the night (mid_night - 12h to mid_night + 12h) for informative 2-panel plot
        plot_start = mid_night - 12.0 * u.hour
        plot_times = plot_start + np.linspace(0.0, 24.0, 145) * u.hour
        plot_frame = AltAz(obstime=plot_times, location=self.location)
        plot_t_alts = np.asarray(coord.transform_to(plot_frame).alt.deg, dtype=float)
        plot_m_coords = get_body("moon", plot_times, self.location)
        plot_m_alts = np.asarray(plot_m_coords.transform_to(plot_frame).alt.deg, dtype=float)
        plot_m_seps = np.asarray(
            coord.separation(SkyCoord(ra=plot_m_coords.ra, dec=plot_m_coords.dec)).deg,
            dtype=float,
        )
        sunset_t = self.observer.sun_set_time(mid_night, which="previous", horizon=0.0 * u.deg)
        sunrise_t = self.observer.sun_rise_time(mid_night, which="next", horizon=0.0 * u.deg)

        return SiteObservability(
            ra_deg=ra_deg,
            dec_deg=dec_deg,
            ra_hms=coord.ra.to_string(unit=u.hourangle, sep=":", precision=2, pad=True),
            dec_dms=coord.dec.to_string(unit=u.deg, sep=":", precision=1, alwayssign=True, pad=True),
            eval_time_utc=now_t.to_datetime(timezone=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            eval_time_ist=now_t.to_datetime(timezone=IST).strftime("%Y-%m-%d %H:%M IST"),
            is_dark_now=is_dark_now,
            night_start_utc=_fmt_utc(night_start),
            night_end_utc=_fmt_utc(night_end),
            night_start_ist=_fmt_ist(night_start),
            night_end_ist=_fmt_ist(night_end),
            moon_illum_pct=round(moon_illum_pct, 1),
            moon_up_any=moon_up_any,
            overall_status=best_status,
            telescopes=tel_reports,
            grid_times_utc=[dt for dt in grid_times.to_datetime(timezone=timezone.utc)],
            grid_target_alt=[round(float(a), 2) for a in target_alts],
            grid_moon_alt=[round(float(a), 2) for a in moon_alts],
            plot_times_utc=[dt for dt in plot_times.to_datetime(timezone=timezone.utc)],
            plot_target_alt=[round(float(a), 2) for a in plot_t_alts],
            plot_moon_alt=[round(float(a), 2) for a in plot_m_alts],
            plot_moon_sep=[round(float(s), 2) for s in plot_m_seps],
            sunset_utc=sunset_t.to_datetime(timezone=timezone.utc),
            sunrise_utc=sunrise_t.to_datetime(timezone=timezone.utc),
            astro_dusk_utc=night_start.to_datetime(timezone=timezone.utc),
            astro_dawn_utc=night_end.to_datetime(timezone=timezone.utc),
            moon_sep_warn_deg=self.moon_sep_warn_deg,
        )

    def _evaluate_telescope(
        self,
        t_cfg: TelescopeConfig,
        dec_deg: float,
        error_arcsec: float | None,
        now_t: Time,
        is_dark_now: bool,
        now_alt: float,
        now_airmass: float | None,
        ha_now: float,
        grid_times: Time,
        step_min: float,
        target_alts: np.ndarray,
        ha_grid: np.ndarray,
        moon_alts: np.ndarray,
        moon_seps: np.ndarray,
        transit_t: Time,
        transit_alt: float,
        transit_am: float | None,
    ) -> TelescopeReport:
        notes: list[str] = []
        instruments = [triage_instrument(inst, error_arcsec) for inst in t_cfg.instruments]

        dec_ok = t_cfg.max_dec_deg is None or dec_deg <= t_cfg.max_dec_deg
        if not dec_ok:
            notes.append(f"Declination {dec_deg:+.2f}° exceeds {t_cfg.display_name} limit (+{t_cfg.max_dec_deg:.1f}°)")

        ha_mask = (
            np.abs(ha_grid) <= t_cfg.max_ha_hours
            if t_cfg.max_ha_hours is not None
            else np.ones(len(ha_grid), dtype=bool)
        )
        ha_now_ok = t_cfg.max_ha_hours is None or abs(ha_now) <= t_cfg.max_ha_hours

        obs_mask = (target_alts >= t_cfg.min_alt_deg) & ha_mask & dec_ok
        marg_mask = (target_alts >= t_cfg.marginal_alt_deg) & ha_mask & dec_ok

        obs_start, obs_end, obs_min = _find_contiguous_window(grid_times, obs_mask, step_min)
        marg_start, marg_end, marg_min = _find_contiguous_window(grid_times, marg_mask, step_min)

        # Soft zenith keyhole warning (does NOT mark NOT_OBSERVABLE)
        zenith_keyhole: ZenithKeyholeInfo | None = None
        if t_cfg.max_alt_deg is not None and dec_ok:
            kh_mask = target_alts > t_cfg.max_alt_deg
            if np.any(kh_mask):
                kh_start, kh_end, kh_min = _find_contiguous_window(grid_times, kh_mask, step_min)
                peak_alt = float(np.max(target_alts[kh_mask]))
                zenith_keyhole = ZenithKeyholeInfo(
                    max_alt_deg=t_cfg.max_alt_deg,
                    start_ist=_fmt_ist(kh_start),
                    end_ist=_fmt_ist(kh_end),
                    duration_min=round(kh_min, 0),
                    peak_alt_deg=round(peak_alt, 1),
                )
                notes.append(
                    f"Zenith keyhole (>{t_cfg.max_alt_deg:.0f}°): pause tracking "
                    f"{zenith_keyhole.start_ist}–{zenith_keyhole.end_ist} IST (~{int(round(kh_min))} min, peak {peak_alt:.1f}°)"
                )

        # Moon separation during observable/marginal dark window (only warn if moon is up)
        active_mask = obs_mask if np.any(obs_mask) else marg_mask
        moon_up_in_win = active_mask & (moon_alts > 0.0)
        if np.any(moon_up_in_win):
            min_moon_sep = float(np.min(moon_seps[moon_up_in_win]))
            moon_warning = min_moon_sep < self.moon_sep_warn_deg
            if moon_warning:
                notes.append(
                    f"Moon proximity warning: min sep {min_moon_sep:.1f}° (< {self.moon_sep_warn_deg:.0f}°) while Moon is up"
                )
        elif np.any(active_mask):
            min_moon_sep = float(np.min(moon_seps[active_mask]))
            moon_warning = False
        else:
            min_moon_sep = float(np.min(moon_seps)) if len(moon_seps) else None
            moon_warning = False

        # Classify status
        if not dec_ok:
            status = "NOT_OBSERVABLE"
        elif obs_min >= self.min_duration_min:
            # Check remaining observable time from now if currently dark
            remaining_mask = obs_mask & (grid_times.mjd >= now_t.mjd)
            remaining_min = float(np.sum(remaining_mask)) * step_min
            if is_dark_now and now_alt >= t_cfg.min_alt_deg and ha_now_ok and remaining_min >= self.min_duration_min:
                status = "OBSERVABLE_NOW"
            else:
                status = "OBSERVABLE_TONIGHT"
        elif marg_min >= self.min_duration_min:
            status = "MARGINAL"
            if obs_min > 0:
                notes.append(
                    f"Above {t_cfg.min_alt_deg:.0f}° for only {obs_min:.0f} min (< {self.min_duration_min:.0f} min); "
                    f"marginal ({t_cfg.marginal_alt_deg:.0f}°–{t_cfg.min_alt_deg:.0f}°) for {marg_min/60.0:.1f} h"
                )
            else:
                notes.append(
                    f"Low altitude ({t_cfg.marginal_alt_deg:.0f}°–{t_cfg.min_alt_deg:.0f}°): "
                    f"peak {float(np.max(target_alts)):.1f}° during dark hours"
                )
        else:
            status = "NOT_OBSERVABLE"
            notes.append(
                f"Never reaches {t_cfg.marginal_alt_deg:.0f}° for ≥{int(self.min_duration_min)} min during dark hours "
                f"(peak dark alt {float(np.max(target_alts)):.1f}°)"
            )

        # Pick reported window (observable window if present, else marginal window)
        win_start = obs_start if obs_start is not None else marg_start
        win_end = obs_end if obs_end is not None else marg_end

        max_alt_dark = float(np.max(target_alts)) if len(target_alts) else -90.0
        min_am_dark = _airmass_from_alt(max_alt_dark)

        return TelescopeReport(
            key=t_cfg.key,
            display_name=t_cfg.display_name,
            status=status,
            min_alt_deg=t_cfg.min_alt_deg,
            marginal_alt_deg=t_cfg.marginal_alt_deg,
            now_alt_deg=round(now_alt, 1),
            now_airmass=round(now_airmass, 2) if now_airmass is not None else None,
            obs_start_ist=_fmt_ist(win_start) if win_start is not None else None,
            obs_end_ist=_fmt_ist(win_end) if win_end is not None else None,
            obs_start_utc=_fmt_utc(win_start) if win_start is not None else None,
            obs_end_utc=_fmt_utc(win_end) if win_end is not None else None,
            obs_duration_hours=round(obs_min / 60.0, 2),
            marginal_duration_hours=round(marg_min / 60.0, 2),
            transit_ist=_fmt_ist(transit_t),
            transit_alt_deg=round(transit_alt, 1),
            transit_airmass=round(transit_am, 2) if transit_am is not None else None,
            min_airmass_dark=round(min_am_dark, 2) if min_am_dark is not None else None,
            max_alt_dark=round(max_alt_dark, 1),
            min_moon_sep_deg=round(min_moon_sep, 1) if min_moon_sep is not None else None,
            moon_warning=moon_warning,
            zenith_keyhole=zenith_keyhole,
            notes=notes,
            instruments=instruments,
        )
