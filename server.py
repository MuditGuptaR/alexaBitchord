"""Minimal zero-dependency Alexa AudioPlayer test server (dev-only).

Serves both the Alexa HTTPS skill endpoint and a Range-capable audio file
so you can verify whether an Echo Stereo Pair plays custom AudioPlayer skills
on both speakers before modifying BitChord.

NOTE: Alexa request-signature verification is omitted strictly for quick
Development Mode testing. Use a random SECRET_TOKEN path, stop the server
when done, and add signature verification (e.g. ask-sdk-webservice-support)
for any long-lived deployment.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sys
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BIND_HOST = os.environ.get("BIND_HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8080"))
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
SECRET_TOKEN = os.environ.get("SECRET_TOKEN", "").strip("/")
AUDIO_FILE = Path(os.environ.get("AUDIO_FILE", "test.mp3")).resolve()

CONTENT_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
}

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def expected_path(prefix: str, suffix: str = "") -> str:
    parts = [p for p in (prefix.strip("/"), SECRET_TOKEN, suffix.strip("/")) if p]
    return "/" + "/".join(parts)


def paths_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def stream_url(host_header: str) -> str:
    base = PUBLIC_BASE_URL or f"https://{host_header}"
    return base + expected_path("stream", AUDIO_FILE.name)


def build_play_response(url: str, speech: str | None = None) -> dict:
    resp: dict = {
        "directives": [
            {
                "type": "AudioPlayer.Play",
                "playBehavior": "REPLACE_ALL",
                "audioItem": {
                    "stream": {
                        "url": url,
                        "token": f"stereo-test-{uuid.uuid4().hex[:12]}",
                        "offsetInMilliseconds": 0,
                    }
                },
            }
        ],
        "shouldEndSession": True,
    }
    if speech:
        resp["outputSpeech"] = {"type": "PlainText", "text": speech}
    return {"version": "1.0", "response": resp}


def build_stop_response() -> dict:
    return {
        "version": "1.0",
        "response": {
            "directives": [{"type": "AudioPlayer.Stop"}],
            "shouldEndSession": True,
        },
    }


def build_empty_response() -> dict:
    return {"version": "1.0", "response": {}}


def build_help_response() -> dict:
    return {
        "version": "1.0",
        "response": {
            "outputSpeech": {
                "type": "PlainText",
                "text": "Say play to run the stereo test, or stop to end playback.",
            },
            "shouldEndSession": False,
        },
    }


def handle_alexa_request(payload: dict, host_header: str) -> dict:
    req = payload.get("request") or {}
    req_type = req.get("type", "Unknown")
    device_id = (
        payload.get("context", {})
        .get("System", {})
        .get("device", {})
        .get("deviceId", "unknown")
    )
    print(f"[alexa] type={req_type} device={device_id[-10:]}")

    if req_type == "LaunchRequest":
        url = stream_url(host_header)
        print(f"[alexa] -> AudioPlayer.Play {url}")
        return build_play_response(url, "Playing stereo test.")

    if req_type == "IntentRequest":
        intent = (req.get("intent") or {}).get("name", "")
        print(f"[alexa] intent={intent}")
        if intent in ("PlayTestIntent", "AMAZON.ResumeIntent"):
            url = stream_url(host_header)
            print(f"[alexa] -> AudioPlayer.Play {url}")
            return build_play_response(url)
        if intent in ("AMAZON.PauseIntent", "AMAZON.StopIntent", "AMAZON.CancelIntent"):
            return build_stop_response()
        if intent == "AMAZON.HelpIntent":
            return build_help_response()
        return build_help_response()

    if req_type == "AudioPlayer.PlaybackFailed":
        print(f"[alexa] PLAYBACK FAILED: {json.dumps(req.get('error', {}))}")
        return build_empty_response()

    if req_type == "System.ExceptionEncountered":
        print(f"[alexa] SYSTEM EXCEPTION: {json.dumps(req.get('error', {}))}")
        return build_empty_response()

    if req_type == "SessionEndedRequest":
        reason = req.get("reason", "unknown")
        err = req.get("error")
        extra = f" error={json.dumps(err)}" if err else ""
        print(f"[alexa] session ended reason={reason}{extra}")
        return build_empty_response()

    if req_type.startswith("AudioPlayer."):
        offset = req.get("offsetInMilliseconds")
        if offset is not None:
            print(f"[alexa] offset_ms={offset}")
        return build_empty_response()

    return build_empty_response()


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


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        print(f"[http] {self.address_string()} - {format % args}")

    def send_json(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def serve_audio(self, head_only: bool) -> None:
        if not AUDIO_FILE.is_file():
            self.send_json(HTTPStatus.NOT_FOUND, {"error": f"missing {AUDIO_FILE.name}"})
            return

        file_size = AUDIO_FILE.stat().st_size
        content_type = CONTENT_TYPES.get(AUDIO_FILE.suffix.lower(), "application/octet-stream")
        range_header = self.headers.get("Range")

        if range_header:
            parsed = parse_byte_range(range_header, file_size)
            if parsed is None:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed
            length = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        else:
            start, length = 0, file_size
            self.send_response(HTTPStatus.OK)

        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        if head_only:
            return

        remaining = length
        with AUDIO_FILE.open("rb") as fh:
            fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self.send_json(HTTPStatus.OK, {"ok": True, "audioFile": AUDIO_FILE.name, "audioPresent": AUDIO_FILE.is_file()})
            return
        if paths_equal(path, expected_path("stream", AUDIO_FILE.name)):
            self.serve_audio(head_only=False)
            return
        self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_HEAD(self) -> None:
        path = urlparse(self.path).path
        if paths_equal(path, expected_path("stream", AUDIO_FILE.name)):
            self.serve_audio(head_only=True)
            return
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if not paths_equal(path, expected_path("alexa")):
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
            return
        if length < 0 or length > 1_048_576:
            self.send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "body too large"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid json"})
            return
        host = self.headers.get("Host", f"127.0.0.1:{PORT}")
        self.send_json(HTTPStatus.OK, handle_alexa_request(payload, host))


def main() -> None:
    if not SECRET_TOKEN:
        print("[warn] SECRET_TOKEN not set; endpoints are unauthenticated at /alexa and /stream/...", file=sys.stderr)
    if not PUBLIC_BASE_URL:
        print("[warn] PUBLIC_BASE_URL not set; falling back to request Host header (https://...).", file=sys.stderr)
    if not AUDIO_FILE.is_file():
        print(f"[warn] AUDIO_FILE not found yet: {AUDIO_FILE}", file=sys.stderr)
    print(f"[start] listening on {BIND_HOST}:{PORT}")
    print(f"[start] alexa endpoint:  {expected_path('alexa')}")
    print(f"[start] audio endpoint:  {expected_path('stream', AUDIO_FILE.name)}")
    server = ThreadingHTTPServer((BIND_HOST, PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[stop] shutting down")


if __name__ == "__main__":
    main()
