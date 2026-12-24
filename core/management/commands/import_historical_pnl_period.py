from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from apps.finance.services.historical_period_service import import_historical_period
from apps.marketplace.models import BusinessEntity
from core.models import Company


class Command(BaseCommand):
    help = "Import one historical P&L workbook as a frozen period."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--company", required=True)
        parser.add_argument("--entity", required=True)
        parser.add_argument("--period", required=True)
        parser.add_argument("--file", required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            company = Company.objects.get(pk=options["company"])
            entity = BusinessEntity.objects.get(pk=options["entity"], company=company)
            import_historical_period(company, entity, options["period"], options["file"])
        except (Company.DoesNotExist, BusinessEntity.DoesNotExist, ValueError) as error:
            raise CommandError(f"Historical P&L import failed: {error}") from error
