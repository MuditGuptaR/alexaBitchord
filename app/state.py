"""VPS source-of-truth player state, queue management, and WebSocket fan-out."""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from typing import Any

from .media_store import MediaStore, Track


class PlayerState:
    def __init__(self, *, state_file, media_store: MediaStore, default_device_name: str = "") -> None:
        self.state_file = state_file
        self.media_store = media_store
        self.default_device_name = default_device_name

        self.tracks: dict[str, Track] = {}
        self.queue: list[str] = []
        self.current_index: int = -1
        self.is_playing: bool = False
        self.offset_ms: int = 0
        self.started_at: float | None = None
        self.repeat_mode: str = "off"  # off | all | one
        self.shuffle: bool = False
        self.volume: int = 50
        self.target_device_id: str = ""
        self.target_device_name: str = default_device_name
        self.last_error: str = ""
        self.last_event: str = ""
        self.pending_offset_ms: int | None = None
        self.active_stream_token: str = ""
        self.active_alexa_token: str = ""
        self.token_to_track: dict[str, str] = {}
        self.control_gen: int = 0
        self.playback_started_seq: int = 0
        self.playback_stopped_seq: int = 0
        self.stop_requested_until: float = 0.0

        self._ws_clients: set[Any] = set()
        self._lock = asyncio.Lock()
        self._load()

    def _load(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for item in raw.get("tracks", []):
            try:
                t = Track.from_persist(item)
            except (KeyError, TypeError, ValueError):
                continue
            if t.status != "ready":
                continue
            if t.mode not in ("proxy", "direct") and (not t.stored_file or not self.media_store.file_path(t).is_file()):
                continue
            # Proxy/direct URLs are short-lived; skip restoring stale remote URLs on restart
            if t.mode in ("proxy", "direct"):
                continue
            self.tracks[t.id] = t
        self.queue = [tid for tid in raw.get("queue", []) if tid in self.tracks]
        idx = int(raw.get("current_index", -1))
        self.current_index = idx if 0 <= idx < len(self.queue) else (0 if self.queue else -1)
        self.offset_ms = max(0, int(raw.get("offset_ms", 0)))
        rep = str(raw.get("repeat_mode", "off"))
        self.repeat_mode = rep if rep in ("off", "all", "one") else "off"
        self.shuffle = bool(raw.get("shuffle", False))
        self.volume = max(0, min(100, int(raw.get("volume", 50))))
        self.target_device_id = str(raw.get("target_device_id", ""))
        self.target_device_name = str(raw.get("target_device_name", self.default_device_name))
        self.is_playing = False
        self.started_at = None

    def save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "tracks": [t.to_persist() for t in self.tracks.values() if t.status == "ready"],
            "queue": self.queue,
            "current_index": self.current_index,
            "offset_ms": self.effective_offset_ms(),
            "repeat_mode": self.repeat_mode,
            "shuffle": self.shuffle,
            "volume": self.volume,
            "target_device_id": self.target_device_id,
            "target_device_name": self.target_device_name,
        }
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def current_track(self) -> Track | None:
        if 0 <= self.current_index < len(self.queue):
            return self.tracks.get(self.queue[self.current_index])
        return None

    def effective_offset_ms(self) -> int:
        if self.is_playing and self.started_at is not None:
            elapsed = max(0, int((time.time() - self.started_at) * 1000))
            pos = self.offset_ms + elapsed
            cur = self.current_track()
            if cur and cur.duration_ms > 0:
                return min(pos, cur.duration_ms)
            return pos
        return self.offset_ms

    def get_track_by_stream_token(self, token: str) -> Track | None:
        for t in self.tracks.values():
            if t.status == "ready" and t.stream_token == token:
                t.last_used_at = time.time()
                return t
        return None

    def add_track(self, track: Track, *, enqueue: bool = True) -> None:
        self.tracks[track.id] = track
        if enqueue and track.id not in self.queue:
            self.queue.append(track.id)
            if self.current_index == -1:
                self.current_index = 0
        self.save()

    def remove_track(self, track_id: str) -> bool:
        track = self.tracks.pop(track_id, None)
        if track is None:
            return False
        self.media_store.delete_track_file(track)
        if track_id in self.queue:
            old_idx = self.queue.index(track_id)
            self.queue.remove(track_id)
            if not self.queue:
                self.current_index = -1
                self.is_playing = False
                self.started_at = None
                self.offset_ms = 0
            elif old_idx < self.current_index:
                self.current_index -= 1
            elif old_idx == self.current_index:
                self.current_index = min(self.current_index, len(self.queue) - 1)
                self.offset_ms = 0
                self.is_playing = False
                self.started_at = None
        self.save()
        return True

    def move_queue_item(self, from_index: int, to_index: int) -> bool:
        if not (0 <= from_index < len(self.queue) and 0 <= to_index < len(self.queue)):
            return False
        if from_index == to_index:
            return True
        current_id = self.queue[self.current_index] if 0 <= self.current_index < len(self.queue) else None
        item = self.queue.pop(from_index)
        self.queue.insert(to_index, item)
        if current_id is not None:
            self.current_index = self.queue.index(current_id)
        self.save()
        return True

    def _ready_indices(self) -> list[int]:
        return [
            idx
            for idx, tid in enumerate(self.queue)
            if (t := self.tracks.get(tid)) is not None and t.status == "ready"
        ]

    def pick_next_index(self, *, auto: bool = False) -> int | None:
        ready = self._ready_indices()
        if not ready:
            return None
        if auto and self.repeat_mode == "one" and self.current_index in ready:
            return self.current_index
        if self.shuffle and len(ready) > 1:
            choices = [i for i in ready if i != self.current_index]
            return random.choice(choices) if choices else ready[0]
        for i in ready:
            if i > self.current_index:
                return i
        if self.repeat_mode == "all" or not auto:
            return ready[0]
        return None

    def pick_prev_index(self) -> int | None:
        ready = self._ready_indices()
        if not ready:
            return None
        for i in reversed(ready):
            if i < self.current_index:
                return i
        if self.repeat_mode == "all":
            return ready[-1]
        return ready[0]

    def peek_next_track(self) -> Track | None:
        idx = self.pick_next_index(auto=True)
        if idx is None:
            return None
        return self.tracks.get(self.queue[idx])

    def protected_track_ids(self) -> set[str]:
        protected: set[str] = set()
        cur = self.current_track()
        if cur:
            protected.add(cur.id)
        nxt = self.peek_next_track()
        if nxt:
            protected.add(nxt.id)
        for t in self.tracks.values():
            if t.status in ("uploading", "streaming", "transcoding") or not t.stream_done:
                protected.add(t.id)
        return protected

    def enforce_cache_limit(self) -> list[str]:
        evicted = self.media_store.evict_lru(self.tracks, self.protected_track_ids())
        for tid in evicted:
            self.tracks.pop(tid, None)
            if tid in self.queue:
                old_idx = self.queue.index(tid)
                self.queue.remove(tid)
                if old_idx < self.current_index:
                    self.current_index -= 1
                elif old_idx == self.current_index:
                    self.current_index = min(self.current_index, len(self.queue) - 1)
        if evicted:
            self.save()
        return evicted

    def register_alexa_token(self, alexa_token: str, track_id: str) -> None:
        self.token_to_track[alexa_token] = track_id
        # Keep lookup map bounded
        if len(self.token_to_track) > 64:
            oldest = next(iter(self.token_to_track))
            self.token_to_track.pop(oldest, None)

    def select_track_by_alexa_token(self, alexa_token: str) -> Track | None:
        tid = self.token_to_track.get(alexa_token)
        if not tid:
            return None
        if tid in self.queue:
            self.current_index = self.queue.index(tid)
        return self.tracks.get(tid)

    def request_remote_stop(self, window_seconds: float = 15.0) -> None:
        self.stop_requested_until = time.time() + window_seconds

    def clear_remote_stop(self) -> None:
        self.stop_requested_until = 0.0

    def consume_stop_request(self) -> bool:
        if self.stop_requested_until > time.time():
            self.stop_requested_until = 0.0
            return True
        self.stop_requested_until = 0.0
        return False

    def mark_playback_started(self, alexa_token: str, offset_ms: int) -> None:
        track = self.select_track_by_alexa_token(alexa_token)
        if track:
            track.last_used_at = time.time()
            self.active_stream_token = track.stream_token
        self.active_alexa_token = alexa_token
        self.is_playing = True
        self.offset_ms = max(0, int(offset_ms))
        self.started_at = time.time()
        self.pending_offset_ms = None
        self.last_error = ""
        self.last_event = "PlaybackStarted"
        self.playback_started_seq += 1
        self.stop_requested_until = 0.0
        self.save()

    def mark_playback_stopped(
        self,
        offset_ms: int | None = None,
        *,
        alexa_token: str = "",
        from_echo: bool = False,
    ) -> bool:
        if alexa_token:
            event_tid = self.token_to_track.get(alexa_token)
            cur = self.current_track()
            if event_tid and cur and event_tid != cur.id:
                return False
        if offset_ms is not None:
            self.offset_ms = max(0, int(offset_ms))
        else:
            self.offset_ms = self.effective_offset_ms()
        self.is_playing = False
        self.started_at = None
        self.last_event = "PlaybackStopped"
        if from_echo:
            self.playback_stopped_seq += 1
        self.save()
        return True

    def mark_playback_finished(self, *, alexa_token: str = "") -> bool:
        if alexa_token:
            event_tid = self.token_to_track.get(alexa_token)
            cur = self.current_track()
            if event_tid and cur and event_tid != cur.id:
                return False
        self.is_playing = False
        self.started_at = None
        self.offset_ms = 0
        self.last_event = "PlaybackFinished"
        self.save()
        return True

    def mark_playback_failed(self, err: dict[str, Any], *, alexa_token: str = "") -> None:
        if alexa_token:
            self.select_track_by_alexa_token(alexa_token)
        self.is_playing = False
        self.started_at = None
        self.last_error = json.dumps(err)
        self.last_event = "PlaybackFailed"
        self.save()

    def prepare_play_track(self, track_id: str, offset_ms: int = 0) -> Track:
        track = self.tracks.get(track_id)
        if track is None:
            raise KeyError("track not found")
        if track.status != "ready":
            raise ValueError(f"track is not ready (status={track.status})")
        if track_id not in self.queue:
            self.queue.append(track_id)
        self.current_index = self.queue.index(track_id)
        self.offset_ms = max(0, int(offset_ms))
        self.pending_offset_ms = self.offset_ms
        self.is_playing = True
        self.started_at = time.time()
        track.last_used_at = time.time()
        self.last_error = ""
        self.control_gen += 1
        self.stop_requested_until = 0.0
        self.save()
        return track

    def snapshot(self, *, alexa_status: dict[str, Any] | None = None) -> dict[str, Any]:
        cur = self.current_track()
        payload: dict[str, Any] = {
            "type": "state",
            "server_ts": time.time(),
            "current_track_id": cur.id if cur else None,
            "current_index": self.current_index,
            "is_playing": self.is_playing,
            "offset_ms": self.effective_offset_ms(),
            "started_at": self.started_at,
            "repeat_mode": self.repeat_mode,
            "shuffle": self.shuffle,
            "volume": self.volume,
            "target_device_id": self.target_device_id,
            "target_device_name": self.target_device_name,
            "last_error": self.last_error,
            "last_event": self.last_event,
            "cache_used_bytes": self.media_store.cache_usage_bytes(),
            "cache_max_bytes": self.media_store.cache_max_bytes,
            "queue": [
                self.tracks[tid].public_dict()
                for tid in self.queue
                if tid in self.tracks
            ],
        }
        if alexa_status is not None:
            payload["alexa"] = alexa_status
        return payload

    def add_ws(self, ws: Any) -> None:
        self._ws_clients.add(ws)

    def remove_ws(self, ws: Any) -> None:
        self._ws_clients.discard(ws)

    async def broadcast(self, *, alexa_status: dict[str, Any] | None = None) -> None:
        if not self._ws_clients:
            return
        msg = json.dumps(self.snapshot(alexa_status=alexa_status))
        dead: list[Any] = []
        for ws in list(self._ws_clients):
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._ws_clients.discard(ws)
