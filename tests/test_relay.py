"""Unit tests for alexaBitchord v1 relay core modules (stdlib-only)."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.alexa_bridge import diagnose_cookie_keys, parse_imported_auth
from app.alexa_skill import handle_alexa_payload
from app.media_store import (
    PROGRESSIVE_READY_BYTES,
    MediaStore,
    Track,
    parse_byte_range,
    parse_content_range_total,
)
from app.state import PlayerState
from datetime import datetime, timedelta, timezone
from app.verifier import (
    AlexaRequestVerifier,
    AlexaVerificationError,
    validate_cert_chain_url,
    verify_timestamp,
)


def _make_ready_track(store: MediaStore, track_id: str, size: int, last_used: float) -> Track:
    fname = f"{track_id}.mp3"
    path = store.cache_dir / fname
    path.write_bytes(b"\x00" * size)
    return Track(
        id=track_id,
        title=f"Track {track_id}",
        artist="Artist",
        filename=fname,
        stored_file=fname,
        stream_token=f"st-{track_id}",
        mime_type="audio/mpeg",
        size_bytes=size,
        duration_ms=180_000,
        status="ready",
        codec="mp3",
        last_used_at=last_used,
    )


class TestRangeAndAuthParsing(unittest.TestCase):
    def test_parse_byte_range(self) -> None:
        self.assertEqual(parse_byte_range("bytes=0-99", 1000), (0, 99))
        self.assertEqual(parse_byte_range("bytes=900-", 1000), (900, 999))
        self.assertEqual(parse_byte_range("bytes=-100", 1000), (900, 999))
        self.assertEqual(parse_byte_range("bytes=0-5000", 1000), (0, 999))
        self.assertIsNone(parse_byte_range("bytes=1000-", 1000))
        self.assertIsNone(parse_byte_range("bytes=50-10", 1000))
        self.assertIsNone(parse_byte_range("bytes=-", 1000))
        self.assertEqual(parse_content_range_total("bytes 0-65535/2841234"), 2841234)
        self.assertEqual(parse_content_range_total("bytes */123"), 0)
        self.assertEqual(parse_content_range_total(None), 0)

    def test_public_url_ssrf_guard(self) -> None:
        from app.media_store import is_public_http_url

        self.assertTrue(is_public_http_url("https://rr1---sn.googlevideo.com/videoplayback"))
        for bad in (
            "file:///etc/passwd",
            "http://127.0.0.1:8080/health",
            "http://localhost/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/audio.mp3",
            "http://192.168.1.1/x.mp3",
        ):
            self.assertFalse(is_public_http_url(bad), bad)

    def test_parse_imported_auth_formats(self) -> None:
        self.assertEqual(
            parse_imported_auth('{"session-id": "s1", "ubid-acbin": "u1"}'),
            {"cookies": {"session-id": "s1", "ubid-acbin": "u1"}},
        )
        self.assertEqual(
            parse_imported_auth('[{"name": "at-acbin", "value": "tok"}]'),
            {"cookies": {"at-acbin": "tok"}},
        )
        self.assertEqual(
            parse_imported_auth("session-id=abc; csrf=xyz"),
            {"cookies": {"session-id": "abc", "csrf": "xyz"}},
        )
        rt = parse_imported_auth('{"domain": "amazon.in", "refresh_token": "r1"}')
        self.assertEqual(rt["refresh_token"], "r1")
        with self.assertRaises(ValueError):
            parse_imported_auth("   ")

    def test_cookie_filtering_and_diagnostics(self) -> None:
        parsed = parse_imported_auth(
            '[{"name": "session-id", "value": "s1", "domain": ".amazon.in"}, '
            '{"name": "unrelated", "value": "u1", "domain": ".google.com"}]'
        )
        self.assertEqual(parsed, {"cookies": {"session-id": "s1"}})
        diag = diagnose_cookie_keys({"at-main": "secret", "session-id": "s"}, "amazon.in")
        self.assertIn("at-main", diag)
        self.assertNotIn("secret", diag)
        self.assertIn("amazon.com cookie", diag)


class TestVerifier(unittest.TestCase):
    def test_skill_id_pinning(self) -> None:
        v = AlexaRequestVerifier(verify_signature=False, expected_skill_id="amzn1.ask.skill.expected")
        good = json.dumps(
            {
                "version": "1.0",
                "context": {"System": {"application": {"applicationId": "amzn1.ask.skill.expected"}}},
                "request": {"type": "LaunchRequest"},
            }
        ).encode("utf-8")
        bad = json.dumps(
            {
                "version": "1.0",
                "context": {"System": {"application": {"applicationId": "amzn1.ask.skill.other"}}},
                "request": {"type": "LaunchRequest"},
            }
        ).encode("utf-8")
        self.assertEqual(v.verify_and_parse({}, good)["request"]["type"], "LaunchRequest")
        with self.assertRaises(AlexaVerificationError):
            v.verify_and_parse({}, bad)
        with self.assertRaises(AlexaVerificationError):
            v.verify_and_parse({}, b"not-json")

    def test_cert_url_and_timestamp_validation(self) -> None:
        validate_cert_chain_url("https://s3.amazonaws.com/echo.api/echo-api-cert-15-ats.pem")
        validate_cert_chain_url("https://s3.amazonaws.com:443/echo.api/echo-api-cert.pem")
        for bad_url in (
            "http://s3.amazonaws.com/echo.api/cert.pem",
            "https://evil.example.com/echo.api/cert.pem",
            "https://s3.amazonaws.com:8443/echo.api/cert.pem",
            "https://s3.amazonaws.com/echo.api/../other/cert.pem",
            "https://s3.amazonaws.com/other/cert.pem",
        ):
            with self.assertRaises(AlexaVerificationError):
                validate_cert_chain_url(bad_url)

        now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
        ok_ts = (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
        old_ts = (now - timedelta(seconds=200)).isoformat().replace("+00:00", "Z")
        verify_timestamp({"request": {"timestamp": ok_ts}}, now=now)
        with self.assertRaises(AlexaVerificationError):
            verify_timestamp({"request": {"timestamp": old_ts}}, now=now)


class TestStateAndAlexaRouting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.store = MediaStore(
            cache_dir=root / "cache",
            tmp_dir=root / "tmp",
            cache_max_bytes=250,
        )
        self.state = PlayerState(
            state_file=root / "state.json",
            media_store=self.store,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_lru_eviction_protects_current_and_next(self) -> None:
        now = time.time()
        t1 = _make_ready_track(self.store, "t1", 100, now - 40)  # current (protected)
        t2 = _make_ready_track(self.store, "t2", 100, now - 30)  # next (protected)
        t3 = _make_ready_track(self.store, "t3", 100, now - 20)  # oldest unprotected -> evict
        t4 = _make_ready_track(self.store, "t4", 100, now - 10)  # newer unprotected
        for t in (t1, t2, t3, t4):
            self.state.add_track(t)
        self.state.current_index = 0
        evicted = self.state.enforce_cache_limit()
        self.assertIn("t3", evicted)
        self.assertIn("t1", self.state.tracks)
        self.assertIn("t2", self.state.tracks)
        self.assertTrue(self.store.cache_usage_bytes() <= 300)

    def test_proxy_and_progressive_tracks(self) -> None:
        proxy = self.store.new_proxy_track(
            remote_url="https://example.com/song.m4a",
            remote_headers={"User-Agent": "SecretUA"},
            mime_type="audio/mp4",
            total_bytes=2_000_000,
            title="Proxy Song",
        )
        pub = proxy.public_dict()
        self.assertNotIn("remote_url", pub)
        self.assertNotIn("remote_headers", pub)
        self.assertNotIn("stream_token", pub)
        self.assertEqual(pub["mode"], "proxy")
        self.assertEqual(pub["status"], "ready")
        self.state.add_track(proxy)
        self.assertNotIn(proxy.id, self.state.enforce_cache_limit())

        prog = self.store.new_progressive_track(
            original_filename="fast.m4a",
            mime_type="audio/mp4",
            total_bytes=PROGRESSIVE_READY_BYTES + 1000,
            title="Fast Song",
        )
        self.assertEqual(prog.status, "streaming")
        self.assertFalse(self.store.write_chunk(prog, 0, b"a" * 1024))
        self.assertEqual(prog.status, "streaming")
        self.assertTrue(self.store.write_chunk(prog, 1024, b"b" * PROGRESSIVE_READY_BYTES))
        self.assertEqual(prog.status, "ready")
        self.assertFalse(prog.stream_done)
        self.store.finish_progressive(prog)
        self.assertTrue(prog.stream_done)
        self.assertEqual(prog.size_bytes, 1024 + PROGRESSIVE_READY_BYTES)

    def test_queue_move_preserves_current_track(self) -> None:
        for tid in ("a", "b", "c"):
            self.state.add_track(_make_ready_track(self.store, tid, 10, time.time()))
        self.state.current_index = 1  # "b"
        self.assertTrue(self.state.move_queue_item(0, 2))
        self.assertEqual(self.state.queue, ["b", "c", "a"])
        self.assertEqual(self.state.current_track().id, "b")

    def test_alexa_launch_enqueue_pause_next_and_stale_stop(self) -> None:
        t1 = _make_ready_track(self.store, "t1", 64, time.time())
        t2 = _make_ready_track(self.store, "t2", 64, time.time())
        self.state.add_track(t1)
        self.state.add_track(t2)

        # Silent LaunchRequest -> REPLACE_ALL
        resp, bcast = handle_alexa_payload(
            {"request": {"type": "LaunchRequest"}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertTrue(bcast)
        self.assertNotIn("outputSpeech", resp["response"])
        d1 = resp["response"]["directives"][0]
        self.assertEqual(d1["playBehavior"], "REPLACE_ALL")
        tok1 = d1["audioItem"]["stream"]["token"]
        self.assertIn("/stream/st-t1/t1.mp3", d1["audioItem"]["stream"]["url"])

        # PlaybackStarted sets active track
        handle_alexa_payload(
            {"request": {"type": "AudioPlayer.PlaybackStarted", "token": tok1, "offsetInMilliseconds": 500}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertTrue(self.state.is_playing)
        self.assertEqual(self.state.current_track().id, "t1")

        # PlaybackNearlyFinished -> ENQUEUE t2
        resp, _ = handle_alexa_payload(
            {"request": {"type": "AudioPlayer.PlaybackNearlyFinished", "token": tok1}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        d2 = resp["response"]["directives"][0]
        self.assertEqual(d2["playBehavior"], "ENQUEUE")
        self.assertEqual(d2["audioItem"]["stream"]["expectedPreviousToken"], tok1)
        tok2 = d2["audioItem"]["stream"]["token"]
        self.assertIn("/stream/st-t2/t2.mp3", d2["audioItem"]["stream"]["url"])

        # Switch to t2, then stale PlaybackStopped from t1 must be ignored
        handle_alexa_payload(
            {"request": {"type": "AudioPlayer.PlaybackStarted", "token": tok2, "offsetInMilliseconds": 0}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        resp, changed = handle_alexa_payload(
            {"request": {"type": "AudioPlayer.PlaybackStopped", "token": tok1, "offsetInMilliseconds": 99999}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertFalse(changed)
        self.assertTrue(self.state.is_playing)
        self.assertEqual(self.state.current_track().id, "t2")

        # PauseIntent records exact Echo context offset
        resp, changed = handle_alexa_payload(
            {
                "request": {"type": "IntentRequest", "intent": {"name": "AMAZON.PauseIntent"}},
                "context": {"AudioPlayer": {"offsetInMilliseconds": 42100}},
            },
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertTrue(changed)
        self.assertEqual(resp["response"]["directives"][0]["type"], "AudioPlayer.Stop")
        self.assertFalse(self.state.is_playing)
        self.assertEqual(self.state.offset_ms, 42100)
        self.assertEqual(self.state.playback_stopped_seq, 1)
        self.assertGreaterEqual(self.state.playback_started_seq, 2)

        # ResumeIntent picks up at 42100
        resp, _ = handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "AMAZON.ResumeIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertEqual(resp["response"]["directives"][0]["audioItem"]["stream"]["offsetInMilliseconds"], 42100)

        # Shuffle & Loop intents update state
        handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "AMAZON.ShuffleOnIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "AMAZON.LoopOnIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertTrue(self.state.shuffle)
        self.assertEqual(self.state.repeat_mode, "all")

    def test_previous_intent_restarts_if_past_5s(self) -> None:
        t1 = _make_ready_track(self.store, "t1", 64, time.time())
        t2 = _make_ready_track(self.store, "t2", 64, time.time())
        self.state.add_track(t1)
        self.state.add_track(t2)
        self.state.current_index = 1
        self.state.offset_ms = 8000
        self.state.is_playing = False
        resp, _ = handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "AMAZON.PreviousIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertEqual(self.state.current_track().id, "t2")
        self.assertEqual(resp["response"]["directives"][0]["audioItem"]["stream"]["offsetInMilliseconds"], 0)

        # Now at 0ms -> goes to t1
        self.state.offset_ms = 0
        self.state.is_playing = False
        handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "AMAZON.PreviousIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertEqual(self.state.current_track().id, "t1")

    def test_voice_rewind_ff_song_info_up_next_and_repeat_one(self) -> None:
        t1 = _make_ready_track(self.store, "t1", 64, time.time())
        t1.title = "Track One"
        t1.artist = "Singer A"
        t2 = _make_ready_track(self.store, "t2", 64, time.time())
        t2.title = "Track Two"
        t2.artist = "Singer B"
        self.state.add_track(t1)
        self.state.add_track(t2)
        self.state.current_index = 0

        # Rewind 30s from 45s -> 15s
        resp, _ = handle_alexa_payload(
            {
                "context": {"AudioPlayer": {"offsetInMilliseconds": 45000}},
                "request": {
                    "type": "IntentRequest",
                    "intent": {"name": "RewindIntent", "slots": {"seconds": {"value": "30"}}},
                },
            },
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertEqual(resp["response"]["directives"][0]["audioItem"]["stream"]["offsetInMilliseconds"], 15000)

        # Fast-forward default 15s from 10s -> 25s
        resp, _ = handle_alexa_payload(
            {
                "context": {"AudioPlayer": {"offsetInMilliseconds": 10000}},
                "request": {"type": "IntentRequest", "intent": {"name": "FastForwardIntent"}},
            },
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertEqual(resp["response"]["directives"][0]["audioItem"]["stream"]["offsetInMilliseconds"], 25000)

        # StartOverIntent restarts at 0
        resp, _ = handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "AMAZON.StartOverIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertEqual(resp["response"]["directives"][0]["audioItem"]["stream"]["offsetInMilliseconds"], 0)

        # NowPlayingIntent / UpNextIntent / TimeLeftIntent / RepeatOneIntent
        np_resp, _ = handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "NowPlayingIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertIn("Track One by Singer A", np_resp["response"]["outputSpeech"]["text"])
        self.assertNotIn("directives", np_resp["response"])

        up_resp, _ = handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "UpNextIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertIn("Track Two by Singer B", up_resp["response"]["outputSpeech"]["text"])

        tl_resp, _ = handle_alexa_payload(
            {
                "context": {"AudioPlayer": {"offsetInMilliseconds": 60000}},
                "request": {"type": "IntentRequest", "intent": {"name": "TimeLeftIntent"}},
            },
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertIn("2 minutes left", tl_resp["response"]["outputSpeech"]["text"])

        rep_resp, changed = handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "RepeatOneIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertTrue(changed)
        self.assertEqual(self.state.repeat_mode, "one")
        self.assertIn("Repeating", rep_resp["response"]["outputSpeech"]["text"])

        # Minutes + seconds rewind / fast-forward / seek-to
        resp_min, _ = handle_alexa_payload(
            {
                "context": {"AudioPlayer": {"offsetInMilliseconds": 150000}},
                "request": {
                    "type": "IntentRequest",
                    "intent": {
                        "name": "RewindIntent",
                        "slots": {"minutes": {"value": "1"}, "seconds": {"value": "30"}},
                    },
                },
            },
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertEqual(resp_min["response"]["directives"][0]["audioItem"]["stream"]["offsetInMilliseconds"], 60000)

        resp_seek, _ = handle_alexa_payload(
            {
                "request": {
                    "type": "IntentRequest",
                    "intent": {"name": "SeekToIntent", "slots": {"minutes": {"value": "2"}}},
                },
            },
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertEqual(resp_seek["response"]["directives"][0]["audioItem"]["stream"]["offsetInMilliseconds"], 120000)

        # Queue info (English) & NowPlaying / TimeLeft (Hindi)
        qi_resp, _ = handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "QueueInfoIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertIn("2 songs in the queue", qi_resp["response"]["outputSpeech"]["text"])

        hi_resp, _ = handle_alexa_payload(
            {"request": {"type": "IntentRequest", "locale": "hi-IN", "intent": {"name": "NowPlayingIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertIn("अभी चल रहा है Track One, Singer A", hi_resp["response"]["outputSpeech"]["text"])

        hi_tl, _ = handle_alexa_payload(
            {
                "context": {"AudioPlayer": {"offsetInMilliseconds": 60000}},
                "request": {"type": "IntentRequest", "locale": "hi-IN", "intent": {"name": "TimeLeftIntent"}},
            },
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertIn("2 मिनट", hi_tl["response"]["outputSpeech"]["text"])

        art_en, _ = handle_alexa_payload(
            {"request": {"type": "IntentRequest", "intent": {"name": "ArtistIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertIn("sung by Singer A", art_en["response"]["outputSpeech"]["text"])

        art_hi, _ = handle_alexa_payload(
            {"request": {"type": "IntentRequest", "locale": "hi-IN", "intent": {"name": "ArtistIntent"}}},
            state=self.state,
            public_base_url="https://example.test",
            host_header="example.test",
        )
        self.assertIn("Singer A ने गाया है", art_hi["response"]["outputSpeech"]["text"])


if __name__ == "__main__":
    unittest.main()
