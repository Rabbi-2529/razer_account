from django.contrib import admin
from django.utils.html import format_html

from .models import Order, RazerAccount, Region, SyncRun


@admin.register(Region)
class RegionAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "currency_code", "razer_region_id", "is_active")
    list_filter = ("is_active", "currency_code")
    search_fields = ("name", "code")


@admin.register(RazerAccount)
class RazerAccountAdmin(admin.ModelAdmin):
    list_display = (
        "email",
        "label",
        "owner",
        "region",
        "status_label",
        "has_2fa",
        "last_login_at",
        "last_sync_at",
    )
    list_filter = ("status", "is_active", "region")
    search_fields = ("email", "label")
    readonly_fields = (
        "password_enc",
        "auth_key_enc",
        "session_path",
        "last_login_at",
        "last_sync_at",
        "created_at",
        "updated_at",
    )

    @admin.display(description="Status")
    def status_label(self, obj):
        return format_html(
            '<span class="badge" style="padding:2px 8px;border-radius:4px;'
            'background:{};color:#fff">{}</span>',
            {"success": "#198754", "danger": "#dc3545"}.get(
                obj.status_badge, "#6c757d"
            ),
            obj.get_status_display(),
        )


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = (
        "txn_num",
        "account",
        "txn_date",
        "description",
        "amount",
        "currency_code",
        "status",
        "txn_tab_type",
    )
    list_filter = ("status", "txn_tab_type", "currency_code", "account")
    search_fields = ("txn_num", "description", "payment_method")
    date_hierarchy = "txn_date"
    readonly_fields = ("raw", "detail_raw", "first_seen_at", "synced_at")


@admin.register(SyncRun)
class SyncRunAdmin(admin.ModelAdmin):
    list_display = (
        "account",
        "started_at",
        "success",
        "pages_fetched",
        "orders_created",
        "orders_updated",
    )
    list_filter = ("success", "account")
    readonly_fields = [f.name for f in SyncRun._meta.fields]
