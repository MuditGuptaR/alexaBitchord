# alexaBitchord — v1 Relay & Web Test Player

> **For AI agents:** start with [AGENTS.md](AGENTS.md) for current architecture, decisions, and next steps ([RESEARCH.md](RESEARCH.md) holds the condensed platform facts).
>
> **Preserved v0 harness:** the original zero-dependency stereo test server lives at git tag `v0-stereo-test`. This branch (`v1-relay`) upgrades it into the full Spotify-Connect-style relay + web test player before merging to `main` (so Coolify auto-deploy stays safe).

## Features
- **FastAPI + WebSocket relay** (`app/`) acting as the VPS source of truth for queue, play/pause/next/prev/seek, shuffle, repeat (`off` / `all` / `one`), volume, and target Echo device.
- **Built-in dark web test player** (`static/`) served at `/` behind `API_TOKEN` — drag-and-drop upload, live `uploading → transcoding → ready` status, interpolated scrub bar, Echo speaker picker, volume slider, and Amazon Settings dialog.
- **Direct pass-through + `ffmpeg` transcoding:** MP3 / M4A (AAC-LC) stream untouched; FLAC / Opus / OGG / WAV / WebM auto-transcode in the background to static **MP3 CBR 256 kbps, 44.1 kHz** for exact `Content-Length` and `206` byte-range seeking.
- **250 MB rolling LRU cache** under `/app/data/cache` (never evicts the active or queued-next track).
- **Bidirectional Echo sync:**
  - Voice controls (`AudioPlayer.PlaybackStarted/Stopped/NearlyFinished/Failed` + `Next`/`Previous`/`Pause`/`Resume`/`Shuffle`/`Loop`/`Repeat`) update the web UI live over WebSocket.
  - Auto-next uses `AudioPlayer.PlaybackNearlyFinished` → `ENQUEUE`.
  - Phone/web Play, Skip, Seek, Pause, and Volume trigger Amazon's `Alexa.TextCommand` / `Alexa.DeviceControls.Volume` via `alexapy` (`amazon.in` / `en-IN`), with graceful voice fallback if the session cookie expires.
- **Hardened webhook:** official Alexa request-signature, certificate-chain (`echo-api.amazon.com`), and timestamp verification (`cryptography>=42.0.0` + `certifi`, OpenSSL 3.x safe), optional `ALEXA_SKILL_ID` pinning, separate `API_TOKEN` vs `ALEXA_WEBHOOK_TOKEN` vs per-track random stream tokens.

---

## 1. Deploy `v1-relay` on Coolify

1. Switch your Coolify resource branch to **`v1-relay`** (or create a staging resource pointing to `v1-relay` while keeping `main` running).
2. Confirm persistent storage mounts `/app/data` (already declared in `docker-compose.yml` as `alexa-relay-data:/app/data` — stores `alexa_auth.json`, `state.json`, and the 250 MB LRU cache).
3. Generate **two fresh random tokens** (rotate the old v0 token):
   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(24))"
   python3 -c "import secrets; print(secrets.token_urlsafe(24))"
   ```
4. Set these environment variables in Coolify (see [`.env.example`](.env.example)):
   - `PUBLIC_BASE_URL=https://alexa.truffleshark.com`
   - `API_TOKEN=<token-1>` *(protects `/api/*`, WebSocket, and web UI)*
   - `ALEXA_WEBHOOK_TOKEN=<token-2>` *(used in Alexa Console endpoint URL)*
   - `ALEXA_SKILL_ID=amzn1.ask.skill.<your-skill-id>`
   - `VERIFY_ALEXA_SIGNATURE=true`
   - `AMAZON_DOMAIN=amazon.in`
   - `ALEXA_LOCALE=en-IN`
   - `SKILL_INVOCATION=truffle shark`
   - `CACHE_MAX_MB=250`
5. Deploy! Container listens on `8080` (or loopback `127.0.0.1:3091:8080` under local `docker compose up -d --build`).

---

## 2. Update the Alexa Developer Console Skill

1. **Endpoint → HTTPS → Default Region:** update to your rotated token:
   ```
   https://alexa.truffleshark.com/alexa/<ALEXA_WEBHOOK_TOKEN>
   ```
   Save Endpoints.
2. **Interaction Model → JSON Editor:** paste the updated [interaction_model.json](interaction_model.json) (`"truffle shark"` invocation + playback intents: `Play`, `Next`, `Previous`, `Repeat`, `LoopOn/Off`, `ShuffleOn/Off`), then **Save** → **Build Model**.
3. Copy your **Skill ID** (`amzn1.ask.skill....`) into Coolify's `ALEXA_SKILL_ID` env var.

---

## 3. Connect Your `amazon.in` Account (for phone/web Play/Pause/Skip/Volume)

1. Open `https://alexa.truffleshark.com/` and sign in with `API_TOKEN`.
2. Click **Settings → Amazon Alexa Bridge**.
3. Paste any of:
   - Exported `amazon.in` cookies from your browser (Cookie-Editor JSON array or dict — avoids headless VPS CAPTCHAs),
   - Raw `Cookie:` header string, or
   - `alexa_auth.json` generated locally with [`login_amazon.py`](login_amazon.py).
4. Click **Connect Alexa** — your Echo Dot 4th Gen Stereo Pair and MRM groups populate in the speaker dropdown.

*(If you ever skip this or the cookie expires, voice commands like `"Alexa, open truffle shark"` and `"Alexa, next"` continue working.)*

---

## 4. API Contract (for BitChord Android `:app` v2)

All `/api/*` endpoints require `Authorization: Bearer <API_TOKEN>` (WebSocket accepts `?token=<API_TOKEN>`):

- `GET /health` — unauthenticated health + cache usage check
- `GET /api/state` — full player state snapshot + queue + Alexa bridge status
- `POST /api/tracks` — `multipart/form-data` (`file`, optional `title`, `artist`, `source`)
- `DELETE /api/tracks/{id}` — remove track & cached file
- `POST /api/queue/move` — `{from_index, to_index}`
- `POST /api/control/play` — `{track_id?, offset_ms?}`
- `POST /api/control/pause` · `/next` · `/previous`
- `POST /api/control/seek` — `{offset_ms}`
- `POST /api/control/volume` — `{volume}` (`0–100`)
- `POST /api/control/mode` — `{repeat_mode?: "off"|"all"|"one", shuffle?: bool}`
- `POST /api/control/device` — `{device_id}`
- `GET /api/devices?refresh=true` — list Echo devices / Stereo Pairs / MRM groups
- `POST /api/auth/alexa` (`{payload}`) · `DELETE /api/auth/alexa`
- `WS /api/ws?token=<API_TOKEN>` — pushes `{type: "state", ...}` on every Echo event, upload/transcode update, and control action.

Echo devices hit:
- `POST /alexa/{ALEXA_WEBHOOK_TOKEN}` — signature- and timestamp-verified Alexa webhook
- `GET/HEAD /stream/{stream_token}/{filename}` — immutable per-track `206` byte-range endpoint

---

## 5. Run Unit Tests Locally

```bash
python -m unittest discover -s tests -v
```
