"""
Log a batch of accounts into Razer, sequentially.

Built to run detached on the server (systemd-run / nohup) rather than from a
web request: logging in dozens of accounts drives a headless Chromium each and
takes hours, which is far too long to tie to a Gunicorn worker.

One account at a time, on purpose -- running many Chromium instances at once
would exhaust memory, and Razer is friendlier to serial sign-ins. Each target
is flipped to "Logging in" up front so the account list in the panel shows
live progress and auto-refreshes while the batch runs.

    ./venv/bin/python manage.py login_accounts --owner admin
"""

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from accounts.models import RazerAccount


class Command(BaseCommand):
    help = "Log every not-yet-online account into Razer, one at a time."

    def add_arguments(self, parser):
        parser.add_argument(
            "--owner", help="Dashboard username. Default: the first superuser."
        )
        parser.add_argument(
            "--include-online",
            action="store_true",
            help="Also re-login accounts that are already online.",
        )
        parser.add_argument(
            "--limit", type=int, help="Only process the first N accounts."
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List what would be attempted without launching a browser.",
        )

    def handle(self, *args, **options):
        owner = self._resolve_owner(options.get("owner"))

        qs = RazerAccount.objects.filter(owner=owner, is_active=True)
        if not options["include_online"]:
            qs = qs.exclude(status=RazerAccount.STATUS_ONLINE)
        qs = qs.order_by("email")
        if options.get("limit"):
            qs = qs[: options["limit"]]

        accounts = list(qs)
        if not accounts:
            self.stdout.write("Nothing to do: no matching accounts.")
            return

        self.stdout.write(
            f"{timezone.now():%Y-%m-%d %H:%M:%S}  "
            f"Logging in {len(accounts)} account(s) for {owner.username!r}."
        )

        if options["dry_run"]:
            for a in accounts:
                self.stdout.write(f"  would log in: {a.email}")
            self.stdout.write(self.style.WARNING("Dry run -- nothing attempted."))
            return

        # Flip them all to "Logging in" so the panel reflects the batch at once.
        RazerAccount.objects.filter(pk__in=[a.pk for a in accounts]).update(
            status=RazerAccount.STATUS_LOGGING_IN
        )

        # Imported here so a --dry-run never needs Playwright present.
        from accounts.razer import orders as order_service
        from accounts.razer.login import LoginError, login as razer_login

        ok = failed = 0
        total = len(accounts)
        for i, account in enumerate(accounts, start=1):
            account.refresh_from_db()
            stamp = timezone.now().strftime("%H:%M:%S")
            self.stdout.write(f"[{i}/{total}] {stamp}  {account.email} ... ", ending="")
            self.stdout.flush()
            try:
                session_path = razer_login(account)
            except LoginError as exc:
                account.mark_error(str(exc))
                failed += 1
                self.stdout.write(self.style.ERROR(f"FAILED: {exc}"))
                continue
            except Exception as exc:  # pragma: no cover
                account.mark_error(f"Unexpected: {exc}")
                failed += 1
                self.stdout.write(self.style.ERROR(f"CRASHED: {exc}"))
                continue

            account.mark_online(session_path)
            try:
                balances = order_service.fetch_balances(account)
                account.set_balances(balances["gold"], balances["silver"])
                bal = f" (gold {account.gold_balance}, silver {account.silver_balance})"
            except Exception:
                bal = ""
            ok += 1
            self.stdout.write(self.style.SUCCESS(f"online{bal}"))

        self.stdout.write(
            f"{timezone.now():%Y-%m-%d %H:%M:%S}  "
            + self.style.SUCCESS(f"Done: {ok} online, {failed} failed of {total}.")
        )

    def _resolve_owner(self, username):
        if username:
            try:
                return User.objects.get(username=username)
            except User.DoesNotExist:
                raise CommandError(f"No dashboard user named {username!r}.")
        owner = User.objects.filter(is_superuser=True).order_by("pk").first()
        if owner is None:
            raise CommandError("No superuser exists.")
        return owner
