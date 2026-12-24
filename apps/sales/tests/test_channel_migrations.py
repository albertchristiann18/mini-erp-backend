from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import StateApps
from django.test import TransactionTestCase

from apps.catalog.tests.factories import ProductFactory
from apps.marketplace.models import Brand, MarketplaceConnection
from apps.marketplace.tests.factories import BrandFactory, BusinessEntityFactory
from apps.sales.models import SalesOrder
from apps.sales.tests.factories import SalesOrderFactory
from core.factories import CompanyFactory

BEFORE_MARKETPLACE = ("marketplace", "0008_brand_marketplace_optional")
BEFORE_SALES = ("sales", "0013_salesorder_shopee_paid_date")
BEFORE_UNIQUE_NUMBER = ("sales", "0014_require_sales_channel")


def _migrate_to(target: tuple[str, str]) -> StateApps:
    """Roll back to the target and return the historical models of that point."""
    return MigrationExecutor(connection).migrate([target]).apps


def _migrate_to_latest() -> None:
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


def _is_applied(app: str, name: str) -> bool:
    return (app, name) in MigrationRecorder(connection).applied_migrations()


class SalesChannelGuardMigrationTest(TransactionTestCase):
    def test_stops_on_an_order_without_a_channel_and_passes_once_assigned(self) -> None:
        order = SalesOrderFactory()
        channel_id = order.sales_channel.pk
        self.addCleanup(_migrate_to_latest)
        apps = _migrate_to(BEFORE_SALES)
        orders = apps.get_model("sales", "SalesOrder").objects

        def drop_bad_rows() -> None:
            # Only after a failed run: the old models no longer match a migrated table.
            if not _is_applied("sales", "0014_require_sales_channel"):
                orders.all().delete()

        self.addCleanup(drop_bad_rows)
        orders.update(sales_channel=None)

        with self.assertRaisesMessage(RuntimeError, "1 sales order(s) have none"):
            _migrate_to_latest()

        orders.update(sales_channel_id=channel_id)
        _migrate_to_latest()
        self.assertEqual(SalesOrder.objects.get().sales_channel.pk, channel_id)
        self.assertTrue(MarketplaceConnection.objects.filter(pk=channel_id).exists())


class OrderNumberGuardMigrationTest(TransactionTestCase):
    def test_lists_duplicate_numbers_and_passes_once_fixed(self) -> None:
        company = CompanyFactory()
        orders_made = SalesOrderFactory.create_batch(6, company=company)
        # The DB trigger assigns the SO numbers; read them while the model matches the schema.
        for order in orders_made:
            order.refresh_from_db()
        channel = orders_made[0].sales_channel
        self.addCleanup(_migrate_to_latest)
        apps = _migrate_to(BEFORE_UNIQUE_NUMBER)
        orders = apps.get_model("sales", "SalesOrder").objects

        def drop_bad_rows() -> None:
            if not _is_applied("sales", "0015_unique_order_number_per_channel"):
                orders.all().delete()

        self.addCleanup(drop_bad_rows)
        # The last two orders keep a blank number, which is never a duplicate.
        first, second, third, fourth = [order.order_number for order in orders_made[:4]]
        orders.filter(order_number__in=[first, second]).update(marketplace_order_number="CLASH-1")
        orders.filter(order_number__in=[third, fourth]).update(marketplace_order_number="CLASH-2")

        with self.assertRaises(RuntimeError) as caught:
            _migrate_to_latest()

        groups = str(caught.exception).splitlines()[1:]
        prefix = f"channel {channel.pk} ({channel.display_name}), number "
        self.assertEqual(
            groups,
            [
                f"{prefix}CLASH-1: {', '.join(sorted([first, second]))}",
                f"{prefix}CLASH-2: {', '.join(sorted([third, fourth]))}",
            ],
        )

        orders.filter(order_number__in=[second, fourth]).update(marketplace_order_number="")
        _migrate_to_latest()
        self.assertEqual(SalesOrder.objects.count(), 6)


class BrandLinkGuardMigrationTest(TransactionTestCase):
    def test_stops_on_unmapped_links_and_open_conflicts_and_keeps_surviving_data(
        self,
    ) -> None:
        entity = BusinessEntityFactory()
        product = ProductFactory(
            company=entity.company, category__company=entity.company, business_entity=None
        )
        other_brand = BrandFactory(company=entity.company)
        third_brand = BrandFactory(company=entity.company)
        matched = ProductFactory(
            company=entity.company, category__company=entity.company, business_entity=entity
        )
        self.addCleanup(_migrate_to_latest)
        apps = _migrate_to(BEFORE_MARKETPLACE)
        links = apps.get_model("marketplace", "ProductBusinessEntity").objects
        conflicts = apps.get_model("marketplace", "ProductEntityConflict").objects

        def drop_bad_rows() -> None:
            if not _is_applied("marketplace", "0009_remove_legacy_organization_models"):
                links.all().delete()
                conflicts.all().delete()

        self.addCleanup(drop_bad_rows)
        links.create(
            company_id=entity.company.pk,
            product_id=product.pk,
            business_entity_id=entity.brand.pk,
        )
        conflicts.create(
            company_id=entity.company.pk, product_id=product.pk, reason="DIRECT_MISMATCH"
        )
        for brand in (entity.brand, other_brand):
            links.create(
                company_id=entity.company.pk, product_id=matched.pk, business_entity_id=brand.pk
            )

        with self.assertRaisesMessage(RuntimeError, "1 link(s)"):
            _migrate_to_latest()

        apps.get_model("catalog", "Product").objects.filter(pk=product.pk).update(
            business_entity_id=entity.pk
        )
        with self.assertRaisesMessage(RuntimeError, "1 product entity conflict(s)"):
            _migrate_to_latest()

        # Two wrong links and no conflict row: one product, counted once.
        conflicts.all().delete()
        links.filter(product_id=product.pk).update(business_entity_id=other_brand.pk)
        links.create(
            company_id=entity.company.pk,
            product_id=product.pk,
            business_entity_id=third_brand.pk,
        )
        with self.assertRaisesMessage(RuntimeError, "1 product(s) have brand links"):
            _migrate_to_latest()

        conflicts.create(
            company_id=entity.company.pk,
            product_id=product.pk,
            reason="DIRECT_MISMATCH",
            resolved_at=product.cdate,
        )
        _migrate_to_latest()
        self.assertTrue(Brand.objects.filter(pk=entity.brand.pk).exists())
        product.refresh_from_db()
        self.assertEqual(product.business_entity_id, entity.pk)
