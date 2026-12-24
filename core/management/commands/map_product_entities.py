from argparse import ArgumentParser
from typing import Any

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.marketplace.services.product_entity_mapping_service import map_product_entities
from core.models import Company


class Command(BaseCommand):
    help = "Map legacy product brand links to the product's business entity."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--company", required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            company = Company.objects.get(pk=options["company"])
        except (Company.DoesNotExist, ValueError, ValidationError) as error:
            raise CommandError(f"Unknown company: {options['company']}") from error
        counts = map_product_entities(company)
        self.stdout.write(
            f"Assigned: {counts.assigned}, already assigned: {counts.already_assigned}, "
            f"conflicts: {counts.conflicts}, unmapped: {counts.unmapped}, "
            f"skipped resolved: {counts.skipped_resolved}"
        )
