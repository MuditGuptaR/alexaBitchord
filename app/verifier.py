"""Official Alexa request signature, timestamp, and skill-ID verification."""

from __future__ import annotations

import json
from typing import Any


class AlexaVerificationError(Exception):
    """Raised when an incoming /alexa webhook request fails validation."""


class AlexaRequestVerifier:
    def __init__(self, *, verify_signature: bool, expected_skill_id: str) -> None:
        self.verify_signature = verify_signature
        self.expected_skill_id = expected_skill_id
        self._req_verifier: Any = None
        self._ts_verifier: Any = None
        self._serializer: Any = None
        self._envelope_cls: Any = None
        self._verification_exc: Any = None

    def _ensure_sdk(self) -> None:
        if self._serializer is not None:
            return
        from ask_sdk_core.serialize import DefaultSerializer
        from ask_sdk_model.request_envelope import RequestEnvelope
        from ask_sdk_webservice_support.verifier import (
            RequestVerifier,
            TimestampVerifier,
            VerificationException,
        )

        self._serializer = DefaultSerializer()
        self._envelope_cls = RequestEnvelope
        self._req_verifier = RequestVerifier()
        self._ts_verifier = TimestampVerifier()
        self._verification_exc = VerificationException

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
            self._ensure_sdk()
            try:
                envelope = self._serializer.deserialize(
                    payload=body_text, obj_type=self._envelope_cls
                )
                # Case-preserving copy works with both lower- and title-case header lookups
                norm_headers: dict[str, str] = {}
                for k, v in headers.items():
                    norm_headers[k] = v
                    lk = k.lower()
                    if lk == "signaturecertchainurl":
                        norm_headers["SignatureCertChainUrl"] = v
                    elif lk == "signature":
                        norm_headers["Signature"] = v
                self._req_verifier.verify(
                    headers=norm_headers,
                    serialized_request_env=body_text,
                    deserialized_request_env=envelope,
                )
                self._ts_verifier.verify(
                    headers=norm_headers,
                    serialized_request_env=body_text,
                    deserialized_request_env=envelope,
                )
            except self._verification_exc as exc:
                raise AlexaVerificationError(str(exc)) from exc
            except Exception as exc:
                raise AlexaVerificationError(f"signature verification error: {exc}") from exc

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
