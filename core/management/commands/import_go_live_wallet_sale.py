from argparse import ArgumentParser
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from rest_framework.exceptions import APIException

from apps.finance.services.go_live_wallet_service import import_go_live_wallet_sale
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from core.models import Company


class Command(BaseCommand):
    help = "Book released wallet cash as the entity's go-live Sales row."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--company", required=True)
        parser.add_argument("--entity", required=True)
        parser.add_argument("--channel", required=True)
        parser.add_argument("--amount", required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            company = Company.objects.get(pk=options["company"])
            entity = BusinessEntity.objects.get(pk=options["entity"], company=company)
            channel = MarketplaceConnection.objects.get(pk=options["channel"], company=company)
            _, created = import_go_live_wallet_sale(
                company, entity, channel, Decimal(options["amount"])
            )
        except (
            Company.DoesNotExist,
            BusinessEntity.DoesNotExist,
            MarketplaceConnection.DoesNotExist,
            InvalidOperation,
            ValidationError,
            ValueError,
            APIException,
        ) as error:
            raise CommandError(f"Go-live wallet sale import failed: {error}") from error
        self.stdout.write("Created" if created else "Already imported")
