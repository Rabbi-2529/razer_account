"""
Fill the dashboard with believable sample orders.

Useful for seeing the table, filters and date behaviour before trusting a real
Razer credential to it. Everything created here is tagged so `--clear` can
remove it again without touching real data.
"""

import random
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from accounts.models import Order, RazerAccount, Region

DEMO_PREFIX = "demo-"
DEMO_TXN_PREFIX = "DEMO"

PRODUCTS = [
    ("PUBG Mobile 600 UC", "purchase", "9.99"),
    ("PUBG Mobile 1800 UC", "purchase", "24.99"),
    ("Free Fire 1080 Diamonds", "purchase", "14.50"),
    ("Mobile Legends 500 Diamonds", "purchase", "7.25"),
    ("Genshin Impact 3280 Crystals", "purchase", "49.99"),
    ("Valorant 1000 VP", "purchase", "9.99"),
    ("Razer Gold Reload 20", "reload", "20.00"),
    ("Razer Gold Reload 50", "reload", "50.00"),
    ("Steam Wallet Code 10", "purchase", "10.00"),
    ("Razer Silver Redeem", "redeem", "0.00"),
]

PAYMENTS = ["Razer Gold Wallet", "Visa Credit Card", "bKash", "Nagad", "PayPal"]


class Command(BaseCommand):
    help = "Create sample accounts and orders so the dashboard has data to show."

    def add_arguments(self, parser):
        parser.add_argument(
            "--owner",
            default=None,
            help="Dashboard username to attach the demo data to. "
                 "Default: the first superuser.",
        )
        parser.add_argument(
            "--accounts", type=int, default=3, help="How many demo accounts (default 3)."
        )
        parser.add_argument(
            "--days", type=int, default=45, help="Spread orders over this many past days."
        )
        parser.add_argument(
            "--per-day", type=int, default=3, help="Up to this many orders per day."
        )
        parser.add_argument(
            "--clear",
            action="store_true",
            help="Remove demo data instead of creating it.",
        )

    def handle(self, *args, **options):
        if options["clear"]:
            orders = Order.objects.filter(txn_num__startswith=DEMO_TXN_PREFIX)
            accounts = RazerAccount.objects.filter(email__startswith=DEMO_PREFIX)
            counts = (orders.count(), accounts.count())
            orders.delete()
            accounts.delete()
            self.stdout.write(
                self.style.SUCCESS(
                    f"Removed {counts[0]} demo order(s) and {counts[1]} demo account(s)."
                )
            )
            return

        owner = self._resolve_owner(options["owner"])
        region = Region.objects.filter(code="global").first()
        if region is None:
            raise CommandError("No regions found. Run `manage.py seed_regions` first.")

        rng = random.Random(20261202)  # fixed seed: re-running gives the same data
        today = timezone.localdate()

        accounts = []
        for index in range(1, options["accounts"] + 1):
            email = f"{DEMO_PREFIX}account{index}@example.com"
            account, _ = RazerAccount.objects.get_or_create(
                owner=owner,
                email=email,
                defaults={
                    "label": f"Demo Account {index}",
                    "region": region,
                    "status": RazerAccount.STATUS_ONLINE,
                    "session_path": "",
                    "last_login_at": timezone.now() - timedelta(hours=index),
                    "last_sync_at": timezone.now() - timedelta(minutes=index * 7),
                    "gold_balance": Decimal(rng.randrange(500, 9000)) / 100,
                    "silver_balance": Decimal(rng.randrange(0, 4000)),
                },
            )
            if not account.password_enc:
                account.password = f"demo-password-{index}"
                account.save(update_fields=["password_enc"])
            accounts.append(account)

        created = 0
        for day_offset in range(options["days"] + 1):
            day = today - timedelta(days=day_offset)
            # Today always gets orders, so the "created today" banner has
            # something to report on a fresh install.
            count = (
                options["per_day"]
                if day_offset == 0
                else rng.randint(0, options["per_day"])
            )
            for n in range(count):
                account = rng.choice(accounts)
                name, ttype, amount = rng.choice(PRODUCTS)
                status = rng.choices(
                    [Order.STATUS_SUCCESS, Order.STATUS_PENDING, Order.STATUS_FAILED],
                    weights=[80, 12, 8],
                )[0]
                when = timezone.make_aware(
                    timezone.datetime.combine(
                        day,
                        timezone.datetime.min.time().replace(
                            hour=rng.randint(7, 22), minute=rng.randint(0, 59)
                        ),
                    )
                )
                txn = f"{DEMO_TXN_PREFIX}{day:%Y%m%d}{account.pk}{n}"
                _, was_created = Order.objects.update_or_create(
                    account=account,
                    txn_num=txn,
                    defaults={
                        "txn_date": when,
                        "description": name,
                        "amount": Decimal(amount),
                        "currency_code": "USD",
                        "status": status,
                        "status_description": {
                            Order.STATUS_SUCCESS: "Completed",
                            Order.STATUS_PENDING: "Awaiting payment",
                            Order.STATUS_FAILED: "Payment declined",
                        }[status],
                        "txn_tab_type": ttype,
                        "payment_method": rng.choice(PAYMENTS),
                        "region_id": region.razer_region_id,
                        "raw": {
                            "txnNum": txn,
                            "description": name,
                            "amount": amount,
                            "currencyCode": "USD",
                            "note": "sample data created by manage.py seed_demo",
                        },
                    },
                )
                if was_created:
                    created += 1

        today_count = Order.objects.filter(
            account__owner=owner, txn_date__date=today
        ).count()
        self.stdout.write(
            self.style.SUCCESS(
                f"Created {len(accounts)} demo account(s) and {created} order(s) "
                f"for {owner.username}. {today_count} carry today's date."
            )
        )
        self.stdout.write("Remove it later with: manage.py seed_demo --clear")

    def _resolve_owner(self, username):
        if username:
            try:
                return User.objects.get(username=username)
            except User.DoesNotExist:
                raise CommandError(f"No dashboard user named {username!r}.")
        owner = User.objects.filter(is_superuser=True).order_by("pk").first()
        if owner is None:
            raise CommandError(
                "No superuser exists. Run `manage.py createsuperuser` first."
            )
        return owner
