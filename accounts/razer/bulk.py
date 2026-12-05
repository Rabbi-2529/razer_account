"""
Bulk login and balance refresh across many accounts.

Each Razer login drives a real headless Chromium and takes tens of seconds,
so running "log in all accounts" inline in the web request would blow past the
proxy timeout and, worse, launch a browser per account at once -- enough to
exhaust memory on a modest server.

So bulk work runs in a single background daemon thread that processes accounts
**one at a time**. The web request returns immediately; the account list shows
each account flip from "Logging in" to Online/Error as the thread advances,
and the page auto-refreshes while any are still in flight.

This is deliberately not Celery. For a hands-on admin tool with a handful of
accounts, a background thread is the honest amount of machinery. The trade-off:
if a Gunicorn worker is recycled mid-run the thread dies with it, leaving the
remaining accounts offline -- clicking the button again simply resumes them.
"""

import logging
import threading

from django.db import connection
from django.utils import timezone

from ..models import Order, RazerAccount
from . import orders as order_service
from .login import LoginError, login as razer_login

logger = logging.getLogger(__name__)

# Guards against two overlapping bulk runs touching the same account.
_lock = threading.Lock()
_active = set()


def _refresh_balances(account):
    """Best effort: a balance read must never fail a login that worked."""
    try:
        balances = order_service.fetch_balances(account)
        account.set_balances(balances["gold"], balances["silver"])
        return True
    except Exception:
        logger.debug("Balance refresh failed for %s", account.email, exc_info=True)
        return False


def _login_one(account):
    try:
        session_path = razer_login(account)
    except LoginError as exc:
        account.mark_error(str(exc))
        logger.warning("Bulk login failed for %s: %s", account.email, exc)
        return False
    except Exception as exc:  # pragma: no cover - unexpected driver failure
        account.mark_error(f"Unexpected error: {exc}")
        logger.exception("Bulk login crashed for %s", account.email)
        return False

    account.mark_online(session_path)
    _refresh_balances(account)
    return True


def _run(account_ids, do_login, do_balance, label):
    """Thread body. Owns its own DB connection and releases it at the end."""
    logged_in = failed = balances = 0
    try:
        for account_id in account_ids:
            try:
                account = RazerAccount.objects.get(pk=account_id)
            except RazerAccount.DoesNotExist:
                continue

            if do_login:
                account.mark_logging_in()
                if _login_one(account):
                    logged_in += 1
                    balances += 1
                else:
                    failed += 1
            elif do_balance:
                if not account.is_logged_in:
                    continue
                if _refresh_balances(account):
                    balances += 1
                else:
                    failed += 1

        logger.info(
            "Bulk %s done: %d logged in, %d balances, %d failed",
            label, logged_in, balances, failed,
        )
    finally:
        with _lock:
            _active.difference_update(account_ids)
        # A background thread gets its own connection; close it so it is not
        # held open for the life of the worker process.
        connection.close()


def start_bulk_login(accounts):
    """
    Kick off a background login for `accounts` (a queryset or list).

    Returns the number of accounts actually queued (those not already in a
    running batch). Marks them "Logging in" up front so the UI reflects it on
    the very next page load, before the thread has reached them.
    """
    ids = [a.pk for a in accounts]
    with _lock:
        ids = [i for i in ids if i not in _active]
        _active.update(ids)

    if not ids:
        return 0

    # Flip them all to "Logging in" immediately; the thread works through them.
    RazerAccount.objects.filter(pk__in=ids).update(
        status=RazerAccount.STATUS_LOGGING_IN
    )

    thread = threading.Thread(
        target=_run,
        args=(ids, True, True, "login"),
        name="razer-bulk-login",
        daemon=True,
    )
    thread.start()
    return len(ids)


def start_bulk_balance(accounts):
    """Background balance refresh for already-logged-in accounts."""
    ids = [a.pk for a in accounts if a.is_logged_in]
    with _lock:
        ids = [i for i in ids if i not in _active]
        _active.update(ids)

    if not ids:
        return 0

    thread = threading.Thread(
        target=_run,
        args=(ids, False, True, "balance"),
        name="razer-bulk-balance",
        daemon=True,
    )
    thread.start()
    return len(ids)


# --------------------------------------------------------------------------
# Bulk sync (new orders since each account's last sync)
# --------------------------------------------------------------------------
def _sync_one(account):
    """
    Sync one account's new orders. Returns (created, updated); never raises.

    The walk goes back to the *previous* sync's day (not just today), so an
    order placed on a day the user did not sync is still picked up next time.
    A never-synced account gets a full walk.
    """
    since = None
    if account.last_sync_at:
        since = timezone.localtime(account.last_sync_at).date()
    try:
        run = order_service.sync_account_orders(
            account, stop_when_known=True, since_date=since
        )
        return run.orders_created, run.orders_updated
    except order_service.SyncError as exc:
        logger.warning("Bulk sync failed for %s: %s", account.email, exc)
    except Exception:  # pragma: no cover - unexpected failure
        logger.exception("Bulk sync crashed for %s", account.email)
    return 0, 0


def _run_sync(account_ids):
    """Thread body for a bulk sync. One account at a time; owns its connection."""
    synced = created = updated = 0
    try:
        for account_id in account_ids:
            try:
                account = RazerAccount.objects.get(pk=account_id)
            except RazerAccount.DoesNotExist:
                continue
            if not account.is_logged_in:
                continue
            new, upd = _sync_one(account)
            synced += 1
            created += new
            updated += upd

        logger.info(
            "Bulk sync done: %d account(s), %d new, %d updated",
            synced, created, updated,
        )
    finally:
        with _lock:
            _active.difference_update(account_ids)
        # Release this thread's own DB connection, as the login/balance runs do.
        connection.close()


def start_bulk_sync(accounts):
    """
    Kick off a background sync of new orders for every logged-in account.

    Like "Log in all", the web request returns immediately and the work runs in
    a single daemon thread, one account at a time. Returns the number queued.
    Each account is read back only to its previous sync (see `_sync_one`), so
    skipped days are still caught but older history is never re-fetched.
    """
    ids = [a.pk for a in accounts if a.is_logged_in]
    with _lock:
        ids = [i for i in ids if i not in _active]
        _active.update(ids)

    if not ids:
        return 0

    thread = threading.Thread(
        target=_run_sync,
        args=(ids,),
        name="razer-bulk-sync",
        daemon=True,
    )
    thread.start()
    return len(ids)


# --------------------------------------------------------------------------
# Bulk detail fetch (pull per-order detail so codes can be exported in bulk)
# --------------------------------------------------------------------------
_detail_lock = threading.Lock()
_detail_owners = set()


def _run_detail(owner_id, order_ids):
    """Fetch and store per-order detail for many orders, one at a time.

    Each stored detail carries that order's voucher / PIN codes, so afterwards
    the codes export covers them. Resumable: detail is saved per order, so a
    worker restart just means clicking the button again picks up where it left
    off (orders that already have detail are skipped).
    """
    fetched = failed = 0
    try:
        for oid in order_ids:
            try:
                order = Order.objects.select_related("account").get(pk=oid)
            except Order.DoesNotExist:
                continue
            if order.detail_raw is not None or not order.account.is_logged_in:
                continue
            try:
                order.detail_raw = order_service.fetch_order_detail(
                    order.account, order.txn_num
                )
                order.save(update_fields=["detail_raw"])
                fetched += 1
            except order_service.SyncError as exc:
                failed += 1
                logger.debug("Detail fetch failed for %s: %s", order.txn_num, exc)
            except Exception:  # pragma: no cover - unexpected failure
                failed += 1
                logger.exception("Detail fetch crashed for %s", order.txn_num)
        logger.info(
            "Bulk detail done for owner %s: %d fetched, %d failed",
            owner_id, fetched, failed,
        )
    finally:
        with _detail_lock:
            _detail_owners.discard(owner_id)
        connection.close()


def start_bulk_detail(owner, order_ids):
    """
    Background fetch of per-order detail for `order_ids`, so the codes export
    can include them. Returns the number queued, or 0 when a run is already in
    flight for this owner or there is nothing to do.
    """
    ids = list(order_ids)
    with _detail_lock:
        if owner.id in _detail_owners or not ids:
            return 0
        _detail_owners.add(owner.id)

    thread = threading.Thread(
        target=_run_detail,
        args=(owner.id, ids),
        name="razer-bulk-detail",
        daemon=True,
    )
    thread.start()
    return len(ids)
