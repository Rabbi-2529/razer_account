from django.core.management.base import BaseCommand

from accounts.crypto import generate_key


class Command(BaseCommand):
    help = (
        "Generate a Fernet key for RAZER_ENCRYPTION_KEY. Copy the output into "
        "your .env file. Changing this key later makes already-stored Razer "
        "passwords unreadable, so they would need re-entering."
    )

    def handle(self, *args, **options):
        key = generate_key()
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS("Add this line to your .env file:"))
        self.stdout.write("")
        self.stdout.write(f"RAZER_ENCRYPTION_KEY={key}")
        self.stdout.write("")
        self.stdout.write(
            self.style.WARNING(
                "Keep it out of version control. Losing it means re-entering "
                "every stored Razer password."
            )
        )
