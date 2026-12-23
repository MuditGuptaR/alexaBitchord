# Verified Research Reference

Condensed facts gathered across all feasibility investigations (December 2026). Read on demand from `AGENTS.md`.

## 1. Amazon Echo Stereo Pair & Bluetooth Limits
- **Why only 1 speaker works over Bluetooth:** Echo Stereo Pairs and Multi-Room Music (MRM) groups synchronize strictly over **Wi-Fi** for cloud services (Spotify Connect, Amazon Music, etc.). Classic Bluetooth A2DP pairs to **one** primary Echo only.
- **LE Audio / Auracast:** Older Echos have no LE Audio. Even 2025/2026 Echo Dot Max and Echo Studio (2nd Gen) (BT 5.3) lack working consumer Auracast broadcast-receiver support — and dropped 3.5mm wired inputs too.
- **3.5mm Aux-In:** On models that still have Line-In (Echo 4th Gen, Echo Studio 1st Gen), wired input plays only on that single Echo, not across a Stereo Pair. Discontinued **Echo Link** is the only Amazon hardware whose Line-In Distribution broadcasts to an MRM group (used market, noticeable Wi-Fi lag).
- **Custom firmware (leaves Alexa completely):**
  - [EchoMuse](https://github.com/wilbowes/EchoMuse) — Echo Dot 2nd Gen, replaces Alexa with local audio + Music Assistant / Sendspin.
  - [techo5-dot](https://github.com/HuskerMinion/techo5-dot) — Echo Dot 2nd–5th Gen (broader `techo5` covers Echo Pop/Input/etc.), replaces Fire OS/Alexa with local voice + Sendspin.

## 2. BitChord Architecture ([`kushagrasinghx/BitChord`](https://github.com/kushagrasinghx/BitChord))
- **License & repos:** GPL-3.0. Main repo has `:app` (Android), `:tv` (`BitChordTV`), `:wearos`. Desktop companion: [`TeamBitChord/BitChord-PC`](https://github.com/TeamBitChord/BitChord-PC).
- **Releases safety:** Download APKs only from [`github.com/kushagrasinghx/BitChord/releases`](https://github.com/kushagrasinghx/BitChord/releases). Avoid `bitchord.org` (flagged as an unofficial impersonation mirror).
- **Addons & modules (source-only, no output-sink API):**
  - HTTP addons: `/manifest.json`, `/search`, `/stream` (v1.9.1+ supports `bitchordAuth`; see [Issue #1524](https://github.com/kushagrasinghx/BitChord/issues/1524)).
  - Sandboxed QuickJS modules: `app/src/main/java/com/music/bitchord/data/sources/module/ModuleManager.kt`.
- **Output / casting seam (for a fork):**
  - **`RemoteSpeaker`** model (`CastPlayback` + `resolveForCast`, also Wear OS watch speaker) — proposed for DLNA/UPnP in [Issue #1607](https://github.com/kushagrasinghx/BitChord/issues/1607).
  - Playback service: `app/src/main/java/com/music/bitchord/playback/PlaybackService.kt` (AndroidX Media3 / ExoPlayer).
  - Custom `AudioSink` precedent exists (`BitPerfectAudioSink.kt` for USB DAC).
  - Local sync: `com.music.bitchord.connect.LanConnect`.
- **Existing Spotify code:** `SpotifyLibrary.kt` / `SpotifyImporter.kt` use an in-app `WebView` `sp_dc` cookie + Pathfinder GraphQL for playlist import and text metadata matching (no ISRC lookup, no official Spotify OAuth / Connect control).
- **Zero-code shortcut — `BitChordTV` + Alexa Home Theater:** `BitChordTV-*.apk` targets Android TV / Google TV / **Fire TV** with `minSdk = 26` (Android 8.0+), so it runs on **Fire OS 7+**. Pairing a Fire TV to an Echo Stereo Pair via **Alexa Home Theater** routes all Fire TV audio to both Echos over native Wi-Fi L/R stereo.

## 3. Alexa `AudioPlayer` & Direct YouTube URLs
- **Official docs:** [`AudioPlayer` Interface Reference](https://developer.amazon.com/en-US/docs/alexa/custom-skills/audioplayer-interface-reference.html) · [Stream Long-Form Audio](https://developer.amazon.com/en-US/docs/alexa/custom-skills/stream-long-form-audio-with-audioplayer.html) · [Music Skill API](https://developer.amazon.com/en-US/docs/alexa/music-skills/understand-the-music-skill-api.html)
- **Format & transport limits:** MP3, AAC/MP4 (M4A), HLS, M3U/M3U8, PLS; 16–384 kbps (CBR preferred). **HTTPS port 443 with a publicly trusted CA cert required** (self-signed certs fail for stream URLs). No custom HTTP headers (`Authorization`, `User-Agent`, `Cookie`). WebM/Opus (`itag 251`) and FLAC are **not** supported.
- **No targeting API:** `AudioPlayer.Play` exposes zero API to target a Stereo Pair or MRM group.
  - **MRM groups:** Not natively supported for custom `AudioPlayer` skills.
  - **Stereo Pairs:** Community reports are inconsistent (sometimes plays both, sometimes only 1 speaker). Room Group → **Preferred Speakers** → *Always* workaround is documented by [My Media for Alexa](https://mymediaalexa.com), though Amazon updates occasionally break it.
- **Latency & proactive push:** Echo pre-buffering yields **~2–5s minimum** lag (often 5–30s+ on default Icecast/HLS). Official APIs cannot push `AudioPlayer.Play` without voice invocation. Home Assistant [`alexa_media_player`](https://github.com/alandtse/alexa_media_player) / `alexa_devices.send_text_command` uses unofficial session cookies (`Alexa.TextCommand` / newer Alexa+ `Alexa.LLM.CustomTextCommand`), isn't guaranteed silent, and still cannot unlock MRM for custom skills.
- **Alexa+ (2025–2026):** Natural-language media prompts may route away from custom skills unless launched explicitly (`"Alexa, launch [Skill]"`).
- **Why raw `googlevideo.com` URLs fail on Echo:** IP-bound (`403` across IPs), require matching `User-Agent`/cookies/chunk limits (per [`yt-dlp` FAQ](https://github.com/yt-dlp/yt-dlp-wiki/blob/master/FAQ.md)), expire after a few hours, and increasingly hit SABR/`403`. Resilient YouTube-to-Alexa projects like [`denzilrdz/echo-tunes`](https://github.com/denzilrdz/echo-tunes) **proxy audio in 64 KB chunks with `Range` forwarding**; older direct-link skills like [`ndg63276/alexa-youtube`](https://github.com/ndg63276/alexa-youtube) are broken.
- **Other Amazon APIs:** Radio Skills Kit requires broadcast licensing; Music Skill API requires a catalog backend (not ad-hoc live audio); Matter Casting targets screen devices only (Fire TV / Echo Show).

## 4. Spotify Connect Handoff (Feb 2026 API Rules)
- **No external URL injection:** Spotify Connect sends cloud track URIs; Echoes pull DRM audio from Spotify's servers. Local Files do not stream to Echo devices.
- **Track-matching handoff flow:** `GET /v1/search` → `GET /v1/me/player/devices` → wake with `PUT /v1/me/player` (`{"device_ids": [...], "play": false}`) → `PUT /v1/me/player/play?device_id=...`. Idle Echo Stereo Pairs sometimes drop off `/devices` or return `404` / `NO_ACTIVE_DEVICE`; deep sleep may require a voice/app wake.
- **Feb 2026 Development Mode changes** (enforced Feb 11, 2026 for new apps; Mar 9, 2026 for existing):
  - **Spotify Premium required** on the developer account.
  - Max **5 authorized users** per Dev-Mode app (Extended Quota requires a registered business + 250k MAU).
  - `GET /v1/search` `limit` capped at **10** (default **5**).
  - Fine for a personal fork (or bring-your-own-Client-ID), misses YouTube-exclusive tracks (unreleased remixes/covers).

## 5. OpenWrt vs. Oracle VPS & Open-Source Bridges
- **`cloudflared` on OpenWrt:** Unpacks to ~24–35+ MB and uses ~20–50 MB RAM; needs **≥32–128 MB flash (or USB `extroot`)** and **≥128–256 MB RAM**. Oracle VPS + Caddy/Let's Encrypt is much cleaner as the HTTPS relay. (Note: OpenWrt 25.12 switched from `opkg` to `apk`.)
- **DNS hijacking ([`1Panic/AlexaPcStreaming`](https://github.com/1Panic/AlexaPcStreaming)):** Only rewrites plain-HTTP downstream TuneIn domains (not HTTPS, Spotify, or Alexa APIs); fragile on current firmware.
- **Stock Echo incompatible tools:** `snapserver`, `shairport-sync`, `minidlna`, `upmpdcli`, `AirConnect`, `OwnTone` (Issue #985 closed), and `librespot` cannot stream directly to stock Echoes (closed WHA protocol). Music Assistant's [Alexa integration](https://www.music-assistant.io/integrations/alexa/) uses the same custom-skill HTTPS push pattern.
- **OpenWrt USB dual-Bluetooth:** `bluez-alsa` and `pipewire` are not in official OpenWrt feeds; weak router CPUs stutter when resampling two drifting A2DP sinks.

## 6. Custom Dual-Bluetooth Desktop / Mobile Software (If Breaking Stereo Pair)
- Requires **(1)** L/R channel split, **(2)** startup mic acoustic delay calibration, and **(3)** periodic drift resampling (two independent Echo hardware clocks drift out of sync within minutes; base A2DP latency is ~150–300 ms).
- **Linux (PipeWire + BlueZ):** Best DIY target (`libpipewire-module-combine-stream` maps `FL`/`FR`; add a 2nd USB BT dongle).
- **macOS (CoreAudio):** Proven by commercial ref [Stereo Duo](https://stereoduo.com). Built-in Multi-Output Device only mirrors audio; Drift Correction misses initial BT DSP delay.
- **Windows 10/11:** Single BT adapter frequently drops a 2nd A2DP stream (Windows 11 Shared Audio requires LE Audio). Use 2 USB BT dongles + WASAPI loopback (refs: [`SoundSync`](https://github.com/KasunRocz-Softwares/SoundSync), [`WaveSync`](https://github.com/Indal-Singh/WaveSync)).
- **Android / iOS:** Non-root Android SDK restricts dual active A2DP (`@SystemApi`); Samsung One UI Media Output mirrors with no L/R split. **iOS hard-blocks it** (`multiRoute` clears `.allowBluetoothA2DP`; Audio Sharing is AirPods/Beats only).
