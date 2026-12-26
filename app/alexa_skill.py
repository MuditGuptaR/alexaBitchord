"""Alexa AudioPlayer request router and directive builders."""

from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.parse import urlparse

from .media_store import Track
from .state import PlayerState


def build_stream_url(public_base_url: str, host_header: str, track: Track) -> str:
    if track.mode == "direct" and track.remote_url:
        return track.remote_url
    base = public_base_url or f"https://{host_header}"
    return f"{base}/stream/{track.stream_token}/{track.filename}"


def _safe_log_url(track: Track, url: str) -> str:
    if track.mode == "direct":
        host = urlparse(url).hostname or "unknown"
        return f"direct://{host}/{track.filename}"
    return url


def build_play_directive(
    *,
    url: str,
    alexa_token: str,
    offset_ms: int = 0,
    play_behavior: str = "REPLACE_ALL",
    expected_previous_token: str | None = None,
    title: str = "",
    artist: str = "",
) -> dict[str, Any]:
    stream: dict[str, Any] = {
        "url": url,
        "token": alexa_token,
        "offsetInMilliseconds": max(0, int(offset_ms)),
    }
    if play_behavior == "ENQUEUE" and expected_previous_token:
        stream["expectedPreviousToken"] = expected_previous_token

    audio_item: dict[str, Any] = {"stream": stream}
    if title or artist:
        audio_item["metadata"] = {
            "title": title or "BitChord Track",
            "subtitle": artist or "alexaBitchord Relay",
        }

    return {
        "type": "AudioPlayer.Play",
        "playBehavior": play_behavior,
        "audioItem": audio_item,
    }


def play_response(directive: dict[str, Any], speech: str | None = None) -> dict[str, Any]:
    resp: dict[str, Any] = {"directives": [directive], "shouldEndSession": True}
    if speech:
        resp["outputSpeech"] = {"type": "PlainText", "text": speech}
    return {"version": "1.0", "response": resp}


def stop_response(*, clear_queue: bool = False) -> dict[str, Any]:
    directives = [{"type": "AudioPlayer.Stop"}]
    if clear_queue:
        directives.append({"type": "AudioPlayer.ClearQueue", "clearBehavior": "CLEAR_ALL"})
    return {
        "version": "1.0",
        "response": {
            "directives": directives,
            "shouldEndSession": True,
        },
    }


def speech_response(text: str, *, end_session: bool = False) -> dict[str, Any]:
    return {
        "version": "1.0",
        "response": {
            "outputSpeech": {"type": "PlainText", "text": text},
            "shouldEndSession": end_session,
        },
    }


def empty_response() -> dict[str, Any]:
    return {"version": "1.0", "response": {}}


def _current_offset_ms(audio_ctx: dict[str, Any], state: PlayerState) -> int:
    raw = audio_ctx.get("offsetInMilliseconds")
    if raw is not None:
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            pass
    return state.effective_offset_ms()


def _slot_int(req: dict[str, Any], name: str, default: int = 15, min_val: int = 1, max_val: int = 600) -> int:
    slots = (req.get("intent") or {}).get("slots") or {}
    raw = (slots.get(name) or {}).get("value")
    if raw is None or raw == "":
        return default
    try:
        return max(min_val, min(max_val, int(float(raw))))
    except (TypeError, ValueError):
        return default


def _format_duration(ms: int) -> str:
    total_sec = max(0, int(ms // 1000))
    mins, secs = divmod(total_sec, 60)
    parts: list[str] = []
    if mins:
        parts.append(f"{mins} minute" if mins == 1 else f"{mins} minutes")
    if secs or not parts:
        parts.append(f"{secs} second" if secs == 1 else f"{secs} seconds")
    return " and ".join(parts)


def _describe_track(track: Track) -> str:
    if track.artist:
        return f"{track.title} by {track.artist}"
    return track.title


def _play_current(state: PlayerState, public_base_url: str, host_header: str) -> dict[str, Any]:
    track = state.current_track()
    if track is None or track.status != "ready":
        # Pick first ready track if current isn't ready
        nxt = state.pick_next_index(auto=False)
        if nxt is None:
            return speech_response("No tracks are queued yet. Upload a track in the player.", end_session=True)
        state.current_index = nxt
        track = state.current_track()
        assert track is not None

    offset = state.pending_offset_ms if state.pending_offset_ms is not None else state.offset_ms
    if track.duration_ms > 0 and offset >= track.duration_ms:
        offset = 0

    alexa_token = f"bt-{track.id}-{uuid.uuid4().hex[:8]}"
    state.register_alexa_token(alexa_token, track.id)
    url = build_stream_url(public_base_url, host_header, track)
    directive = build_play_directive(
        url=url,
        alexa_token=alexa_token,
        offset_ms=offset,
        play_behavior="REPLACE_ALL",
        title=track.title,
        artist=track.artist,
    )
    print(f"[alexa] -> REPLACE_ALL track={track.id} offset_ms={offset} url={_safe_log_url(track, url)}")
    # Silent start/skip per v1 design
    return play_response(directive, speech=None)


def handle_alexa_payload(
    payload: dict[str, Any],
    *,
    state: PlayerState,
    public_base_url: str,
    host_header: str,
) -> tuple[dict[str, Any], bool]:
    """Process a verified Alexa JSON payload. Returns (response_dict, should_broadcast)."""
    req = payload.get("request") or {}
    req_type = str(req.get("type", "Unknown"))
    device_id = (
        payload.get("context", {})
        .get("System", {})
        .get("device", {})
        .get("deviceId", "unknown")
    )
    audio_ctx = payload.get("context", {}).get("AudioPlayer") or {}
    print(f"[alexa] type={req_type} device={str(device_id)[-10:]}")

    if req_type == "LaunchRequest":
        if state.consume_stop_request():
            ctx_offset = audio_ctx.get("offsetInMilliseconds")
            state.mark_playback_stopped(
                int(ctx_offset) if ctx_offset is not None else None,
                from_echo=True,
            )
            print(f"[alexa] -> STOP (remote pause) offset_ms={state.offset_ms}")
            return stop_response(clear_queue=True), True
        return _play_current(state, public_base_url, host_header), True

    if req_type == "IntentRequest":
        intent = str((req.get("intent") or {}).get("name", ""))
        print(f"[alexa] intent={intent}")

        if intent in ("PlayTestIntent", "AMAZON.ResumeIntent"):
            # Resume uses saved offset_ms when pending_offset_ms isn't explicitly set
            return _play_current(state, public_base_url, host_header), True

        if intent in ("AMAZON.PauseIntent", "AMAZON.StopIntent", "AMAZON.CancelIntent"):
            ctx_offset = audio_ctx.get("offsetInMilliseconds")
            state.mark_playback_stopped(
                int(ctx_offset) if ctx_offset is not None else None,
                from_echo=True,
            )
            return stop_response(), True

        if intent == "AMAZON.NextIntent":
            nxt_idx = state.pick_next_index(auto=False)
            if nxt_idx is None:
                return speech_response("No next track in the queue.", end_session=True), False
            state.current_index = nxt_idx
            state.offset_ms = 0
            state.pending_offset_ms = 0
            state.save()
            return _play_current(state, public_base_url, host_header), True

        if intent == "AMAZON.PreviousIntent":
            if _current_offset_ms(audio_ctx, state) > 5000 and state.current_track() is not None:
                state.offset_ms = 0
                state.pending_offset_ms = 0
            else:
                prv_idx = state.pick_prev_index()
                if prv_idx is None:
                    return speech_response("No previous track in the queue.", end_session=True), False
                state.current_index = prv_idx
                state.offset_ms = 0
                state.pending_offset_ms = 0
            state.save()
            return _play_current(state, public_base_url, host_header), True

        if intent in ("AMAZON.StartOverIntent", "AMAZON.RepeatIntent"):
            if state.current_track() is None:
                return speech_response("Nothing is playing right now.", end_session=True), False
            state.offset_ms = 0
            state.pending_offset_ms = 0
            state.save()
            return _play_current(state, public_base_url, host_header), True

        if intent in ("RewindIntent", "FastForwardIntent"):
            track = state.current_track()
            if track is None or track.status != "ready":
                return speech_response("Nothing is playing right now.", end_session=True), False
            delta_s = _slot_int(req, "seconds", default=15)
            delta_ms = delta_s * 1000
            cur_ms = _current_offset_ms(audio_ctx, state)
            new_ms = max(0, cur_ms - delta_ms) if intent == "RewindIntent" else cur_ms + delta_ms
            if track.duration_ms > 0:
                new_ms = min(new_ms, max(0, track.duration_ms - 1000))
            state.offset_ms = new_ms
            state.pending_offset_ms = new_ms
            state.save()
            return _play_current(state, public_base_url, host_header), True

        if intent == "NowPlayingIntent":
            track = state.current_track()
            if track is None:
                return speech_response("Nothing is queued right now.", end_session=True), False
            return speech_response(f"This is {_describe_track(track)}.", end_session=True), False

        if intent == "UpNextIntent":
            nxt = state.peek_next_track()
            if nxt is None or (nxt == state.current_track() and state.repeat_mode != "one"):
                return speech_response("Nothing else is queued up next.", end_session=True), False
            return speech_response(f"Up next is {_describe_track(nxt)}.", end_session=True), False

        if intent == "TimeLeftIntent":
            track = state.current_track()
            if track is None:
                return speech_response("Nothing is playing right now.", end_session=True), False
            pos_ms = _current_offset_ms(audio_ctx, state)
            if track.duration_ms > 0:
                left_ms = max(0, track.duration_ms - pos_ms)
                return (
                    speech_response(
                        f"About {_format_duration(left_ms)} left in {track.title}.",
                        end_session=True,
                    ),
                    False,
                )
            return (
                speech_response(
                    f"You are {_format_duration(pos_ms)} into {track.title}.",
                    end_session=True,
                ),
                False,
            )

        if intent == "RepeatOneIntent":
            state.repeat_mode = "one"
            state.save()
            return speech_response("Repeating this song.", end_session=True), True

        if intent == "AMAZON.ShuffleOnIntent":
            state.shuffle = True
            state.save()
            return speech_response("Shuffle on.", end_session=True), True

        if intent == "AMAZON.ShuffleOffIntent":
            state.shuffle = False
            state.save()
            return speech_response("Shuffle off.", end_session=True), True

        if intent == "AMAZON.LoopOnIntent":
            state.repeat_mode = "all"
            state.save()
            return speech_response("Repeat on.", end_session=True), True

        if intent == "AMAZON.LoopOffIntent":
            state.repeat_mode = "off"
            state.save()
            return speech_response("Repeat off.", end_session=True), True

        if intent == "AMAZON.HelpIntent":
            return (
                speech_response(
                    "You can say what's playing, what's next, rewind 30 seconds, fast forward 30 seconds, "
                    "start over, time left, pause, next, previous, shuffle on, or repeat this song.",
                    end_session=False,
                ),
                False,
            )

        if intent == "AMAZON.FallbackIntent":
            return (
                speech_response(
                    "Sorry, I didn't catch that. Try saying what's playing, rewind 30 seconds, next, or pause.",
                    end_session=True,
                ),
                False,
            )

        return speech_response(
            "Say what's playing, rewind, fast forward, pause, next, previous, or shuffle.",
            end_session=True,
        ), False

    if req_type == "AudioPlayer.PlaybackStarted":
        token = str(req.get("token", ""))
        offset = int(req.get("offsetInMilliseconds", 0))
        print(f"[alexa] PlaybackStarted offset_ms={offset}")
        state.mark_playback_started(token, offset)
        return empty_response(), True

    if req_type == "AudioPlayer.PlaybackNearlyFinished":
        prev_token = str(req.get("token", ""))
        nxt = state.peek_next_track()
        if nxt is None or nxt.status != "ready":
            return empty_response(), False
        alexa_token = f"bt-{nxt.id}-{uuid.uuid4().hex[:8]}"
        state.register_alexa_token(alexa_token, nxt.id)
        url = build_stream_url(public_base_url, host_header, nxt)
        directive = build_play_directive(
            url=url,
            alexa_token=alexa_token,
            offset_ms=0,
            play_behavior="ENQUEUE",
            expected_previous_token=prev_token,
            title=nxt.title,
            artist=nxt.artist,
        )
        print(f"[alexa] -> ENQUEUE next={nxt.id} url={_safe_log_url(nxt, url)}")
        return play_response(directive, speech=None), False

    if req_type == "AudioPlayer.PlaybackStopped":
        token = str(req.get("token", ""))
        offset = req.get("offsetInMilliseconds")
        print(f"[alexa] PlaybackStopped offset_ms={offset}")
        changed = state.mark_playback_stopped(
            int(offset) if offset is not None else None,
            alexa_token=token,
            from_echo=True,
        )
        return empty_response(), changed

    if req_type == "AudioPlayer.PlaybackFinished":
        token = str(req.get("token", ""))
        print("[alexa] PlaybackFinished")
        changed = state.mark_playback_finished(alexa_token=token)
        return empty_response(), changed

    if req_type == "AudioPlayer.PlaybackFailed":
        err = req.get("error") or {}
        token = str(req.get("token", ""))
        print(f"[alexa] PLAYBACK FAILED: {json.dumps(err)}")
        state.mark_playback_failed(err, alexa_token=token)
        return empty_response(), True

    if req_type == "System.ExceptionEncountered":
        print(f"[alexa] SYSTEM EXCEPTION: {json.dumps(req.get('error', {}))}")
        return empty_response(), False

    if req_type == "SessionEndedRequest":
        reason = req.get("reason", "unknown")
        err = req.get("error")
        extra = f" error={json.dumps(err)}" if err else ""
        print(f"[alexa] session ended reason={reason}{extra}")
        return empty_response(), False

    return empty_response(), False
