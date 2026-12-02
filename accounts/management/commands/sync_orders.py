"""
Sync order history from the command line.

This is what to point Windows Task Scheduler (or cron) at for an unattended
refresh:

    venv\\Scripts\\python.exe manage.py sync_orders --incremental
"""

from django.core.management.base import BaseCommand, CommandError

from accounts.models import RazerAccount
from accounts.razer.orders import SyncError, sync_account_orders


class Command(BaseCommand):
    help = "Pull Razer transaction history into the local database."

    def add_arguments(self, parser):
        parser.add_argument(
            "--email",
            help="Sync only this Razer account. Default: every logged-in account.",
        )
        parser.add_argument(
            "--incremental",
            action="store_true",
            help="Stop at the first page with nothing new. Best for scheduled runs.",
        )
        parser.add_argument(
            "--max-pages",
            type=int,
            help="Cap the number of history pages walked.",
        )

    def handle(self, *args, **options):
        accounts = RazerAccount.objects.filter(
            is_active=True, status=RazerAccount.STATUS_ONLINE
        )
        if options.get("email"):
            accounts = accounts.filter(email__iexact=options["email"])
            if not accounts.exists():
                raise CommandError(
                    f"No logged-in active account matches {options['email']!r}."
                )

        if not accounts.exists():
            self.stdout.write(
                self.style.WARNING(
                    "No logged-in accounts. Log one in from the dashboard first."
                )
            )
            return

        failures = 0
        for account in accounts:
            self.stdout.write(f"Syncing {account.email} ... ", ending="")
            try:
                run = sync_account_orders(
                    account,
                    max_pages=options.get("max_pages"),
                    stop_when_known=options["incremental"],
                )
            except SyncError as exc:
                failures += 1
                self.stdout.write(self.style.ERROR(f"failed: {exc}"))
                continue
            self.stdout.write(
                self.style.SUCCESS(
                    f"{run.orders_created} new, {run.orders_updated} updated"
                )
            )

        if failures:
            raise CommandError(f"{failures} account(s) failed to sync.")
