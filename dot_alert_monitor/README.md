# DOT & DFOT Real-Time GCN Alert Monitor

Real-time NASA GCN Kafka listener (Circulars + Notices) that evaluates transient observability for optical/NIR telescopes (configured by default for the 3.6m DOT and 1.3m DFOT at Devasthal Observatory), generates self-contained HTML reports with visibility plots, and pushes alerts to Telegram.

## Subscribe to Live Alerts & Hosted Demo

If you want real-time Devasthal observability alerts without running your own server:

- **Telegram Channel:** [https://t.me/DOT_Transient_Alerts](https://t.me/DOT_Transient_Alerts)
- **Live Alerts Dashboard:** [https://void-pc.tail511a34.ts.net/](https://void-pc.tail511a34.ts.net/)
- **Interactive Visibility Planner:** [https://void-pc.tail511a34.ts.net/planner/](https://void-pc.tail511a34.ts.net/planner/) *(source: [dot-visibility-planner](https://github.com/yashandyash30/dot-visibility-planner))*

> Note: The hosted dashboard and planner demo run on a personal workstation via Tailscale Funnel and may occasionally restart or be briefly offline.

## Self-Hosting

### 1. Install dependencies

```bash
git clone https://github.com/yashandyash30/dot-alert-monitor.git
cd dot-alert-monitor
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure credentials and observatory

```bash
cp .env.example .env
cp config.example.yaml config.yaml
```

Edit `.env` with your own credentials:
- `GCN_CLIENT_ID` and `GCN_CLIENT_SECRET`: free OAuth2 Kafka credentials from [gcn.nasa.gov/quickstart](https://gcn.nasa.gov/quickstart).
- `TELEGRAM_BOT_TOKEN`: create a bot with `@BotFather` on Telegram.
- `TELEGRAM_CHAT_ID`: numeric chat/group ID, public `@channel` handle, or a comma-separated list of targets.
- `PUBLIC_BASE_URL` *(optional)*: public URL serving `reports/` (e.g. `https://alerts.example.org`). Leave empty to omit web report buttons in Telegram messages.

Edit `config.yaml` to customize `observatory` (`lat_deg`, `lon_deg`, `height_m`, `timezone`), `telescopes` (elevation limits, FoV instruments), and `filters` (`max_error_arcmin`, enabled categories).

### 3. Test and run

```bash
# Manual coordinate check (no Telegram sent unless --send is passed)
python3 -m dot_monitor.main --check-coord "06:34:25.7" "-29:32:43.1" --name GRB261205A --err-arcsec 10

# Backfill all GCN Circulars for an event
python3 -m dot_monitor.main --backfill "GRB 261205A"

# Send a test Telegram message
python3 -m dot_monitor.main --send-test-telegram

# Run the live Kafka daemon
python3 -m dot_monitor.main --daemon

# Optional: serve reports/ locally on 127.0.0.1:8765
python3 -m dot_monitor.main --serve
```

### 4. Run as a systemd user service (optional)

Copy `deploy/dot-monitor.service.example` (and optionally `deploy/dot-reports-web.service.example`) to `~/.config/systemd/user/`, replace `/path/to/dot_alert_monitor` with your install path, and enable:

```bash
systemctl --user daemon-reload
systemctl --user enable --now dot-monitor.service
```

### 5. Pairing with the Visibility Planner

Clone [dot-visibility-planner](https://github.com/yashandyash30/dot-visibility-planner) and symlink it into `reports/planner` to serve it at `/planner/`:

```bash
ln -s /path/to/dot-visibility-planner reports/planner
```

## License

MIT — see [LICENSE](LICENSE).
