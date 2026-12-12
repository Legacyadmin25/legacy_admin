from branches.banks import sync_south_african_banks


def add_initial_banks():
    created_count, updated_count = sync_south_african_banks()
    print(f"South African banks synchronized ({created_count} added, {updated_count} updated).")


if __name__ == "__main__":
    import os
    import django

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "legacyadmin.settings")
    django.setup()
    add_initial_banks()
