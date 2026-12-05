import csv
import json
import logging
from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView, LogoutView
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import AccountImportForm, OrderFilterForm, RazerAccountForm
from .importer import parse_accounts, parse_uploaded_file
from .models import Order, RazerAccount, Region, SyncRun
from .razer import bulk as bulk_service
from .razer import orders as order_service
from .razer.login import LoginError, login as razer_login
from .razer.orders import SyncError

logger = logging.getLogger(__name__)


# ==========================================================================
# Auth (dashboard user, not the Razer account)
# ==========================================================================
class DashboardLoginView(LoginView):
    template_name = "auth/login.html"
    redirect_authenticated_user = True


class DashboardLogoutView(LogoutView):
    next_page = reverse_lazy("accounts:login")


# ==========================================================================
# Razer accounts
# ==========================================================================
@login_required
def account_list(request):
    accounts = (
        RazerAccount.objects.filter(owner=request.user)
        .select_related("region")
        .annotate(
            order_count=Count("orders", distinct=True),
            today_count=Count(
                "orders",
                filter=Q(orders__txn_date__date=timezone.localdate()),
                distinct=True,
            ),
        )
    )
    accounts = list(accounts)

    summary = {
        "total": len(accounts),
        "online": sum(1 for a in accounts if a.status == RazerAccount.STATUS_ONLINE),
        "logging_in": sum(1 for a in accounts if a.is_logging_in),
        "offline": sum(1 for a in accounts if a.status == RazerAccount.STATUS_OFFLINE),
        "error": sum(1 for a in accounts if a.status == RazerAccount.STATUS_ERROR),
        "gold": sum((a.gold_balance for a in accounts), Decimal("0.00")),
        "silver": sum((a.silver_balance for a in accounts), Decimal("0.00")),
    }

    # "Sync all" runs in a background thread, possibly in a different Gunicorn
    # worker than the one rendering this page, so an in-memory flag would not be
    # seen here. Each account's sync opens a SyncRun and closes it when done, so
    # an open (or just-closed) run is the cross-worker signal that a batch is
    # live. The 30-minute floor keeps a crashed, never-closed run from pinning
    # the banner on forever.
    now = timezone.now()
    sync_in_progress = (
        SyncRun.objects.filter(account__owner=request.user)
        .filter(
            Q(finished_at__isnull=True, started_at__gte=now - timedelta(minutes=30))
            | Q(finished_at__gte=now - timedelta(seconds=20))
        )
        .exists()
    )

    return render(
        request,
        "accounts/account_list.html",
        {
            "accounts": accounts,
            "summary": summary,
            "sync_in_progress": sync_in_progress,
            # While any login or sync is in flight, the page auto-refreshes so
            # the user watches accounts flip state and today's counts tick up.
            "auto_refresh": summary["logging_in"] > 0 or sync_in_progress,
            "active_nav": "accounts",
        },
    )


@login_required
def account_create(request):
    if request.method == "POST":
        form = RazerAccountForm(request.POST, owner=request.user)
        if form.is_valid():
            account = form.save()
            messages.success(
                request,
                f"Added {account.email}. Use Log in to establish its session.",
            )
            return redirect("accounts:account_list")
    else:
        form = RazerAccountForm(owner=request.user)

    return render(
        request,
        "accounts/account_form.html",
        {"form": form, "active_nav": "accounts", "is_create": True},
    )


@login_required
def account_edit(request, pk):
    account = get_object_or_404(RazerAccount, pk=pk, owner=request.user)
    if request.method == "POST":
        form = RazerAccountForm(request.POST, instance=account, owner=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, f"Updated {account.email}.")
            return redirect("accounts:account_list")
    else:
        form = RazerAccountForm(instance=account, owner=request.user)

    return render(
        request,
        "accounts/account_form.html",
        {
            "form": form,
            "account": account,
            "active_nav": "accounts",
            "is_create": False,
        },
    )


@login_required
@require_POST
def account_delete(request, pk):
    account = get_object_or_404(RazerAccount, pk=pk, owner=request.user)
    email = account.email
    account.delete()
    messages.success(request, f"Deleted {email} and its synced orders.")
    return redirect("accounts:account_list")


@login_required
@require_POST
def account_login(request, pk):
    """
    Establish a Razer session for one account.

    Playwright runs inline here, which blocks the request for up to
    RAZER_LOGIN_TIMEOUT seconds. That is acceptable for a hands-on dashboard
    and keeps the stack to Django alone; if this ever needs to run for many
    accounts at once, this is the call to move onto a worker.
    """
    account = get_object_or_404(RazerAccount, pk=pk, owner=request.user)
    wants_json = request.headers.get("x-requested-with") == "XMLHttpRequest"

    try:
        session_path = razer_login(account)
    except LoginError as exc:
        account.mark_error(str(exc))
        logger.warning("Login failed for %s: %s", account.email, exc)
        if wants_json:
            return JsonResponse({"success": False, "message": str(exc)}, status=400)
        messages.error(request, f"Login failed for {account.email}: {exc}")
        return redirect("accounts:account_list")

    account.mark_online(session_path)

    # A fresh session is the cheapest moment to read the wallet.
    try:
        balances = order_service.fetch_balances(account)
        account.gold_balance = balances["gold"]
        account.silver_balance = balances["silver"]
        account.save(update_fields=["gold_balance", "silver_balance", "updated_at"])
    except Exception:
        logger.debug("Balance refresh after login failed", exc_info=True)

    if wants_json:
        return JsonResponse(
            {"success": True, "message": f"{account.email} is logged in."}
        )
    messages.success(request, f"{account.email} is logged in.")
    return redirect("accounts:account_list")


@login_required
@require_POST
def account_sync(request, pk):
    """Pull this account's transaction history into the local table."""
    account = get_object_or_404(RazerAccount, pk=pk, owner=request.user)
    wants_json = request.headers.get("x-requested-with") == "XMLHttpRequest"
    incremental = request.POST.get("mode") == "incremental"

    try:
        run = order_service.sync_account_orders(
            account, stop_when_known=incremental
        )
    except SyncError as exc:
        if wants_json:
            return JsonResponse({"success": False, "message": str(exc)}, status=400)
        messages.error(request, f"Sync failed for {account.email}: {exc}")
        return redirect("accounts:account_list")

    detail = (
        f"{account.email}: {run.orders_created} new, "
        f"{run.orders_updated} updated."
    )
    if wants_json:
        return JsonResponse(
            {
                "success": True,
                "message": detail,
                "created": run.orders_created,
                "updated": run.orders_updated,
            }
        )
    messages.success(request, detail)
    return redirect("accounts:order_list")


@login_required
@require_POST
def sync_all(request):
    """
    Sync new orders for every logged-in account, in the background.

    The work runs in a daemon thread (one account at a time) so the request
    returns at once instead of blocking the page for the whole batch; the
    account list then polls for progress. Each account is read back only to its
    previous sync, so a day that was skipped is still picked up while older
    history (which cannot change) is not re-fetched.
    """
    accounts = RazerAccount.objects.filter(
        owner=request.user, is_active=True, status=RazerAccount.STATUS_ONLINE
    )
    if not accounts:
        messages.warning(
            request, "No logged-in accounts to sync. Log an account in first."
        )
        return redirect("accounts:account_list")

    queued = bulk_service.start_bulk_sync(accounts)
    if queued:
        messages.success(
            request,
            f"Syncing new orders for {queued} account(s) in the background, "
            "one at a time. This page refreshes as each finishes.",
        )
    else:
        messages.info(request, "Those accounts are already being synced.")
    return redirect("accounts:account_list")


# ==========================================================================
# Bulk operations: import, log in all, refresh balances
# ==========================================================================
@login_required
def account_import(request):
    """Bulk-add accounts from a pasted list or an uploaded file."""
    region_codes = list(
        Region.objects.filter(is_active=True).values_list("code", flat=True)
    )

    if request.method == "POST":
        form = AccountImportForm(request.POST, request.FILES, owner=request.user)
        if form.is_valid():
            if form.cleaned_data.get("upload"):
                records, errors = parse_uploaded_file(
                    form.cleaned_data["upload"],
                    delimiter=form.cleaned_data.get("delimiter") or "auto",
                    known_region_codes=region_codes,
                )
            else:
                records, errors = parse_accounts(
                    form.cleaned_data["pasted"],
                    delimiter=form.cleaned_data.get("delimiter") or "auto",
                    known_region_codes=region_codes,
                )

            result = _apply_import(
                request,
                records,
                default_region=form.cleaned_data.get("region"),
                update_existing=form.cleaned_data.get("update_existing"),
                login_after=form.cleaned_data.get("login_after"),
            )
            result["parse_errors"] = errors

            # Report, but stay on the page so the summary and any line errors
            # are visible rather than flashing past in a redirect.
            _flash_import_summary(request, result)
            if result["created"] or result["updated"]:
                return redirect("accounts:account_list")

            return render(
                request,
                "accounts/account_import.html",
                {"form": form, "active_nav": "accounts", "result": result},
            )
    else:
        form = AccountImportForm(owner=request.user)

    return render(
        request,
        "accounts/account_import.html",
        {"form": form, "active_nav": "accounts"},
    )


def _apply_import(request, records, default_region, update_existing, login_after):
    """Create or update accounts from parsed records. Returns a summary dict."""
    regions_by_code = {
        r.code.lower(): r for r in Region.objects.filter(is_active=True)
    }

    created_accounts = []
    created = updated = skipped = 0
    skipped_emails = []

    for rec in records:
        region = default_region
        if rec.get("region_code"):
            region = regions_by_code.get(rec["region_code"], default_region)

        existing = RazerAccount.objects.filter(
            owner=request.user, email=rec["email"]
        ).first()

        if existing:
            if not update_existing:
                skipped += 1
                if len(skipped_emails) < 10:
                    skipped_emails.append(rec["email"])
                continue
            existing.password = rec["password"]
            if rec.get("auth_key"):
                existing.auth_key = rec["auth_key"]
            if region and not existing.region_id:
                existing.region = region
            # Credentials changed -> the saved session is no longer trusted.
            existing.status = RazerAccount.STATUS_OFFLINE
            existing.save()
            updated += 1
            created_accounts.append(existing)
        else:
            account = RazerAccount(owner=request.user, email=rec["email"], region=region)
            account.password = rec["password"]
            if rec.get("auth_key"):
                account.auth_key = rec["auth_key"]
            account.save()
            created += 1
            created_accounts.append(account)

    queued = 0
    if login_after and created_accounts:
        queued = bulk_service.start_bulk_login(created_accounts)

    return {
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "skipped_emails": skipped_emails,
        "queued_login": queued,
        "total_rows": len(records),
    }


def _flash_import_summary(request, result):
    if result["created"] or result["updated"]:
        messages.success(
            request,
            f"Imported {result['created']} new account(s)"
            + (f", updated {result['updated']}" if result["updated"] else "")
            + ".",
        )
    if result["skipped"]:
        messages.info(
            request,
            f"Skipped {result['skipped']} account(s) already added "
            "(tick 'update password' to overwrite).",
        )
    if result.get("queued_login"):
        messages.info(
            request,
            f"Logging in {result['queued_login']} account(s) in the background. "
            "This page refreshes as each finishes.",
        )
    if result.get("parse_errors"):
        shown = " | ".join(result["parse_errors"][:8])
        more = len(result["parse_errors"]) - 8
        messages.warning(
            request,
            f"{len(result['parse_errors'])} line(s) could not be read: {shown}"
            + (f" (+{more} more)" if more > 0 else ""),
        )
    if not result["created"] and not result["updated"] and not result["skipped"]:
        messages.error(request, "Nothing was imported. Check the format and try again.")


@login_required
@require_POST
def login_all(request):
    """Log in every offline / errored account, in the background."""
    accounts = list(
        RazerAccount.objects.filter(owner=request.user, is_active=True).exclude(
            status=RazerAccount.STATUS_ONLINE
        )
    )
    if request.POST.get("scope") == "all":
        accounts = list(
            RazerAccount.objects.filter(owner=request.user, is_active=True)
        )

    if not accounts:
        messages.info(request, "No accounts need logging in.")
        return redirect("accounts:account_list")

    queued = bulk_service.start_bulk_login(accounts)
    if queued:
        messages.success(
            request,
            f"Logging in {queued} account(s) in the background, one at a time. "
            "This page refreshes as each finishes.",
        )
    else:
        messages.info(request, "Those accounts are already being logged in.")
    return redirect("accounts:account_list")


@login_required
@require_POST
def account_refresh_balance(request, pk):
    """Re-read one account's wallet balances."""
    account = get_object_or_404(RazerAccount, pk=pk, owner=request.user)
    if not account.is_logged_in:
        messages.warning(request, f"{account.email} is not logged in.")
        return redirect("accounts:account_list")
    try:
        balances = order_service.fetch_balances(account)
        account.set_balances(balances["gold"], balances["silver"])
        messages.success(
            request,
            f"{account.email}: {account.gold_balance} gold, "
            f"{account.silver_balance} silver.",
        )
    except Exception as exc:
        messages.error(request, f"Could not read balance for {account.email}: {exc}")
    return redirect("accounts:account_list")


@login_required
@require_POST
def refresh_all_balances(request):
    """Background balance refresh for every logged-in account."""
    accounts = RazerAccount.objects.filter(
        owner=request.user, status=RazerAccount.STATUS_ONLINE
    )
    queued = bulk_service.start_bulk_balance(accounts)
    if queued:
        messages.success(
            request, f"Refreshing balances for {queued} account(s) in the background."
        )
    else:
        messages.info(request, "No logged-in accounts to refresh.")
    return redirect("accounts:account_list")


# ==========================================================================
# Orders dashboard
# ==========================================================================
def _apply_filters(queryset, params, owner):
    """
    Narrow `queryset` by the dashboard filters.

    Dates are compared against the *local* calendar day, so "today" means the
    user's today rather than UTC's.
    """
    account_id = (params.get("account") or "").strip()
    if account_id.isdigit():
        queryset = queryset.filter(account_id=int(account_id), account__owner=owner)

    status = (params.get("status") or "").strip()
    if status.lstrip("-").isdigit():
        queryset = queryset.filter(status=int(status))

    txn_type = (params.get("txn_type") or "").strip()
    if txn_type:
        queryset = queryset.filter(txn_tab_type=txn_type)

    date_from = (params.get("date_from") or "").strip()
    if date_from:
        queryset = queryset.filter(txn_date__date__gte=date_from)

    date_to = (params.get("date_to") or "").strip()
    if date_to:
        queryset = queryset.filter(txn_date__date__lte=date_to)

    return queryset


def _preset_range(preset):
    """Translate a quick-range button into (date_from, date_to) local dates."""
    today = timezone.localdate()
    if preset == "today":
        return today, today
    if preset == "yesterday":
        day = today - timedelta(days=1)
        return day, day
    if preset == "7d":
        return today - timedelta(days=6), today
    if preset == "30d":
        return today - timedelta(days=29), today
    if preset == "month":
        return today.replace(day=1), today
    return None, None


@login_required
def order_list(request):
    """The dashboard shell. DataTables fetches the rows separately."""
    params = request.GET.copy()

    preset = params.get("preset", "")
    if preset:
        start, end = _preset_range(preset)
        if start:
            params["date_from"] = start.isoformat()
            params["date_to"] = end.isoformat()

    form = OrderFilterForm(params or None, owner=request.user)
    form.is_valid()  # populate cleaned_data; every field is optional

    base = Order.objects.filter(account__owner=request.user)
    filtered = _apply_filters(base, params, request.user)

    totals = filtered.aggregate(
        count=Count("id"),
        amount=Sum("amount"),
        success=Count("id", filter=Q(status=Order.STATUS_SUCCESS)),
        pending=Count("id", filter=Q(status=Order.STATUS_PENDING)),
        failed=Count("id", filter=Q(status=Order.STATUS_FAILED)),
    )

    today = timezone.localdate()
    accounts = RazerAccount.objects.filter(owner=request.user).select_related("region")

    # Codes live in each order's fetched detail. Count how many orders already
    # carry detail (ready to export), and how many successful orders still need
    # their detail pulled -- split into ones we can fetch now (account online)
    # and ones blocked on a signed-out account.
    code_base = Order.objects.filter(account__owner=request.user)
    codes_ready = code_base.filter(detail_raw__isnull=False).count()
    codes_fetchable = code_base.filter(
        detail_raw__isnull=True,
        status=Order.STATUS_SUCCESS,
        account__status=RazerAccount.STATUS_ONLINE,
    ).count()
    codes_locked = (
        code_base.filter(detail_raw__isnull=True, status=Order.STATUS_SUCCESS)
        .exclude(account__status=RazerAccount.STATUS_ONLINE)
        .count()
    )

    # The headline answer: did anything get ordered today, and by whom?
    today_by_account = (
        accounts.annotate(
            today_count=Count(
                "orders",
                filter=Q(orders__txn_date__date=today),
                distinct=True,
            )
        )
        .filter(today_count__gt=0)
        .order_by("-today_count")
    )

    context = {
        "form": form,
        "accounts": accounts,
        "totals": totals,
        "today": today,
        "today_total": base.filter(txn_date__date=today).count(),
        "today_by_account": today_by_account,
        "accounts_with_orders_today": today_by_account.count(),
        "accounts_total": accounts.count(),
        "codes_ready": codes_ready,
        "codes_fetchable": codes_fetchable,
        "codes_locked": codes_locked,
        "query_string": params.urlencode(),
        "preset": preset,
        "active_nav": "orders",
        "last_sync": SyncRun.objects.filter(account__owner=request.user).first(),
    }
    return render(request, "orders/order_list.html", context)


# Columns in the order DataTables declares them, so `order[0][column]` maps.
DATATABLE_COLUMNS = [
    "txn_date",
    "account__email",
    "txn_num",
    "description",
    "txn_tab_type",
    "amount",
    "status",
]


@login_required
def order_datatable(request):
    """
    Server-side DataTables endpoint.

    Paging, sorting, searching and filtering all happen in SQL, so the browser
    only ever receives one page of rows no matter how large the history gets.
    """
    params = request.GET

    try:
        draw = int(params.get("draw", 1))
        start = max(int(params.get("start", 0)), 0)
        length = int(params.get("length", 25))
    except (TypeError, ValueError):
        draw, start, length = 1, 0, 25

    if length in (-1, 0):          # DataTables "All"
        length = 1000              # still bounded, to keep one response sane
    length = min(length, 1000)

    base = Order.objects.filter(account__owner=request.user).select_related("account")
    records_total = base.count()

    queryset = _apply_filters(base, params, request.user)

    search = (params.get("search[value]") or "").strip()
    if search:
        queryset = queryset.filter(
            Q(txn_num__icontains=search)
            | Q(description__icontains=search)
            | Q(account__email__icontains=search)
            | Q(payment_method__icontains=search)
            | Q(status_description__icontains=search)
            | Q(txn_tab_type__icontains=search)
        )

    records_filtered = queryset.count()

    # Sorting
    order_col = params.get("order[0][column]")
    order_dir = params.get("order[0][dir]", "desc")
    sort_field = "-txn_date"
    if order_col is not None and str(order_col).isdigit():
        index = int(order_col)
        if 0 <= index < len(DATATABLE_COLUMNS):
            field = DATATABLE_COLUMNS[index]
            sort_field = field if order_dir == "asc" else f"-{field}"
    queryset = queryset.order_by(sort_field, "-id")

    rows = []
    for order in queryset[start : start + length]:
        local_dt = timezone.localtime(order.txn_date)
        rows.append(
            {
                "id": order.pk,
                "txn_date": local_dt.strftime("%Y-%m-%d %H:%M"),
                "txn_date_iso": local_dt.isoformat(),
                "is_today": local_dt.date() == timezone.localdate(),
                "account": order.account.label or order.account.email,
                "account_email": order.account.email,
                "txn_num": order.txn_num,
                "description": order.description or "-",
                "txn_type": (order.txn_tab_type or "-").replace("_", " ").title(),
                "amount": f"{order.amount:,.2f}",
                "currency": order.currency_code or "",
                "status": order.status,
                "status_text": order.status_text,
                "status_badge": order.status_badge,
                "status_description": order.status_description,
                "payment_method": order.payment_method or "-",
                "detail_url": reverse("accounts:order_detail", args=[order.pk]),
                "detail_page_url": reverse(
                    "accounts:order_detail_page", args=[order.pk]
                ),
            }
        )

    return JsonResponse(
        {
            "draw": draw,
            "recordsTotal": records_total,
            "recordsFiltered": records_filtered,
            "data": rows,
        }
    )


@login_required
def order_detail(request, pk):
    """
    Order detail for the modal.

    The per-order payload is fetched from Razer the first time it is asked for
    and then cached on the row, so reopening the modal costs nothing.
    """
    order = get_object_or_404(
        Order.objects.select_related("account"), pk=pk, account__owner=request.user
    )

    refresh = request.GET.get("refresh") == "1"
    detail_error = None

    if order.detail_raw is None or refresh:
        try:
            order.detail_raw = order_service.fetch_order_detail(
                order.account, order.txn_num
            )
            order.save(update_fields=["detail_raw"])
        except SyncError as exc:
            detail_error = str(exc)
            logger.info("Detail fetch failed for %s: %s", order.txn_num, exc)

    payload = {
        "success": True,
        "order": {
            "id": order.pk,
            "txn_num": order.txn_num,
            "txn_date": timezone.localtime(order.txn_date).strftime(
                "%d %b %Y, %H:%M"
            ),
            "account": order.account.label or order.account.email,
            "account_email": order.account.email,
            "description": order.description or "-",
            "txn_type": (order.txn_tab_type or "-").replace("_", " ").title(),
            "amount": f"{order.amount:,.2f}",
            "currency": order.currency_code or "",
            "status_text": order.status_text,
            "status_badge": order.status_badge,
            "status_description": order.status_description or "-",
            "payment_method": order.payment_method or "-",
            "region_id": order.region_id,
            "synced_at": timezone.localtime(order.synced_at).strftime(
                "%d %b %Y, %H:%M"
            ),
        },
        "line_items": _extract_line_items(order.detail_raw),
        "raw": order.raw,
        "detail_raw": order.detail_raw,
        "detail_error": detail_error,
        "account_online": order.account.is_logged_in,
    }
    return JsonResponse(payload)


@login_required
def order_detail_page(request, pk):
    """
    Full, shareable page for one order -- the same information the quick-view
    modal shows, but on its own URL with the raw payloads laid out in full.

    Like the modal, the per-order detail is fetched from Razer the first time
    (or when ?refresh=1) and cached on the row, so a reload costs nothing.
    """
    order = get_object_or_404(
        Order.objects.select_related("account", "account__region"),
        pk=pk,
        account__owner=request.user,
    )

    refresh = request.GET.get("refresh") == "1"
    detail_error = None
    if order.detail_raw is None or refresh:
        try:
            order.detail_raw = order_service.fetch_order_detail(
                order.account, order.txn_num
            )
            order.save(update_fields=["detail_raw"])
        except SyncError as exc:
            detail_error = str(exc)
            logger.info("Detail fetch failed for %s: %s", order.txn_num, exc)

    detail_json = None
    if order.detail_raw:
        detail_json = json.dumps(order.detail_raw, indent=2, ensure_ascii=False)

    line_items = _extract_line_items(order.detail_raw)

    return render(
        request,
        "orders/order_detail.html",
        {
            "order": order,
            "txn_type": (order.txn_tab_type or "-").replace("_", " ").title(),
            "account_online": order.account.is_logged_in,
            "line_items": line_items,
            # How many items carry a code -- drives the single-vs-multiple UI.
            "code_count": sum(1 for it in line_items if it.get("code")),
            "detail_error": detail_error,
            "raw_json": json.dumps(order.raw or {}, indent=2, ensure_ascii=False),
            "detail_json": detail_json,
            "is_today": timezone.localtime(order.txn_date).date()
            == timezone.localdate(),
            "active_nav": "orders",
        },
    )


def _extract_line_items(detail_raw):
    """
    Pull a readable product + code list out of Razer's detail payload.

    Razer's voucher / gift-card shape puts the product at the top level and the
    codes under `fullfillment.pins` (that is Razer's own misspelling), where
    each pin entry can carry up to three serial / PIN pairs. Older or other
    shapes use an `items`-style list. Returns dicts with name, quantity, amount,
    serial, code and expiry; an empty list when there is nothing readable.
    """
    if not isinstance(detail_raw, dict):
        return []

    fulfil = detail_raw.get("fullfillment") or detail_raw.get("fulfillment")
    if isinstance(fulfil, dict) and isinstance(fulfil.get("pins"), list) and fulfil["pins"]:
        name = detail_raw.get("productName") or detail_raw.get("description") or "-"
        amount = detail_raw.get("amount") or ""
        items = []
        for pin in fulfil["pins"]:
            if not isinstance(pin, dict):
                continue
            expiry = pin.get("expiryDate") or ""
            # A pin entry can hold up to three serial/code pairs.
            for i in ("1", "2", "3"):
                serial = pin.get("serialNumber" + i)
                code = pin.get("pinCode" + i)
                if not serial and not code:
                    continue
                items.append(
                    {
                        "name": name,
                        "quantity": 1,
                        "amount": amount,
                        "serial": serial or "",
                        "code": code or "",
                        "expiry": expiry,
                    }
                )
        if items:
            return items

    for key in ("items", "Items", "orderItems", "OrderItems", "products"):
        candidate = detail_raw.get(key)
        if isinstance(candidate, list) and candidate:
            items = []
            for entry in candidate:
                if not isinstance(entry, dict):
                    continue
                items.append(
                    {
                        "name": entry.get("productName")
                        or entry.get("name")
                        or entry.get("itemName")
                        or "-",
                        "quantity": entry.get("quantity") or entry.get("qty") or 1,
                        "amount": entry.get("amount")
                        or entry.get("price")
                        or entry.get("unitPrice")
                        or "",
                        "serial": entry.get("serialNumber") or "",
                        "code": entry.get("pinCode") or entry.get("code") or "",
                        "expiry": entry.get("expiryDate") or "",
                    }
                )
            return items
    return []


@login_required
@require_POST
def fetch_all_codes(request):
    """
    Pull per-order detail (which carries the codes) for every not-yet-fetched
    *successful* order of a logged-in account, in the background, so "Download
    codes" can include them all.

    Signed-out accounts are skipped: their detail cannot be read until the
    account is logged in again. The work runs one order at a time in a daemon
    thread and is resumable -- clicking again continues where it stopped.
    """
    ids = list(
        Order.objects.filter(
            account__owner=request.user,
            detail_raw__isnull=True,
            status=Order.STATUS_SUCCESS,
            account__status=RazerAccount.STATUS_ONLINE,
        ).values_list("id", flat=True)
    )
    queued = bulk_service.start_bulk_detail(request.user, ids)
    if queued:
        messages.success(
            request,
            f"Fetching codes for {queued} order(s) in the background from "
            "logged-in accounts. Reload this page to watch the count rise, then "
            "click Download codes once it settles.",
        )
    else:
        pending_signed_out = (
            Order.objects.filter(
                account__owner=request.user,
                detail_raw__isnull=True,
                status=Order.STATUS_SUCCESS,
            )
            .exclude(account__status=RazerAccount.STATUS_ONLINE)
            .exists()
        )
        if pending_signed_out:
            messages.info(
                request,
                "Nothing to fetch right now -- the orders still missing codes "
                "belong to signed-out accounts. Log those accounts in, then "
                "click Fetch all codes again.",
            )
        else:
            messages.info(
                request, "All available order details are already fetched."
            )
    return redirect("accounts:order_list")


@login_required
def codes_export(request):
    """
    Download every stored voucher / PIN code for the current filter, in one CSV.

    Only orders whose detail has already been fetched carry codes (the detail is
    pulled lazily when an order is opened), so this exports what is stored rather
    than hitting Razer for 700+ orders. Two columns -- product name and the PIN
    code -- with one row per code, so an order that delivered several products
    exports each on its own line. The same account / status / type / date
    filters as the orders page apply.
    """
    base = (
        Order.objects.filter(account__owner=request.user, detail_raw__isnull=False)
        .select_related("account")
    )
    queryset = _apply_filters(base, request.GET, request.user).order_by("-txn_date")

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        'attachment; filename="razer-codes-%s.csv"'
        % timezone.localdate().isoformat()
    )
    writer = csv.writer(response)
    writer.writerow(["Product", "Code / PIN"])

    for order in queryset.iterator():
        for it in _extract_line_items(order.detail_raw):
            # Prefer the redeemable PIN; fall back to a serial-only voucher so a
            # code is never dropped.
            code = it.get("code") or it.get("serial")
            if not code:
                continue
            writer.writerow([it.get("name") or order.description, code])

    return response


# ==========================================================================
# Calendar
# ==========================================================================
@login_required
def order_calendar(request):
    """Month view of order activity. The events load separately as JSON."""
    accounts = RazerAccount.objects.filter(owner=request.user).select_related("region")
    form = OrderFilterForm(request.GET or None, owner=request.user)
    form.is_valid()

    return render(
        request,
        "orders/order_calendar.html",
        {
            "form": form,
            "accounts": accounts,
            "accounts_total": accounts.count(),
            "today": timezone.localdate(),
            "active_nav": "calendar",
        },
    )


@login_required
def calendar_events(request):
    """
    One event per day that has orders, for FullCalendar.

    FullCalendar asks for a window with `start`/`end` as it is navigated, so
    only the visible month is aggregated rather than the whole history.
    """
    queryset = Order.objects.filter(account__owner=request.user)

    # Honour the account / status / type filters, but not the date filters:
    # the calendar's own visible range is the date filter here.
    date_free = {
        key: value
        for key, value in request.GET.items()
        if key in {"account", "status", "txn_type"}
    }
    queryset = _apply_filters(queryset, date_free, request.user)

    start = (request.GET.get("start") or "")[:10]
    end = (request.GET.get("end") or "")[:10]
    if start:
        queryset = queryset.filter(txn_date__date__gte=start)
    if end:
        queryset = queryset.filter(txn_date__date__lte=end)

    daily = (
        queryset.annotate(day=TruncDate("txn_date"))
        .values("day")
        .annotate(
            total=Count("id"),
            success=Count("id", filter=Q(status=Order.STATUS_SUCCESS)),
            pending=Count("id", filter=Q(status=Order.STATUS_PENDING)),
            failed=Count("id", filter=Q(status=Order.STATUS_FAILED)),
            amount=Sum("amount"),
        )
        .order_by("day")
    )

    base_query = request.GET.copy()
    for key in ("start", "end", "date_from", "date_to", "preset", "_"):
        base_query.pop(key, None)

    events = []
    for row in daily:
        day = row["day"]
        if day is None:
            continue
        # Red when anything failed that day, amber when something is still
        # pending, green when the day came out clean -- so a month view shows
        # problem days without having to open them.
        if row["failed"]:
            colour, tone = "#dc3545", "failed"
        elif row["pending"]:
            colour, tone = "#d99100", "pending"
        else:
            colour, tone = "#35ab22", "clean"

        day_query = base_query.copy()
        day_query["date_from"] = day.isoformat()
        day_query["date_to"] = day.isoformat()

        events.append(
            {
                "title": f"{row['total']} order{'s' if row['total'] != 1 else ''}",
                "start": day.isoformat(),
                "allDay": True,
                "backgroundColor": colour,
                "borderColor": colour,
                "url": f"{reverse('accounts:order_list')}?{day_query.urlencode()}",
                "extendedProps": {
                    "total": row["total"],
                    "success": row["success"],
                    "pending": row["pending"],
                    "failed": row["failed"],
                    "amount": f"{row['amount'] or 0:,.2f}",
                    "tone": tone,
                },
            }
        )

    return JsonResponse(events, safe=False)


# ==========================================================================
# Sync history
# ==========================================================================
@login_required
def sync_history(request):
    runs = (
        SyncRun.objects.filter(account__owner=request.user)
        .select_related("account")[:100]
    )
    return render(
        request,
        "accounts/sync_history.html",
        {"runs": runs, "active_nav": "sync"},
    )
