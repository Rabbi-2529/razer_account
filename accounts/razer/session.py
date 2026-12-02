"""
Turning a saved Playwright cookie jar back into an authenticated
`requests.Session` plus a fresh access token.

Razer's web APIs want three things on every call: the cookies, a short-lived
access token, and the account's Razer UUID. The cookies live on disk after a
successful login; the token and UUID are minted from those cookies by posting
to the SSO endpoint, which is why a session keeps working for days without
replaying the password.
"""

import json
import logging
from pathlib import Path

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

COOKIE_FILENAME = "razer_cookies.json"
TOKEN_FILENAME = "razer_token.txt"

SSO_URL = "https://oauth2.razer.com/services/sso"


class SessionError(RuntimeError):
    """Raised when a usable session cannot be built for an account."""


def cookie_file_for(session_path) -> Path:
    """Accept either a session directory or a direct path to the cookie file."""
    path = Path(session_path)
    if path.is_dir():
        return path / COOKIE_FILENAME
    return path


def load_requests_session(session_path) -> requests.Session:
    """Build a requests.Session carrying the cookies saved at login."""
    cookie_file = cookie_file_for(session_path)
    if not cookie_file.exists():
        raise SessionError(f"No saved cookies at {cookie_file}")

    try:
        cookies = json.loads(cookie_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SessionError(f"Cookie file unreadable: {exc}") from exc

    if not cookies:
        raise SessionError("Cookie file is empty")

    session = requests.Session()
    for cookie in cookies:
        name, value = cookie.get("name"), cookie.get("value")
        if not name or value is None:
            continue
        session.cookies.set(
            name, value, domain=cookie.get("domain", ".razer.com")
        )
    return session


def refresh_token(session: requests.Session):
    """
    Exchange the session cookies for a fresh access token and Razer UUID.

    Returns (access_token, razer_uuid). Raises SessionError when the cookies
    are no longer good, which is the signal to log in again.
    """
    headers = {
        "accept": "application/json, text/plain, */*",
        "content-type": "application/x-www-form-urlencoded",
        "origin": "https://razerid.razer.com",
        "referer": "https://razerid.razer.com/",
        "user-agent": settings.RAZER_USER_AGENT,
    }
    payload = {"client_id": settings.RAZER_SSO_CLIENT_ID, "scope": "sso cop"}

    try:
        resp = session.post(SSO_URL, data=payload, headers=headers, timeout=20)
    except requests.RequestException as exc:
        raise SessionError(f"SSO request failed: {exc}") from exc

    if resp.status_code != 200:
        raise SessionError(
            f"SSO refused the saved cookies (HTTP {resp.status_code}). "
            "The session has expired -- log the account in again."
        )

    try:
        data = resp.json()
    except ValueError as exc:
        raise SessionError("SSO returned a non-JSON body") from exc

    token, uuid = data.get("access_token"), data.get("uuid")
    if not token:
        raise SessionError("SSO response carried no access_token")
    return token, uuid


def api_headers(session: requests.Session, access_token: str, razer_uuid: str) -> dict:
    """The header set Razer's gold APIs expect."""
    cookie_string = "; ".join(f"{c.name}={c.value}" for c in session.cookies)
    return {
        "User-Agent": settings.RAZER_USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "x-razer-accesstoken": access_token,
        "x-razer-razerid": razer_uuid or "",
        "x-razer-language": "en",
        "Cookie": cookie_string,
        "Origin": "https://gold.razer.com",
        "Referer": "https://gold.razer.com/global/en",
    }


def authenticated_session(account):
    """
    One call to get everything an API request needs for an account.

    Returns (session, headers). Raises SessionError with a message fit to show
    the user when the account needs a fresh login.
    """
    if not account.session_path:
        raise SessionError("This account has never been logged in.")

    session = load_requests_session(account.session_path)
    token, uuid = refresh_token(session)
    return session, api_headers(session, token, uuid)
