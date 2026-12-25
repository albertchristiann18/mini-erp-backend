import io
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import openpyxl
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.catalog.models import Product, ProductVariant
from apps.catalog.services.catalog_import_service import CatalogImportService
from apps.catalog.tests.factories import (
    CategoryFactory,
    ProductFactory,
    ProductVariantFactory,
    ProductVariantMarketplaceFactory,
)
from apps.inventory.tests.factories import ProductVariantWarehouseFactory
from apps.marketplace.shopee.order_sync import ShopeeOrderSyncer
from apps.marketplace.shopee.product_match import ShopeeProductMatchService
from apps.marketplace.shopee.tests.factories import ShopeeShopFactory
from apps.marketplace.tests.factories import (
    BusinessEntityFactory,
    MarketplaceConnectionFactory,
    MarketplaceFactory,
)
from apps.marketplace.tiktok.order_sync import TikTokOrderSyncer
from apps.marketplace.tiktok.tests.factories import TikTokShopFactory
from apps.purchasing.models import PurchaseOrderDetail
from apps.purchasing.services.po_import_service import build_po_variant_map
from apps.purchasing.services.sourcing_product_service import SourcingProductService
from apps.purchasing.services.sourcing_service import SourcingService
from apps.purchasing.tests.factories import PurchaseOrderFactory, SupplierFactory
from apps.sales.services.sales_import_service import build_sales_variant_map
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory
from core.parsers.import_master_data_parser import MasterSkuRow, VariantRow
from core.parsers.import_purchase_orders_parser import ParsedPoSheet, PoLineRow
from core.parsers.import_sales_parser import ParsedSalesItem, ParsedSalesOrder


class TwoEntityTestMixin:
    """The same codes exist in two entities of one company, and in another company."""

    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.entity = BusinessEntityFactory(company=self.company)
        self.other_entity = BusinessEntityFactory(company=self.company)
        other_company = CompanyFactory()
        # Made first, so an unscoped lookup would find these.
        self.foreign = self._variant(BusinessEntityFactory(company=other_company), other_company)
        self.theirs = self._variant(self.other_entity)
        self.ours = self._variant(self.entity)

    def _variant(
        self, entity: object, company: object = None, code: str = "VAR-1", sku: str = "SEG-001"
    ) -> ProductVariant:
        product = ProductFactory(
            company=company or self.company, business_entity=entity, sku_code=sku
        )
        return ProductVariantFactory(product=product, sku_variant_code=code)


class MarketplaceSkuLookupTest(TwoEntityTestMixin, TestCase):
    def _shopee_channel(self) -> object:
        shop = ShopeeShopFactory(
            company=self.company,
            marketplace=MarketplaceFactory(),
            default_warehouse=self.warehouse,
        )
        MarketplaceConnectionFactory(
            company=self.company, shopee_shop=shop, business_entity=self.entity
        )
        return shop

    def test_shopee_order_picks_the_shops_entity(self) -> None:
        syncer = ShopeeOrderSyncer(self._shopee_channel())

        self.assertEqual(syncer._find_variants([{"model_sku": "VAR-1"}]), [self.ours])

    def test_shopee_order_looks_up_all_items_in_one_query(self) -> None:
        second = self._variant(self.entity, code="VAR-2", sku="SEG-002")
        syncer = ShopeeOrderSyncer(self._shopee_channel())
        items = [
            {"model_sku": "VAR-1", "item_sku": "VAR-2"},
            {"model_sku": "UNKNOWN", "item_sku": "VAR-2"},
            {"item_sku": "UNKNOWN"},
        ]

        with self.assertNumQueries(1):
            variants = syncer._find_variants(items)

        self.assertEqual(variants, [self.ours, second, None])

    def test_shopee_order_does_not_match_a_product_without_entity(self) -> None:
        self._variant(None, code="FREE", sku="SEG-002")

        syncer = ShopeeOrderSyncer(self._shopee_channel())

        self.assertEqual(syncer._find_variants([{"model_sku": "FREE"}]), [None])

    @patch("apps.marketplace.shopee.product_match.ShopeeClient")
    def test_shopee_matching_links_the_shops_entity_variant(self, client_class: MagicMock) -> None:
        shop = self._shopee_channel()
        listings = [
            ProductVariantMarketplaceFactory(
                product_variant=variant, marketplace=shop.marketplace, company=self.company
            )
            for variant in (self.theirs, self.ours)
        ]
        client = client_class.return_value
        client.get_item_list.return_value = {"item_id_list": [1, 2]}
        client.get_item_base_info.return_value = {
            "item_list": [{"item_id": 1, "item_sku": ""}, {"item_id": 2, "item_sku": "VAR-1"}]
        }
        client.get_model_list.side_effect = [
            {"model": [{"model_sku": "VAR-1", "model_id": 7}]},
            {"model": []},
        ]

        result = ShopeeProductMatchService().match_products_for_shop(shop)

        for listing in listings:
            listing.refresh_from_db()
        self.assertEqual(result["matched"], 2)
        self.assertEqual([listing.shopee_item_id for listing in listings], [None, 2])

    @patch("apps.marketplace.shopee.product_match.ShopeeClient")
    def test_shopee_matching_queries_do_not_grow_with_listings(
        self, client_class: MagicMock
    ) -> None:
        second = self._variant(self.entity, code="VAR-2", sku="SEG-002")
        shop = self._shopee_channel()
        listings = [
            ProductVariantMarketplaceFactory(
                product_variant=variant, marketplace=shop.marketplace, company=self.company
            )
            for variant in (self.ours, second)
        ]
        client = client_class.return_value
        client.get_model_list.return_value = {"model": []}

        def match(*skus: str) -> tuple[int, int]:
            ids = list(range(1, len(skus) + 1))
            client.get_item_list.return_value = {"item_id_list": ids}
            client.get_item_base_info.return_value = {
                "item_list": [{"item_id": i, "item_sku": sku} for i, sku in zip(ids, skus)]
            }
            with CaptureQueriesContext(connection) as queries:
                result = ShopeeProductMatchService().match_products_for_shop(shop)
            return result["matched"], len(queries)

        _, one_listing_queries = match("VAR-1")
        matched, queries = match("VAR-1", "VAR-1", "VAR-2")

        for listing in listings:
            listing.refresh_from_db()
        self.assertEqual(matched, 3)
        self.assertEqual(queries, one_listing_queries)
        # Items 1 and 2 share VAR-1: the later one wins.
        self.assertEqual([listing.shopee_item_id for listing in listings], [2, 3])

    def test_shopee_matching_ignores_a_connection_of_another_company(self) -> None:
        shop = ShopeeShopFactory(company=self.company, marketplace=MarketplaceFactory())
        MarketplaceConnectionFactory(company=CompanyFactory(), shopee_shop=shop)

        result = ShopeeProductMatchService().match_products_for_shop(shop)

        self.assertEqual(result["errors"], ["No active MarketplaceConnection for this shop"])
        self.assertEqual((result["matched"], result["skipped"]), (0, 0))

    @patch("apps.marketplace.tiktok.order_sync.TikTokClient")
    def test_tiktok_order_picks_the_shops_entity(self, _client: MagicMock) -> None:
        shop = TikTokShopFactory(company=self.company, warehouse=self.warehouse)
        MarketplaceConnectionFactory(
            company=self.company, platform="TIKTOK", tiktok_shop=shop, business_entity=self.entity
        )

        order = TikTokOrderSyncer(shop).upsert_order(
            {"order_id": "TT-1", "line_items": [{"seller_sku": "VAR-1", "sale_price": 1000}]}
        )

        self.assertEqual(order.items.get().product_variant_id, self.ours.pk)


class ReconciliationSkuLookupTest(TwoEntityTestMixin, APITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stocks = [
            ProductVariantWarehouseFactory(
                product_variant=variant,
                warehouse=self.warehouse,
                company=self.company,
                physical_qty=5,
            )
            for variant in (self.ours, self.theirs)
        ]
        profile = UserProfileFactory(company=self.company, user=UserFactory(is_staff=True))
        self.client.force_authenticate(user=profile.user)

    def _reconcile(self, **data: str) -> dict:
        workbook = openpyxl.Workbook()
        workbook.active.append(["SKU", "Stock"])
        workbook.active.append(["VAR-1", 9])
        content = io.BytesIO()
        workbook.save(content)
        data["file"] = SimpleUploadedFile("stock.xlsx", content.getvalue())
        data["warehouse_id"] = str(self.warehouse.id)
        response = self.client.post("/inventory/marketplace_reconcile/", data, format="multipart")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def _quantities(self) -> list[int]:
        for stock in self.stocks:
            stock.refresh_from_db()
        return [stock.physical_qty for stock in self.stocks]

    def test_with_a_channel_only_that_entity_changes(self) -> None:
        channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.other_entity
        )

        self._reconcile(channel=str(channel.pk))

        self.assertEqual(self._quantities(), [5, 9])

    def test_without_a_channel_a_code_in_two_entities_is_reported_not_guessed(self) -> None:
        for dry_run in ("true", "false"):
            result = self._reconcile(dry_run=dry_run)

            self.assertEqual(result["reconciled"], [])
            self.assertIn("more than one", result["not_found"][0]["reason"])
        self.assertEqual(self._quantities(), [5, 5])

    def test_an_inactive_twin_in_another_entity_still_makes_the_code_ambiguous(self) -> None:
        ProductVariant.objects.filter(pk=self.theirs.pk).update(is_active=False)

        for dry_run in ("true", "false"):
            result = self._reconcile(dry_run=dry_run)

            self.assertEqual(result["reconciled"], [])
            self.assertIn("more than one", result["not_found"][0]["reason"])
        self.assertEqual(self._quantities(), [5, 5])

    def test_a_single_inactive_variant_is_not_found_without_a_reason(self) -> None:
        ProductVariant.objects.filter(pk=self.theirs.pk).update(sku_variant_code="OTHER")
        ProductVariant.objects.filter(pk=self.ours.pk).update(is_active=False)

        result = self._reconcile()

        self.assertNotIn("reason", result["not_found"][0])
        self.assertEqual(self._quantities(), [5, 5])


class ImportSkuLookupTest(TwoEntityTestMixin, TestCase):
    def test_sales_import_matches_the_channels_entity_and_skips_unknown_codes(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.company, business_entity=self.entity)
        order = ParsedSalesOrder(
            order_number="1",
            status="COMPLETED",
            is_stock_affecting=False,
            order_date=datetime(2025, 5, 1, tzinfo=timezone.utc),
            customer_name="",
            courier_name="",
            tracking_number="",
            subtotal=0,
            net_revenue=0,
            sheet_name="Sales May 2025",
            items=[ParsedSalesItem(code, 1, 0, 0) for code in ("VAR-1", "UNKNOWN")],
        )

        variant_map = build_sales_variant_map(self.company, str(channel.pk), [order])

        self.assertEqual(variant_map, {"VAR-1": str(self.ours.pk)})

    def test_po_import_refuses_a_code_in_two_entities(self) -> None:
        row = PoLineRow(
            sku_variant_code="VAR-1",
            order_qty=1,
            unit_price_rmb=Decimal("1"),
            stock_on_hand=None,
        )
        sheet = ParsedPoSheet("PO", date(2025, 4, 1), 2200, [row])

        with self.assertRaisesMessage(ValidationError, "VAR-1"):
            build_po_variant_map(self.company, [sheet])

    def test_catalog_reimport_after_entity_assignment_creates_nothing(self) -> None:
        CategoryFactory(company=self.company, category_code="SEG")
        rows = (
            [MasterSkuRow("SEG-001", "SEG", "Set", "")],
            [VariantRow("SEG-001", "VAR-1", "", "Set", "", "", "", Decimal(0), Decimal(0), 3)],
        )
        before = (Product.objects.count(), ProductVariant.objects.count())

        result = CatalogImportService().import_master_data(self.company, *rows)

        self.assertEqual(result.ambiguous_product_codes, ["SEG-001"])
        self.assertEqual(result.ambiguous_variant_codes, ["VAR-1"])
        self.assertEqual((Product.objects.count(), ProductVariant.objects.count()), before)
        self.assertEqual(result.warehouse_stock_created, 0)


class SourcingSkuLookupTest(TwoEntityTestMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.supplier = SupplierFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)

    def _import(self, buying_entity: object, code: str) -> dict:
        po = PurchaseOrderFactory(
            company=self.company, warehouse=self.warehouse, buying_entity=buying_entity
        )
        row = {
            "product_name": "Set",
            "variant_code": code,
            "category_id": str(self.category.id),
            "unit_price": "10",
        }
        return SourcingProductService().import_and_add(
            po=po, supplier_id=str(self.supplier.id), rows=[row]
        )

    def test_the_buying_entitys_variant_is_preferred(self) -> None:
        result = self._import(self.entity, "VAR-1")

        self.assertEqual(len(result["added"]), 1, result)
        self.assertEqual(PurchaseOrderDetail.objects.get().product_variant.pk, self.ours.pk)

    def test_a_code_still_ambiguous_is_skipped_with_a_reason(self) -> None:
        before = ProductVariant.objects.count()

        result = self._import(None, "VAR-1")

        self.assertIn("more than one", str(result["skipped"]))
        self.assertEqual(result["added"], [])
        self.assertEqual(ProductVariant.objects.count(), before)

    def test_an_ambiguous_product_code_creates_no_third_product(self) -> None:
        before = Product.objects.count()

        result = self._import(None, "SEG-001-NEW")

        self.assertIn("more than one", str(result["skipped"]))
        self.assertEqual(Product.objects.count(), before)

    def test_a_variant_code_already_in_the_company_creates_no_second_product(self) -> None:
        self._variant(self.entity, code="ABC-9-RED", sku="SEG-002")

        result = self._import(None, "ABC-9-RED")

        self.assertEqual(len(result["added"]), 1, result)
        self.assertFalse(Product.objects.filter(sku_code="ABC-9").exists())

    def test_a_variant_under_another_product_than_the_derived_one_is_asked_about(self) -> None:
        self._variant(self.entity, code="ABC-9-RED", sku="SEG-002")
        derived = ProductFactory(
            company=self.company, business_entity=self.entity, sku_code="ABC-9"
        )

        result = self._import(None, "ABC-9-RED")

        self.assertEqual(result["added"], [])
        self.assertEqual(
            [c["existing_product_id"] for c in result["sku_conflicts"]], [str(derived.id)]
        )

    def _two_derived_products(self, variant_product_sku: str) -> None:
        """ABC-9 exists in both entities; ABC-9-RED sits under `variant_product_sku`."""
        self._variant(self.entity, code="ABC-9-RED", sku=variant_product_sku)
        for entity in (self.entity, self.other_entity):
            if (entity, variant_product_sku) != (self.entity, "ABC-9"):
                ProductFactory(company=self.company, business_entity=entity, sku_code="ABC-9")

    def test_an_ambiguous_derived_code_with_the_variant_elsewhere_is_skipped(self) -> None:
        self._two_derived_products("SEG-002")

        result = self._import(None, "ABC-9-RED")

        self.assertIn("more than one", str(result["skipped"]))
        self.assertEqual(result["added"], [])

    def test_a_variant_under_one_of_the_derived_products_is_added(self) -> None:
        self._two_derived_products("ABC-9")

        result = self._import(None, "ABC-9-RED")

        self.assertEqual(len(result["added"]), 1, result)

    def test_preview_does_not_link_an_ambiguous_code(self) -> None:
        workbook = openpyxl.Workbook()
        workbook.active.title = "Items"
        workbook.active.append(["variant_code", "unit_price"])
        workbook.active.append(["VAR-1", 10])
        content = io.BytesIO()
        workbook.save(content)

        result = SourcingService().parse_excel_preview(content.getvalue(), self.company)

        self.assertIsNone(result["valid"][0]["variant_id"])
