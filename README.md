# Alexa Stereo Pair `AudioPlayer` Test

> **For AI agents in Antigravity IDE:** start with [AGENTS.md](AGENTS.md) for project status, constraints, and next steps ([RESEARCH.md](RESEARCH.md) holds the condensed verified findings).

A minimal, zero-dependency Python test skill—packaged with **Docker** (and a pre-generated 30s stereo `test.mp3` baked into the image)—to check whether **your specific Echo Stereo Pair** (and Multi-Room Music group) plays custom `AudioPlayer` HTTPS streams on **both** speakers before investing time forking BitChord.

> **Dev-test note:** Request signature verification is intentionally omitted in `server.py` so the test takes minutes. Use a random `SECRET_TOKEN`, stop the container when done, and add signature verification (e.g. `ask-sdk-webservice-support`) before keeping a public endpoint running long-term.

---

## 1. Push to a new GitHub repo

Create an empty repository on GitHub (e.g. `alexa-stereo-test`), then push this folder from PowerShell:

```powershell
cd E:\Antigravity\alexa-stereo-test
git init -b main
git add .
git commit -m "Initial Dockerized Alexa stereo test"
git remote add origin https://github.com/<YOUR_USER>/<YOUR_REPO>.git
git push -u origin main
```

Once pushed to `main`, `.github/workflows/docker.yml` also builds and publishes a multi-arch (`linux/amd64` + `linux/arm64`) image to `ghcr.io/<your_user>/<your_repo>:latest` automatically.

---

## 2. Deploy on your Oracle VPS with Docker

`Dockerfile` generates the 30-second **Left → Right → Both** stereo MP3 during build (no `ffmpeg` install needed on the VPS):
- Seconds **0–10**: 440 Hz on **LEFT speaker only**
- Seconds **10–20**: 660 Hz on **RIGHT speaker only**
- Seconds **20–30**: 523 Hz on **BOTH speakers**

The container binds only to loopback `127.0.0.1:3091` on the host (override with `HOST_PORT`), avoiding `2026` / `3080` / `3081` / `3090`.

### Option A — Clone & build with Docker Compose (recommended)
```bash
git clone https://github.com/<YOUR_USER>/<YOUR_REPO>.git
cd <YOUR_REPO>
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(16))"
```
Edit `.env` and set:
- `SECRET_TOKEN=<generated-token>`
- `PUBLIC_BASE_URL=https://stereo-test.yourdomain.com` *(your `cloudflared` or Caddy HTTPS origin, no trailing slash)*

Start and tail logs:
```bash
docker compose up -d --build
docker compose logs -f
```

### Option B — Pull the prebuilt GHCR image (no build on VPS)
After GitHub Actions finishes building (for a private package, run `docker login ghcr.io` first; for a public repo, no login needed):
```bash
docker run -d --name alexa-stereo-test --restart unless-stopped \
  -p 127.0.0.1:3091:8080 \
  -e SECRET_TOKEN="<generated-token>" \
  -e PUBLIC_BASE_URL="https://stereo-test.yourdomain.com" \
  ghcr.io/<your_user>/<your_repo>:latest
docker logs -f alexa-stereo-test
```

### Option C — Coolify (from GitHub)
Create a resource from your GitHub repo using **Docker Compose** (uses `docker-compose.yml` directly, exposes port `8080`, no `container_name`). Set `SECRET_TOKEN` and `PUBLIC_BASE_URL` in Coolify's environment variables, then assign your HTTPS domain pointing to the service.

*(To test your own stereo file instead of the baked-in tones, mount it into `/app/audio/custom.mp3` and set `AUDIO_FILE=/app/audio/custom.mp3`.)*

---

## 3. Expose over HTTPS (port 443, trusted CA cert)

Alexa `AudioPlayer` requires HTTPS on port 443 with a publicly trusted CA certificate.

- **`cloudflared` tunnel (existing VPS setup):** add an ingress entry **before** the catch-all `404`:
  ```yaml
  - hostname: stereo-test.yourdomain.com
    service: http://127.0.0.1:3091
  ```
  *(No domain yet? Run `cloudflared tunnel --url http://127.0.0.1:3091` for a temporary `https://*.trycloudflare.com` URL and set `PUBLIC_BASE_URL` to match.)*
- **Caddy (direct ports 80/443):** open TCP `80` and `443` in both Oracle Cloud VCN Security List and the VPS OS firewall (`iptables`/`ufw`), replace `YOUR_DOMAIN` in `Caddyfile`, and run `sudo caddy run --config Caddyfile` (already configured for `127.0.0.1:3091`).

### Quick sanity check
```bash
curl -s https://stereo-test.yourdomain.com/health
curl -sI -H "Range: bytes=0-99" "https://stereo-test.yourdomain.com/stream/<SECRET_TOKEN>/test.mp3"
```
Expect `{"ok": true, "audioFile": "test.mp3", "audioPresent": true}` from `/health`, and **`206`** (`Accept-Ranges: bytes`, `Content-Type: audio/mpeg`) from the stream `HEAD`.

---

## 4. Create the Dev-Mode Alexa Skill

1. Open the [Alexa Developer Console](https://developer.amazon.com/alexa/console/ask) signed into the **exact same Amazon account** as your Echo speakers.
2. Click **Create Skill**:
   - Name: `Stereo Test`
   - Primary locale: **match your Echo's configured language** (e.g. `English (IN)` or `English (US)`)
   - Model: **Custom**
   - Hosting: **Provision your own**
   - Template: **Start from scratch**
3. Left sidebar → **Build** → **Interfaces** → toggle **Audio Player** **ON** → **Save Interfaces**.
4. **Interaction Model** → **JSON Editor** → paste `interaction_model.json` → **Save Model** → **Build Model**.
5. **Endpoint** → select **HTTPS**:
   - Default Region: `https://stereo-test.yourdomain.com/alexa/<SECRET_TOKEN>`
   - SSL certificate option:
     - **Single-domain CA cert (Caddy / Let's Encrypt):** *My development endpoint has a certificate from a trusted certificate authority*
     - **Wildcard cert (`*.trycloudflare.com`):** *My development endpoint is a sub-domain of a domain that has a wildcard certificate from a certificate authority*
   - Click **Save Endpoints**.
6. Top bar → **Test** tab → switch dropdown from `Off` to **Development**. *(Live on all Echoes tied to this Amazon account—no certification needed.)*

---

## 5. Run the 3 Tests on Your Echo Speakers

Watch `docker compose logs -f` as you speak each command:

1. **Test 1 — Stereo Pair (direct):**
   - Say: `"Alexa, open stereo test"`
   - Check: Do you hear 10s from **Left**, 10s from **Right**, and 10s from **Both**? Or does it play only on the one speaker that answered?
2. **Test 2 — Room Group "Preferred Speakers" workaround** *(run if Test 1 only played on 1 speaker)*:
   - In the Alexa app: open your **Room Group** → **Speakers / Preferred Speakers** → pick your **Stereo Pair** → playback option **Always**.
   - Say `"Alexa, open stereo test"` again and check both speakers.
3. **Test 3 — Multi-Room Music (MRM) group:**
   - Say: `"Alexa, ask stereo test to play on <your group name>"`
   - Expected: Alexa either rejects it or plays only on the responding Echo.

### What to look for in container logs
- Working stream: `[alexa] -> AudioPlayer.Play`, `[http] ... "GET /stream/.../test.mp3 ..." 200` (or `206`), `[alexa] type=AudioPlayer.PlaybackStarted`.
- Broken stream: `[alexa] PLAYBACK FAILED: {...}` or `[alexa] SYSTEM EXCEPTION: {...}` — copy that error message if it happens.

### Cleanup when done
```bash
docker compose down
```
*(Or `docker rm -f alexa-stereo-test` if started via `docker run`.)*
