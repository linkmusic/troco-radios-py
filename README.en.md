# Troço Rádios Py

A lightweight web radio panel in **Python (FastAPI) + SQLite** — no
Docker, no MariaDB, no Redis. The interface is based on the
[AzuraCast](https://www.azuracast.com/) Vue frontend, rebranded as
Troço Rádios (black and orange) with Portuguese texts; the streaming
engine, AutoDJ, API and database were rewritten in Python for small
VPSs.

> **Stable release 2.2.0.** Back up before migrating real stations.
> This is **not** the official AzuraCast and is not affiliated with
> or endorsed by the AzuraCast project.

## Screenshots

![Station on air](docs/screenshots/station.png)

![Dashboard](docs/screenshots/dashboard.png)

| Login | Public player |
|---|---|
| ![Login](docs/screenshots/login.png) | ![Public player](docs/screenshots/public-player.png) |

## Quick install (Ubuntu/Debian)

```bash
curl -fsSL https://raw.githubusercontent.com/linkmusic/troco-radios-py/main/install.sh | sudo bash
```

The installer creates a `troco-radios` service user, installs to
`/opt/troco-radios-py` and starts the systemd service. On first
access in the browser, like the official AzuraCast, the setup
screen opens: you choose your administrator **email and password**
and create your **first station**. There is no default account.

**Built-in spoken time announcement (Hora Certa)** — a feature the
official panel does not have: the panel itself generates the spoken
time every minute, in each station's timezone, with no external
script or cron. Central voices live in `data/hora_certa/<voice>/`
(ZaraRadio `HRSxx`/`MINxx` format), a "Hora Certa" playlist is
created automatically on every station (every 2 songs; the owner
picks the voice), announcements are assembled at play time
(Full, Short, ZaraRadio or Custom formats), and a default voice can
be generated on the server with espeak-ng.

It runs comfortably on a **1 CPU / 300 MB RAM VPS** for one station
(measured at ~174 MB, ~250 MB peak, 15–30% of one core); use
512 MB–1 GB for several stations or production headroom.

## Languages

The interface is available in **all 20 languages of the official
AzuraCast** (Brazilian and European Portuguese, English, Spanish,
German, French, Italian, Dutch, Polish, Czech, Greek, Hungarian,
Norwegian, Swedish, Turkish, Russian, Ukrainian, Japanese, Korean
and Simplified Chinese).
The language is detected from the browser, can be switched on the
login screen and in each user's profile preferences, and public
pages follow the visitor's language. Set `TROCO_LOCALE=en_US` or
`TROCO_LOCALE=es_ES` in `.env` (or pass it to the installer) to
choose the instance default.

Default ports: `8000` panel/public pages/streams, `8001` live
encoder/DJ, `2022` media SFTP. Put the panel behind HTTPS before
exposing it. The built-in Cloudflare tunnel is **off by default**
(`ENABLE_TUNNEL=1` to enable).

## Manual run

```bash
git clone https://github.com/linkmusic/troco-radios-py.git
cd troco-radios-py
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
TROCO_ADMIN_EMAIL=you@example.com \
TROCO_ADMIN_PASSWORD='change-this-password' \
python3 main.py
```

Open <http://localhost:8000>. Without `TROCO_ADMIN_PASSWORD`, the
first access opens the setup screen (`/setup`), like the official
AzuraCast: you choose the administrator email/password and create
the first station.

Data lives in `data/` (SQLite database, media, backups, recordings).
Never commit `data/`, `.env` or backups. See
[`.env.example`](.env.example) for configuration and the
[Portuguese README](README.md) for the full documentation.

## License

GNU AGPL-3.0 — see [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE). The
interface derives from the AzuraCast frontend (AGPL-3.0); changes are
in `docs/troco-radios-frontend.patch`.
