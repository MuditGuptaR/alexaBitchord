"""FastAPI server for alexaBitchord v1 relay + built-in web test player."""

from __future__ import annotations

import asyncio
import hmac
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .alexa_bridge import AlexaBridge
from .alexa_skill import handle_alexa_payload
from .config import Settings, load_settings
from .media_store import (
    PROXY_SAFE_MIMES,
    MediaStore,
    Track,
    ext_for_mime,
    is_public_http_url,
    parse_byte_range,
    parse_content_range_total,
)
from .state import PlayerState
from .verifier import AlexaRequestVerifier, AlexaVerificationError

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
PROGRESSIVE_WAIT_SECONDS = 20.0
SAFE_PROXY_FORWARD_HEADERS = {"user-agent", "referer", "origin", "accept-language"}


def _secret_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _filter_proxy_headers(raw: dict[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not raw:
        return out
    for k, v in raw.items():
        if k.lower() in SAFE_PROXY_FORWARD_HEADERS and v:
            out[k] = str(v)
    return out


class ProxyUrlBody(BaseModel):
    url: str
    headers: dict[str, str] = {}
    title: str = ""
    artist: str = ""
    duration_ms: int = 0
    mime_type: str = "audio/mp4"
    source: str = "bitchord"
    allow_direct: bool = False


class StreamStartBody(BaseModel):
    filename: str = "track.m4a"
    mime_type: str = "audio/mp4"
    title: str = ""
    artist: str = ""
    total_bytes: int = 0
    duration_ms: int = 0
    source: str = "bitchord"


class ControlSeekBody(BaseModel):
    offset_ms: int
    skip_alexa: bool = False


class ControlPlayBody(BaseModel):
    track_id: str | None = None
    offset_ms: int = 0
    skip_alexa: bool = False


class ControlPauseBody(BaseModel):
    skip_alexa: bool = False


class ControlVolumeBody(BaseModel):
    volume: int
    skip_alexa: bool = False


class ControlModeBody(BaseModel):
    repeat_mode: str | None = None
    shuffle: bool | None = None


class ControlDeviceBody(BaseModel):
    device_id: str


class QueueMoveBody(BaseModel):
    from_index: int
    to_index: int


class AlexaAuthImportBody(BaseModel):
    payload: str


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    media_store = MediaStore(
        cache_dir=cfg.cache_dir,
        tmp_dir=cfg.tmp_dir,
        cache_max_bytes=cfg.cache_max_bytes,
        transcode_bitrate=cfg.transcode_bitrate,
        transcode_sample_rate=cfg.transcode_sample_rate,
    )
    media_store.clear_tmp()
    state = PlayerState(
        state_file=cfg.state_file,
        media_store=media_store,
        default_device_name=cfg.default_device_name,
    )
    bridge = AlexaBridge(
        auth_file=cfg.alexa_auth_file,
        amazon_domain=cfg.amazon_domain,
        locale=cfg.alexa_locale,
        skill_invocation=cfg.skill_invocation,
        skill_id=cfg.alexa_skill_id,
        pause_text_command=cfg.pause_text_command,
    )
    verifier = AlexaRequestVerifier(
        verify_signature=cfg.verify_alexa_signature,
        expected_skill_id=cfg.alexa_skill_id,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not cfg.api_token:
            print("[warn] API_TOKEN not set; /api/* endpoints return 503 until configured.")
        if not cfg.alexa_webhook_token:
            print("[warn] ALEXA_WEBHOOK_TOKEN not set; /alexa/{token} disabled until configured.")
        if not cfg.public_base_url:
            print("[warn] PUBLIC_BASE_URL not set; falling back to incoming Host header.")
        if cfg.verify_alexa_signature and not cfg.alexa_skill_id:
            print("[warn] ALEXA_SKILL_ID not set; signature checks run without skill-ID pinning.")
        await bridge.startup()
        if not state.target_device_id and bridge.list_devices():
            pick = None
            if cfg.default_device_name:
                target_l = cfg.default_device_name.lower()
                for d in bridge.list_devices():
                    if d["name"].lower() == target_l:
                        pick = d
                        break
            if pick is None:
                pick = bridge.list_devices()[0]
            state.target_device_id = pick["id"]
            state.target_device_name = pick["name"]
            state.save()
        print(f"[start] alexaBitchord v1 relay ready on {cfg.bind_host}:{cfg.port}")
        yield
        await bridge.close()

    app = FastAPI(title="alexaBitchord Relay", version="1.0.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.media_store = media_store
    app.state.player_state = state
    app.state.bridge = bridge

    def require_api_token(
        authorization: str | None = Header(default=None),
        x_api_token: str | None = Header(default=None),
    ) -> None:
        if not cfg.api_token:
            raise HTTPException(status_code=503, detail="API_TOKEN is not configured")
        provided = ""
        if authorization and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        elif x_api_token:
            provided = x_api_token.strip()
        if not provided or not _secret_eq(provided, cfg.api_token):
            raise HTTPException(status_code=401, detail="Invalid API token")

    async def broadcast_all() -> None:
        await state.broadcast(alexa_status=bridge.status())

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "version": "1.0.0",
            "apiConfigured": bool(cfg.api_token),
            "alexaWebhookConfigured": bool(cfg.alexa_webhook_token),
            "alexaConnected": bridge.status()["connected"],
            "tracks": len(state.tracks),
            "cacheUsedBytes": media_store.cache_usage_bytes(),
            "cacheMaxBytes": cfg.cache_max_bytes,
        }

    # --- Verified Alexa Skills Kit webhook ---
    @app.post("/alexa/{webhook_token}")
    async def alexa_webhook(webhook_token: str, request: Request) -> Response:
        if not cfg.alexa_webhook_token or not _secret_eq(webhook_token, cfg.alexa_webhook_token):
            raise HTTPException(status_code=404, detail="not found")
        raw_body = await request.body()
        if len(raw_body) > 1_048_576:
            raise HTTPException(status_code=413, detail="payload too large")
        try:
            payload = await asyncio.to_thread(
                verifier.verify_and_parse, dict(request.headers), raw_body
            )
        except AlexaVerificationError as exc:
            print(f"[alexa] verification failed: {exc}")
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        host = request.headers.get("host", f"127.0.0.1:{cfg.port}")
        resp_obj, should_broadcast = handle_alexa_payload(
            payload,
            state=state,
            public_base_url=cfg.public_base_url,
            host_header=host,
        )
        if should_broadcast:
            await broadcast_all()
        import json

        return Response(content=json.dumps(resp_obj), media_type="application/json")

    # --- Range-capable audio streaming endpoint for Echo devices ---
    async def _stream_proxy_track(track: Track, request: Request) -> Response:
        import aiohttp

        range_header = request.headers.get("range")
        req_headers = dict(track.remote_headers)
        if range_header:
            req_headers["Range"] = range_header

        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(connect=8, sock_read=30))
        resp: aiohttp.ClientResponse | None = None
        try:
            url = track.remote_url
            for _ in range(4):
                if not await asyncio.to_thread(is_public_http_url, url, resolve_dns=True):
                    raise HTTPException(status_code=502, detail="Blocked non-public redirect URL")
                cand = await session.get(url, headers=req_headers, allow_redirects=False)
                if cand.status in (301, 302, 303, 307, 308):
                    loc = cand.headers.get("Location", "")
                    await cand.release()
                    if not loc:
                        raise HTTPException(status_code=502, detail="Invalid upstream redirect")
                    url = urljoin(url, loc)
                    continue
                resp = cand
                break

            if resp is None or resp.status not in (200, 206, 416):
                code = resp.status if resp is not None else 502
                if resp is not None:
                    await resp.release()
                await session.close()
                raise HTTPException(status_code=502, detail=f"Upstream returned HTTP {code}")

            out_headers = {
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-store",
                "Content-Type": track.mime_type,
            }
            for h in ("Content-Range", "Content-Length"):
                val = resp.headers.get(h)
                if val:
                    out_headers[h] = val

            status_code = resp.status
            if request.method == "HEAD" or status_code == 416:
                await resp.release()
                await session.close()
                return Response(status_code=status_code, headers=out_headers)

            active_resp = resp

            async def iter_proxy():
                try:
                    async for chunk in active_resp.content.iter_chunked(65536):
                        if chunk:
                            yield chunk
                finally:
                    await active_resp.release()
                    await session.close()

            return StreamingResponse(
                iter_proxy(),
                status_code=status_code,
                media_type=track.mime_type,
                headers=out_headers,
            )
        except HTTPException:
            if resp is not None:
                await resp.release()
            await session.close()
            raise
        except Exception as exc:
            if resp is not None:
                await resp.release()
            await session.close()
            raise HTTPException(status_code=502, detail=f"Proxy error: {exc}") from exc

    @app.api_route("/stream/{stream_token}/{filename}", methods=["GET", "HEAD"])
    async def stream_audio(stream_token: str, filename: str, request: Request) -> Response:
        track = state.get_track_by_stream_token(stream_token)
        if track is None or track.status != "ready":
            raise HTTPException(status_code=404, detail="track not found")

        if track.mode == "proxy":
            return await _stream_proxy_track(track, request)

        path = media_store.file_path(track)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="audio file missing")

        actual_size = path.stat().st_size
        growing = track.mode == "progressive" and not track.stream_done
        advertised_size = max(track.expected_bytes, actual_size) if growing else actual_size
        range_header = request.headers.get("range")
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "Content-Type": track.mime_type,
        }

        if range_header and advertised_size > 0:
            parsed = parse_byte_range(range_header, advertised_size)
            if parsed is None:
                return Response(
                    status_code=416,
                    headers={"Content-Range": f"bytes */{advertised_size}", "Content-Length": "0"},
                )
            start, end = parsed
            length = end - start + 1
            headers["Content-Range"] = f"bytes {start}-{end}/{advertised_size}"
            headers["Content-Length"] = str(length)
            status_code = 206
        elif not growing or track.expected_bytes > 0:
            start = 0
            length = advertised_size
            headers["Content-Length"] = str(length)
            status_code = 200
        else:
            start = 0
            length = -1
            status_code = 200

        if request.method == "HEAD":
            return Response(status_code=status_code, headers=headers)

        async def iter_file():
            pos = start
            remaining = length
            waited = 0.0
            with path.open("rb") as fh:
                while remaining != 0:
                    fh.seek(pos)
                    want = 65536 if remaining < 0 else min(65536, remaining)
                    chunk = fh.read(want)
                    if chunk:
                        waited = 0.0
                        pos += len(chunk)
                        if remaining > 0:
                            remaining -= len(chunk)
                        yield chunk
                        continue
                    if not track.stream_done and waited < PROGRESSIVE_WAIT_SECONDS:
                        await asyncio.sleep(0.05)
                        waited += 0.05
                        continue
                    break

        return StreamingResponse(
            iter_file(),
            status_code=status_code,
            media_type=track.mime_type,
            headers=headers,
        )

    # --- Authenticated API (used by web player and BitChord Android fork) ---
    @app.get("/api/state", dependencies=[Depends(require_api_token)])
    async def api_state() -> dict[str, Any]:
        return state.snapshot(alexa_status=bridge.status())

    @app.post("/api/tracks/url", dependencies=[Depends(require_api_token)])
    async def api_register_proxy_url(body: ProxyUrlBody) -> dict[str, Any]:
        clean_mime = body.mime_type.lower().split(";", 1)[0].strip()
        safe_format = clean_mime in PROXY_SAFE_MIMES or ext_for_mime(clean_mime, body.url) in (".mp3", ".m4a", ".aac", ".mp4")

        async def _decline_or_direct(reason: str, *, can_try_direct: bool = False) -> dict[str, Any]:
            host = urlparse(body.url).hostname or ""
            if (
                can_try_direct
                and cfg.allow_direct_echo_url
                and body.allow_direct
                and safe_format
                and body.url.lower().startswith("https://")
                and len(body.url) <= 8000
                and await asyncio.to_thread(is_public_http_url, body.url, resolve_dns=True)
            ):
                track = media_store.new_direct_track(
                    remote_url=body.url,
                    mime_type=clean_mime if clean_mime in PROXY_SAFE_MIMES else "audio/mp4",
                    title=body.title,
                    artist=body.artist,
                    duration_ms=body.duration_ms,
                    source=body.source or "bitchord",
                )
                state.add_track(track, enqueue=True)
                await broadcast_all()
                print(
                    f"[proxy] direct fallback id={track.id} host={host} "
                    f"mime={track.mime_type} (vps probe: {reason})"
                )
                return {"mode": "direct", "track": track.public_dict()}
            print(f"[proxy] declined host={host} mime={clean_mime} reason={reason}")
            return {"mode": "upload_required", "reason": reason}

        if not safe_format:
            return await _decline_or_direct(f"mime requires transcode ({clean_mime})")
        if not await asyncio.to_thread(is_public_http_url, body.url, resolve_dns=True):
            return await _decline_or_direct("non-public url")

        import aiohttp

        fwd_headers = _filter_proxy_headers(body.headers)
        probe_headers = {**fwd_headers, "Range": "bytes=0-65535"}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
                url = body.url
                for _ in range(4):
                    if not await asyncio.to_thread(is_public_http_url, url, resolve_dns=True):
                        return await _decline_or_direct("redirect blocked")
                    async with session.get(url, headers=probe_headers, allow_redirects=False) as resp:
                        if resp.status in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("Location", "")
                            if not loc:
                                return await _decline_or_direct("bad redirect")
                            url = urljoin(url, loc)
                            continue
                        if resp.status not in (200, 206):
                            return await _decline_or_direct(
                                f"origin HTTP {resp.status}",
                                can_try_direct=resp.status in (401, 403, 451),
                            )
                        resp_mime = resp.headers.get("Content-Type", clean_mime).lower().split(";", 1)[0].strip()
                        if resp_mime and resp_mime not in PROXY_SAFE_MIMES and resp_mime != "application/octet-stream":
                            return await _decline_or_direct(f"origin content-type {resp_mime}")
                        total = parse_content_range_total(resp.headers.get("Content-Range"))
                        if total <= 0 and resp.status == 200:
                            try:
                                total = int(resp.headers.get("Content-Length", "0"))
                            except ValueError:
                                total = 0
                        # Confirm origin actually serves bytes
                        first = await resp.content.read(16)
                        if not first:
                            return await _decline_or_direct("empty origin body")
                        track = media_store.new_proxy_track(
                            remote_url=url,
                            remote_headers=fwd_headers,
                            mime_type=resp_mime if resp_mime in PROXY_SAFE_MIMES else clean_mime,
                            total_bytes=total,
                            title=body.title,
                            artist=body.artist,
                            duration_ms=body.duration_ms,
                            source=body.source or "bitchord",
                        )
                        state.add_track(track, enqueue=True)
                        await broadcast_all()
                        host = urlparse(url).hostname or ""
                        print(f"[proxy] accepted id={track.id} host={host} mime={track.mime_type} bytes={total}")
                        return {"mode": "proxy", "track": track.public_dict(), "total_bytes": total}
        except Exception as exc:
            return await _decline_or_direct(f"probe failed: {exc}", can_try_direct=True)
        return await _decline_or_direct("too many redirects")

    @app.post("/api/tracks/stream/start", dependencies=[Depends(require_api_token)])
    async def api_stream_start(body: StreamStartBody) -> dict[str, Any]:
        try:
            track = media_store.new_progressive_track(
                original_filename=body.filename,
                mime_type=body.mime_type,
                total_bytes=body.total_bytes,
                title=body.title,
                artist=body.artist,
                duration_ms=body.duration_ms,
                source=body.source or "bitchord",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        state.add_track(track, enqueue=True)
        await broadcast_all()
        return {"track": track.public_dict()}

    @app.put("/api/tracks/stream/{track_id}/chunk", dependencies=[Depends(require_api_token)])
    async def api_stream_chunk(
        track_id: str,
        request: Request,
        offset: int = Query(default=0),
    ) -> dict[str, Any]:
        track = state.tracks.get(track_id)
        if track is None or track.mode != "progressive":
            raise HTTPException(status_code=404, detail="streaming track not found")
        data = await request.body()
        if offset + len(data) > cfg.max_upload_bytes:
            raise HTTPException(status_code=413, detail="stream exceeds upload limit")
        became_ready = media_store.write_chunk(track, offset, data)
        if became_ready:
            state.save()
            await broadcast_all()
        return {
            "ok": True,
            "bytes_written": track.bytes_written,
            "status": track.status,
            "became_ready": became_ready,
        }

    @app.post("/api/tracks/stream/{track_id}/finish", dependencies=[Depends(require_api_token)])
    async def api_stream_finish(track_id: str) -> dict[str, Any]:
        track = state.tracks.get(track_id)
        if track is None or track.mode != "progressive":
            raise HTTPException(status_code=404, detail="streaming track not found")
        media_store.finish_progressive(track)
        state.enforce_cache_limit()
        state.save()
        await broadcast_all()
        return {"ok": True, "track": track.public_dict()}

    @app.post("/api/tracks", dependencies=[Depends(require_api_token)])
    async def api_upload_track(
        file: UploadFile = File(...),
        title: str = Form(default=""),
        artist: str = Form(default=""),
        source: str = Form(default="upload"),
    ) -> dict[str, Any]:
        original = file.filename or "track.mp3"
        try:
            track, tmp_path = media_store.new_track_record(
                original_filename=original,
                title=title,
                artist=artist,
                source=source or "upload",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        written = 0
        try:
            with tmp_path.open("wb") as out:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > cfg.max_upload_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"File exceeds {cfg.max_upload_bytes // (1024 * 1024)} MB limit",
                        )
                    out.write(chunk)
        except HTTPException:
            if tmp_path.is_file():
                tmp_path.unlink()
            raise
        finally:
            await file.close()

        track.size_bytes = written
        state.add_track(track, enqueue=True)
        await broadcast_all()

        async def on_ingest_update() -> None:
            if track.status == "ready":
                state.enforce_cache_limit()
            state.save()
            await broadcast_all()

        media_store.schedule_ingest(track, tmp_path, on_ingest_update)
        return {"track": track.public_dict()}

    @app.delete("/api/tracks/{track_id}", dependencies=[Depends(require_api_token)])
    async def api_delete_track(track_id: str) -> dict[str, Any]:
        if not state.remove_track(track_id):
            raise HTTPException(status_code=404, detail="track not found")
        await broadcast_all()
        return {"ok": True}

    @app.post("/api/queue/move", dependencies=[Depends(require_api_token)])
    async def api_queue_move(body: QueueMoveBody) -> dict[str, Any]:
        if not state.move_queue_item(body.from_index, body.to_index):
            raise HTTPException(status_code=400, detail="invalid queue indices")
        await broadcast_all()
        return {"ok": True}

    async def _confirm_echo_started(gen: int, seq_before: int) -> None:
        # If /api/np/command PlayCommand silently returned 200 without starting Echo,
        # fall back to SkillConnections.Launch at the saved offset_ms.
        for _ in range(14):
            await asyncio.sleep(0.15)
            if state.control_gen != gen or not state.is_playing:
                return
            if state.playback_started_seq > seq_before:
                return
        print("[alexa] PlayCommand got no PlaybackStarted ack; falling back to SkillConnections.Launch")
        ok = await bridge.trigger_play(state.target_device_id)
        if not ok and state.control_gen == gen:
            state.is_playing = False
            state.started_at = None
            state.save()
            await broadcast_all()

    async def _confirm_echo_stopped(gen: int, seq_before: int, target_id: str) -> None:
        # On Echo Stereo Pairs / WHA groups, /api/np/command PauseCommand often
        # returns HTTP 200 without stopping an AudioPlayer skill — confirm with ack,
        # try PauseCommand on clusterMembers (no behaviors 429 quota), then fall back
        # to TextCommand ("pause").
        for _ in range(10):
            await asyncio.sleep(0.15)
            if state.control_gen != gen or state.is_playing:
                return
            if state.playback_stopped_seq > seq_before:
                print(f"[alexa] pause confirmed via PlaybackStopped target={target_id[-10:]}")
                return

        members = [] if bridge.last_np_fanned_out else bridge.cluster_member_ids(target_id)
        if members:
            print(
                f"[alexa] PauseCommand no ack on target={target_id[-10:]}; "
                f"trying clusterMembers={[m[-10:] for m in members]}"
            )
            for member_id in members:
                if state.control_gen != gen or state.is_playing:
                    return
                ok = await bridge.trigger_pause_np(member_id)
                print(f"[alexa] pause np member={member_id[-10:]} ok={ok} err={bridge.status()['last_error']!r}")
            for _ in range(7):
                await asyncio.sleep(0.15)
                if state.control_gen != gen or state.is_playing:
                    return
                if state.playback_stopped_seq > seq_before:
                    print("[alexa] pause confirmed via PlaybackStopped after clusterMembers")
                    return

        if bridge.skill_id:
            print(f"[alexa] pause no ack; falling back to SkillConnections.Launch STOP target={target_id[-10:]}")
            ok = await bridge.trigger_play(target_id)
            print(f"[alexa] pause skill-stop target={target_id[-10:]} ok={ok} err={bridge.status()['last_error']!r}")
        else:
            print(f"[alexa] PauseCommand no PlaybackStopped ack; falling back to TextCommand pause target={target_id[-10:]}")
            ok = await bridge.trigger_pause_text(target_id)
            print(f"[alexa] pause TextCommand target={target_id[-10:]} ok={ok} err={bridge.status()['last_error']!r}")
        if not ok and state.control_gen == gen:
            state.clear_remote_stop()
            state.is_playing = True
            state.started_at = time.time()
            state.save()
            await broadcast_all()

    async def trigger_and_sync_play(track_id: str, offset_ms: int) -> tuple[Any, bool]:
        track = state.prepare_play_track(track_id, offset_ms=offset_ms)
        # Optimistic UI update so controls feel instant while Alexa fetches/buffers (~1-3s)
        await broadcast_all()
        triggered = await bridge.trigger_play(state.target_device_id)
        err = "" if triggered else bridge.status()["last_error"]
        print(f"[alexa] trigger_play track={track_id} offset_ms={offset_ms} ok={triggered} err={err!r}")
        if not triggered:
            state.is_playing = False
            state.started_at = None
            state.save()
            await broadcast_all()
        return track, triggered

    @app.post("/api/control/play", dependencies=[Depends(require_api_token)])
    async def api_control_play(body: ControlPlayBody) -> dict[str, Any]:
        cur = state.current_track()
        resuming_same = False
        if body.track_id is None:
            if cur and cur.status == "ready":
                target_id = cur.id
                offset = body.offset_ms if body.offset_ms > 0 else state.effective_offset_ms()
                resuming_same = body.offset_ms == 0 and bool(state.active_alexa_token) and not state.is_playing
            else:
                nxt = state.pick_next_index(auto=False)
                if nxt is None:
                    raise HTTPException(status_code=400, detail="No ready tracks in queue")
                target_id = state.queue[nxt]
                offset = 0
        else:
            target_id = body.track_id
            offset = max(0, body.offset_ms)

        if body.skip_alexa:
            try:
                track = state.prepare_play_track(target_id, offset_ms=offset)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="track not found") from exc
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            await broadcast_all()
            return {"ok": True, "track_id": track.id, "triggered_alexa": True, "skip_alexa": True, "alexa_error": ""}

        if resuming_same:
            seq_before = state.playback_started_seq
            if await bridge.trigger_resume_np(state.target_device_id):
                state.prepare_play_track(target_id, offset_ms=offset)
                gen = state.control_gen
                await broadcast_all()
                asyncio.create_task(_confirm_echo_started(gen, seq_before))
                return {"ok": True, "track_id": target_id, "triggered_alexa": True, "alexa_error": ""}

        try:
            track, triggered = await trigger_and_sync_play(target_id, offset)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="track not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        return {
            "ok": True,
            "track_id": track.id,
            "triggered_alexa": triggered,
            "alexa_error": "" if triggered else bridge.status()["last_error"],
        }

    @app.post("/api/control/pause", dependencies=[Depends(require_api_token)])
    async def api_control_pause(body: ControlPauseBody | None = None) -> dict[str, Any]:
        target_id = state.target_device_id
        was_playing = state.is_playing
        seq_before = state.playback_stopped_seq
        state.control_gen += 1
        gen = state.control_gen
        state.mark_playback_stopped()
        state.request_remote_stop(15.0)
        await broadcast_all()
        if body is not None and body.skip_alexa:
            return {"ok": True, "triggered_alexa": True, "skip_alexa": True, "alexa_error": ""}
        np_ok = await bridge.trigger_pause_np(target_id)
        print(f"[alexa] pause np target={target_id[-10:]} ok={np_ok} err={bridge.status()['last_error']!r}")
        if np_ok:
            asyncio.create_task(_confirm_echo_stopped(gen, seq_before, target_id))
            return {"ok": True, "triggered_alexa": True, "alexa_error": ""}
        if bridge.skill_id:
            triggered = await bridge.trigger_play(target_id)
            print(f"[alexa] pause skill-stop target={target_id[-10:]} ok={triggered} err={bridge.status()['last_error']!r}")
        else:
            triggered = await bridge.trigger_pause_text(target_id)
            print(f"[alexa] pause TextCommand target={target_id[-10:]} ok={triggered} err={bridge.status()['last_error']!r}")
        if not triggered:
            state.clear_remote_stop()
            if was_playing and state.control_gen == gen:
                state.is_playing = True
                state.started_at = time.time()
                state.save()
            await broadcast_all()
        return {
            "ok": True,
            "triggered_alexa": triggered,
            "alexa_error": "" if triggered else bridge.status()["last_error"],
        }

    @app.post("/api/control/next", dependencies=[Depends(require_api_token)])
    async def api_control_next() -> dict[str, Any]:
        nxt = state.pick_next_index(auto=False)
        if nxt is None:
            raise HTTPException(status_code=400, detail="No ready next track")
        # Prefer low-rate-limit /api/np/command when our skill is actively playing
        if state.is_playing and state.active_alexa_token:
            if await bridge.trigger_next(state.target_device_id):
                return {"ok": True, "track_id": state.queue[nxt], "triggered_alexa": True, "alexa_error": ""}
        track, triggered = await trigger_and_sync_play(state.queue[nxt], 0)
        return {
            "ok": True,
            "track_id": track.id,
            "triggered_alexa": triggered,
            "alexa_error": "" if triggered else bridge.status()["last_error"],
        }

    @app.post("/api/control/previous", dependencies=[Depends(require_api_token)])
    async def api_control_previous() -> dict[str, Any]:
        if state.is_playing and state.active_alexa_token:
            if await bridge.trigger_previous(state.target_device_id):
                cur = state.current_track()
                return {"ok": True, "track_id": cur.id if cur else None, "triggered_alexa": True, "alexa_error": ""}
        if state.effective_offset_ms() > 5000 and state.current_track() is not None:
            target = state.current_track()
            assert target is not None
        else:
            prv = state.pick_prev_index()
            if prv is None:
                raise HTTPException(status_code=400, detail="No ready previous track")
            target = state.tracks[state.queue[prv]]
        track, triggered = await trigger_and_sync_play(target.id, 0)
        return {
            "ok": True,
            "track_id": track.id,
            "triggered_alexa": triggered,
            "alexa_error": "" if triggered else bridge.status()["last_error"],
        }

    @app.post("/api/control/seek", dependencies=[Depends(require_api_token)])
    async def api_control_seek(body: ControlSeekBody) -> dict[str, Any]:
        cur = state.current_track()
        if cur is None or cur.status != "ready":
            raise HTTPException(status_code=400, detail="No active ready track")
        offset = max(0, body.offset_ms)
        if cur.duration_ms > 0:
            offset = min(offset, cur.duration_ms)
        if body.skip_alexa:
            state.prepare_play_track(cur.id, offset_ms=offset)
            await broadcast_all()
            return {"ok": True, "offset_ms": offset, "triggered_alexa": True, "skip_alexa": True, "alexa_error": ""}
        _, triggered = await trigger_and_sync_play(cur.id, offset)
        return {
            "ok": True,
            "offset_ms": offset,
            "triggered_alexa": triggered,
            "alexa_error": "" if triggered else bridge.status()["last_error"],
        }

    @app.post("/api/control/volume", dependencies=[Depends(require_api_token)])
    async def api_control_volume(body: ControlVolumeBody) -> dict[str, Any]:
        vol = max(0, min(100, body.volume))
        state.volume = vol
        state.save()
        if body.skip_alexa:
            await broadcast_all()
            return {"ok": True, "volume": vol, "triggered_alexa": True, "skip_alexa": True}
        triggered = await bridge.set_volume(state.target_device_id, vol)
        await broadcast_all()
        return {"ok": True, "volume": vol, "triggered_alexa": triggered}

    @app.get("/api/alexa/trigger-config", dependencies=[Depends(require_api_token)])
    async def api_alexa_trigger_config(
        device_id: str = Query(default=""),
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        target = device_id.strip() or state.target_device_id
        try:
            return await bridge.export_trigger_config(target, force_refresh=refresh)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/control/mode", dependencies=[Depends(require_api_token)])
    async def api_control_mode(body: ControlModeBody) -> dict[str, Any]:
        if body.repeat_mode is not None:
            if body.repeat_mode not in ("off", "all", "one"):
                raise HTTPException(status_code=400, detail="repeat_mode must be off, all, or one")
            state.repeat_mode = body.repeat_mode
        if body.shuffle is not None:
            state.shuffle = body.shuffle
        state.save()
        await broadcast_all()
        return {"ok": True, "repeat_mode": state.repeat_mode, "shuffle": state.shuffle}

    @app.post("/api/control/device", dependencies=[Depends(require_api_token)])
    async def api_control_device(body: ControlDeviceBody) -> dict[str, Any]:
        match = next((d for d in bridge.list_devices() if d["id"] == body.device_id), None)
        state.target_device_id = body.device_id
        state.target_device_name = match["name"] if match else body.device_id
        state.save()
        await broadcast_all()
        return {"ok": True, "target_device_id": state.target_device_id, "target_device_name": state.target_device_name}

    @app.get("/api/devices", dependencies=[Depends(require_api_token)])
    async def api_devices(refresh: bool = Query(default=False)) -> dict[str, Any]:
        devices = await bridge.refresh_devices() if refresh else bridge.list_devices()
        return {"devices": devices, "alexa": bridge.status()}

    @app.post("/api/auth/alexa", dependencies=[Depends(require_api_token)])
    async def api_import_alexa_auth(body: AlexaAuthImportBody) -> dict[str, Any]:
        try:
            status = await bridge.import_auth(body.payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not state.target_device_id and bridge.list_devices():
            pick = bridge.list_devices()[0]
            state.target_device_id = pick["id"]
            state.target_device_name = pick["name"]
            state.save()
        await broadcast_all()
        return {"alexa": status, "devices": bridge.list_devices()}

    @app.delete("/api/auth/alexa", dependencies=[Depends(require_api_token)])
    async def api_clear_alexa_auth() -> dict[str, Any]:
        status = await bridge.clear_auth()
        await broadcast_all()
        return {"alexa": status}

    @app.websocket("/api/ws")
    async def api_ws(websocket: WebSocket, token: str = Query(default="")) -> None:
        if not cfg.api_token or not token or not _secret_eq(token, cfg.api_token):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        state.add_ws(websocket)
        try:
            await websocket.send_json(state.snapshot(alexa_status=bridge.status()))
            while True:
                # Keep-alive / client pings
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            state.remove_ws(websocket)

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        async def serve_index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})

    return app


app = create_app()
