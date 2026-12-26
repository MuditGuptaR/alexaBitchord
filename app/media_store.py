"""Upload storage, proxy/progressive tracks, ffprobe, ffmpeg transcoding, and LRU cache."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

PASS_THROUGH_CODECS = {"mp3", "aac"}
PASS_THROUGH_EXTS = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
}
CONTENT_TYPES = {**PASS_THROUGH_EXTS}
ALLOWED_UPLOAD_EXTS = {
    ".mp3",
    ".m4a",
    ".mp4",
    ".aac",
    ".flac",
    ".ogg",
    ".opus",
    ".webm",
    ".wav",
    ".mka",
}
PROXY_SAFE_MIMES = {
    "audio/mpeg",
    "audio/mp3",
    "audio/mp4",
    "audio/x-m4a",
    "audio/aac",
    "audio/aacp",
}
PROGRESSIVE_READY_BYTES = 512 * 1024  # 512 KB (~15-30s of M4A/MP3)
SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
CONTENT_RANGE_TOTAL_RE = re.compile(r"^bytes\s+\d+-\d+/(\d+)$", re.IGNORECASE)


def parse_byte_range(header: str, file_size: int) -> tuple[int, int] | None:
    match = RANGE_RE.match(header.strip())
    if not match or file_size <= 0:
        return None
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        return None
    if not start_s:
        length = int(end_s)
        if length <= 0:
            return None
        return max(file_size - length, 0), file_size - 1
    start = int(start_s)
    end = int(end_s) if end_s else file_size - 1
    if start >= file_size or end < start:
        return None
    return start, min(end, file_size - 1)


def parse_content_range_total(header: str | None) -> int:
    if not header:
        return 0
    m = CONTENT_RANGE_TOTAL_RE.match(header.strip())
    return int(m.group(1)) if m else 0


def is_public_http_url(raw_url: str, *, resolve_dns: bool = False) -> bool:
    parsed = urlparse(raw_url.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower().strip("[]")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    if not resolve_dns:
        return True
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            if not ipaddress.ip_address(info[4][0]).is_global:
                return False
        except ValueError:
            return False
    return True


def sanitize_filename(raw: str, fallback: str = "track") -> str:
    stem = Path(raw).stem
    clean = SAFE_NAME_RE.sub("-", stem).strip("-.")
    return clean[:64] or fallback


def title_from_filename(raw: str) -> str:
    stem = Path(raw).stem.replace("_", " ").replace("-", " ")
    return " ".join(stem.split())[:120] or "Untitled Track"


def ext_for_mime(mime: str, fallback_name: str = "") -> str:
    m = mime.lower().split(";", 1)[0].strip()
    mapping = {
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/mp4": ".m4a",
        "audio/x-m4a": ".m4a",
        "audio/aac": ".m4a",
        "audio/aacp": ".m4a",
    }
    if m in mapping:
        return mapping[m]
    ext = Path(fallback_name.split("?", 1)[0]).suffix.lower()
    return ext if ext in PASS_THROUGH_EXTS else ".m4a"


@dataclass
class Track:
    id: str
    title: str
    artist: str
    filename: str
    stored_file: str
    stream_token: str
    mime_type: str
    size_bytes: int = 0
    duration_ms: int = 0
    status: str = "uploading"  # uploading | streaming | transcoding | ready | error
    error: str = ""
    codec: str = ""
    source: str = "upload"
    mode: str = "file"  # file | proxy | direct | progressive
    remote_url: str = ""
    remote_headers: dict[str, str] = field(default_factory=dict)
    expected_bytes: int = 0
    bytes_written: int = 0
    stream_done: bool = True
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)

    def public_dict(self) -> dict[str, Any]:
        # Intentionally omit remote_url, remote_headers, and stream_token from public state
        return {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "duration_ms": self.duration_ms,
            "status": self.status,
            "error": self.error,
            "codec": self.codec,
            "source": self.source,
            "mode": self.mode,
            "stream_done": self.stream_done,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
        }

    def to_persist(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_persist(cls, data: dict[str, Any]) -> Track:
        raw_headers = data.get("remote_headers")
        headers = (
            {str(k): str(v) for k, v in raw_headers.items()}
            if isinstance(raw_headers, dict)
            else {}
        )
        return cls(
            id=str(data["id"]),
            title=str(data.get("title", "Untitled Track")),
            artist=str(data.get("artist", "")),
            filename=str(data.get("filename", "track.mp3")),
            stored_file=str(data.get("stored_file", "")),
            stream_token=str(data.get("stream_token", secrets.token_urlsafe(16))),
            mime_type=str(data.get("mime_type", "audio/mpeg")),
            size_bytes=int(data.get("size_bytes", 0)),
            duration_ms=int(data.get("duration_ms", 0)),
            status=str(data.get("status", "ready")),
            error=str(data.get("error", "")),
            codec=str(data.get("codec", "")),
            source=str(data.get("source", "upload")),
            mode=str(data.get("mode", "file")),
            remote_url=str(data.get("remote_url", "")),
            remote_headers=headers,
            expected_bytes=int(data.get("expected_bytes", 0)),
            bytes_written=int(data.get("bytes_written", 0)),
            stream_done=bool(data.get("stream_done", True)),
            created_at=float(data.get("created_at", time.time())),
            last_used_at=float(data.get("last_used_at", time.time())),
        )


class MediaStore:
    def __init__(
        self,
        *,
        cache_dir: Path,
        tmp_dir: Path,
        cache_max_bytes: int,
        transcode_bitrate: str = "192k",
        transcode_sample_rate: int = 44100,
    ) -> None:
        self.cache_dir = cache_dir
        self.tmp_dir = tmp_dir
        self.cache_max_bytes = cache_max_bytes
        self.transcode_bitrate = transcode_bitrate
        self.transcode_sample_rate = transcode_sample_rate
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._tasks: set[asyncio.Task[None]] = set()

    def clear_tmp(self) -> None:
        for child in self.tmp_dir.iterdir():
            try:
                if child.is_file():
                    child.unlink()
            except OSError:
                pass

    def file_path(self, track: Track) -> Path:
        return self.cache_dir / track.stored_file

    def new_track_record(
        self,
        *,
        original_filename: str,
        title: str = "",
        artist: str = "",
        source: str = "upload",
    ) -> tuple[Track, Path]:
        ext = Path(original_filename).suffix.lower()
        if ext not in ALLOWED_UPLOAD_EXTS:
            raise ValueError(f"Unsupported audio extension: {ext or 'none'}")
        track_id = uuid.uuid4().hex[:12]
        safe_stem = sanitize_filename(original_filename, track_id)
        tmp_path = self.tmp_dir / f"{track_id}{ext}"
        track = Track(
            id=track_id,
            title=title.strip() or title_from_filename(original_filename),
            artist=artist.strip(),
            filename=f"{safe_stem}{ext}",
            stored_file="",
            stream_token=secrets.token_urlsafe(16),
            mime_type=CONTENT_TYPES.get(ext, "audio/mpeg"),
            status="uploading",
            source=source,
            mode="file",
        )
        return track, tmp_path

    def new_proxy_track(
        self,
        *,
        remote_url: str,
        remote_headers: dict[str, str],
        mime_type: str,
        total_bytes: int,
        title: str = "",
        artist: str = "",
        duration_ms: int = 0,
        source: str = "bitchord",
    ) -> Track:
        track_id = uuid.uuid4().hex[:12]
        clean_mime = mime_type.split(";", 1)[0].strip().lower() or "audio/mp4"
        ext = ext_for_mime(clean_mime, remote_url)
        safe_stem = sanitize_filename(title or track_id, track_id)
        return Track(
            id=track_id,
            title=title.strip() or "Track",
            artist=artist.strip(),
            filename=f"{safe_stem}{ext}",
            stored_file="",
            stream_token=secrets.token_urlsafe(16),
            mime_type=PASS_THROUGH_EXTS.get(ext, clean_mime),
            size_bytes=max(0, total_bytes),
            expected_bytes=max(0, total_bytes),
            duration_ms=max(0, duration_ms),
            status="ready",
            codec="mp3" if ext == ".mp3" else "aac",
            source=source,
            mode="proxy",
            remote_url=remote_url,
            remote_headers=dict(remote_headers),
            stream_done=True,
        )

    def new_direct_track(
        self,
        *,
        remote_url: str,
        mime_type: str,
        title: str = "",
        artist: str = "",
        duration_ms: int = 0,
        source: str = "bitchord",
    ) -> Track:
        track_id = uuid.uuid4().hex[:12]
        clean_mime = mime_type.split(";", 1)[0].strip().lower() or "audio/mp4"
        ext = ext_for_mime(clean_mime, remote_url)
        safe_stem = sanitize_filename(title or track_id, track_id)
        return Track(
            id=track_id,
            title=title.strip() or "Track",
            artist=artist.strip(),
            filename=f"{safe_stem}{ext}",
            stored_file="",
            stream_token=secrets.token_urlsafe(16),
            mime_type=PASS_THROUGH_EXTS.get(ext, clean_mime),
            size_bytes=0,
            expected_bytes=0,
            duration_ms=max(0, duration_ms),
            status="ready",
            codec="mp3" if ext == ".mp3" else "aac",
            source=source,
            mode="direct",
            remote_url=remote_url,
            stream_done=True,
        )

    def new_progressive_track(
        self,
        *,
        original_filename: str,
        mime_type: str,
        total_bytes: int = 0,
        title: str = "",
        artist: str = "",
        duration_ms: int = 0,
        source: str = "bitchord",
    ) -> Track:
        ext = ext_for_mime(mime_type, original_filename)
        if ext not in PASS_THROUGH_EXTS:
            raise ValueError(f"Progressive streaming requires MP3/M4A/AAC, got {ext}")
        track_id = uuid.uuid4().hex[:12]
        safe_stem = sanitize_filename(original_filename or title, track_id)
        stored = f"{track_id}{ext}"
        (self.cache_dir / stored).write_bytes(b"")
        return Track(
            id=track_id,
            title=title.strip() or title_from_filename(original_filename),
            artist=artist.strip(),
            filename=f"{safe_stem}{ext}",
            stored_file=stored,
            stream_token=secrets.token_urlsafe(16),
            mime_type=PASS_THROUGH_EXTS[ext],
            size_bytes=max(0, total_bytes),
            expected_bytes=max(0, total_bytes),
            bytes_written=0,
            duration_ms=max(0, duration_ms),
            status="streaming",
            codec="mp3" if ext == ".mp3" else "aac",
            source=source,
            mode="progressive",
            stream_done=False,
        )

    def write_chunk(self, track: Track, offset: int, data: bytes) -> bool:
        """Write chunk at byte offset. Returns True if track transitioned to 'ready'."""
        if track.mode != "progressive" or not track.stored_file:
            raise ValueError("Track is not a progressive upload")
        if offset < 0:
            raise ValueError("Negative offset")
        path = self.file_path(track)
        mode = "r+b" if path.exists() else "wb"
        with path.open(mode) as fh:
            fh.seek(offset)
            fh.write(data)
        end_pos = offset + len(data)
        if end_pos > track.bytes_written:
            track.bytes_written = end_pos
        track.last_used_at = time.time()
        became_ready = False
        if track.status != "ready" and track.bytes_written >= PROGRESSIVE_READY_BYTES:
            track.status = "ready"
            became_ready = True
        return became_ready

    def finish_progressive(self, track: Track) -> None:
        if track.mode != "progressive" or not track.stored_file:
            return
        path = self.file_path(track)
        actual = path.stat().st_size if path.is_file() else track.bytes_written
        track.size_bytes = actual
        track.expected_bytes = actual
        track.bytes_written = actual
        track.stream_done = True
        track.status = "ready"
        track.last_used_at = time.time()

    def cache_usage_bytes(self) -> int:
        total = 0
        for child in self.cache_dir.iterdir():
            if child.is_file():
                try:
                    total += child.stat().st_size
                except OSError:
                    pass
        return total

    def delete_track_file(self, track: Track) -> None:
        if not track.stored_file:
            return
        path = self.file_path(track)
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass

    def schedule_ingest(
        self,
        track: Track,
        src_path: Path,
        on_update: Callable[[], Awaitable[None]],
    ) -> None:
        task = asyncio.create_task(self._ingest_file(track, src_path, on_update))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def probe(self, path: Path) -> tuple[str, int]:
        if shutil.which("ffprobe") is None:
            return "", 0
        proc = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name:format=duration",
            "-of",
            "json",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode != 0 or not stdout:
            return "", 0
        try:
            info = json.loads(stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return "", 0
        streams = info.get("streams") or []
        codec = str(streams[0].get("codec_name", "")).lower() if streams else ""
        dur_raw = (info.get("format") or {}).get("duration")
        duration_ms = 0
        if dur_raw not in (None, "", "N/A"):
            try:
                duration_ms = max(0, int(round(float(dur_raw) * 1000)))
            except ValueError:
                duration_ms = 0
        return codec, duration_ms

    async def _ingest_file(
        self,
        track: Track,
        src_path: Path,
        on_update: Callable[[], Awaitable[None]],
    ) -> None:
        ext = src_path.suffix.lower()
        try:
            codec, duration_ms = await self.probe(src_path)
            track.codec = codec
            track.duration_ms = duration_ms

            can_passthrough = ext in PASS_THROUGH_EXTS and (
                not codec or codec in PASS_THROUGH_CODECS
            )
            if can_passthrough:
                dst_name = f"{track.id}{ext}"
                dst_path = self.cache_dir / dst_name
                shutil.move(str(src_path), str(dst_path))
                track.stored_file = dst_name
                track.filename = f"{sanitize_filename(track.filename, track.id)}{ext}"
                track.mime_type = PASS_THROUGH_EXTS[ext]
                track.size_bytes = dst_path.stat().st_size
                track.expected_bytes = track.size_bytes
                track.stream_done = True
                track.status = "ready"
                track.last_used_at = time.time()
                await on_update()
                return

            if shutil.which("ffmpeg") is None:
                raise RuntimeError(
                    f"Cannot transcode '{ext}' (codec={codec or 'unknown'}): ffmpeg not installed"
                )

            track.status = "transcoding"
            await on_update()

            dst_name = f"{track.id}.mp3"
            dst_path = self.cache_dir / dst_name
            partial_path = self.tmp_dir / f"{track.id}.out.mp3"

            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(src_path),
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                self.transcode_bitrate,
                "-compression_level",
                "7",
                "-ar",
                str(self.transcode_sample_rate),
                "-ac",
                "2",
                str(partial_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0 or not partial_path.is_file():
                err = stderr.decode("utf-8", errors="replace").strip() or "ffmpeg failed"
                raise RuntimeError(err[:300])

            os.replace(partial_path, dst_path)
            track.stored_file = dst_name
            track.filename = f"{sanitize_filename(track.filename, track.id)}.mp3"
            track.mime_type = "audio/mpeg"
            track.codec = "mp3"
            track.duration_ms = duration_ms
            track.size_bytes = dst_path.stat().st_size
            track.expected_bytes = track.size_bytes
            track.stream_done = True
            track.status = "ready"
            track.last_used_at = time.time()
            await on_update()
        except Exception as exc:
            track.status = "error"
            track.error = str(exc)[:300]
            await on_update()
        finally:
            try:
                if src_path.is_file():
                    src_path.unlink()
            except OSError:
                pass
            partial = self.tmp_dir / f"{track.id}.out.mp3"
            try:
                if partial.is_file():
                    partial.unlink()
            except OSError:
                pass

    def evict_lru(
        self,
        tracks: dict[str, Track],
        protected_ids: set[str],
    ) -> list[str]:
        """Evict oldest unprotected disk-backed ready tracks until cache fits cache_max_bytes."""
        total = self.cache_usage_bytes()
        if total <= self.cache_max_bytes:
            return []

        candidates = [
            t
            for t in tracks.values()
            if t.mode not in ("proxy", "direct")
            and t.status == "ready"
            and t.stream_done
            and t.id not in protected_ids
            and t.stored_file
        ]
        candidates.sort(key=lambda t: t.last_used_at)

        removed: list[str] = []
        for track in candidates:
            if total <= self.cache_max_bytes:
                break
            path = self.file_path(track)
            sz = 0
            try:
                if path.is_file():
                    sz = path.stat().st_size
                    path.unlink()
            except OSError:
                continue
            total = max(0, total - sz)
            removed.append(track.id)
        return removed
