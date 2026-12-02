"""
Headless Razer Gold login via Playwright.

The flow after submitting credentials is not a single predictable page: Razer
may show a newsletter popup, a new terms-and-conditions modal, a 2FA prompt,
or go straight to the logged-in header -- in any order, at any time. So rather
than a fixed sequence of waits, this polls for whichever of those states is on
screen and reacts, until it either sees the logged-in profile element or runs
out of time.

On success the cookie jar is written to the account's session directory;
`accounts.razer.session` turns that back into API calls later.
"""

import json
import logging
import shutil
import time
from pathlib import Path

import pyotp
from django.conf import settings

logger = logging.getLogger(__name__)

# The element that only renders once Razer considers you signed in.
LOGGED_IN_SELECTOR = "div.component-profile.is-logged-in"

TWO_FA_SELECTOR = (
    'input[autocomplete="one-time-code"], '
    'input[name="code"], '
    ".TwoFactorAuthentication input"
)


class LoginError(RuntimeError):
    """Login did not complete. The message is safe to show the user."""


def session_dir_for(account) -> Path:
    """Stable per-account session folder, so re-logins reuse the same path."""
    root = Path(settings.RAZER_SESSION_ROOT)
    return root / f"account_{account.pk}"


def login(account) -> str:
    """
    Log `account` into Razer Gold and save its cookies.

    Returns the session directory as a string. Raises LoginError on failure,
    leaving a screenshot in the session directory to diagnose from.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - environment problem
        raise LoginError(
            "Playwright is not installed. Run: pip install playwright && "
            "playwright install chromium"
        ) from exc

    email = account.email
    password = account.password
    totp_secret = account.auth_key
    region_url = account.region_url

    if not password:
        raise LoginError(
            "No usable password stored for this account. Re-enter it "
            "(the encryption key may have changed since it was saved)."
        )

    session_dir = session_dir_for(account)
    if session_dir.exists():
        shutil.rmtree(session_dir, ignore_errors=True)
    session_dir.mkdir(parents=True, exist_ok=True)

    logger.info("Login starting for %s (headless=%s)", email, settings.RAZER_HEADLESS)

    captured_token = None

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=settings.RAZER_HEADLESS,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )
        context = browser.new_context(
            user_agent=settings.RAZER_USER_AGENT,
            viewport={"width": 1366, "height": 820},
            locale="en-US",
        )
        # Headless Chromium otherwise advertises itself through navigator.webdriver.
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        page = context.new_page()

        def on_response(response):
            nonlocal captured_token
            if (
                "services/sso" in response.url
                and response.request.method == "POST"
                and response.status == 200
            ):
                try:
                    token = response.json().get("access_token")
                except Exception:
                    return
                if token:
                    captured_token = token

        page.on("response", on_response)

        try:
            page.goto(region_url, wait_until="domcontentloaded", timeout=60_000)

            _dismiss_cookie_banner(page)
            _submit_credentials(page, email, password)
            _settle_post_login(page, totp_secret)

            cookies = context.cookies()
            if not cookies:
                raise LoginError("Login looked successful but no cookies were set.")

            (session_dir / "razer_cookies.json").write_text(
                json.dumps(cookies, indent=2), encoding="utf-8"
            )
            if captured_token:
                (session_dir / "razer_token.txt").write_text(
                    captured_token, encoding="utf-8"
                )

            logger.info("Login succeeded for %s (%d cookies)", email, len(cookies))
            return str(session_dir)

        except LoginError:
            _save_failure_artifacts(page, session_dir)
            raise
        except Exception as exc:
            _save_failure_artifacts(page, session_dir)
            logger.exception("Unexpected login failure for %s", email)
            raise LoginError(f"Login failed: {exc}") from exc
        finally:
            try:
                context.close()
                browser.close()
            except Exception:
                pass


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------
def _dismiss_cookie_banner(page):
    """Best effort. Absence of the banner is the normal case, not an error."""
    try:
        button = page.get_by_role("button", name="Accept All")
        button.wait_for(state="visible", timeout=5_000)
        button.click()
        logger.debug("Cookie banner accepted")
    except Exception:
        logger.debug("No cookie banner shown")


def _submit_credentials(page, email, password):
    try:
        page.click('a[aria-label*="Log in"]', timeout=20_000)
    except Exception as exc:
        raise LoginError(
            "Could not find the Log in link on the storefront. Check the "
            "region URL is reachable."
        ) from exc

    try:
        page.wait_for_selector("#input-login-email", state="visible", timeout=20_000)
    except Exception as exc:
        raise LoginError("The Razer ID login form never appeared.") from exc

    page.click("#input-login-email")
    page.type("#input-login-email", email, delay=40)
    page.click("#input-login-password")
    page.type("#input-login-password", password, delay=40)
    page.click("#btn-log-in")


def _settle_post_login(page, totp_secret):
    """
    Poll for whatever Razer puts on screen until we are logged in.

    The success check is last on purpose: while a modal overlays the page the
    profile element can already be in the DOM, and clicking through the modals
    first keeps the saved session clean.
    """
    deadline = time.time() + settings.RAZER_LOGIN_TIMEOUT
    two_fa_attempted = False
    last_seen = "nothing yet"

    while time.time() < deadline:
        # Newsletter / promo popup.
        if _visible(page, "#btn-skip"):
            last_seen = "newsletter popup"
            _click_through(page, "#btn-skip")
            continue

        # New terms and conditions modal.
        if _visible(page, "#btn-accept"):
            last_seen = "terms modal"
            _click_through(page, "#btn-accept")
            continue

        # Wrong credentials -- fail fast rather than burn the whole timeout.
        error_text = _login_error_text(page)
        if error_text:
            raise LoginError(f"Razer rejected the sign-in: {error_text}")

        # Two-factor prompt.
        if _visible(page, TWO_FA_SELECTOR):
            last_seen = "2FA prompt"
            if not totp_secret:
                raise LoginError(
                    "This account asked for a 2FA code but no TOTP secret is "
                    "stored for it. Add the authenticator key to the account."
                )
            if two_fa_attempted:
                raise LoginError(
                    "The 2FA code was rejected. Check the stored TOTP secret."
                )
            two_fa_attempted = True
            _enter_totp(page, totp_secret)
            continue

        if _visible(page, LOGGED_IN_SELECTOR):
            return

        page.wait_for_timeout(1_000)

    raise LoginError(
        "Timed out waiting for the signed-in state "
        f"(last thing seen: {last_seen}). A screenshot was saved."
    )


def _enter_totp(page, secret):
    code = pyotp.TOTP(secret).now()
    field = page.locator(TWO_FA_SELECTOR).first
    field.click()
    page.keyboard.type(code, delay=60)
    for label in ("Verify", "Next", "Submit", "Continue"):
        button = page.locator(f'button:has-text("{label}")').first
        try:
            if button.is_visible():
                button.click(force=True)
                break
        except Exception:
            continue
    page.wait_for_timeout(3_000)


def _login_error_text(page):
    """Read Razer's inline validation message, if one is showing."""
    for selector in (
        ".input-error-message",
        ".rz-alert--danger",
        '[class*="error-message"]',
    ):
        try:
            node = page.locator(selector).first
            if node.is_visible():
                text = (node.inner_text() or "").strip()
                if text:
                    return text[:300]
        except Exception:
            continue
    return None


def _visible(page, selector) -> bool:
    try:
        return page.locator(selector).first.is_visible()
    except Exception:
        return False


def _click_through(page, selector):
    """force=True gets past Razer's animation classes intercepting the click."""
    try:
        page.locator(selector).first.click(force=True)
        page.wait_for_timeout(1_500)
    except Exception as exc:
        logger.warning("Could not click %s: %s", selector, exc)
        page.wait_for_timeout(1_000)


def _save_failure_artifacts(page, session_dir: Path):
    try:
        page.screenshot(path=str(session_dir / "login_failure.png"), full_page=True)
        (session_dir / "login_failure.html").write_text(
            page.content(), encoding="utf-8"
        )
    except Exception:
        logger.debug("Could not save login failure artifacts", exc_info=True)
