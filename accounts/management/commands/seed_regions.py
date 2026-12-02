from django.core.management.base import BaseCommand

from accounts.models import Region

# The storefronts in common use. `razer_region_id` is Razer's own numeric id,
# which some catalog endpoints want; it is optional for order history.
REGIONS = [
    ("Global", "global", "https://gold.razer.com/global/en", 28, "USD"),
    ("Bangladesh", "bd", "https://gold.razer.com/bd/en", 8, "BDT"),
    ("Malaysia", "my", "https://gold.razer.com/my/en", 1, "MYR"),
    ("Singapore", "sg", "https://gold.razer.com/sg/en", 2, "SGD"),
    ("Indonesia", "id", "https://gold.razer.com/id/en", 3, "IDR"),
    ("Philippines", "ph", "https://gold.razer.com/ph/en", 4, "PHP"),
    ("Thailand", "th", "https://gold.razer.com/th/en", 5, "THB"),
    ("Vietnam", "vn", "https://gold.razer.com/vn/en", 6, "VND"),
    ("India", "in", "https://gold.razer.com/in/en", 7, "INR"),
    ("Turkey", "tr", "https://gold.razer.com/tr/en", 18, "TRY"),
    ("Brazil", "br", "https://gold.razer.com/br/en", 20, "BRL"),
    ("United States", "us", "https://gold.razer.com/us/en", 22, "USD"),
    ("Pakistan", "pk", "https://gold.razer.com/pk/en", 9, "PKR"),
    ("Nepal", "np", "https://gold.razer.com/np/en", 10, "NPR"),
]


class Command(BaseCommand):
    help = "Create or update the built-in Razer region list. Safe to re-run."

    def handle(self, *args, **options):
        created = updated = 0
        for name, code, url, region_id, currency in REGIONS:
            _, was_created = Region.objects.update_or_create(
                code=code,
                defaults={
                    "name": name,
                    "url": url,
                    "razer_region_id": region_id,
                    "currency_code": currency,
                    "is_active": True,
                },
            )
            if was_created:
                created += 1
            else:
                updated += 1

        self.stdout.write(
            self.style.SUCCESS(f"Regions: {created} created, {updated} updated.")
        )
