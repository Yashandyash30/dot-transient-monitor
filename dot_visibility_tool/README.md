# DOT & DFOT Visibility & Observation Planner

Static HTML/CSS/JS observation planner for the 3.6m DOT and 1.3m DFOT at Devasthal Observatory: elevation & airmass curves, Moon separation, sky radar dome, interactive Aladin Lite v3 FoV/slit overlay (`aladin.html`), batch target queue, and optional live observatory weather/all-sky integration.

- **Live Hosted Demo:** [https://void-pc.tail511a34.ts.net/planner/](https://void-pc.tail511a34.ts.net/planner/) *(runs on a personal workstation via Tailscale Funnel)*
- **Companion GCN Alert Monitor:** [dot-alert-monitor](https://github.com/yashandyash30/dot-alert-monitor)

## Usage

Serve the directory with any static HTTP server (no build step required):

```bash
python3 -m http.server 8080
```

Then open `http://127.0.0.1:8080/`.

### URL Parameters

- **Planner (`index.html`):** `?ra=<deg>&dec=<deg>&name=<label>` populates target coordinates and recalculates all charts immediately.
- **Full-Tab Aladin (`aladin.html`):** `?ra=<deg>&dec=<deg>&name=<label>&inst=<name>&fovW=<arcmin>&fovH=<arcmin>&pa=<deg>&crosshair=<arcsec>&offE=<arcsec>&offN=<arcsec>&survey=<hips_id>`.

### Optional Live Weather & All-Sky

When hosted behind [dot-alert-monitor](https://github.com/yashandyash30/dot-alert-monitor)'s web server at `/planner/`, the weather card automatically queries same-origin `/api/weather` and `/api/allsky`. When hosted standalone without those endpoints, the planner continues working normally and shows the weather panel as offline.

## License

MIT — see [LICENSE](LICENSE).
