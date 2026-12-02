import logging
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView, LogoutView
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import OrderFilterForm, RazerAccountForm
from .models import Order, RazerAccount, SyncRun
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
    return render(
        request,
        "accounts/account_list.html",
        {"accounts": accounts, "active_nav": "accounts"},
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
    """Sync every active, logged-in account. Partial failure is reported, not fatal."""
    accounts = RazerAccount.objects.filter(
        owner=request.user, is_active=True, status=RazerAccount.STATUS_ONLINE
    )
    if not accounts:
        messages.warning(
            request, "No logged-in accounts to sync. Log an account in first."
        )
        return redirect("accounts:account_list")

    created = updated = 0
    failures = []
    for account in accounts:
        try:
            run = order_service.sync_account_orders(account, stop_when_known=True)
            created += run.orders_created
            updated += run.orders_updated
        except SyncError as exc:
            failures.append(f"{account.email}: {exc}")

    if created or updated:
        messages.success(
            request, f"Synced {accounts.count()} account(s): {created} new, {updated} updated."
        )
    if failures:
        messages.error(request, "Some accounts failed -- " + " | ".join(failures[:5]))
    elif not created and not updated:
        messages.info(request, "Already up to date; nothing new found.")

    return redirect("accounts:order_list")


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
    }
    return JsonResponse(payload)


def _extract_line_items(detail_raw):
    """
    Pull a readable product list out of Razer's detail payload.

    The shape varies between product types, so this tries the keys we have
    seen and returns an empty list rather than guessing wrong.
    """
    if not isinstance(detail_raw, dict):
        return []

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
                        "code": entry.get("pinCode")
                        or entry.get("serialNumber")
                        or entry.get("code")
                        or "",
                    }
                )
            return items
    return []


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
