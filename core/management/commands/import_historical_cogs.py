from argparse import ArgumentParser
from datetime import datetime
from typing import Any
from zipfile import BadZipFile

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from openpyxl.utils.exceptions import InvalidFileException

from apps.finance.services.historical_cogs_service import (
    HistoricalCogsWorkbookError,
    import_historical_cogs,
)
from apps.marketplace.models import BusinessEntity
from core.models import Company


class Command(BaseCommand):
    help = "Import Shopee historical COGS and optional manually verified buyer-paid interval."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--company", required=True)
        parser.add_argument("--entity", required=True)
        parser.add_argument("--register", required=True)
        parser.add_argument("--costs", required=True)
        parser.add_argument(
            "--verified-start",
            help="Inclusive timezone-aware buyer-paid time; manually verified, never inferred.",
        )
        parser.add_argument(
            "--verified-end",
            help="Exclusive timezone-aware buyer-paid time; manually verified, never inferred.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            company = Company.objects.get(pk=options["company"])
            entity = BusinessEntity.objects.get(pk=options["entity"], company=company)
            start = (
                datetime.fromisoformat(options["verified_start"])
                if options["verified_start"]
                else None
            )
            end = (
                datetime.fromisoformat(options["verified_end"]) if options["verified_end"] else None
            )
            import_historical_cogs(
                company, entity, options["register"], options["costs"], start, end
            )
        except HistoricalCogsWorkbookError as error:
            raise CommandError(f"Historical COGS import failed: {error}") from error
        except (
            Company.DoesNotExist,
            BusinessEntity.DoesNotExist,
            ValueError,
            OSError,
            ValidationError,
            InvalidFileException,
            BadZipFile,
        ) as error:
            raise CommandError("Historical COGS import failed") from error
