# LED Dashboard Web

Flask web dashboard for managing Raspberry Pi LED departure boards (`dash.rubenp.com`). Users can register/log in, link boards to their account, update board settings (stations, platforms, weather location/hours), send coloured messages, and view live board modes over MQTT.

Admins can register and delete boards at `/admin`.

---

## Architecture on the VPS

```
Browser / Pi ──HTTPS (443)──► Nginx (Certbot TLS) ──► Gunicorn (127.0.0.1:5050) ──► Flask app
                                                                                      ├── Database (PostgreSQL or SQLite via DATABASE_URL)
                                                                                      └── MQTT client (TLS 8883) ──► Mosquitto / Broker
Pi Boards ───────────────────MQTTS (8883)───────────────────────────────────────────► Mosquitto / Broker
```

- **Important:** Run Gunicorn with **`--workers 1 --threads 4`**. `routes.py` starts a single in-process MQTT listener and stores live board modes in memory (`shared_state.board_mode`). Multiple workers will create duplicate MQTT connections and split state.
- **Nginx:** Serves `dash.rubenp.com` as a reverse proxy to `http://127.0.0.1:5050` alongside any other sites on the VPS.
- **MQTT:** Uses TLS (`PROTOCOL_TLSv1_2`) with username/password auth on port `8883`.
  - Subscribes to `board/+/status` (via `#` currently) to receive mode updates from boards.
  - Publishes settings and message triggers to `boards/<BOARD_ID>/settings` and `boards/<BOARD_ID>/message`.

---

## Environment Variables (`.env`)

Create `/var/www/LED-dashboard-web/.env` (`chmod 600 .env`):

```env
FLASK_SECRET_KEY=<random hex string>
DATABASE_URL=postgresql://leddash:CHANGE_ME@localhost/leddash
MQTT_BROKER=dash.rubenp.com
MQTT_PORT=8883
MQTT_USERNAME=boarduser
MQTT_PWD=YOUR_MQTT_PASSWORD
ADMIN_EMAILS=you@example.com
```

| Variable             | Description                                                                                                |
| -------------------- | ---------------------------------------------------------------------------------------------------------- |
| `FLASK_SECRET_KEY` | Session signing key (`python3 -c "import secrets; print(secrets.token_hex(32))"`).                       |
| `DATABASE_URL`     | SQLAlchemy URI — local PostgreSQL (`postgresql://...`), local SQLite (`sqlite:///...`), or remote DB. |
| `MQTT_BROKER`      | Hostname of the MQTT broker.                                                                               |
| `MQTT_PORT`        | Broker TLS port (usually `8883`).                                                                        |
| `MQTT_USERNAME`    | MQTT auth username.                                                                                        |
| `MQTT_PWD`         | MQTT auth password *(note: `departureBoard` uses `MQTT_PASSWORD`)*.                                  |
| `ADMIN_EMAILS`     | Comma-separated list of user emails allowed to access `/admin` (case-insensitive).                       |

---

## Refreshing / Redeploying Updates on the VPS

SSH into the VPS and run:

```bash
cd /var/www/LED-dashboard-web   # or your deploy path

# 1. Pull latest code
git pull

# 2. Update Python dependencies (if requirements.txt changed)
source venv/bin/activate
pip install -r requirements.txt

# 3. Apply database migrations (if migrations/ changed)
set -a && source .env && set +a
FLASK_APP=app.py flask db upgrade

# 4. Restart the Gunicorn service
sudo systemctl restart led-dashboard

# 5. Check it came back up cleanly
sudo systemctl status led-dashboard --no-pager
sudo journalctl -u led-dashboard -n 30 --no-pager
```

Look for `Website MQTT client connected with result code 0` in the logs.

> **Only editing `.env`?** Just run `sudo systemctl restart led-dashboard`.
>
> **Only editing Nginx config?** Run `sudo nginx -t && sudo systemctl reload nginx`.
>
> **SSL cert renewed?** If self-hosting Mosquitto, the Certbot deploy hook in `/etc/letsencrypt/renewal-hooks/deploy/mosquitto-certs.sh` copies updated certs to `/etc/mosquitto/certs/` and reloads Mosquitto.

---

## Initial VPS Setup Summary

1. **DNS:** Point `A` record for `dash.rubenp.com` to the VPS IP.
2. **Database:** Create a PostgreSQL database/user (or configure SQLite in `DATABASE_URL`).
3. **App & Venv:** Clone repo, create `venv`, `pip install -r requirements.txt`, create `.env`, run `flask db upgrade` (with `.env` exported).
4. **Systemd service (`/etc/systemd/system/led-dashboard.service`):**

   ```ini
   [Unit]
   Description=LED Dashboard Web (Gunicorn)
   After=network-online.target postgresql.service mosquitto.service
   Wants=network-online.target

   [Service]
   User=www-data
   Group=www-data
   WorkingDirectory=/var/www/LED-dashboard-web
   EnvironmentFile=/var/www/LED-dashboard-web/.env
   ExecStart=/var/www/LED-dashboard-web/venv/bin/gunicorn \
       --workers 1 \
       --threads 4 \
       --bind 127.0.0.1:5050 \
       --access-logfile - \
       --error-logfile - \
       app:app
   Restart=always
   RestartSec=5

   [Install]
   WantedBy=multi-user.target
   ```

   Enable with:
   ```bash
   sudo chown -R www-data:www-data /var/www/LED-dashboard-web
   sudo systemctl daemon-reload
   sudo systemctl enable --now led-dashboard
   ```
5. **Nginx (`/etc/nginx/sites-available/dash.rubenp.com`):** Proxy `/` to `http://127.0.0.1:5050` with `Host`, `X-Real-IP`, `X-Forwarded-For`, and `X-Forwarded-Proto` headers, symlink into `sites-enabled/`, test with `sudo nginx -t && sudo systemctl reload nginx`, and run `sudo certbot --nginx -d dash.rubenp.com`.
6. **MQTT (Mosquitto):** Configure TLS listener on port `8883` with `allow_anonymous false`, `password_file`, `certfile`, `keyfile`, and `tls_version tlsv1.2`. Open `8883/tcp` in the firewall.

---

## Admin Page (`/admin`)

1. Set `ADMIN_EMAILS=you@example.com` in `.env` and restart `led-dashboard`.
2. Log in with that email and open the **Admin** tab (or go to `https://dash.rubenp.com/admin`).
3. Add boards with a `board_id`, optional `name`, `size` (`large` or `small`), and optional `api_key` (auto-generated if left blank). Default settings are seeded automatically.
4. Users can then link those boards via **Link a Board** or by scanning the board's QR code (`/addBoard/<board_id>`).

---

## Verification & Troubleshooting

```bash
# Service status
sudo systemctl status led-dashboard nginx mosquitto --no-pager

# Recent app logs
sudo journalctl -u led-dashboard -n 50 --no-pager

# Local & public HTTP checks
curl -I http://127.0.0.1:5050/
curl -I https://dash.rubenp.com/

# MQTT round-trip (run in two terminals)
mosquitto_sub -h dash.rubenp.com -p 8883 -u USER -P 'PASS' --capath /etc/ssl/certs -t 'boards/#' -t 'board/#' -v
mosquitto_pub -h dash.rubenp.com -p 8883 -u USER -P 'PASS' --capath /etc/ssl/certs -t 'boards/test/ping' -m 'hello'

# Inspect database users & boards (PostgreSQL)
sudo -u postgres psql -d leddash -c 'SELECT id, email, colour FROM "user";'
sudo -u postgres psql -d leddash -c 'SELECT id, board_id, size, name FROM device;'
```
