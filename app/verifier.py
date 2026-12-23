"""Amazon Alexa request signature, certificate-chain, timestamp, and skill-ID verification.

Uses `cryptography` directly (OpenSSL 3.x compatible on amd64 and arm64) instead of
`ask-sdk-webservice-support`, which pulls in unmaintained `oscrypto` that crashes on
OpenSSL 3.0.10+ (`LibraryNotFoundError: Error detecting the version of libcrypto`).
"""

from __future__ import annotations

import base64
import json
import posixpath
import ssl
import threading
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

MAX_TIMESTAMP_SKEW_SECONDS = 150
CERT_CACHE_TTL_SECONDS = 3600
MAX_CERT_BYTES = 128 * 1024
ALEXA_CERT_HOST = "s3.amazonaws.com"
ALEXA_CERT_PATH_PREFIX = "/echo.api/"
ALEXA_SAN_DNS = "echo-api.amazon.com"


class AlexaVerificationError(Exception):
    """Raised when an incoming /alexa webhook request fails validation."""


def validate_cert_chain_url(url: str) -> None:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise AlexaVerificationError("SignatureCertChainUrl must use https")
    if (parsed.hostname or "").lower() != ALEXA_CERT_HOST:
        raise AlexaVerificationError("SignatureCertChainUrl host must be s3.amazonaws.com")
    if parsed.port not in (None, 443):
        raise AlexaVerificationError("SignatureCertChainUrl port must be 443")
    norm_path = posixpath.normpath(parsed.path or "")
    if not norm_path.startswith(ALEXA_CERT_PATH_PREFIX):
        raise AlexaVerificationError("SignatureCertChainUrl path must start with /echo.api/")


def parse_alexa_timestamp(raw: Any) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise AlexaVerificationError("Missing request.timestamp")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise AlexaVerificationError("Invalid request.timestamp format") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def verify_timestamp(payload: dict[str, Any], *, now: datetime | None = None, tolerance_seconds: int = MAX_TIMESTAMP_SKEW_SECONDS) -> None:
    req = payload.get("request") or {}
    ts = parse_alexa_timestamp(req.get("timestamp"))
    ref = now or datetime.now(timezone.utc)
    if abs((ref - ts).total_seconds()) > tolerance_seconds:
        raise AlexaVerificationError("Request timestamp outside tolerance window")


class AlexaRequestVerifier:
    def __init__(self, *, verify_signature: bool, expected_skill_id: str) -> None:
        self.verify_signature = verify_signature
        self.expected_skill_id = expected_skill_id
        self._cert_cache: dict[str, tuple[Any, float]] = {}
        self._cache_lock = threading.Lock()
        self._trust_store: Any = None

    def _get_trust_store(self) -> Any:
        if self._trust_store is not None:
            return self._trust_store
        import certifi
        from cryptography.x509 import load_pem_x509_certificates
        from cryptography.x509.verification import Store

        with open(certifi.where(), "rb") as fh:
            roots = load_pem_x509_certificates(fh.read())
        self._trust_store = Store(roots)
        return self._trust_store

    def _load_verified_leaf(self, cert_url: str) -> Any:
        from cryptography.x509 import DNSName, load_pem_x509_certificates
        from cryptography.x509.verification import PolicyBuilder

        now_mono = time.monotonic()
        with self._cache_lock:
            cached = self._cert_cache.get(cert_url)
            if cached and cached[1] > now_mono:
                leaf = cached[0]
                now_utc = datetime.now(timezone.utc)
                if leaf.not_valid_before_utc <= now_utc <= leaf.not_valid_after_utc:
                    return leaf

        ssl_ctx = ssl.create_default_context()
        try:
            with urllib.request.urlopen(cert_url, timeout=5, context=ssl_ctx) as resp:
                pem_bytes = resp.read(MAX_CERT_BYTES + 1)
        except Exception as exc:
            raise AlexaVerificationError(f"Failed to download cert chain: {exc}") from exc

        if len(pem_bytes) > MAX_CERT_BYTES:
            raise AlexaVerificationError("Certificate chain exceeds size limit")

        try:
            certs = load_pem_x509_certificates(pem_bytes)
        except Exception as exc:
            raise AlexaVerificationError(f"Invalid PEM certificate chain: {exc}") from exc

        if not certs:
            raise AlexaVerificationError("Empty certificate chain")

        leaf, intermediates = certs[0], certs[1:]
        now_utc = datetime.now(timezone.utc)
        if not (leaf.not_valid_before_utc <= now_utc <= leaf.not_valid_after_utc):
            raise AlexaVerificationError("Signing certificate expired or not yet valid")

        try:
            verifier = (
                PolicyBuilder()
                .store(self._get_trust_store())
                .time(now_utc)
                .build_server_verifier(DNSName(ALEXA_SAN_DNS))
            )
            verifier.verify(leaf, intermediates)
        except Exception as exc:
            raise AlexaVerificationError(f"Certificate chain verification failed: {exc}") from exc

        remaining = max(0.0, (leaf.not_valid_after_utc - now_utc).total_seconds())
        ttl = min(CERT_CACHE_TTL_SECONDS, remaining)
        if ttl > 0:
            with self._cache_lock:
                self._cert_cache[cert_url] = (leaf, now_mono + ttl)
        return leaf

    def _verify_signature(self, headers: dict[str, str], raw_body: bytes) -> None:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        lower_headers = {k.lower(): v for k, v in headers.items()}
        cert_url = lower_headers.get("signaturecertchainurl", "").strip()
        if not cert_url:
            raise AlexaVerificationError("Missing SignatureCertChainUrl header")
        validate_cert_chain_url(cert_url)

        sig_256 = lower_headers.get("signature-256", "").strip()
        sig_legacy = lower_headers.get("signature", "").strip()
        if sig_256:
            sig_b64 = sig_256
            hash_alg: Any = hashes.SHA256()
        elif sig_legacy:
            sig_b64 = sig_legacy
            hash_alg = hashes.SHA1()
        else:
            raise AlexaVerificationError("Missing Signature-256 / Signature header")

        try:
            sig_bytes = base64.b64decode(sig_b64, validate=True)
        except Exception as exc:
            raise AlexaVerificationError("Invalid base64 signature header") from exc

        leaf = self._load_verified_leaf(cert_url)
        try:
            leaf.public_key().verify(sig_bytes, raw_body, padding.PKCS1v15(), hash_alg)
        except InvalidSignature as exc:
            raise AlexaVerificationError("Alexa request signature mismatch") from exc
        except Exception as exc:
            raise AlexaVerificationError(f"Signature verify error: {exc}") from exc

    def verify_and_parse(self, headers: dict[str, str], raw_body: bytes) -> dict[str, Any]:
        try:
            body_text = raw_body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AlexaVerificationError("invalid utf-8 body") from exc

        try:
            payload = json.loads(body_text)
        except json.JSONDecodeError as exc:
            raise AlexaVerificationError("invalid json body") from exc

        if not isinstance(payload, dict):
            raise AlexaVerificationError("json root must be an object")

        if self.verify_signature:
            self._verify_signature(headers, raw_body)
            verify_timestamp(payload)

        if self.expected_skill_id:
            app_id = (
                payload.get("context", {})
                .get("System", {})
                .get("application", {})
                .get("applicationId")
                or payload.get("session", {}).get("application", {}).get("applicationId")
                or ""
            )
            if app_id != self.expected_skill_id:
                raise AlexaVerificationError("unexpected Alexa applicationId")

        return payload
