from decimal import Decimal
from io import BytesIO
from typing import Any
from unittest.mock import MagicMock, patch

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from PIL import Image
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.catalog.models import Product, ProductVariant
from apps.catalog.selectors import products_by_sku, variants_by_sku
from apps.catalog.services.catalog_import_service import CatalogImportService
from apps.catalog.services.product_service import (
    ProductService,
    SkuClashError,
    sync_mirror_variants,
)
from apps.catalog.tests.factories import (
    ProductDimensionImageFactory,
    ProductFactory,
    ProductPhotoFactory,
    ProductVariantFactory,
    ProductVariantMarketplaceFactory,
    create_mirror_of,
)
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.shopee.exceptions import ShopeeAPIError
from apps.marketplace.shopee.tests.factories import ShopeeShopFactory
from apps.marketplace.tests.factories import (
    BusinessEntityFactory,
    MarketplaceConnectionFactory,
    MarketplaceFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory
from core.parsers.import_master_data_parser import MasterSkuRow, VariantRow
from core.permissions import IsStaffOrReadOnly

_real_staff_permission = IsStaffOrReadOnly.has_permission


class MirroredProductTestCase(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.owner = BusinessEntityFactory(company=self.company)
        self.seller = BusinessEntityFactory(company=self.company)
        self.warehouse = WarehouseFactory(company=self.company)
        self.product = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=self.owner,
            name="Shirt",
            variant_options={"size": ["S"]},
            dim1_key="size",
            dim1_options=["S"],
        )
        self.product.refresh_from_db()
        self.variant = ProductVariantFactory(
            product=self.product,
            name="S",
            sku_variant_code="SHIRT-S",
            variant_values={"size": "S"},
            base_price=Decimal("100.00"),
            current_cogs=Decimal("40.00"),
            total_available_qty=7,
            total_incoming_qty=3,
        )
        profile = UserProfileFactory(company=self.company, user=UserFactory(is_staff=True))
        self.client.force_authenticate(user=profile.user)

    def _create(self, entity_id: object, product: Product | None = None) -> Response:
        product = product or self.product
        return self.client.post(
            f"/product/{product.id}/mirrors/", {"business_entity": str(entity_id)}, format="json"
        )

    def _mirror(self) -> Product:
        return create_mirror_of(self.product, self.seller)

    def _save_variants(self, product: Product, variants: list[dict], options: Any) -> Response:
        return self.client.post(
            f"/product/{product.id}/save_variants/",
            {"variant_options": options, "variants": variants},
            format="json",
        )

    def _row(self, variant: ProductVariant, **changes: Any) -> dict:
        return {
            "id": str(variant.id),
            "variant_values": variant.variant_values,
            "sku_variant_code": variant.sku_variant_code,
            "base_price": str(variant.base_price),
            **changes,
        }

    def _add_size_to_source(self) -> Response:
        return self._save_variants(
            self.product,
            [
                self._row(self.variant),
                {
                    "variant_values": {"size": "M"},
                    "sku_variant_code": "SHIRT-M",
                    "base_price": "120.00",
                },
            ],
            {"size": ["S", "M"]},
        )


class CreateMirrorApiTest(MirroredProductTestCase):
    def test_mirror_is_a_linked_copy_in_the_other_entity(self) -> None:
        self.variant.photo.save("s.jpg", ContentFile(b"variant"))
        ProductDimensionImageFactory(product=self.product, dim_key="size", dim_value="S")
        ProductPhotoFactory(product=self.product)

        response = self._create(self.seller.id)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["business_entity"], str(self.seller.id))
        self.assertEqual(
            response.data["mirror_of"],
            {
                "id": str(self.product.id),
                "business_entity": str(self.owner.id),
                "business_entity_name": self.owner.name,
            },
        )
        mirror = Product.objects.get(pk=response.data["id"])
        self.assertEqual(
            (mirror.name, mirror.sku_code, mirror.dim1_options, mirror.variant_options),
            ("Shirt", self.product.sku_code, ["S"], {"size": ["S"]}),
        )
        variant = mirror.variants.get()
        self.assertEqual(variant.mirror_of_id, self.variant.id)
        self.assertEqual(
            (variant.sku_variant_code, variant.base_price, variant.variant_values),
            ("SHIRT-S", Decimal("100.00"), {"size": "S"}),
        )
        self.assertNotEqual(variant.photo.name, self.variant.photo.name)
        self.assertEqual(mirror.photos.count(), 1)
        self.assertNotEqual(
            mirror.dimension_images.get().photo.name,
            self.product.dimension_images.get().photo.name,
        )
        self.assertFalse(variant.warehouse_stocks.exists())

        source = self.client.get(f"/product/{self.product.id}/").data
        self.assertIsNone(source["mirror_of"])
        self.assertEqual(
            source["mirrors"],
            [
                {
                    "id": str(mirror.id),
                    "business_entity": str(self.seller.id),
                    "business_entity_name": self.seller.name,
                    "is_active": True,
                }
            ],
        )

    def _assert_refused(self, response: Response) -> None:
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn("error", response.data)

    def test_product_without_an_entity_cannot_be_mirrored(self) -> None:
        product = ProductFactory(company=self.company, category__company=self.company)

        self._assert_refused(self._create(self.seller.id, product))

    def test_a_mirror_cannot_be_mirrored(self) -> None:
        third = BusinessEntityFactory(company=self.company)

        self._assert_refused(self._create(third.id, self._mirror()))

    def test_the_products_own_entity_is_refused(self) -> None:
        self._assert_refused(self._create(self.owner.id))

    def test_a_second_mirror_for_an_entity_is_refused(self) -> None:
        self._mirror()

        self._assert_refused(self._create(self.seller.id))
        self.assertEqual(self.product.mirrors.count(), 1)

    def test_a_taken_product_or_variant_code_is_refused_and_nothing_is_made(self) -> None:
        other = ProductFactory(
            company=self.company, category__company=self.company, business_entity=self.seller
        )
        taken = ProductVariantFactory(product=other, sku_variant_code="SHIRT-S")
        products = Product.objects.count()

        self._assert_refused(self._create(self.seller.id))
        self.assertEqual(Product.objects.count(), products)

        taken.delete()
        Product.objects.filter(pk=other.pk).update(sku_code=self.product.sku_code)

        self._assert_refused(self._create(self.seller.id))
        self.assertEqual(Product.objects.count(), products)

    def test_another_companys_product_or_entity_is_not_found(self) -> None:
        foreign_product = ProductFactory()

        for response in (
            self._create(self.seller.id, foreign_product),
            self._create(BusinessEntityFactory().id),
        ):
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(self.product.mirrors.exists())

    def test_non_staff_cannot_create_a_mirror(self) -> None:
        profile = UserProfileFactory(company=self.company)
        self.client.force_authenticate(user=profile.user)

        with patch.object(IsStaffOrReadOnly, "has_permission", _real_staff_permission):
            response = self._create(self.seller.id)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.product.mirrors.exists())


class MirrorOwnDetailsTest(MirroredProductTestCase):
    def test_own_name_price_and_code_leave_the_source_unchanged(self) -> None:
        mirror = self._mirror()
        variant = mirror.variants.get()

        renamed = self.client.patch(
            f"/product/{mirror.id}/", {"name": "Seller shirt"}, format="json"
        )
        repriced = self._save_variants(
            mirror,
            [self._row(variant, base_price="150.00", sku_variant_code="SELL-S")],
            {"size": ["S"]},
        )

        self.assertEqual(renamed.status_code, status.HTTP_200_OK, renamed.data)
        self.assertEqual(repriced.status_code, status.HTTP_200_OK, repriced.data)
        variant.refresh_from_db()
        self.assertEqual(
            (variant.sku_variant_code, variant.base_price), ("SELL-S", Decimal("150.00"))
        )
        self.product.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.product.name, "Shirt")
        self.assertEqual(
            (self.variant.sku_variant_code, self.variant.base_price),
            ("SHIRT-S", Decimal("100.00")),
        )

    def test_deleting_a_mirrors_variant_photo_keeps_the_sources_file(self) -> None:
        self.variant.photo.save("s.jpg", ContentFile(b"variant"))
        mirror = self._mirror()
        variant = mirror.variants.get()

        response = self.client.delete(f"/product/{mirror.id}/variants/{variant.id}/photo/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(self.variant.photo.storage.exists(self.variant.photo.name))

    def test_new_product_code_and_photo_on_the_mirror_leave_the_source_unchanged(self) -> None:
        self.variant.photo.save("s.jpg", ContentFile(b"variant"))
        source_photo = self.variant.photo.name
        source_code = self.product.sku_code
        mirror = self._mirror()
        variant = mirror.variants.get()
        copy_photo = variant.photo.name
        image = BytesIO()
        Image.new("RGB", (1, 1)).save(image, format="PNG")

        ProductService().update_product(
            str(mirror.id), str(self.company.id), {"sku_code": "SELL-SHIRT"}
        )
        response = self.client.post(
            f"/product/{mirror.id}/variants/{variant.id}/photo/",
            {"image": SimpleUploadedFile("new.png", image.getvalue(), content_type="image/png")},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        mirror.refresh_from_db()
        variant.refresh_from_db()
        self.assertEqual(mirror.sku_code, "SELL-SHIRT")
        self.assertNotEqual(variant.photo.name, copy_photo)
        self.product.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.product.sku_code, source_code)
        self.assertEqual(self.variant.photo.name, source_photo)
        self.assertTrue(self.variant.photo.storage.exists(source_photo))

    def test_a_photo_missing_from_storage_does_not_stop_the_mirror(self) -> None:
        self.variant.photo.save("s.jpg", ContentFile(b"variant"))
        self.variant.photo.storage.delete(self.variant.photo.name)
        image = ProductDimensionImageFactory(product=self.product, dim_key="size", dim_value="S")
        image.photo.storage.delete(image.photo.name)

        with self.assertLogs("apps.catalog.services.product_service", "WARNING") as logs:
            response = self._create(self.seller.id)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(len(logs.records), 2)
        mirror = Product.objects.get(pk=response.data["id"])
        self.assertFalse(mirror.variants.get().photo)
        self.assertFalse(mirror.dimension_images.get().photo)

    def test_sizes_and_colours_cannot_be_changed_on_the_mirror(self) -> None:
        mirror = self._mirror()
        variant = mirror.variants.get()
        refused = {
            "new size": ([self._row(variant), {"variant_values": {"size": "M"}}], {"size": ["S"]}),
            "missing size": ([], {"size": ["S"]}),
            "changed value": (
                [self._row(variant, variant_values={"size": "L"})],
                {"size": ["S"]},
            ),
            "changed options": ([self._row(variant)], {"size": ["S", "M"]}),
        }

        for case, (variants, options) in refused.items():
            with self.subTest(case=case):
                response = self._save_variants(mirror, variants, options)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        patched = self.client.patch(
            f"/product/{mirror.id}/", {"dim1_options": ["S", "M"]}, format="json"
        )

        self.assertEqual(patched.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(mirror.variants.get().variant_values, {"size": "S"})

    def test_mirror_of_an_imported_product_can_still_change_its_code(self) -> None:
        Product.objects.filter(pk=self.product.pk).update(
            variant_options=[{"id": "size", "name": "Size", "order": 1, "values": []}]
        )
        mirror = self._mirror()
        variant = mirror.variants.get()

        response = self._save_variants(mirror, [self._row(variant, sku_variant_code="SELL-S")], {})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        variant.refresh_from_db()
        self.assertEqual(variant.sku_variant_code, "SELL-S")
        mirror.refresh_from_db()
        self.assertEqual(len(mirror.variant_options), 1)

    def test_full_form_save_with_unchanged_sizes_passes(self) -> None:
        mirror = self._mirror()

        response = self.client.patch(
            f"/product/{mirror.id}/",
            {
                "name": "Seller shirt",
                "business_entity": str(self.seller.id),
                "variant_options": {"size": ["S"]},
                "dim1_key": "size",
                "dim1_options": ["S"],
                "dim2_key": "",
                "dim2_options": [],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["name"], "Seller shirt")


class SizesFollowSourceTest(MirroredProductTestCase):
    def test_a_new_size_reaches_every_mirror_with_the_sources_price_and_code(self) -> None:
        third = BusinessEntityFactory(company=self.company)
        mirrors = [self._mirror(), create_mirror_of(self.product, third)]

        response = self._add_size_to_source()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        added = self.product.variants.get(sku_variant_code="SHIRT-M")
        for mirror in mirrors:
            copy = mirror.variants.get(mirror_of=added)
            self.assertEqual(
                (copy.sku_variant_code, copy.base_price, copy.variant_values),
                ("SHIRT-M", Decimal("120.00"), {"size": "M"}),
            )
            mirror.refresh_from_db()
            self.assertEqual(mirror.variant_options, {"size": ["S", "M"]})

    def test_a_clash_on_the_mirrors_side_saves_nothing_and_names_the_code(self) -> None:
        self._mirror()
        other = ProductFactory(
            company=self.company, category__company=self.company, business_entity=self.seller
        )
        ProductVariantFactory(product=other, sku_variant_code="SHIRT-M")

        response = self._add_size_to_source()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("SHIRT-M", str(response.data["error"]))
        self.assertEqual(self.product.variants.count(), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variant_options, {"size": ["S"]})

    def _new_size_query_count(self, sources: list[Product], code: str) -> int:
        for number, source in enumerate(sources):
            ProductVariantFactory(product=source, sku_variant_code=f"{code}-{number}")
        with CaptureQueriesContext(connection) as queries:
            sync_mirror_variants(sources)
        return len(queries)

    def test_more_mirrors_and_more_sources_take_no_more_queries(self) -> None:
        self._mirror()
        one_mirror = self._new_size_query_count([self.product], "SHIRT-M")

        for _ in range(2):
            create_mirror_of(self.product, BusinessEntityFactory(company=self.company))
        three_mirrors = self._new_size_query_count([self.product], "SHIRT-L")

        other = ProductFactory(
            company=self.company, category__company=self.company, business_entity=self.owner
        )
        create_mirror_of(other, self.seller)
        two_sources = self._new_size_query_count([self.product, other], "SHIRT-XL")

        self.assertEqual((three_mirrors, two_sources), (one_mirror, one_mirror))

    def test_one_import_cannot_give_two_mirrors_of_an_entity_the_same_code(self) -> None:
        self._mirror()
        other = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=BusinessEntityFactory(company=self.company),
        )
        other.refresh_from_db()
        ProductVariantFactory(product=other, sku_variant_code="PANTS-S")
        create_mirror_of(other, self.seller)
        variants = ProductVariant.objects.count()
        codes = [self.product.sku_code, other.sku_code]

        with self.assertRaisesMessage(SkuClashError, "NEW-XL"):
            CatalogImportService().import_master_data(
                self.company,
                [MasterSkuRow(code, "SEG", "Shirt", "") for code in codes],
                [
                    VariantRow(code, "NEW-XL", "", "Shirt", "", "", "XL", Decimal(0), Decimal(0), 3)
                    for code in codes
                ],
            )

        self.assertEqual(ProductVariant.objects.count(), variants)

    def test_catalog_import_adds_a_new_size_to_the_mirror(self) -> None:
        mirror = self._mirror()

        CatalogImportService().import_master_data(
            self.company,
            [MasterSkuRow(self.product.sku_code, "SEG", "Shirt", "")],
            [
                VariantRow(
                    self.product.sku_code,
                    "SHIRT-L",
                    "",
                    "Shirt",
                    "",
                    "",
                    "L",
                    Decimal(0),
                    Decimal(0),
                    3,
                )
            ],
        )

        added = self.product.variants.get(sku_variant_code="SHIRT-L")
        self.assertEqual(mirror.variants.get(mirror_of=added).sku_variant_code, "SHIRT-L")
        self.assertFalse(mirror.variants.get(mirror_of=added).warehouse_stocks.exists())


class MirrorStockReadTest(MirroredProductTestCase):
    def setUp(self) -> None:
        super().setUp()
        ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse=self.warehouse, physical_qty=10
        )
        Product.objects.filter(pk=self.product.pk).update(total_qty=10, total_cogs=400)
        self.mirror = self._mirror()
        self.copy = self.mirror.variants.get()

    def test_product_response_shows_the_sources_stock(self) -> None:
        data = self.client.get(f"/product/{self.mirror.id}/").data

        self.assertEqual((data["total_qty"], data["total_cogs"]), (10, 400))
        variant = data["variants"][0]
        self.assertEqual(
            (
                variant["total_available_qty"],
                variant["total_incoming_qty"],
                Decimal(variant["current_cogs"]),
            ),
            (7, 3, Decimal("40.00")),
        )

    def test_stock_list_shows_the_sources_stock_with_and_without_a_warehouse(self) -> None:
        for query in ({}, {"warehouse": str(self.warehouse.id)}):
            with self.subTest(query=query):
                data = self.client.get("/product-variants/", query).data
                rows = data["results"] if isinstance(data, dict) else data
                stock = {
                    row["id"]: (row["physical_qty"], row["total_available_qty"]) for row in rows
                }
                self.assertEqual(stock[str(self.copy.id)], (10, 7))
                self.assertEqual(stock[str(self.variant.id)], (10, 7))

    def test_stock_list_says_which_rows_belong_to_a_mirror(self) -> None:
        data = self.client.get("/product-variants/").data
        rows = data["results"] if isinstance(data, dict) else data
        links = {row["id"]: row["mirror_of"] for row in rows}

        self.assertEqual(
            links[str(self.copy.id)],
            {
                "id": str(self.product.id),
                "business_entity": str(self.owner.id),
                "business_entity_name": self.owner.name,
            },
        )
        self.assertIsNone(links[str(self.variant.id)])

    def test_valuation_is_the_same_before_and_after_mirroring(self) -> None:
        ProductCogsFactory(
            company=self.company, product_variant=self.variant, warehouse=self.warehouse
        )
        before = self.client.get("/inventory-summary/").data

        create_mirror_of(self.product, BusinessEntityFactory(company=self.company))

        self.assertEqual(self.client.get("/inventory-summary/").data, before)

    def test_product_list_query_count_does_not_grow_with_mirrors(self) -> None:
        self.client.get("/product/")  # loads the signed-in user once
        with CaptureQueriesContext(connection) as one:
            self.client.get("/product/")
        for _ in range(3):
            create_mirror_of(self.product, BusinessEntityFactory(company=self.company))

        with CaptureQueriesContext(connection) as many:
            self.client.get("/product/")

        self.assertEqual(len(many), len(one))

    def _stock_costs(self, product: Product) -> tuple[str, str]:
        variant = self.client.get(f"/product/{product.id}/").data["variants"][0]
        return variant["unit_stock_cost"], variant["stock_cost_total"]

    def test_mirrors_stock_cost_comes_from_the_sources_fifo_layers(self) -> None:
        # Partly consumed: valued at remaining_cost, not quantity x unit cost.
        ProductCogsFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse,
            cogs_amount=Decimal("50"),
            remaining_qty=4,
            remaining_cost=Decimal("220.00"),
        )

        self.assertEqual(self._stock_costs(self.mirror), ("55.00", "220.00"))
        self.assertEqual(self._stock_costs(self.product), ("55.00", "220.00"))

    def test_mirrors_stock_cost_without_layers_uses_the_sources_current_cogs(self) -> None:
        self.assertEqual(self._stock_costs(self.mirror), ("40.00", "400.00"))
        self.assertEqual(self._stock_costs(self.product), ("40.00", "400.00"))


class StopMirrorApiTest(MirroredProductTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.mirror = self._mirror()

    def _patch(self, product: Product, data: dict) -> Response:
        return self.client.patch(f"/product/{product.id}/mirror/", data, format="json")

    def test_stops_and_resumes_selling_and_updates_the_shops(self) -> None:
        for is_active in (False, True):
            with self.subTest(is_active=is_active):
                with patch.object(ProductService, "_trigger_shopee_product_update") as push:
                    with self.captureOnCommitCallbacks(execute=True):
                        response = self._patch(self.mirror, {"is_active": is_active})

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["mirror_of"]["id"], str(self.product.id))
                push.assert_called_once_with(str(self.mirror.id))
                detail = self.client.get(f"/product/{self.product.id}/").data
                self.assertEqual(detail["mirrors"][0]["is_active"], is_active)
                self.product.refresh_from_db()
                self.assertTrue(self.product.is_active)

    def _list_mirror_on_shopee(self) -> None:
        warehouse = WarehouseFactory(company=self.company, is_marketplace_visible=True)
        ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse=warehouse, physical_qty=12
        )
        shop = ShopeeShopFactory(company=self.company, marketplace=MarketplaceFactory())
        MarketplaceConnectionFactory(company=self.company, shopee_shop=shop)
        ProductVariantMarketplaceFactory(
            product_variant=self.mirror.variants.get(),
            marketplace=shop.marketplace,
            company=self.company,
            shopee_item_id=1,
            shopee_model_id=2,
        )

    @patch("apps.marketplace.shopee.product_push.ShopeeClient")
    @patch("apps.marketplace.shopee.stock_sync.ShopeeClient")
    def test_stop_sends_zero_and_resume_sends_the_sources_stock(
        self, client: MagicMock, _push_client: MagicMock
    ) -> None:
        self._list_mirror_on_shopee()
        client.return_value.update_stock.return_value = {}

        for is_active, quantity in ((False, 0), (True, 12)):
            with self.subTest(is_active=is_active):
                client.return_value.update_stock.reset_mock()
                with self.captureOnCommitCallbacks(execute=True):
                    self._patch(self.mirror, {"is_active": is_active})

                client.return_value.update_stock.assert_called_once_with(
                    1, [{"model_id": 2, "normal_stock": quantity}]
                )

    @patch("apps.marketplace.shopee.product_push.ShopeeClient")
    @patch("apps.marketplace.shopee.stock_sync.ShopeeClient")
    def test_the_ordinary_edit_sends_stock_only_when_selling_changes(
        self, client: MagicMock, _push_client: MagicMock
    ) -> None:
        self._list_mirror_on_shopee()
        client.return_value.update_stock.return_value = {}
        url = f"/product/{self.mirror.id}/"

        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(url, {"is_active": False}, format="json")

        client.return_value.update_stock.assert_called_once_with(
            1, [{"model_id": 2, "normal_stock": 0}]
        )

        client.return_value.update_stock.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                url, {"description": "New", "is_active": False}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        client.return_value.update_stock.assert_not_called()

    @patch("apps.marketplace.shopee.product_push.ShopeeClient")
    @patch("apps.marketplace.shopee.stock_sync.ShopeeClient")
    def test_a_shop_failure_does_not_fail_the_stop(
        self, client: MagicMock, _push_client: MagicMock
    ) -> None:
        self._list_mirror_on_shopee()
        client.return_value.update_stock.side_effect = ShopeeAPIError(500, "API_ERROR", "down")

        with self.captureOnCommitCallbacks(execute=True):
            response = self._patch(self.mirror, {"is_active": False})

        client.return_value.update_stock.assert_called_once()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.mirror.refresh_from_db()
        self.assertFalse(self.mirror.is_active)

    def test_refuses_a_product_that_is_not_a_mirror(self) -> None:
        response = self._patch(self.product, {"is_active": False})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.product.refresh_from_db()
        self.assertTrue(self.product.is_active)

    def test_requires_is_active(self) -> None:
        response = self._patch(self.mirror, {})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("is_active", response.data)

    def test_another_companys_user_gets_404(self) -> None:
        profile = UserProfileFactory(company=CompanyFactory(), user=UserFactory(is_staff=True))
        self.client.force_authenticate(user=profile.user)

        response = self._patch(self.mirror, {"is_active": False})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_non_staff_cannot_stop_a_mirror(self) -> None:
        profile = UserProfileFactory(company=self.company)
        self.client.force_authenticate(user=profile.user)

        with patch.object(IsStaffOrReadOnly, "has_permission", _real_staff_permission):
            response = self._patch(self.mirror, {"is_active": False})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.mirror.refresh_from_db()
        self.assertTrue(self.mirror.is_active)


class MirrorEntityRulesTest(MirroredProductTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.mirror = self._mirror()

    def _move(self, product: Product, entity_id: object) -> Response:
        return self.client.patch(
            f"/product/{product.id}/",
            {"business_entity": str(entity_id) if entity_id else None},
            format="json",
        )

    def test_a_mirrors_entity_cannot_be_changed(self) -> None:
        third = BusinessEntityFactory(company=self.company)

        for entity_id in (third.id, self.owner.id, None):
            with self.subTest(entity_id=entity_id):
                response = self._move(self.mirror, entity_id)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.mirror.refresh_from_db()
        self.assertEqual(self.mirror.business_entity_id, self.seller.id)

    def test_source_cannot_move_to_a_mirroring_entity_or_be_cleared(self) -> None:
        for entity_id in (self.seller.id, None):
            with self.subTest(entity_id=entity_id):
                response = self._move(self.product, entity_id)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("business_entity", response.data)
        self.product.refresh_from_db()
        self.assertEqual(self.product.business_entity_id, self.owner.id)

    def test_source_moves_to_an_entity_without_a_mirror(self) -> None:
        third = BusinessEntityFactory(company=self.company)

        response = self._move(self.product, third.id)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["mirrors"][0]["id"], str(self.mirror.id))

    def test_deleting_a_mirrored_source_is_refused(self) -> None:
        response = self.client.delete(f"/product/{self.product.id}/")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())

    def test_lookups_without_an_entity_find_the_source(self) -> None:
        variants, ambiguous = variants_by_sku(self.company.id, ["SHIRT-S"])
        products, ambiguous_products = products_by_sku(
            self.company.id, [self.product.sku_code], preferred_entity_id=self.seller.id
        )
        own, _ = variants_by_sku(self.company.id, ["SHIRT-S"], business_entity_id=self.seller.id)

        self.assertEqual((variants["SHIRT-S"], ambiguous), (self.variant, set()))
        self.assertEqual(
            (products[self.product.sku_code], ambiguous_products), (self.product, set())
        )
        self.assertEqual(own["SHIRT-S"].mirror_of_id, self.variant.id)


class MirrorStockListQueryTest(MirroredProductTestCase):
    def _list(self) -> tuple[int, int, int]:
        with CaptureQueriesContext(connection) as queries:
            data = self.client.get("/product-variants/", {"warehouse": str(self.warehouse.id)}).data
        rows = data["results"] if isinstance(data, dict) else data
        return len(rows), sum(row["mirror_of"] is not None for row in rows), len(queries)

    def test_stock_list_of_mirror_rows_takes_no_more_queries_than_ordinary_rows(self) -> None:
        for variant in [self.variant, *ProductVariantFactory.create_batch(2, product=self.product)]:
            ProductVariantWarehouseFactory(product_variant=variant, warehouse=self.warehouse)
        self._list()  # loads the signed-in user once
        ordinary = self._list()

        self._mirror()
        # Leaves only the mirror's rows in the list.
        ProductVariant.objects.filter(product=self.product).update(is_active=False)

        self.assertEqual(ordinary[:2], (3, 0))
        self.assertEqual(self._list(), (3, 3, ordinary[2]))
