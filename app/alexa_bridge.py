"""Alexa unofficial Behaviors bridge via alexapy (TextCommand, Volume, Devices)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any


def parse_imported_auth(raw_text: str) -> dict[str, Any]:
    """Accept cookie JSON dict, Cookie-Editor array, refresh_token JSON, or raw Cookie header."""
    text = raw_text.strip()
    if not text:
        raise ValueError("Empty auth payload")

    if text.startswith("["):
        arr = json.loads(text)
        if not isinstance(arr, list):
            raise ValueError("Expected JSON array of cookies")
        cookies: dict[str, str] = {}
        for item in arr:
            if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                cookies[str(item["name"])] = str(item["value"])
        if not cookies:
            raise ValueError("No cookies found in array")
        return {"cookies": cookies}

    if text.startswith("{"):
        obj = json.loads(text)
        if not isinstance(obj, dict):
            raise ValueError("Expected JSON object")
        if "cookies" in obj and isinstance(obj["cookies"], dict):
            return obj
        if "refresh_token" in obj:
            return obj
        # Treat plain key/value object as cookies dict
        cookies = {str(k): str(v) for k, v in obj.items() if v is not None}
        if not cookies:
            raise ValueError("Empty cookie object")
        return {"cookies": cookies}

    # Raw Cookie header string: "a=b; c=d"
    cookies = {}
    for part in text.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            cookies[k] = v.strip()
    if not cookies:
        raise ValueError("Could not parse Cookie header string")
    return {"cookies": cookies}


class AlexaBridge:
    def __init__(
        self,
        *,
        auth_file: Path,
        amazon_domain: str,
        locale: str,
        skill_invocation: str,
        pause_text_command: str = "pause",
    ) -> None:
        self.auth_file = auth_file
        self.amazon_domain = amazon_domain
        self.locale = locale
        self.skill_invocation = skill_invocation
        self.pause_text_command = pause_text_command

        self._login: Any = None
        self._auth_data: dict[str, Any] = {}
        self._devices: list[dict[str, Any]] = []
        self._devices_by_id: dict[str, dict[str, Any]] = {}
        self._customer_id: str = ""
        self._connected: bool = False
        self._last_error: str = ""
        self._last_checked: float = 0.0
        self._lock = asyncio.Lock()

    def status(self) -> dict[str, Any]:
        return {
            "configured": self.auth_file.is_file(),
            "connected": self._connected,
            "domain": self.amazon_domain,
            "locale": self.locale,
            "skill_invocation": self.skill_invocation,
            "device_count": len(self._devices),
            "last_error": self._last_error,
            "last_checked": self._last_checked,
        }

    def list_devices(self) -> list[dict[str, Any]]:
        return list(self._devices)

    def _save_auth(self, data: dict[str, Any]) -> None:
        self.auth_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.auth_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.auth_file)
        self._auth_data = data

    def _load_auth(self) -> dict[str, Any]:
        if not self.auth_file.is_file():
            return {}
        try:
            return json.loads(self.auth_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    async def startup(self) -> None:
        data = self._load_auth()
        if not data:
            return
        self._auth_data = data
        try:
            await self._connect_locked(data)
        except Exception as exc:
            self._connected = False
            self._last_error = f"Alexa restore failed: {exc}"

    async def close(self) -> None:
        if self._login is not None:
            try:
                await self._login.close()
            except Exception:
                pass
            self._login = None

    async def import_auth(self, raw_text: str) -> dict[str, Any]:
        parsed = parse_imported_auth(raw_text)
        async with self._lock:
            self._save_auth(parsed)
            await self._connect_locked(parsed)
        return self.status()

    async def clear_auth(self) -> dict[str, Any]:
        async with self._lock:
            await self.close()
            self._connected = False
            self._devices = []
            self._devices_by_id = {}
            self._last_error = ""
            self._auth_data = {}
            try:
                if self.auth_file.is_file():
                    self.auth_file.unlink()
            except OSError:
                pass
        return self.status()

    async def _connect_locked(self, data: dict[str, Any]) -> None:
        await self.close()
        from alexapy import AlexaAPI, AlexaLogin

        domain = str(data.get("domain") or self.amazon_domain).lstrip(".").lower()
        email = str(data.get("email") or "")
        oauth = data.get("oauth") if isinstance(data.get("oauth"), dict) else None
        if oauth is None and data.get("refresh_token"):
            oauth = {
                "refresh_token": data["refresh_token"],
                "access_token": data.get("access_token", ""),
                "mac_dms": data.get("mac_dms"),
                "device_info": data.get("device_info"),
                "expires_in": data.get("expires_in"),
            }

        auth_dir = self.auth_file.parent
        login = AlexaLogin(
            url=domain,
            email=email,
            password="",
            outputpath=lambda rel: str(auth_dir / rel),
            oauth=oauth,
            oauth_login=bool(oauth),
        )
        cookies = data.get("cookies") if isinstance(data.get("cookies"), dict) else None
        if oauth and oauth.get("refresh_token"):
            try:
                await login.refresh_access_token()
            except Exception:
                pass
        await login.login(cookies=cookies)
        ok = await login.test_loggedin()
        self._last_checked = time.time()
        if not ok:
            await login.close()
            self._connected = False
            self._last_error = "Amazon session invalid or expired. Please re-import cookies/token."
            raise RuntimeError(self._last_error)

        self._login = login
        self._connected = True
        self._last_error = ""
        self._customer_id = getattr(login, "customer_id", "") or ""
        await self._refresh_devices_locked(AlexaAPI)

    async def refresh_devices(self) -> list[dict[str, Any]]:
        async with self._lock:
            if not self._connected or self._login is None:
                return []
            from alexapy import AlexaAPI

            await self._refresh_devices_locked(AlexaAPI)
            return list(self._devices)

    async def _refresh_devices_locked(self, alexa_api_cls: Any) -> None:
        raw_devices = await alexa_api_cls.get_devices(self._login)
        if isinstance(raw_devices, dict):
            device_list = raw_devices.get("devices") or []
        elif isinstance(raw_devices, list):
            device_list = raw_devices
        else:
            device_list = []

        parsed: list[dict[str, Any]] = []
        by_id: dict[str, dict[str, Any]] = {}
        for d in device_list:
            if not isinstance(d, dict):
                continue
            serial = str(d.get("serialNumber") or "")
            if not serial:
                continue
            family = str(d.get("deviceFamily") or "").upper()
            caps = set(d.get("capabilities") or [])
            # Keep Echo speakers, stereo pairs, and WHA/MRM groups
            if family not in ("ECHO", "ROOK", "KNIGHT", "WHA", "TABLET", "FIRE_TV") and "AUDIO_PLAYER" not in caps:
                continue
            owner_id = str(d.get("deviceOwnerCustomerId") or "")
            if owner_id and not self._customer_id:
                self._customer_id = owner_id
            cluster_members = list(d.get("clusterMembers") or [])
            entry = {
                "id": serial,
                "name": str(d.get("accountName") or serial),
                "family": family or "ECHO",
                "is_group": family == "WHA" or bool(cluster_members),
                "online": bool(d.get("online", True)),
                "device_type": str(d.get("deviceType") or ""),
                "customer_id": owner_id or self._customer_id,
                "cluster_members": cluster_members,
            }
            parsed.append(entry)
            by_id[serial] = d

        # Sort groups/stereo pairs first, then alphabetically
        parsed.sort(key=lambda x: (not x["is_group"], not x["online"], x["name"].lower()))
        self._devices = parsed
        self._devices_by_id = by_id

    async def _post_sequence(self, device: dict[str, Any], op_type: str, op_payload: dict[str, Any]) -> None:
        if not self._connected or self._login is None:
            raise RuntimeError("Alexa bridge not connected")

        sequence = {
            "@type": "com.amazon.alexa.behaviors.model.Sequence",
            "startNode": {
                "@type": "com.amazon.alexa.behaviors.model.SerialNode",
                "nodesToExecute": [
                    {
                        "@type": "com.amazon.alexa.behaviors.model.OpaquePayloadOperationNode",
                        "type": op_type,
                        "operationPayload": op_payload,
                    }
                ],
            },
        }
        body = {
            "behaviorId": "PREVIEW",
            "sequenceJson": json.dumps(sequence),
            "status": "ENABLED",
        }
        session = getattr(self._login, "session", None) or getattr(self._login, "_session", None)
        if session is None:
            raise RuntimeError("Alexa HTTP session unavailable")
        headers = dict(getattr(self._login, "headers", None) or getattr(self._login, "_headers", None) or {})
        csrf = ""
        for c in session.cookie_jar:
            if c.key == "csrf":
                csrf = c.value
                break
        if csrf:
            headers["csrf"] = csrf
        headers["Content-Type"] = "application/json; charset=UTF-8"

        url = f"https://alexa.{self.amazon_domain}/api/behaviors/preview"
        async with session.post(url, json=body, headers=headers) as resp:
            if resp.status in (401, 403):
                self._connected = False
                self._last_error = f"Alexa returned {resp.status}; session likely expired."
                raise RuntimeError(self._last_error)
            if resp.status >= 400:
                text = await resp.text()
                raise RuntimeError(f"Alexa API {resp.status}: {text[:200]}")

    def _resolve_device(self, device_id: str) -> dict[str, Any]:
        if device_id and device_id in self._devices_by_id:
            return self._devices_by_id[device_id]
        if self._devices:
            return self._devices_by_id[self._devices[0]["id"]]
        raise RuntimeError("No Echo devices available")

    async def send_text_command(self, device_id: str, text: str) -> bool:
        async with self._lock:
            if not self._connected or self._login is None:
                self._last_error = "Alexa bridge not connected; use voice command."
                return False
            try:
                dev = self._resolve_device(device_id)
                payload = {
                    "deviceType": str(dev.get("deviceType") or ""),
                    "deviceSerialNumber": str(dev.get("serialNumber") or ""),
                    "locale": self.locale,
                    "customerId": str(dev.get("deviceOwnerCustomerId") or self._customer_id),
                    "skillId": "amzn1.ask.1p.tellalexa",
                    "text": text,
                }
                await self._post_sequence(dev, "Alexa.TextCommand", payload)
                return True
            except Exception as exc:
                self._last_error = str(exc)
                return False

    async def trigger_play(self, device_id: str) -> bool:
        return await self.send_text_command(device_id, f"ask {self.skill_invocation} to play")

    async def trigger_pause(self, device_id: str) -> bool:
        return await self.send_text_command(device_id, self.pause_text_command)

    async def set_volume(self, device_id: str, volume_0_100: int) -> bool:
        vol = max(0, min(100, int(volume_0_100)))
        async with self._lock:
            if not self._connected or self._login is None:
                self._last_error = "Alexa bridge not connected"
                return False
            try:
                dev = self._resolve_device(device_id)
                payload = {
                    "deviceType": str(dev.get("deviceType") or ""),
                    "deviceSerialNumber": str(dev.get("serialNumber") or ""),
                    "locale": self.locale,
                    "customerId": str(dev.get("deviceOwnerCustomerId") or self._customer_id),
                    "value": vol,
                }
                await self._post_sequence(dev, "Alexa.DeviceControls.Volume", payload)
                return True
            except Exception as exc:
                self._last_error = str(exc)
                return False
