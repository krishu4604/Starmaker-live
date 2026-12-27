# StarMaker Go Live Studio

Standalone FastAPI + web UI application to authenticate a StarMaker account and start, keep alive, monitor, and stop a **Go Live** broadcast across all 3 app flavors:

- **`org` — StarMaker Org (`sm`, `9.25.3`)**: Uses modern `live/live/pre` / `start` / `alive` / `stop` and automatic **Kax CDN RTMP relay** (`me://...` + `type="kax"`) when a media mode is selected.
- **`lite` — StarMaker Lite (`tvp`, `9.12.3`)**: Uses Lite (`tvp`) control-plane + automatic **Kax CDN RTMP relay** when streaming audio/video.
- **`suaraku` — Suaraku (`sm_id`, `7.3.2`)**: Uses Suaraku OAuth + native RTMP `push_url` FFmpeg streaming.

All 3 flavors also support TCP gateway room connection (`sg-front.starmakerstudios.com:20000`) for live viewer counts and room chat.

---

## Local Run

```powershell
cd "C:\Users\Asus\.gemini\antigravity\scratch\starmaker-golive"
python run.py
```

Open `http://127.0.0.1:8080`.

## Environment Variables

- `PORT` / `GOLIVE_PORT`: HTTP port (default `8080`).
- `GOLIVE_HOST`: Bind host (`127.0.0.1` locally, `0.0.0.0` automatically in containers/PaaS).
- `GOLIVE_DATA_DIR`: Directory for `sessions.json`, `route_acl.json`, and uploaded `media/` files (default `./data`).
- `GOLIVE_AUTH_USER` & `GOLIVE_AUTH_PASS`: Optional HTTP Basic Auth protecting the UI and all `/api/*` routes (leaving `/health` open for platform checks). **Always set these before exposing to the public internet.**
- `GOLIVE_OWNER_KEY`: Required Master Key (`>= 8` characters, e.g., a long random passphrase) to unlock **Live Route (`A → B`)** and the **Owner Permission Console**. Until set, Live Route stays strictly **LOCKED** for everyone (`503` on unlock).
- `GOLIVE_SECRET_KEY`: Optional HMAC-SHA256 signing key for isolated workspace and Live Route permission cookies (auto-generated in `GOLIVE_DATA_DIR/.session_secret` if omitted).

---

## Deployment Guides

Because this app runs a **live FFmpeg transcoding subprocess**, a **background heartbeat thread**, and a **TCP gateway socket** in a single process, deploy it on a stateful Docker host with at least **1 GB RAM**, **1 vCPU**, **always-on runtime**, and a **persistent volume** at `/app/data`:

### 1. Any VPS (Hostinger / DigitalOcean / Hetzner / AWS EC2 / Oracle Cloud) via Docker Compose

```bash
cp .env.example .env
# Edit .env and set GOLIVE_AUTH_USER / GOLIVE_AUTH_PASS
docker compose up -d --build
```

App listens on port `8080`, healthcheck at `/health`, and persists accounts + videos in `./data`. Put Caddy or Nginx in front for HTTPS.

### 2. Railway (`railway.toml`)

1. Push this directory (without `data/` — already in `.gitignore`) to a private GitHub repo, or run `railway up`.
2. Attach a persistent Volume mounted at `/app/data`.
3. Set `GOLIVE_AUTH_USER`, `GOLIVE_AUTH_PASS`, and `GOLIVE_DATA_DIR=/app/data`.

### 3. Render (`render.yaml`)

1. Push to a private GitHub repo and connect Blueprint (`render.yaml`) on Render (`starter` plan or higher so the instance does not sleep mid-stream and keeps the `/app/data` disk).

### 4. Fly.io (`fly.toml`)

```bash
fly launch --no-deploy
fly volumes create golive_data --size 5 --region sin
fly secrets set GOLIVE_AUTH_USER=admin GOLIVE_AUTH_PASS="your-strong-password"
fly deploy
```

> Recommended region: Singapore (`sin` / `ap-southeast-1`) or Mumbai (`bom`) because StarMaker's RTMP ingest and TCP chat gateway (`sg-front.starmakerstudios.com:20000`) live in Singapore.

---

## Tests

```powershell
python -m pytest -v
```
