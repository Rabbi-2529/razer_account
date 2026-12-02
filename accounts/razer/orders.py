"""
Pulling Razer transaction history into the local Order table.

Razer's history endpoint returns newest-first pages with a TotalCount, and has
no date-range parameter -- so a sync walks pages until it has everything it
needs, and date filtering happens locally against the synced rows. That is
also why syncing to the database is worth it at all: once the rows are here,
"was there an order today?" is one indexed query instead of an API round trip.
"""

import logging
from datetime import datetime, timezone as dt_timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..models import Order, SyncRun
from .session import SessionError, authenticated_session

logger = logging.getLogger(__name__)

HISTORY_URL = "https://gold.razer.com/api/transactions/history"
DETAIL_URL = "https://gold.razer.com/api/webshopv2/{txn}"
GOLD_BALANCE_URL = "https://gold.razer.com/api/gold/balance"
SILVER_WALLET_URL = "https://gold.razer.com/api/silver/wallet"


class SyncError(RuntimeError):
    """A sync could not be completed. The message is safe to show the user."""


# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------
def _parse_amount(value) -> Decimal:
    """
    Coerce an API amount to 2 decimal places.

    ROUND_HALF_UP rather than Decimal's default banker's rounding: these are
    money figures people cross-check against a Razer receipt, and 12.345
    reading back as 12.34 looks like a bug even when it is statistically
    tidier.
    """
    if value in (None, ""):
        return Decimal("0.00")
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0.00")


def _parse_datetime(value):
    """
    Razer sends ISO-ish timestamps, sometimes without a timezone.

    A naive value is read as UTC rather than as local time: the API reports in
    UTC, and guessing the server's zone would silently shift every row by
    hours and break "created today".
    """
    if not value:
        return None

    text = str(value).strip().replace("Z", "+00:00")
    parsed = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue

    if parsed is None:
        logger.warning("Unparseable txnDate from Razer: %r", value)
        return None

    if timezone.is_naive(parsed):
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    return parsed


def _row_to_fields(row: dict) -> dict:
    return {
        "txn_date": _parse_datetime(row.get("txnDate")),
        "description": (row.get("description") or "")[:500],
        "amount": _parse_amount(row.get("amount")),
        "currency_code": (row.get("currencyCode") or "")[:10],
        "status": Order.normalize_status(row.get("status")),
        "status_description": (row.get("statusDescription") or "")[:255],
        "txn_tab_type": (str(row.get("txnTabType") or ""))[:80],
        "payment_method": (row.get("paymentMethod") or "")[:160],
        "region_id": row.get("regionId"),
        "raw": row,
        "synced_at": timezone.now(),
    }


# --------------------------------------------------------------------------
# API calls
# --------------------------------------------------------------------------
def fetch_history_page(session, headers, page=1, page_size=100):
    """Fetch one page. Returns (rows, total_count)."""
    params = {"page": page, "pageSize": page_size}
    try:
        resp = session.get(HISTORY_URL, headers=headers, params=params, timeout=30)
    except requests.RequestException as exc:
        raise SyncError(f"Could not reach Razer: {exc}") from exc

    if resp.status_code == 401:
        raise SyncError(
            "Razer rejected the session (401). Log the account in again."
        )
    if resp.status_code != 200:
        raise SyncError(
            f"History API returned HTTP {resp.status_code}: {resp.text[:200]}"
        )

    try:
        data = resp.json()
    except ValueError as exc:
        raise SyncError("History API returned a non-JSON body") from exc

    return (data.get("Transactions") or []), int(data.get("TotalCount") or 0)


def fetch_order_detail(account, txn_num):
    """Fetch the per-order detail payload (voucher codes, PINs, line items)."""
    try:
        session, headers = authenticated_session(account)
    except SessionError as exc:
        raise SyncError(str(exc)) from exc

    headers = dict(headers)
    headers["Referer"] = (
        f"https://gold.razer.com/global/en/gold/purchase/transaction/{txn_num}"
    )
    headers["Authorization"] = f"Bearer {headers.get('x-razer-accesstoken', '')}"

    try:
        resp = session.get(
            DETAIL_URL.format(txn=txn_num), headers=headers, timeout=30
        )
    except requests.RequestException as exc:
        raise SyncError(f"Could not reach Razer: {exc}") from exc

    if resp.status_code != 200:
        raise SyncError(f"Detail API returned HTTP {resp.status_code}")

    try:
        return resp.json()
    except ValueError as exc:
        raise SyncError("Detail API returned a non-JSON body") from exc


def fetch_balances(account):
    """Best-effort wallet balances. Returns {'gold': Decimal, 'silver': Decimal}."""
    session, headers = authenticated_session(account)
    out = {"gold": Decimal("0.00"), "silver": Decimal("0.00")}

    try:
        resp = session.get(GOLD_BALANCE_URL, headers=headers, timeout=15)
        if resp.status_code == 200:
            total = (resp.json().get("walletGold") or {}).get("totalGold", 0)
            out["gold"] = _parse_amount(total)
    except (requests.RequestException, ValueError):
        logger.debug("Gold balance lookup failed", exc_info=True)

    try:
        resp = session.get(SILVER_WALLET_URL, headers=headers, timeout=15)
        if resp.status_code == 200:
            wallet = resp.json().get("WalletSilver") or {}
            total = wallet.get("TotalSilver", wallet.get("BonusSilver", 0))
            out["silver"] = _parse_amount(total)
    except (requests.RequestException, ValueError):
        logger.debug("Silver balance lookup failed", exc_info=True)

    return out


# --------------------------------------------------------------------------
# Sync
# --------------------------------------------------------------------------
def sync_account_orders(
    account, max_pages=None, page_size=None, stop_when_known=False, since_date=None
):
    """
    Pull transaction history for one account into the Order table.

    `stop_when_known=True` stops at the first page where every row already
    exists locally -- right for a frequent refresh, wrong for a first import,
    so the default walks the full history.

    `since_date` (a local date) bounds how far back the walk goes: history is
    newest-first, so once a row older than `since_date` is seen there is nothing
    new below it and the walk stops, leaving older saved rows untouched. "Sync
    all" passes the *previous* sync's date, so a refresh re-reads from the last
    sync forward -- catching any day that was skipped -- without re-fetching
    older history that can no longer change. With no `since_date` (a first
    import) the full history is walked, subject to `stop_when_known`.

    Returns the SyncRun record. Raises SyncError on failure (after recording
    the failed run, so the dashboard can show why).
    """
    max_pages = max_pages or settings.RAZER_SYNC_MAX_PAGES
    page_size = page_size or settings.RAZER_SYNC_PAGE_SIZE
    cutoff = since_date

    run = SyncRun.objects.create(account=account)

    def finish(success, message, pages=0, created=0, updated=0):
        run.success = success
        run.message = (message or "")[:2000]
        run.pages_fetched = pages
        run.orders_created = created
        run.orders_updated = updated
        run.finished_at = timezone.now()
        run.save()
        return run

    try:
        session, headers = authenticated_session(account)
    except SessionError as exc:
        account.mark_error(str(exc))
        finish(False, str(exc))
        raise SyncError(str(exc)) from exc

    created_total = 0
    updated_total = 0
    pages_done = 0

    try:
        page = 1
        while page <= max_pages:
            rows, total_count = fetch_history_page(
                session, headers, page=page, page_size=page_size
            )
            pages_done += 1

            if not rows:
                break

            created, updated, all_known, reached_old = _upsert_rows(
                account, rows, cutoff
            )
            created_total += created
            updated_total += updated

            if reached_old:
                logger.info(
                    "Sync for %s stopped at page %d: reached orders older than %s",
                    account.email, page, cutoff,
                )
                break

            if stop_when_known and all_known:
                logger.info(
                    "Sync for %s stopped at page %d: nothing new", account.email, page
                )
                break

            if total_count and page * page_size >= total_count:
                break
            page += 1

    except SyncError as exc:
        account.mark_error(str(exc))
        finish(False, str(exc), pages_done, created_total, updated_total)
        raise
    except Exception as exc:
        logger.exception("Unexpected sync failure for %s", account.email)
        account.mark_error(str(exc))
        finish(False, str(exc), pages_done, created_total, updated_total)
        raise SyncError(f"Sync failed: {exc}") from exc

    account.status = account.STATUS_ONLINE
    account.last_sync_at = timezone.now()
    account.last_error = ""
    account.save(
        update_fields=["status", "last_sync_at", "last_error", "updated_at"]
    )

    message = (
        f"{created_total} new, {updated_total} updated "
        f"across {pages_done} page(s)."
    )
    logger.info("Sync for %s: %s", account.email, message)
    return finish(True, message, pages_done, created_total, updated_total)


def _upsert_rows(account, rows, cutoff=None):
    """
    Write a page of history rows.

    Returns (created, updated, all_known, reached_old):
      - all_known says every row on the page already existed, which is how an
        incremental sync knows to stop.
      - reached_old says a row older than `cutoff` (a local date) was seen and
        skipped; a today-only sync uses it to stop walking into past days.
    """
    created = 0
    updated = 0
    seen_any_new = False
    reached_old = False

    with transaction.atomic():
        for row in rows:
            txn_num = (row.get("txnNum") or "").strip()
            if not txn_num:
                continue

            fields = _row_to_fields(row)
            if fields["txn_date"] is None:
                # Without a timestamp the row cannot be date-filtered, which is
                # the whole point of the table. Skip it loudly instead of
                # storing something that would silently never match a filter.
                logger.warning(
                    "Skipping txn %s for %s: no usable date", txn_num, account.email
                )
                continue

            if cutoff is not None:
                local_date = timezone.localtime(fields["txn_date"]).date()
                if local_date < cutoff:
                    # Older than the day being synced. Leave the row that is
                    # already saved untouched and flag that we have run past the
                    # window -- the caller stops here.
                    reached_old = True
                    continue

            _, was_created = Order.objects.update_or_create(
                account=account, txn_num=txn_num, defaults=fields
            )
            if was_created:
                created += 1
                seen_any_new = True
            else:
                updated += 1

    return created, updated, not seen_any_new, reached_old
