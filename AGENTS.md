# Project Brief & Agent Handoff

## Goal
Play audio from **BitChord** ([`kushagrasinghx/BitChord`](https://github.com/kushagrasinghx/BitChord)) on **two Amazon Echo Dot 4th Gen speakers** in a single room (Stereo Pair or Multi-Room Music group), with Spotify-Connect-style Play/Pause/Next/Seek/Volume sync from the app.

## Completed So Far
- Researched five tracks — condensed in [RESEARCH.md](RESEARCH.md).
- Built and verified the minimal v0 Dev-Mode test harness (preserved at git tag **`v0-stereo-test`**).
- **Physical Echo tests PASSED (2026-12-23):**
  - Test 1 (Echo Dot 4th Gen Stereo Pair direct): **played distinct Left → Right → Both on both speakers.**
  - Test 3 (MRM group): **also worked.**
  - Cloudflare Free-plan **Bot Fight Mode** initially blocked Alexa; disabling Bot Fight Mode resolved it. (Long-term optional improvement: grey-cloud DNS-only + Caddy so Bot Fight Mode can stay ON for the rest of `truffleshark.com`.)
- **Built v1 Relay + Web Test Player on branch `v1-relay`** (Coolify watches `main`, so `main` stays untouched until the user configures env vars and merges):
  - `app/` — FastAPI + WebSocket relay (`config.py`, `verifier.py`, `media_store.py`, `state.py`, `alexa_bridge.py`, `alexa_skill.py`, `main.py`).
  - `static/` — zero-dependency dark Spotify-Connect-style web test player + Amazon cookie/token Settings `<dialog>`.
  - `login_amazon.py` — optional local CLI helper to generate `alexa_auth.json` via `alexapy`.
  - `Dockerfile` (`python:3.12-slim` + `ffmpeg`, multi-arch `amd64`/`arm64`), `docker-compose.yml` (`alexa-relay-data:/app/data` volume, loopback `127.0.0.1:3091:8080`, Coolify-friendly), `.github/workflows/docker.yml` (publishes `:v1-relay` and `:main`/`:latest` on `main`).
  - `interaction_model.json` — keeps `"stereo test"` invocation and adds `Next`, `Previous`, `Repeat`, `LoopOn/Off`, `ShuffleOn/Off`.
  - `tests/test_relay.py` — unit tests for state, queue, stale `PlaybackStopped` guarding, LRU cache eviction, range parsing, auth parsing, and Alexa directive routing.

## Locked Design Decisions (from `/grill-me`)
- **Sync model:** Track-by-track + `Alexa.TextCommand` (`alexapy`, `amazon.in` / `en-IN`) for snappy Play/Pause/Next/Seek/Volume + automatic voice fallback if cookie expires.
- **Source of truth:** VPS holds queue/state + broadcasts live updates over `WS /api/ws`.
- **Audio & cache:** MP3 / M4A (AAC-LC) pass through directly; FLAC / Opus / OGG / WAV / WebM transcode in background via `ffmpeg` to static **MP3 CBR 256 kbps, 44.1 kHz**. **250 MB rolling LRU cache** (`/app/data/cache`).
- **Alexa auth:** Protected Settings panel in web UI (cookie JSON, Cookie-Editor array, raw `Cookie` header, or `alexa_auth.json`) + optional `login_amazon.py`. Stored in `/app/data/alexa_auth.json` (`0600`), never in git.
- **Security:** `ask-sdk-webservice-support` signature + timestamp verification (`VERIFY_ALEXA_SIGNATURE=true`), optional `ALEXA_SKILL_ID` pinning, separate `API_TOKEN` vs `ALEXA_WEBHOOK_TOKEN` vs per-track random `stream_token`. Rotate the old v0 token on deploy.
- **Silent playback:** No `outputSpeech` on normal Play/Skip/Seek/ENQUEUE directives.

## Next Steps
1. User deploys **`v1-relay`** in Coolify with fresh `API_TOKEN`, `ALEXA_WEBHOOK_TOKEN`, `ALEXA_SKILL_ID`, updates the Alexa Console Endpoint + `interaction_model.json`, connects `amazon.in` cookies in Settings, and validates real Echo Play/Pause/Next/Prev/Seek/Volume/auto-next + FLAC/Opus transcoding.
2. Merge `v1-relay` → `main` once validated.
3. **v2:** Fork [`kushagrasinghx/BitChord`](https://github.com/kushagrasinghx/BitChord) (GPL-3.0, `:app`) and add an Echo Stereo `RemoteSpeaker` client talking to the documented `/api/*` + `/api/ws` endpoints.
4. *(Optional hardening later:)* move `alexa.truffleshark.com` to DNS-only grey cloud + Caddy so Cloudflare Bot Fight Mode can be turned back on for `truffleshark.com`.
