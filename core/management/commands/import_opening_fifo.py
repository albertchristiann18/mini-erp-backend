from argparse import ArgumentParser
from datetime import date
from typing import Any

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.inventory.models import Warehouse
from apps.inventory.services.opening_fifo_service import import_opening_fifo
from apps.marketplace.models import BusinessEntity
from core.models import Company


class Command(BaseCommand):
    help = "Import opening FIFO inventory from a FinOps workbook."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--company", required=True)
        parser.add_argument("--entity", required=True)
        parser.add_argument("--warehouse", required=True)
        parser.add_argument(
            "--opening-date",
            required=True,
            help="Workbook closing date; must match the configured opening cutoff if one exists.",
        )
        parser.add_argument("--workbook", required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            company = Company.objects.get(pk=options["company"])
            entity = BusinessEntity.objects.get(pk=options["entity"], company=company)
            warehouse = Warehouse.objects.get(pk=options["warehouse"], company=company)
            count = import_opening_fifo(
                company,
                entity,
                warehouse,
                date.fromisoformat(options["opening_date"]),
                options["workbook"],
            )
        except (
            Company.DoesNotExist,
            BusinessEntity.DoesNotExist,
            Warehouse.DoesNotExist,
            ValueError,
            ValidationError,
        ) as error:
            raise CommandError(f"Opening FIFO import failed: {error}") from error
        self.stdout.write(f"Imported {count} opening FIFO layers")
