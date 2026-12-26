"""Alexa unofficial Behaviors bridge (direct cookies or alexapy OAuth)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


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
            if not isinstance(item, dict) or not item.get("name") or item.get("value") is None:
                continue
            dom = str(item.get("domain") or "").lower()
            if dom and "amazon." not in dom:
                continue
            cookies[str(item["name"])] = str(item["value"])
        if not cookies:
            raise ValueError("No Amazon cookies found in array")
        return {"cookies": cookies}

    if text.startswith("{"):
        obj = json.loads(text)
        if not isinstance(obj, dict):
            raise ValueError("Expected JSON object")
        if "cookies" in obj and isinstance(obj["cookies"], dict):
            return obj
        if "refresh_token" in obj:
            return obj
        cookies = {str(k): str(v) for k, v in obj.items() if v is not None}
        if not cookies:
            raise ValueError("Empty cookie object")
        return {"cookies": cookies}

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


def diagnose_cookie_keys(cookies: dict[str, str], domain: str) -> str:
    """Summarize present/missing auth cookie names without ever exposing values."""
    keys = sorted(cookies.keys())
    hints: list[str] = []
    if domain == "amazon.in":
        if "at-main" in cookies and "at-acbin" not in cookies:
            hints.append("Found 'at-main' (amazon.com cookie) while AMAZON_DOMAIN=amazon.in")
        if not any(k in cookies for k in ("at-acbin", "sess-at-acbin", "x-acbin")):
            hints.append("Missing auth cookie (at-acbin / sess-at-acbin / x-acbin)")
    else:
        if "at-acbin" in cookies and "at-main" not in cookies:
            hints.append(f"Found 'at-acbin' (amazon.in cookie) while AMAZON_DOMAIN={domain}")
    if "csrf" not in cookies:
        hints.append("No 'csrf' cookie in export (bridge will try fetching one)")
    key_preview = ", ".join(keys[:14]) + ("..." if len(keys) > 14 else "")
    suffix = f" | Hints: {'; '.join(hints)}" if hints else ""
    return f"keys=[{key_preview}]{suffix}"


class AlexaBridge:
    def __init__(
        self,
        *,
        auth_file: Path,
        amazon_domain: str,
        locale: str,
        skill_invocation: str,
        skill_id: str = "",
        pause_text_command: str = "pause",
    ) -> None:
        self.auth_file = auth_file
        self.amazon_domain = amazon_domain
        self.locale = locale
        self.skill_invocation = skill_invocation
        self.skill_id = skill_id
        self.pause_text_command = pause_text_command

        self._login: Any = None
        self._direct_session: Any = None
        self._direct_domain: str = amazon_domain
        self._csrf: str = ""
        self._auth_data: dict[str, Any] = {}
        self._devices: list[dict[str, Any]] = []
        self._devices_by_id: dict[str, dict[str, Any]] = {}
        self._customer_id: str = ""
        self._connected: bool = False
        self._last_error: str = ""
        self._last_checked: float = 0.0
        self._last_behavior_ts: float = 0.0
        self._behavior_cooldown_until: float = 0.0
        self._np_disabled_until: float = 0.0
        self.last_np_fanned_out: bool = False
        self._lock = asyncio.Lock()

    def status(self) -> dict[str, Any]:
        auth_mode = "none"
        oauth_data = self._auth_data.get("oauth") if isinstance(self._auth_data.get("oauth"), dict) else {}
        if self._login is not None or oauth_data.get("refresh_token") or self._auth_data.get("refresh_token"):
            auth_mode = "oauth"
        elif self._direct_session is not None or self._auth_data.get("cookies"):
            auth_mode = "cookies"
        return {
            "configured": self.auth_file.is_file(),
            "connected": self._connected,
            "auth_mode": auth_mode,
            "domain": self.amazon_domain,
            "locale": self.locale,
            "skill_invocation": self.skill_invocation,
            "device_count": len(self._devices),
            "last_error": self._last_error,
            "last_checked": self._last_checked,
        }

    def list_devices(self) -> list[dict[str, Any]]:
        return list(self._devices)

    async def export_trigger_config(self, device_id: str = "", *, force_refresh: bool = False) -> dict[str, Any]:
        """Return minimal in-memory trigger payload so the authenticated phone app can call Amazon from its home IP."""
        async with self._lock:
            if not self._connected:
                if not await self._try_refresh_oauth_locked():
                    raise RuntimeError("Alexa bridge not connected")
            elif force_refresh and (self._login is not None or self._current_refresh_token()):
                await self._try_refresh_oauth_locked()
            if not self.skill_id:
                raise RuntimeError("ALEXA_SKILL_ID is not configured on relay")
            dev = self._resolve_device(device_id)
            session, headers, domain = self._active_session()
            cookies: dict[str, str] = {}
            try:
                for c in session.cookie_jar:
                    if c.key and c.value:
                        cookies[str(c.key)] = str(c.value)
            except Exception:
                pass
            if not cookies:
                raise RuntimeError("No Amazon session cookies available")
            return {
                "domain": domain,
                "locale": self.locale,
                "skill_id": self.skill_id,
                "customer_id": str(dev.get("deviceOwnerCustomerId") or self._customer_id),
                "device_type": str(dev.get("deviceType") or ""),
                "device_serial": str(dev.get("serialNumber") or ""),
                "user_agent": BROWSER_UA,
                "csrf": headers.get("csrf", ""),
                "cookies": cookies,
            }

    def cluster_member_ids(self, device_id: str) -> list[str]:
        dev = self._devices_by_id.get(device_id)
        if not dev and self._devices:
            dev = self._devices_by_id.get(self._devices[0]["id"])
        if not dev:
            return []
        own = str(dev.get("serialNumber") or device_id)
        members = dev.get("clusterMembers") or []
        return [
            m
            for m in members
            if isinstance(m, str) and m and m != own and m in self._devices_by_id
        ]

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
        if self._direct_session is not None:
            try:
                await self._direct_session.close()
            except Exception:
                pass
            self._direct_session = None
        if self._login is not None:
            try:
                await self._login.close()
            except Exception:
                pass
            self._login = None
        self._csrf = ""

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

    def _base_headers(self, domain: str, csrf: str = "") -> dict[str, str]:
        headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": f"{self.locale},en;q=0.9",
            "Origin": f"https://alexa.{domain}",
            "Referer": f"https://alexa.{domain}/",
        }
        if csrf:
            headers["csrf"] = csrf
        return headers

    def _active_session(self) -> tuple[Any, dict[str, str], str]:
        if self._direct_session is not None:
            csrf = self._csrf or self._extract_csrf(self._direct_session)
            return self._direct_session, self._base_headers(self._direct_domain, csrf), self._direct_domain
        if self._login is not None:
            session = getattr(self._login, "session", None) or getattr(self._login, "_session", None)
            if session is not None:
                headers = dict(
                    getattr(self._login, "headers", None)
                    or getattr(self._login, "_headers", None)
                    or {}
                )
                csrf = self._extract_csrf(session)
                if csrf:
                    headers["csrf"] = csrf
                return session, headers, self._direct_domain
        raise RuntimeError("Alexa HTTP session unavailable")

    @staticmethod
    def _extract_csrf(session: Any) -> str:
        try:
            for c in session.cookie_jar:
                if c.key == "csrf" and c.value:
                    return str(c.value)
        except Exception:
            pass
        return ""

    async def _connect_locked(self, data: dict[str, Any]) -> None:
        await self.close()
        domain = str(data.get("domain") or self.amazon_domain).lstrip(".").lower()
        self._direct_domain = domain
        oauth = data.get("oauth") if isinstance(data.get("oauth"), dict) else None
        if oauth is None and data.get("refresh_token"):
            oauth = {
                "refresh_token": data["refresh_token"],
                "access_token": data.get("access_token", ""),
                "mac_dms": data.get("mac_dms"),
                "device_info": data.get("device_info"),
                "expires_in": data.get("expires_in"),
            }

        cookies = data.get("cookies") if isinstance(data.get("cookies"), dict) else None
        if oauth and oauth.get("refresh_token"):
            await self._connect_oauth_locked(data, domain, oauth, cookies)
            return

        if not cookies:
            self._connected = False
            self._last_error = "No cookies or refresh_token found in imported payload."
            raise RuntimeError(self._last_error)

        await self._connect_cookies_locked(domain, cookies)

    async def _connect_cookies_locked(self, domain: str, cookies: dict[str, str]) -> None:
        import aiohttp
        from http.cookies import SimpleCookie
        from yarl import URL

        jar = aiohttp.CookieJar(unsafe=False)
        sc = SimpleCookie()
        for k, v in cookies.items():
            try:
                sc[k] = v
                sc[k]["domain"] = f".{domain}"
                sc[k]["path"] = "/"
            except Exception:
                continue
        jar.update_cookies(sc, response_url=URL(f"https://alexa.{domain}"))

        session = aiohttp.ClientSession(
            cookie_jar=jar,
            timeout=aiohttp.ClientTimeout(total=12),
        )
        try:
            csrf = cookies.get("csrf", "")
            if not csrf:
                for probe_path in ("/api/language", "/templates/oobe/d-device-pick.handlebars"):
                    try:
                        async with session.get(
                            f"https://alexa.{domain}{probe_path}",
                            headers=self._base_headers(domain),
                            allow_redirects=True,
                        ) as resp:
                            await resp.read()
                    except Exception:
                        pass
                    csrf = self._extract_csrf(session)
                    if csrf:
                        break

            last_diag = ""
            devices_payload: Any = None
            for endpoint in ("/api/devices-v2/device?cached=false", "/api/bootstrap?version=0"):
                url = f"https://alexa.{domain}{endpoint}"
                async with session.get(
                    url,
                    headers=self._base_headers(domain, csrf),
                    allow_redirects=False,
                ) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    body_text = await resp.text()
                    if resp.status == 200 and "json" in ctype.lower():
                        parsed = json.loads(body_text)
                        if isinstance(parsed, dict) and (
                            "devices" in parsed or "authentication" in parsed
                        ):
                            devices_payload = parsed
                            break
                        last_diag = f"{endpoint} returned 200 JSON without devices"
                    else:
                        loc = resp.headers.get("Location", "")
                        extra = f" redirect={loc[:80]}" if loc else ""
                        last_diag = f"{endpoint} -> HTTP {resp.status} ({ctype or 'no content-type'}){extra}"

            self._last_checked = time.time()
            if devices_payload is None:
                diag = diagnose_cookie_keys(cookies, domain)
                await session.close()
                self._connected = False
                self._last_error = (
                    f"Amazon rejected cookies ({last_diag}; {diag}). "
                    "Try running `python login_amazon.py` locally to generate an OAuth refresh_token."
                )
                raise RuntimeError(self._last_error)

            self._direct_session = session
            self._csrf = csrf or self._extract_csrf(session)
            self._connected = True
            self._last_error = ""

            if "devices" in devices_payload:
                self._ingest_devices(devices_payload.get("devices") or [])
            else:
                auth_info = devices_payload.get("authentication") or {}
                if auth_info.get("customerId"):
                    self._customer_id = str(auth_info["customerId"])
                await self._fetch_devices_direct_locked()
        except Exception:
            if self._direct_session is not session:
                await session.close()
            raise

    def _persist_oauth_state_locked(self) -> None:
        if self._login is None:
            return
        login = self._login
        data = dict(self._auth_data)
        data["domain"] = self._direct_domain
        oauth_existing = data.get("oauth") if isinstance(data.get("oauth"), dict) else {}
        oauth = dict(oauth_existing)
        for attr in ("refresh_token", "access_token", "mac_dms", "device_info", "expires_in"):
            val = getattr(login, attr, None)
            if val is not None:
                oauth[attr] = val
        if oauth.get("refresh_token"):
            data["oauth"] = oauth
        session = getattr(login, "session", None) or getattr(login, "_session", None)
        if session is not None:
            cookies: dict[str, str] = {}
            try:
                for c in session.cookie_jar:
                    if c.key and c.value:
                        cookies[str(c.key)] = str(c.value)
            except Exception:
                pass
            if cookies:
                data["cookies"] = cookies
        self._save_auth(data)

    async def _exchange_refresh_token_for_cookies(
        self,
        refresh_token: str,
        domain: str,
    ) -> tuple[dict[str, str], str]:
        """Exchange a long-lived Atnr|... refresh_token for regional web cookies."""
        import aiohttp

        form = {
            "app_name": "Alexa Media Player",
            "app_version": "2.2.556530.0",
            "di.sdk.version": "6.12.4",
            "domain": f".{domain}",
            "source_token": refresh_token,
            "package_name": "com.amazon.echo",
            "di.hw.version": "iPhone",
            "platform": "iOS",
            "requested_token_type": "auth_cookies",
            "source_token_type": "refresh_token",
            "di.os.name": "iOS",
            "di.os.version": "16.6",
            "current_version": "6.12.4",
            "previous_version": "6.12.4",
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        hosts = [f"www.{domain}"]
        if domain != "amazon.com":
            hosts.append("www.amazon.com")

        errors: list[str] = []
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            for host in hosts:
                url = f"https://{host}/ap/exchangetoken/cookies"
                try:
                    async with session.post(url, data=form, headers=headers, allow_redirects=False) as resp:
                        text = await resp.text()
                        if resp.status != 200:
                            errors.append(f"{host} -> HTTP {resp.status}: {text[:120]}")
                            continue
                        payload = json.loads(text)
                        cookie_map = ((payload.get("response") or {}).get("tokens") or {}).get("cookies") or {}
                        cookies: dict[str, str] = {}
                        for items in cookie_map.values():
                            if not isinstance(items, list):
                                continue
                            for item in items:
                                if not isinstance(item, dict) or not item.get("Name"):
                                    continue
                                val = str(item.get("Value") or "")
                                if val.startswith('"') and val.endswith('"') and len(val) >= 2:
                                    val = val[1:-1]
                                cookies[str(item["Name"])] = val
                        if cookies:
                            print(f"[alexa] exchanged refresh_token via {host} for {len(cookies)} .{domain} cookies")
                            return cookies, ""
                        errors.append(f"{host} -> 200 OK but no cookies returned")
                except Exception as exc:
                    errors.append(f"{host} -> {exc}")
        return {}, "; ".join(errors)

    def _current_refresh_token(self) -> str:
        oauth = self._auth_data.get("oauth") if isinstance(self._auth_data.get("oauth"), dict) else {}
        return str(oauth.get("refresh_token") or self._auth_data.get("refresh_token") or "").strip()

    async def _try_refresh_oauth_locked(self) -> bool:
        refresh_token = self._current_refresh_token()
        if refresh_token:
            fresh_cookies, diag = await self._exchange_refresh_token_for_cookies(refresh_token, self._direct_domain)
            if fresh_cookies:
                try:
                    await self._connect_cookies_locked(self._direct_domain, fresh_cookies)
                    data = dict(self._auth_data)
                    data["domain"] = self._direct_domain
                    data["cookies"] = fresh_cookies
                    self._save_auth(data)
                    print("[alexa] OAuth cookies auto-refreshed from refresh_token")
                    return True
                except Exception as exc:
                    self._last_error = f"Refreshed cookies rejected: {exc}"
                    print(f"[alexa] {self._last_error}")
                    return False
            print(f"[alexa] refresh_token exchange failed: {diag}")

        if self._login is None:
            return False
        login = self._login
        try:
            await login.refresh_access_token()
            await login.exchange_token_for_cookies()
            session = getattr(login, "session", None) or getattr(login, "_session", None)
            cookies: dict[str, str] = {}
            if session is not None:
                for c in session.cookie_jar:
                    if c.key and c.value:
                        cookies[str(c.key)] = str(c.value)
            await login.login(cookies=cookies or None)
            if not await login.test_loggedin():
                self._connected = False
                self._last_error = "OAuth refresh_token rejected or expired."
                return False
            self._connected = True
            self._last_error = ""
            self._last_checked = time.time()
            self._persist_oauth_state_locked()
            print("[alexa] OAuth session auto-refreshed from refresh_token")
            return True
        except Exception as exc:
            self._last_error = f"OAuth refresh failed: {exc}"
            print(f"[alexa] {self._last_error}")
            return False

    async def _connect_oauth_locked(
        self,
        data: dict[str, Any],
        domain: str,
        oauth: dict[str, Any],
        cookies: dict[str, str] | None,
    ) -> None:
        refresh_token = str(oauth.get("refresh_token") or "").strip()
        exchange_diag = ""
        if refresh_token:
            fresh_cookies, exchange_diag = await self._exchange_refresh_token_for_cookies(refresh_token, domain)
            if fresh_cookies:
                await self._connect_cookies_locked(domain, fresh_cookies)
                saved = dict(data)
                saved["domain"] = domain
                saved["oauth"] = oauth
                saved["cookies"] = fresh_cookies
                self._save_auth(saved)
                return

        from alexapy import AlexaAPI, AlexaLogin

        auth_dir = self.auth_file.parent
        login = AlexaLogin(
            url=domain,
            email=str(data.get("email") or ""),
            password="",
            outputpath=lambda rel: str(auth_dir / rel),
            oauth=oauth,
            oauth_login=True,
        )
        fallback_err = ""
        try:
            await login.refresh_access_token()
            await login.exchange_token_for_cookies()
        except Exception as exc:
            fallback_err = str(exc)
        await login.login(cookies=cookies)
        ok = await login.test_loggedin()
        self._last_checked = time.time()
        if not ok:
            await login.close()
            self._connected = False
            detail = exchange_diag or fallback_err
            suffix = f" ({detail})" if detail else ""
            self._last_error = f"OAuth refresh_token rejected or expired{suffix}."
            raise RuntimeError(self._last_error)

        self._login = login
        self._connected = True
        self._last_error = ""
        self._customer_id = getattr(login, "customer_id", "") or ""
        self._persist_oauth_state_locked()
        raw_devices = await AlexaAPI.get_devices(login)
        if isinstance(raw_devices, dict):
            self._ingest_devices(raw_devices.get("devices") or [])
        elif isinstance(raw_devices, list):
            self._ingest_devices(raw_devices)

    async def _fetch_devices_direct_locked(self, *, _retried_oauth: bool = False) -> None:
        session, headers, domain = self._active_session()
        async with session.get(
            f"https://alexa.{domain}/api/devices-v2/device?cached=false",
            headers=headers,
            allow_redirects=False,
        ) as resp:
            if resp.status in (401, 403):
                if not _retried_oauth and await self._try_refresh_oauth_locked():
                    await self._fetch_devices_direct_locked(_retried_oauth=True)
                    return
                self._connected = False
                self._last_error = f"Alexa devices API returned HTTP {resp.status}; session expired."
                raise RuntimeError(self._last_error)
            data = await resp.json()
            self._ingest_devices((data or {}).get("devices") or [])

    async def refresh_devices(self) -> list[dict[str, Any]]:
        async with self._lock:
            if not self._connected:
                return []
            if self._direct_session is not None:
                await self._fetch_devices_direct_locked()
            elif self._login is not None:
                from alexapy import AlexaAPI

                try:
                    raw_devices = await AlexaAPI.get_devices(self._login)
                except Exception:
                    if not await self._try_refresh_oauth_locked():
                        raise
                    raw_devices = await AlexaAPI.get_devices(self._login)
                if isinstance(raw_devices, dict):
                    self._ingest_devices(raw_devices.get("devices") or [])
                elif isinstance(raw_devices, list):
                    self._ingest_devices(raw_devices)
            return list(self._devices)

    def _ingest_devices(self, device_list: list[Any]) -> None:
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
            if family not in ("ECHO", "ROOK", "KNIGHT", "WHA", "TABLET", "FIRE_TV") and "AUDIO_PLAYER" not in caps:
                continue
            owner_id = str(d.get("deviceOwnerCustomerId") or "")
            if owner_id and not self._customer_id:
                self._customer_id = owner_id
            cluster_members = list(d.get("clusterMembers") or [])
            parsed.append(
                {
                    "id": serial,
                    "name": str(d.get("accountName") or serial),
                    "family": family or "ECHO",
                    "is_group": family == "WHA" or bool(cluster_members),
                    "online": bool(d.get("online", True)),
                    "device_type": str(d.get("deviceType") or ""),
                    "customer_id": owner_id or self._customer_id,
                    "cluster_members": cluster_members,
                }
            )
            by_id[serial] = d

        parsed.sort(key=lambda x: (not x["is_group"], not x["online"], x["name"].lower()))
        self._devices = parsed
        self._devices_by_id = by_id

    async def _post_np_command_single(
        self,
        dev: dict[str, Any],
        payload: dict[str, Any],
    ) -> tuple[bool, int]:
        serial = str(dev.get("serialNumber") or "")
        dtype = str(dev.get("deviceType") or "")
        if not serial or not dtype:
            return False, 0
        session, headers, domain = self._active_session()
        headers["Content-Type"] = "application/json; charset=UTF-8"
        url = (
            f"https://alexa.{domain}/api/np/command"
            f"?deviceSerialNumber={serial}&deviceType={dtype}"
        )
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status in (401, 403):
                self._connected = False
                self._last_error = f"Alexa returned {resp.status}; session likely expired."
                return False, resp.status
            if resp.status == 429:
                self._last_error = "Alexa API 429: Rate exceeded. Wait 15-60s and retry."
                return False, resp.status
            if resp.status >= 400:
                text = await resp.text()
                self._last_error = f"Alexa np/command {resp.status}: {text[:160]}"
                return False, resp.status
            self._last_error = ""
            return True, resp.status

    async def _post_np_command(self, device_id: str, payload: dict[str, Any]) -> bool:
        """Send low-overhead media/volume command via /api/np/command (avoids behaviors 429)."""
        async with self._lock:
            self.last_np_fanned_out = False
            if not self._connected:
                return False
            if time.monotonic() < self._np_disabled_until:
                return False
            try:
                dev = self._resolve_device(device_id)
                ok, status = await self._post_np_command_single(dev, payload)
                if ok:
                    return True
                # Stereo Pairs / WHA groups often return 404 "No routes found" on /api/np/command;
                # fan out to the physical clusterMembers instead (still zero behaviors 429 quota).
                if status == 404:
                    serial = str(dev.get("serialNumber") or device_id)
                    members = self.cluster_member_ids(serial)
                    any_ok = False
                    if members:
                        self.last_np_fanned_out = True
                        is_pause = payload.get("type") == "PauseCommand"
                        print(
                            f"[alexa] np/command 404 on group={serial[-10:]}; "
                            f"trying clusterMembers={[m[-10:] for m in members]}"
                        )
                        for member_id in members:
                            mdev = self._devices_by_id.get(member_id)
                            if not mdev:
                                continue
                            mok, mstatus = await self._post_np_command_single(mdev, payload)
                            print(
                                f"[alexa] np member={member_id[-10:]} "
                                f"type={payload.get('type')} ok={mok} status={mstatus}"
                            )
                            if mok:
                                any_ok = True
                                if not is_pause:
                                    break
                        if any_ok:
                            self._last_error = ""
                            return True
                    # Endpoint returned 404 on both group and members; pause probing it for 5m
                    self._np_disabled_until = time.monotonic() + 300.0
                    print("[alexa] np/command returned 404; skipping np/command for 300s")
                return False
            except Exception as exc:
                self._last_error = str(exc)
                return False

    async def _post_sequence(
        self,
        device: dict[str, Any],
        op_type: str,
        op_payload: dict[str, Any],
        *,
        _retried_oauth: bool = False,
    ) -> None:
        if not self._connected:
            raise RuntimeError("Alexa bridge not connected")

        now = time.monotonic()
        if now < self._behavior_cooldown_until:
            wait_left = int(self._behavior_cooldown_until - now) + 1
            raise RuntimeError(
                f"Alexa API 429 cooldown ({wait_left}s left). Say 'Alexa, open {self.skill_invocation}' to start by voice."
            )

        # Gentle pacing reduces Amazon /api/behaviors/preview 429 throttling
        gap = 1.5 - (now - self._last_behavior_ts)
        if gap > 0:
            await asyncio.sleep(gap)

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
        session, headers, domain = self._active_session()
        headers["Content-Type"] = "application/json; charset=UTF-8"

        url = f"https://alexa.{domain}/api/behaviors/preview"
        self._last_behavior_ts = time.monotonic()
        async with session.post(url, json=body, headers=headers) as resp:
            if resp.status in (401, 403):
                if not _retried_oauth and await self._try_refresh_oauth_locked():
                    await self._post_sequence(device, op_type, op_payload, _retried_oauth=True)
                    return
                self._connected = False
                self._last_error = f"Alexa returned {resp.status}; session likely expired."
                raise RuntimeError(self._last_error)
            if resp.status == 429:
                retry_after = resp.headers.get("Retry-After", "")
                text = await resp.text()
                try:
                    cooldown = min(120.0, max(15.0, float(retry_after)))
                except ValueError:
                    cooldown = 15.0
                self._behavior_cooldown_until = time.monotonic() + cooldown
                print(
                    f"[alexa] 429 on {op_type} retry_after={retry_after!r} "
                    f"cooldown={int(cooldown)}s body={text[:160]!r}"
                )
                raise RuntimeError(
                    f"Alexa API 429: Rate exceeded (pausing triggers {int(cooldown)}s). "
                    f"Start once by voice: 'Alexa, open {self.skill_invocation}'."
                )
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
            if not self._connected:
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
                self._last_error = ""
                return True
            except Exception as exc:
                self._last_error = str(exc)
                return False

    async def trigger_resume_np(self, device_id: str) -> bool:
        return await self._post_np_command(device_id, {"type": "PlayCommand"})

    async def trigger_play(self, device_id: str) -> bool:
        # Prefer direct SkillConnections.Launch by skill ID (no NLU/song collisions)
        if self.skill_id:
            async with self._lock:
                if not self._connected:
                    self._last_error = "Alexa bridge not connected; use voice command."
                    return False
                try:
                    dev = self._resolve_device(device_id)
                    payload = {
                        "locale": self.locale,
                        "customerId": str(dev.get("deviceOwnerCustomerId") or self._customer_id),
                        "targetDevice": {
                            "deviceType": str(dev.get("deviceType") or ""),
                            "deviceSerialNumber": str(dev.get("serialNumber") or ""),
                        },
                        "connectionRequest": {
                            "uri": f"connection://AMAZON.Launch/{self.skill_id}",
                            "input": {},
                        },
                    }
                    await self._post_sequence(dev, "Alexa.Operation.SkillConnections.Launch", payload)
                    self._last_error = ""
                    return True
                except Exception as exc:
                    msg = str(exc)
                    self._last_error = msg
                    if "429" in msg or "expired" in msg:
                        return False
        return await self.send_text_command(device_id, f"ask {self.skill_invocation} to play")

    async def trigger_pause_np(self, device_id: str) -> bool:
        return await self._post_np_command(device_id, {"type": "PauseCommand"})

    async def trigger_pause_text(self, device_id: str) -> bool:
        return await self.send_text_command(device_id, self.pause_text_command)

    async def trigger_pause(self, device_id: str) -> bool:
        if await self.trigger_pause_np(device_id):
            return True
        if "429" in self._last_error:
            return False
        return await self.trigger_pause_text(device_id)

    async def trigger_next(self, device_id: str) -> bool:
        return await self._post_np_command(device_id, {"type": "NextCommand"})

    async def trigger_previous(self, device_id: str) -> bool:
        return await self._post_np_command(device_id, {"type": "PreviousCommand"})

    async def set_volume(self, device_id: str, volume_0_100: int) -> bool:
        vol = max(0, min(100, int(volume_0_100)))
        if await self._post_np_command(device_id, {"type": "VolumeLevelCommand", "volumeLevel": vol}):
            return True
        if "429" in self._last_error:
            return False
        async with self._lock:
            if not self._connected:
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
