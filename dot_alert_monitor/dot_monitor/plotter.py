"""Generate two-panel Devasthal elevation/airmass + moon distance visibility plots (PNG)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
import numpy as np

from .observability import IST, SiteObservability


def render_visibility_plot(
    event_id: str,
    obs: SiteObservability,
    out_path: Path,
    dot_max_alt_deg: float | None = 86.0,
) -> Path:
    """Save a two-panel dark observatory chart: Target Elevation/Airmass + Moon Distance vs IST."""
    out_path.parent.mkdir(parents=True, exist_ok=True)

    raw_times = obs.plot_times_utc or obs.grid_times_utc
    times_ist = [dt.astimezone(IST) for dt in raw_times]
    t_alts = np.asarray(obs.plot_target_alt or obs.grid_target_alt, dtype=float)
    m_alts = np.asarray(obs.plot_moon_alt or obs.grid_moon_alt, dtype=float)
    m_seps = np.asarray(obs.plot_moon_sep, dtype=float) if obs.plot_moon_sep else None

    sunset_ist = obs.sunset_utc.astimezone(IST) if obs.sunset_utc else None
    sunrise_ist = obs.sunrise_utc.astimezone(IST) if obs.sunrise_utc else None
    dusk_ist = obs.astro_dusk_utc.astimezone(IST) if obs.astro_dusk_utc else None
    dawn_ist = obs.astro_dawn_utc.astimezone(IST) if obs.astro_dawn_utc else None
    now_ist = datetime.now(IST)

    bg_fig = "#0c0f16"
    bg_dark = "#05070d"
    bg_twilight = "#ea580c"
    bg_day = "#facc15"
    grid_col = "#1c2230"

    plt.style.use("dark_background")
    fig, (ax, ax_m) = plt.subplots(
        2,
        1,
        figsize=(10.5, 6.0),
        dpi=145,
        sharex=True,
        gridspec_kw={"height_ratios": [3.1, 1.15], "hspace": 0.14},
    )
    fig.patch.set_facecolor(bg_fig)

    for axis in (ax, ax_m):
        axis.set_facecolor(bg_dark)
        for spine in axis.spines.values():
            spine.set_color("#1e293b")
            spine.set_linewidth(0.8)
        axis.grid(True, color=grid_col, alpha=0.6, linewidth=0.6)
        axis.tick_params(colors="#94a3b8", labelsize=8.5)

    t0, t1 = times_ist[0], times_ist[-1]

    # Shade daytime (warm yellow) and twilight (warm amber) regions across both panels
    for axis in (ax, ax_m):
        if sunset_ist and t0 < sunset_ist:
            axis.axvspan(t0, min(sunset_ist, t1), color=bg_day, alpha=0.18, zorder=0)
        if sunrise_ist and sunrise_ist < t1:
            axis.axvspan(max(sunrise_ist, t0), t1, color=bg_day, alpha=0.18, zorder=0)
        if sunset_ist and dusk_ist and sunset_ist < dusk_ist:
            axis.axvspan(max(sunset_ist, t0), min(dusk_ist, t1), color=bg_twilight, alpha=0.12, zorder=0)
        if dawn_ist and sunrise_ist and dawn_ist < sunrise_ist:
            axis.axvspan(max(dawn_ist, t0), min(sunrise_ist, t1), color=bg_twilight, alpha=0.12, zorder=0)

    # --- Top panel: Elevation & Airmass ---
    # Limit bands & dashed lines
    ax.axhspan(20.0, 30.0, color="#f59e0b", alpha=0.07, zorder=1)
    ax.axhline(30.0, color="#22c55e", linestyle="--", linewidth=0.95, alpha=0.8, zorder=2)
    ax.axhline(20.0, color="#ef4444", linestyle="--", linewidth=0.9, alpha=0.75, zorder=2)
    ax.text(t0, 31.2, "  Observable Limit (30° / X=2.0)", color="#4ade80", fontsize=7.5, va="bottom", ha="left")
    ax.text(t0, 21.0, "  Marginal Limit (20°)", color="#f87171", fontsize=7.5, va="bottom", ha="left")

    if dot_max_alt_deg is not None:
        ax.axhspan(dot_max_alt_deg, 90.0, color="#ef4444", alpha=0.10, zorder=1)
        ax.axhline(dot_max_alt_deg, color="#ef4444", linestyle="--", linewidth=0.95, alpha=0.8, zorder=2)
        ax.text(
            t0,
            dot_max_alt_deg + 0.8,
            f"  Upper Limit ({dot_max_alt_deg:.0f}° DOT Keyhole)",
            color="#f87171",
            fontsize=7.5,
            va="bottom",
            ha="left",
        )

    # Target & Moon elevation curves
    ax.plot(times_ist, t_alts, color="#5ab9fc", linewidth=2.2, zorder=4)
    ax.fill_between(
        times_ist,
        0.0,
        np.clip(t_alts, 0.0, 90.0),
        color="#5ab9fc",
        alpha=0.09,
        zorder=3,
    )
    ax.plot(times_ist, m_alts, color="#94a3b8", linestyle="--", linewidth=1.25, alpha=0.8, zorder=3)

    # Vertical twilight & Now markers (opposite ha + staggered y prevents Sunset/Dusk & Dawn/Sunrise overlap)
    vlines = [
        (sunset_ist, "#facc15", "--", "Sunset ", 84.5, "right"),
        (dusk_ist, "#fb923c", ":", " Astro Dusk", 79.5, "left"),
        (dawn_ist, "#fb923c", ":", "Astro Dawn ", 79.5, "right"),
        (sunrise_ist, "#facc15", "--", " Sunrise", 84.5, "left"),
    ]
    for dt_mark, col, ls, label, y_pos, align in vlines:
        if dt_mark and t0 <= dt_mark <= t1:
            ax.axvline(dt_mark, color=col, linestyle=ls, linewidth=1.0, alpha=0.85, zorder=2)
            ax_m.axvline(dt_mark, color=col, linestyle=ls, linewidth=0.9, alpha=0.7, zorder=2)
            ax.text(
                dt_mark,
                y_pos,
                label,
                color=col,
                fontsize=7.5,
                va="top",
                ha=align,
                alpha=0.95,
            )

    if t0 <= now_ist <= t1:
        ax.axvline(now_ist, color="#10b981", linestyle="-", linewidth=1.35, alpha=0.9, zorder=5)
        ax_m.axvline(now_ist, color="#10b981", linestyle="-", linewidth=1.2, alpha=0.85, zorder=5)
        ax.text(now_ist, 2.5, " Now", color="#34d399", fontsize=8, fontweight="bold", va="bottom", ha="left")

    ax.set_ylim(0.0, 90.0)
    ax.set_yticks(range(0, 91, 10))
    ax.set_yticklabels([f"{v}°" for v in range(0, 91, 10)])
    ax.set_ylabel("Elevation (degrees)", color="#38bdf8", fontsize=9.5, fontweight="bold")
    ax.set_xlim(t0, t1)

    # Secondary right Y-axis: Airmass (X = sec z)
    ax2 = ax.twinx()
    ax2.set_ylim(0.0, 90.0)
    alt_ticks = [20, 30, 45, 60, 75]
    am_labels = [f"X={1.0 / np.sin(np.radians(a)):.2f}" for a in alt_ticks]
    ax2.set_yticks(alt_ticks)
    ax2.set_yticklabels(am_labels, color="#94a3b8", fontsize=8)
    ax2.set_ylabel("Airmass (Sec z)", color="#94a3b8", fontsize=9)
    for spine in ax2.spines.values():
        spine.set_color("#1e293b")
        spine.set_linewidth(0.8)

    ax.set_title(
        f"TARGET ELEVATION & AIR MASS VS TIME — {event_id}  |  Devasthal ({obs.overall_status.replace('_', ' ')})",
        color="#f8fafc",
        fontsize=10.5,
        fontweight="bold",
        loc="left",
        pad=10,
    )

    # --- Bottom panel: Moon Distance ---
    warn_deg = float(obs.moon_sep_warn_deg or 25.0)
    ax_m.axhspan(0.0, warn_deg, color="#ef4444", alpha=0.14, zorder=1)
    ax_m.axhspan(warn_deg, min(60.0, warn_deg + 30.0), color="#f59e0b", alpha=0.08, zorder=1)
    ax_m.axhline(warn_deg, color="#ef4444", linestyle="--", linewidth=0.9, alpha=0.8, zorder=2)

    if m_seps is not None and len(m_seps) == len(times_ist):
        ax_m.plot(times_ist, m_seps, color="#f59e0b", linewidth=1.8, zorder=4)

    ax_m.set_ylim(0.0, 180.0)
    ax_m.set_yticks([0, 30, 60, 90, 120, 150, 180])
    ax_m.set_yticklabels([f"{v}°" for v in [0, 30, 60, 90, 120, 150, 180]])
    ax_m.set_ylabel("Moon Distance", color="#f59e0b", fontsize=9, fontweight="bold")
    ax_m.set_xlabel("Time of Day (IST - Local Time)", color="#94a3b8", fontsize=9)

    ax_m.xaxis.set_major_locator(mdates.HourLocator(interval=2, tz=IST))
    ax_m.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=IST))

    # Bottom horizontal legend matching observatory dashboard style
    handles = [
        Line2D([0], [0], color="#22d3ee", lw=2.2, label="Target Elevation"),
        Line2D([0], [0], color="#94a3b8", lw=1.3, ls="--", label=f"Moon Elevation ({obs.moon_illum_pct:.0f}% illum)"),
        Line2D([0], [0], color="#f59e0b", lw=1.8, label=f"Moon Separation (<{warn_deg:.0f}° Glare Alert)"),
        Line2D([0], [0], color="#ef4444", lw=1.2, ls="--", label="Sunset / Sunrise (Red)"),
        Line2D([0], [0], color="#3b82f6", lw=1.2, ls=":", label="Astro Twilight -18° (Blue)"),
        Line2D([0], [0], color="#10b981", lw=1.5, label="Current Time (Green)"),
    ]
    fig.legend(
        handles=handles,
        loc="lower center",
        ncol=3,
        frameon=False,
        fontsize=8.2,
        labelcolor="#cbd5e1",
        bbox_to_anchor=(0.5, 0.005),
        handlelength=1.8,
        columnspacing=1.6,
    )

    fig.subplots_adjust(left=0.065, right=0.925, top=0.93, bottom=0.16)
    fig.savefig(out_path, facecolor=fig.get_facecolor())
    plt.close(fig)
    return out_path
