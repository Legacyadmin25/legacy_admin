from django.core.management.base import BaseCommand

from branches.banks import sync_south_african_banks


class Command(BaseCommand):
    help = "Seeds or updates all registered South African banks and universal branch codes."

    def handle(self, *args, **options):
        created_count, updated_count = sync_south_african_banks()
        self.stdout.write(
            self.style.SUCCESS(
                f"South African banks synchronized ({created_count} added, {updated_count} updated)."
            )
        )
