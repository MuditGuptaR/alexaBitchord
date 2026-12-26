"""Optional local CLI helper to generate alexa_auth.json for the relay Settings panel.

Run locally where you can enter OTP/2FA if Amazon prompts for it:
    pip install alexapy
    python login_amazon.py --domain amazon.in --email you@example.com

Then paste the generated `alexa_auth.json` into the web player's Settings dialog
(or copy it to `/app/data/alexa_auth.json` in the VPS Docker volume).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
from pathlib import Path


async def run_login(domain: str, email: str, password: str, otp: str, out_file: Path) -> None:
    from alexapy import AlexaLogin

    work_dir = out_file.parent
    work_dir.mkdir(parents=True, exist_ok=True)
    login = AlexaLogin(
        url=domain,
        email=email,
        password=password,
        outputpath=lambda rel: str(work_dir / rel),
        oauth_login=True,
    )
    try:
        await login.login(data={"otpCode": otp} if otp else None)
        if not await login.test_loggedin():
            code = input("Enter Amazon 2FA / OTP code (if prompted, else press Enter): ").strip()
            await login.login(data={"otpCode": code} if code else None)
        if not await login.test_loggedin():
            raise SystemExit(
                "Login did not complete (Amazon may have shown a CAPTCHA). "
                "Export cookies from amazon.in in your browser (e.g. Cookie-Editor JSON) "
                "and paste them into the web player Settings panel instead."
            )

        cookies: dict[str, str] = {}
        session = getattr(login, "session", None) or getattr(login, "_session", None)
        if session is not None:
            for c in session.cookie_jar:
                cookies[c.key] = c.value

        payload = {
            "domain": domain,
            "email": email,
            "cookies": cookies,
        }
        refresh_token = getattr(login, "refresh_token", None)
        access_token = getattr(login, "access_token", None)
        if refresh_token:
            oauth_obj: dict[str, object] = {
                "refresh_token": refresh_token,
                "access_token": access_token or "",
            }
            for attr in ("mac_dms", "device_info", "expires_in"):
                val = getattr(login, attr, None)
                if val is not None:
                    oauth_obj[attr] = val
            payload["oauth"] = oauth_obj
        out_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"Saved {out_file}. Paste its contents into the relay Settings panel (do NOT commit it to git).")
    finally:
        await login.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate alexa_auth.json for alexaBitchord")
    parser.add_argument("--domain", default="amazon.in", help="Amazon marketplace domain (default: amazon.in)")
    parser.add_argument("--email", required=True, help="Amazon account email")
    parser.add_argument("--otp", default="", help="Optional 2FA OTP code")
    parser.add_argument("--out", default="alexa_auth.json", help="Output JSON path")
    args = parser.parse_args()
    password = getpass.getpass("Amazon password: ")
    asyncio.run(run_login(args.domain, args.email, password, args.otp, Path(args.out).resolve()))


if __name__ == "__main__":
    main()
