from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    # Dashboard auth
    path("login/", views.DashboardLoginView.as_view(), name="login"),
    path("logout/", views.DashboardLogoutView.as_view(), name="logout"),

    # Orders
    path("", views.order_list, name="order_list"),
    path("orders/data/", views.order_datatable, name="order_datatable"),
    path("orders/codes.csv", views.codes_export, name="codes_export"),
    path("orders/fetch-codes/", views.fetch_all_codes, name="fetch_all_codes"),
    path("orders/<int:pk>/view/", views.order_detail_page, name="order_detail_page"),
    path("orders/<int:pk>/", views.order_detail, name="order_detail"),

    # Calendar
    path("calendar/", views.order_calendar, name="order_calendar"),
    path("calendar/events/", views.calendar_events, name="calendar_events"),

    # Razer accounts
    path("accounts/", views.account_list, name="account_list"),
    path("accounts/add/", views.account_create, name="account_create"),
    path("accounts/import/", views.account_import, name="account_import"),
    path("accounts/login-all/", views.login_all, name="login_all"),
    path("accounts/refresh-balances/", views.refresh_all_balances, name="refresh_all_balances"),
    path("accounts/<int:pk>/edit/", views.account_edit, name="account_edit"),
    path("accounts/<int:pk>/delete/", views.account_delete, name="account_delete"),
    path("accounts/<int:pk>/login/", views.account_login, name="account_login"),
    path("accounts/<int:pk>/sync/", views.account_sync, name="account_sync"),
    path("accounts/<int:pk>/balance/", views.account_refresh_balance, name="account_refresh_balance"),
    path("accounts/sync-all/", views.sync_all, name="sync_all"),

    # Audit
    path("sync-history/", views.sync_history, name="sync_history"),
]
