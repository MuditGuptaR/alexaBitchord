# Project Brief & Agent Handoff

## Goal
Play audio from **BitChord** ([`kushagrasinghx/BitChord`](https://github.com/kushagrasinghx/BitChord)) on **two Amazon Echo speakers** in a single room (Stereo Pair or Multi-Room Music group), ideally with a Spotify-Connect-like output picker inside BitChord.

## Completed So Far
- Researched five tracks — results condensed in [RESEARCH.md](RESEARCH.md) (read only when checking platform limits, API rules, or repo references).
- Built and locally smoke-tested a minimal zero-dependency Dev-Mode Alexa `AudioPlayer` test harness in this directory (now Dockerized for GitHub → VPS / Coolify / `cloudflared` testing):
  - `server.py` — stdlib HTTP server (`BIND_HOST`/`PORT`/`SECRET_TOKEN`/`PUBLIC_BASE_URL`/`AUDIO_FILE`) serving `/health`, `/alexa/<SECRET_TOKEN>`, and Range-capable `/stream/<SECRET_TOKEN>/<AUDIO_FILE>` (`206 Partial Content`).
  - `Dockerfile` — multi-stage build generating the 30s L/R/Both `test.mp3` with `ffmpeg` and running `server.py` on `python:3.12-alpine` as non-root `appuser`.
  - `docker-compose.yml` & `.env.example` — loopback-only binding (`127.0.0.1:3091:8080`, Coolify + `cloudflared` + Caddy ready, no `container_name`).
  - `.github/workflows/docker.yml` — builds and pushes multi-arch (`linux/amd64,linux/arm64`) images to GHCR on push to `main`.
  - `interaction_model.json` — `"stereo test"` invocation + `PlayTestIntent` + built-in playback intents.
  - `Caddyfile` — reverse proxy for automatic Let's Encrypt HTTPS on port 443 → `127.0.0.1:3091`.
  - `README.md` — GitHub push, Docker/GHCR/Coolify deployment, and physical Echo test instructions.
- Earlier local verification passed (`py_compile`, JSON parse, `/health`, wrong-token `404` on both routes, byte-range `206`, `LaunchRequest` → `AudioPlayer.Play`, `AMAZON.PauseIntent` → `AudioPlayer.Stop`, `AudioPlayer.PlaybackFailed` → empty response).
- **Not yet done:** GitHub repo push, Docker image build / VPS deployment (`docker` is not installed locally), Alexa Developer Console skill creation, physical Echo Stereo Pair / MRM testing, and any BitChord fork work.

## Constraints & Decisions
- **Relay topology:** Run the HTTPS relay on the user's **Oracle VPS** (port 443, valid CA cert via Caddy/Let's Encrypt). Have the **phone/BitChord push audio bytes** to the VPS rather than having the VPS fetch YouTube streams directly (avoids `googlevideo.com` IP-binding and cloud-IP failures).
- **Codec target:** Send **MP3 CBR** or **AAC-LC/M4A (`itag 140`)**, 16–384 kbps. Alexa `AudioPlayer` rejects WebM/Opus (`itag 251`) and FLAC.
- **BitChord modification:** External addons and QuickJS modules are *source-only*; adding an output target requires a **GPL-3.0 fork** extending BitChord's `RemoteSpeaker` seam. Download official APKs only from GitHub releases (`kushagrasinghx/BitChord/releases`).
- **Security:** `server.py` omits Alexa request-signature verification strictly for quick Dev-Mode testing. Keep it behind a random `SECRET_TOKEN`, stop it after testing, and add signature verification (e.g., `ask-sdk-webservice-support`) before leaving any endpoint public long-term.
- **Open items still unknown (ask the user if relevant):** exact Echo speaker models, Fire TV availability, Spotify Premium status, and laptop OS.

## Next Step (Decision Gate)
Deploy this test harness to the Oracle VPS and run the 3 physical Echo tests in [README.md](README.md). Completion criterion: user reports whether audio plays on **both** Echo speakers (Left → Right → Both) or only one, plus any `PLAYBACK FAILED` log line from `server.py`.

Then branch on the test result:

| Test Outcome | Next Action |
|---|---|
| **Stereo Pair plays BOTH speakers cleanly** | Fork `kushagrasinghx/BitChord` (add a `RemoteSpeaker` target that streams AAC/MP3 bytes to the VPS relay) and trigger the Dev-Mode Alexa skill (voice or `Alexa.TextCommand` with its fragility caveats). |
| **Stereo Pair plays only 1 speaker (even after Room Group → Preferred Speakers)** | Skip custom `AudioPlayer` for BitChord relay. Pivot to either: **(a)** sideload `BitChordTV` (`minSdk 26`) on a Fire OS 7+ Fire TV paired as Alexa Home Theater, **(b)** BitChord fork doing **Spotify Connect track-matching handoff** (requires Spotify Premium, Spotify catalog only), or **(c)** custom dual-Bluetooth desktop app (Linux PipeWire / macOS CoreAudio / Windows + 2 USB BT dongles) with mic delay + drift resampling. |
| **Audio fails to start (`PlaybackFailed`)** | Inspect the exact error logged by `server.py`, verify valid CA HTTPS on port 443 (`curl -sI -H "Range: bytes=0-99"` returns `206`), verify Oracle VCN + OS firewall allow TCP 80/443, and verify `AUDIO_FILE` codec/bitrate. |
