"""
Import Razer accounts from a file, on the server.

This is the headless counterpart to the Import page: same parser, same
create/update rules, but driven from the command line so a large list can be
loaded without a browser.

    ./venv/bin/python manage.py import_accounts --file list.txt --owner admin

The file holds plaintext credentials, so it is the caller's job to delete it
afterwards -- the accounts are stored encrypted, so the file is only needed
for the duration of this command.
"""

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from accounts.importer import parse_accounts
from accounts.models import RazerAccount, Region


class Command(BaseCommand):
    help = "Bulk-import Razer accounts (email:password per line) from a file."

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True, help="Path to the list.")
        parser.add_argument(
            "--owner",
            help="Dashboard username to own the accounts. "
            "Default: the first superuser.",
        )
        parser.add_argument(
            "--region",
            help="Default region code (e.g. global) for accounts without one.",
        )
        parser.add_argument(
            "--delimiter",
            default="auto",
            help="auto | colon | comma | pipe | semicolon | tab",
        )
        parser.add_argument(
            "--update",
            action="store_true",
            help="Overwrite the password on accounts that already exist.",
        )
        parser.add_argument(
            "--login",
            action="store_true",
            help="Log each imported account in afterwards (runs sequentially; "
            "slow for a large list).",
        )

    def handle(self, *args, **options):
        owner = self._resolve_owner(options.get("owner"))

        try:
            with open(options["file"], encoding="utf-8-sig") as fh:
                text = fh.read()
        except OSError as exc:
            raise CommandError(f"Could not read {options['file']}: {exc}")

        regions_by_code = {
            r.code.lower(): r for r in Region.objects.filter(is_active=True)
        }
        default_region = None
        if options.get("region"):
            default_region = regions_by_code.get(options["region"].lower())
            if not default_region:
                raise CommandError(f"Unknown region code: {options['region']!r}")

        records, errors = parse_accounts(
            text,
            delimiter=options["delimiter"],
            known_region_codes=list(regions_by_code.keys()),
        )

        self.stdout.write(f"Parsed {len(records)} account(s) for owner {owner.username!r}.")
        if errors:
            self.stdout.write(self.style.WARNING(f"{len(errors)} line(s) skipped:"))
            for err in errors[:20]:
                self.stdout.write(f"  - {err}")

        created, updated, skipped, touched = self._apply(
            owner, records, default_region, regions_by_code, options["update"]
        )

        self.stdout.write(
            self.style.SUCCESS(
                f"Created {created}, updated {updated}, skipped {skipped} "
                f"(already present)."
            )
        )

        if options["login"] and touched:
            self._login(touched)

    # ----------------------------------------------------------------------
    def _resolve_owner(self, username):
        if username:
            try:
                return User.objects.get(username=username)
            except User.DoesNotExist:
                raise CommandError(f"No dashboard user named {username!r}.")
        owner = User.objects.filter(is_superuser=True).order_by("pk").first()
        if owner is None:
            raise CommandError("No superuser exists. Create one first.")
        return owner

    def _apply(self, owner, records, default_region, regions_by_code, update_existing):
        created = updated = skipped = 0
        touched = []

        for rec in records:
            region = default_region
            if rec.get("region_code"):
                region = regions_by_code.get(rec["region_code"], default_region)

            existing = RazerAccount.objects.filter(
                owner=owner, email=rec["email"]
            ).first()

            if existing:
                if not update_existing:
                    skipped += 1
                    continue
                existing.password = rec["password"]
                if rec.get("auth_key"):
                    existing.auth_key = rec["auth_key"]
                if region and not existing.region_id:
                    existing.region = region
                existing.status = RazerAccount.STATUS_OFFLINE
                existing.save()
                updated += 1
                touched.append(existing)
            else:
                account = RazerAccount(
                    owner=owner, email=rec["email"], region=region
                )
                account.password = rec["password"]
                if rec.get("auth_key"):
                    account.auth_key = rec["auth_key"]
                account.save()
                created += 1
                touched.append(account)

        return created, updated, skipped, touched

    def _login(self, accounts):
        # Imported here so a plain import never drags in Playwright.
        from accounts.razer import orders as order_service
        from accounts.razer.login import LoginError, login as razer_login

        self.stdout.write(f"Logging in {len(accounts)} account(s) sequentially...")
        ok = fail = 0
        for account in accounts:
            self.stdout.write(f"  {account.email} ... ", ending="")
            try:
                session_path = razer_login(account)
            except LoginError as exc:
                account.mark_error(str(exc))
                fail += 1
                self.stdout.write(self.style.ERROR(f"failed: {exc}"))
                continue
            account.mark_online(session_path)
            try:
                balances = order_service.fetch_balances(account)
                account.set_balances(balances["gold"], balances["silver"])
            except Exception:
                pass
            ok += 1
            self.stdout.write(self.style.SUCCESS("online"))

        self.stdout.write(
            self.style.SUCCESS(f"Login done: {ok} online, {fail} failed.")
        )
