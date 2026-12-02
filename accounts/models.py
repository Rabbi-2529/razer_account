from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from . import crypto


class Region(models.Model):
    """A Razer Gold storefront. The URL is where a login starts."""

    name = models.CharField(max_length=120)
    code = models.CharField(max_length=12, unique=True)
    url = models.URLField(help_text="e.g. https://gold.razer.com/global/en")
    razer_region_id = models.IntegerField(
        null=True, blank=True, help_text="Razer's own numeric region id"
    )
    currency_code = models.CharField(max_length=10, default="USD")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.code.upper()})"


class RazerAccount(models.Model):
    """
    One Razer Gold account whose order history we track.

    The password is stored encrypted (see accounts.crypto) because Playwright
    needs to replay it whenever the saved cookies stop working.
    """

    STATUS_OFFLINE = 0
    STATUS_ONLINE = 1
    STATUS_ERROR = 2
    STATUS_LOGGING_IN = 3
    STATUS_CHOICES = [
        (STATUS_OFFLINE, "Offline"),
        (STATUS_ONLINE, "Online"),
        (STATUS_ERROR, "Error"),
        (STATUS_LOGGING_IN, "Logging in"),
    ]

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="razer_accounts",
    )
    label = models.CharField(
        max_length=120,
        blank=True,
        help_text="Optional nickname so you can tell accounts apart",
    )
    email = models.EmailField()
    password_enc = models.CharField(max_length=500, db_column="password_enc")
    auth_key_enc = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="TOTP secret, if the account has 2FA enabled",
    )
    region = models.ForeignKey(
        Region,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="accounts",
    )

    status = models.IntegerField(choices=STATUS_CHOICES, default=STATUS_OFFLINE)
    session_path = models.CharField(max_length=500, blank=True, default="")
    last_login_at = models.DateTimeField(null=True, blank=True)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_balance_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")

    gold_balance = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )
    silver_balance = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["email"]
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "email"], name="uniq_account_per_owner"
            )
        ]

    def __str__(self):
        return self.label or self.email

    # -- credentials --------------------------------------------------------
    @property
    def password(self) -> str:
        return crypto.decrypt(self.password_enc)

    @password.setter
    def password(self, raw: str):
        self.password_enc = crypto.encrypt(raw)

    @property
    def auth_key(self) -> str:
        return crypto.decrypt(self.auth_key_enc)

    @auth_key.setter
    def auth_key(self, raw: str):
        self.auth_key_enc = crypto.encrypt(raw or "")

    @property
    def has_2fa(self) -> bool:
        return bool(self.auth_key_enc)

    # -- presentation -------------------------------------------------------
    @property
    def region_url(self) -> str:
        if self.region and self.region.url:
            return self.region.url
        return "https://gold.razer.com/global/en"

    @property
    def status_badge(self) -> str:
        return {
            self.STATUS_ONLINE: "success",
            self.STATUS_OFFLINE: "secondary",
            self.STATUS_ERROR: "danger",
            self.STATUS_LOGGING_IN: "info",
        }.get(self.status, "secondary")

    @property
    def is_logged_in(self) -> bool:
        return self.status == self.STATUS_ONLINE and bool(self.session_path)

    @property
    def is_logging_in(self) -> bool:
        return self.status == self.STATUS_LOGGING_IN

    @property
    def total_balance_display(self) -> str:
        """Gold is the headline wallet; show silver alongside it."""
        return f"{self.gold_balance:,.2f}"

    def mark_online(self, session_path: str):
        self.status = self.STATUS_ONLINE
        self.session_path = session_path
        self.last_login_at = timezone.now()
        self.last_error = ""
        self.save(
            update_fields=[
                "status",
                "session_path",
                "last_login_at",
                "last_error",
                "updated_at",
            ]
        )

    def mark_error(self, message: str):
        self.status = self.STATUS_ERROR
        self.last_error = (message or "")[:2000]
        self.save(update_fields=["status", "last_error", "updated_at"])

    def mark_logging_in(self):
        """Transient state so a bulk login shows progress on the account list."""
        self.status = self.STATUS_LOGGING_IN
        self.save(update_fields=["status", "updated_at"])

    def set_balances(self, gold, silver):
        self.gold_balance = gold
        self.silver_balance = silver
        self.last_balance_at = timezone.now()
        self.save(
            update_fields=[
                "gold_balance",
                "silver_balance",
                "last_balance_at",
                "updated_at",
            ]
        )

    def orders_on(self, day):
        """Orders whose Razer timestamp falls on `day` (a date)."""
        return self.orders.filter(txn_date__date=day)


class Order(models.Model):
    """
    One row of Razer's transaction history, cached locally.

    `txn_num` is unique per account, which is what lets a re-sync update
    existing rows instead of duplicating them.
    """

    STATUS_PENDING = 0
    STATUS_SUCCESS = 1
    STATUS_FAILED = -1
    STATUS_CHOICES = [
        (STATUS_SUCCESS, "Success"),
        (STATUS_PENDING, "Pending"),
        (STATUS_FAILED, "Failed"),
    ]

    account = models.ForeignKey(
        RazerAccount, on_delete=models.CASCADE, related_name="orders"
    )
    txn_num = models.CharField(max_length=120, db_index=True)
    txn_date = models.DateTimeField(db_index=True)
    description = models.CharField(max_length=500, blank=True, default="")
    amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    currency_code = models.CharField(max_length=10, blank=True, default="")

    status = models.IntegerField(
        choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True
    )
    status_description = models.CharField(max_length=255, blank=True, default="")
    txn_tab_type = models.CharField(
        max_length=80, blank=True, default="", db_index=True,
        help_text="Razer's own grouping: purchase, reload, redeem, ...",
    )
    payment_method = models.CharField(max_length=160, blank=True, default="")
    region_id = models.IntegerField(null=True, blank=True)

    raw = models.JSONField(
        default=dict, blank=True, help_text="The history row exactly as Razer sent it"
    )
    detail_raw = models.JSONField(
        null=True, blank=True, help_text="Lazily fetched per-order detail payload"
    )

    first_seen_at = models.DateTimeField(auto_now_add=True)
    synced_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-txn_date", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["account", "txn_num"], name="uniq_txn_per_account"
            )
        ]
        indexes = [
            models.Index(fields=["account", "-txn_date"]),
            models.Index(fields=["account", "status"]),
        ]

    def __str__(self):
        return f"{self.txn_num} - {self.description[:40]}"

    @property
    def status_text(self) -> str:
        return self.get_status_display()

    @property
    def status_badge(self) -> str:
        return {
            self.STATUS_SUCCESS: "success",
            self.STATUS_PENDING: "warning",
            self.STATUS_FAILED: "danger",
        }.get(self.status, "secondary")

    @staticmethod
    def normalize_status(value):
        """Razer sends 1 for success, 0 for pending, and other ints for failure."""
        try:
            value = int(value)
        except (TypeError, ValueError):
            return Order.STATUS_PENDING
        if value == 1:
            return Order.STATUS_SUCCESS
        if value == 0:
            return Order.STATUS_PENDING
        return Order.STATUS_FAILED


class SyncRun(models.Model):
    """An audit trail of sync attempts, so a failure is not silent."""

    account = models.ForeignKey(
        RazerAccount, on_delete=models.CASCADE, related_name="sync_runs"
    )
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    success = models.BooleanField(default=False)
    pages_fetched = models.IntegerField(default=0)
    orders_created = models.IntegerField(default=0)
    orders_updated = models.IntegerField(default=0)
    message = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-started_at"]

    def __str__(self):
        state = "ok" if self.success else "failed"
        return f"{self.account_id} sync {state} @ {self.started_at:%Y-%m-%d %H:%M}"

    @property
    def duration_seconds(self):
        if not self.finished_at:
            return None
        return (self.finished_at - self.started_at).total_seconds()
