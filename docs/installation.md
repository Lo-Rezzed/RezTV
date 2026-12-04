# Installation Guide

## Requirements

- A Linux VPS (Ubuntu 22.04 or 24.04 recommended)
- Docker and Docker Compose installed
- At least 2 CPU cores and 4 GB RAM (more recommended for multiple channels; uploads are converted on the server, which also uses CPU)
- Enough disk space for your videos. Converted 720p files are typically well under 1 GB per hour; 1080p, if you set that size, is often 0.5 to 1.5 GB per hour

## Install Docker (Ubuntu)

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y ca-certificates curl gnupg
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

Optional: let your user run Docker without `sudo` (log out and back in afterwards):

```bash
sudo usermod -aG docker $USER
```

## Download RezTV

```bash
git clone https://github.com/Lo-Rezzed/RezTV.git
cd RezTV
```

## Set your passwords (required)

RezTV reads its passwords from a `.env` file that you create. It is never committed to Git.

```bash
cp .env.example .env
openssl rand -hex 24   # run three times: ADMIN_PASSWORD, POSTGRES_PASSWORD, SESSION_SECRET
nano .env              # paste in ADMIN_PASSWORD, POSTGRES_PASSWORD and SESSION_SECRET
```

`docker compose` will refuse to start if either password or `SESSION_SECRET` is missing. Use a unique, long password; anyone with the admin password can upload, delete and stream on your station.

> If you change `POSTGRES_PASSWORD` after the database was first created, the existing database keeps the old one. For a fresh install, remove the old volume first: `docker compose down -v` (this deletes all channel and media records).

## Start RezTV

```bash
docker compose up -d --build
docker compose ps        # both reztv-db and reztv-backend should be "running"
```

RezTV only listens on the server itself (`127.0.0.1:8000`), so it is not reachable from the internet until you set up nginx. Follow [Domain & SSL](domain-ssl.md) to put it on your domain with HTTPS, then open `https://yourdomain.com/admin` (you will be sent to a login page). To test before nginx is set up, use an SSH tunnel from your own computer: `ssh -L 8000:localhost:8000 root@your-server-ip`, then open `http://localhost:8000/admin`.

## Security settings

- RezTV will not start if `ADMIN_PASSWORD` or `SESSION_SECRET` is missing (there is no default password).
- After 5 wrong logins from one address within 15 minutes, that address is locked out for 15 minutes. This applies to the login form and to HTTP Basic (used by upload scripts). Change with `LOGIN_MAX_FAILURES` and `LOGIN_WINDOW_SECONDS` in `.env`.
- The admin login page sets a signed, HttpOnly, Secure cookie that lasts 30 days. Open `/logout` to end the session.
- Uploads: MP4, MOV, MKV, WebM and animated GIF only, up to 2 GB by default. Change the limit with `MAX_UPLOAD_MB` in `.env` (and `client_max_body_size` in nginx to match). Every upload is checked with ffprobe and rejected if it isn't a readable video.
- The media library list is only visible to the admin and never shows server file paths.

## Upload conversion settings

Every upload is converted to one station format so channels play smoothly. The defaults suit most stations; to change them, uncomment and edit these lines in `.env`, then run `docker compose up -d`:

| Setting | Default | What it does |
|---|---|---|
| `STATION_RESOLUTION` | `1280x720` | Size of every video. Others are letterboxed to fit |
| `STATION_HLS_TIME` | `4` | HLS segment length in seconds. Keyframes are every 2 seconds (every second if you pick an odd number) |
| `STATION_FPS` | `30` | Frame rate |
| `STREAM_ENGINE` | `encode` | How Standard channels go on air. `auto` copies videos already verified against the station format (no encoding, almost no CPU) and live-encodes the rest; `copy` is the same but retries a failing copy instead of switching to encoding; `encode` always encodes live. Each channel can override it in the admin page. `encode` is the default, so a plain first start keeps today's behaviour; switch to `auto` after the library backfill |
| `STREAM_COPY_BACKOFF_MAX` | `30` | Longest wait (seconds) before a copy run is retried after a failure |
| `STATION_LOUDNORM` | `true` | Evens out volume between videos |
| `STATION_LOUDNORM_TARGET` | `-16` | Loudness target in LUFS |
| `GIF_MIN_SECONDS` | `30` | Short GIFs loop until they last this long |
| `KEEP_ORIGINALS_DAYS` | `14` | Each original upload is kept this many days after it is converted, then removed by a light cleanup (`0` removes it at once). Replaces `KEEP_ORIGINALS` |
| `BACKFILL_SLEEP_SECONDS`, `BACKFILL_MAX_LOAD`, `BACKFILL_MIN_FREE_GB` | `3`, number of CPUs, `2` | Library backfill (opt-in, see the user guide): pause between files, the 1-minute load above which it waits, and the free disk space below which it stops |
| `LOUDNORM_OFF_FOLDERS` | `*filler` | Folders (comma-separated, `*` wildcard, not case-sensitive) whose volume is not evened out, such as ambient Filler |
| `ALIGN_LENGTH_FOLDERS` | `*filler` | Folders (comma-separated, `*` wildcard) where a clip within 15 frames of a whole number of HLS segments is quietly padded or trimmed to it |
| `CLEANUP_NOT_BEFORE_HOUR`, `CLEANUP_TIMEZONE` | `5`, `America/New_York` | The cleanup of expired originals never runs before this hour of the day in that time zone |
| `CONVERT_MAXRATE_KBPS` | `4500` | Caps video bitrate spikes so viewers on slow links keep up (`0` turns the cap off) |
| `INGEST_PREVIEW_TIMEOUT` | `15` | Seconds the admin upload page may spend checking a file; if this elapses the file is still saved and queued |
| `CONVERT_SKIP_MATCHING` | `true` | Uploads already in the station format (including a constant frame rate of exactly `STATION_FPS`) are copied, not re-encoded |

Pick these once, before you upload. Changes only apply to new uploads. See [Preparing videos](preparing-videos.md) for details.

## Updating

```bash
git pull
docker compose up -d --build
```

Code changes only take effect after the rebuild (the server no longer auto-reloads code). Channels that were on before the update come back on by themselves (this needs RezTV from the stream-reliability update onward; on older versions press **Start Stream** again). Both containers use `restart: unless-stopped`, so RezTV also comes back after a server reboot.

Updating to the upload conversion version: existing videos are marked **ready** and keep playing as before; only new uploads are converted. No manual database changes are needed.

RezTV must run as a single process (the default). Don't add `--workers` to the start command, because each worker would start its own copy of every channel.
