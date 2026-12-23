"""FastAPI server for alexaBitchord v1 relay + built-in web test player."""

from __future__ import annotations

import asyncio
import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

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
from .media_store import MediaStore, parse_byte_range
from .state import PlayerState
from .verifier import AlexaRequestVerifier, AlexaVerificationError

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def _secret_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class ControlSeekBody(BaseModel):
    offset_ms: int


class ControlPlayBody(BaseModel):
    track_id: str | None = None
    offset_ms: int = 0


class ControlVolumeBody(BaseModel):
    volume: int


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
    @app.api_route("/stream/{stream_token}/{filename}", methods=["GET", "HEAD"])
    async def stream_audio(stream_token: str, filename: str, request: Request) -> Response:
        track = state.get_track_by_stream_token(stream_token)
        if track is None or track.status != "ready":
            raise HTTPException(status_code=404, detail="track not found")
        path = media_store.file_path(track)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="audio file missing")

        file_size = path.stat().st_size
        range_header = request.headers.get("range")
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "Content-Type": track.mime_type,
        }

        if range_header:
            parsed = parse_byte_range(range_header, file_size)
            if parsed is None:
                return Response(
                    status_code=416,
                    headers={"Content-Range": f"bytes */{file_size}", "Content-Length": "0"},
                )
            start, end = parsed
            length = end - start + 1
            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            headers["Content-Length"] = str(length)
            status_code = 206
        else:
            start = 0
            length = file_size
            headers["Content-Length"] = str(length)
            status_code = 200

        if request.method == "HEAD":
            return Response(status_code=status_code, headers=headers)

        def iter_file():
            remaining = length
            with path.open("rb") as fh:
                fh.seek(start)
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(
            iter_file(),
            status_code=status_code,
            media_type=track.mime_type,
            headers=headers,
        )

    # --- Authenticated API (used by web player and future BitChord Android fork) ---
    @app.get("/api/state", dependencies=[Depends(require_api_token)])
    async def api_state() -> dict[str, Any]:
        return state.snapshot(alexa_status=bridge.status())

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

    async def trigger_and_sync_play(track_id: str, offset_ms: int) -> tuple[Any, bool]:
        track = state.prepare_play_track(track_id, offset_ms=offset_ms)
        # Optimistic UI update so controls feel instant while Alexa fetches/buffers (~1-3s)
        await broadcast_all()
        triggered = await bridge.trigger_play(state.target_device_id)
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

        if resuming_same and await bridge.trigger_resume_np(state.target_device_id):
            state.prepare_play_track(target_id, offset_ms=offset)
            await broadcast_all()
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
    async def api_control_pause() -> dict[str, Any]:
        state.mark_playback_stopped()
        await broadcast_all()
        triggered = await bridge.trigger_pause(state.target_device_id)
        if not triggered:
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
        triggered = await bridge.set_volume(state.target_device_id, vol)
        await broadcast_all()
        return {"ok": True, "volume": vol, "triggered_alexa": triggered}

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
