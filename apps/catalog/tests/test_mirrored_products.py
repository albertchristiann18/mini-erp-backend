from decimal import Decimal
from functools import partial
from io import BytesIO
from typing import Any
from unittest.mock import MagicMock, patch

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models import Sum
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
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
    before_entity_lock,
    create_mirror_of,
    move_product,
)
from apps.finance.models import IntercompanyFifoPosting
from apps.finance.services.period_service import period_for
from apps.inventory.models import (
    ProductCogs,
    ProductVariantWarehouse,
    StockMovement,
    StockValueEntry,
)
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.shopee.exceptions import ShopeeAPIError
from apps.marketplace.shopee.tests.factories import ShopeeShopFactory
from apps.marketplace.tests.factories import (
    BusinessEntityFactory,
    MarketplaceConnectionFactory,
    MarketplaceFactory,
)
from apps.purchasing.models import ProductSupplier, PurchaseOrder, PurchaseOrderDetail
from apps.purchasing.services.purchasing_service import PurchaseOrderService
from apps.purchasing.tests.factories import (
    ProductSupplierFactory,
    PurchaseOrderDetailFactory,
    PurchaseOrderFactory,
    SupplierFactory,
)
from apps.sales.models import SalesOrder, SalesReturn
from apps.sales.tests.factories import (
    SalesOrderFactory,
    SalesOrderItemFactory,
    SalesReturnFactory,
    SalesReturnItemFactory,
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

    def _move(self, product: Product, entity_id: object, **changes: Any) -> Response:
        return self.client.patch(
            f"/product/{product.id}/",
            {"business_entity": str(entity_id) if entity_id else None, **changes},
            format="json",
        )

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

    def test_a_switched_off_entity_cannot_also_sell_the_product(self) -> None:
        self.seller.is_active = False
        self.seller.save()
        products = Product.objects.count()

        response = self._create(self.seller.id)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual(
            response.json(), {"business_entity": ["This business entity is switched off."]}
        )
        self.assertEqual(Product.objects.count(), products)

    def test_product_cannot_swap_with_a_mirror_of_a_switched_off_entity(self) -> None:
        mirror = self._mirror()
        self.seller.is_active = False
        self.seller.save()

        response = self._move(self.product, self.seller.id)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual(
            response.json(), {"business_entity": ["This business entity is switched off."]}
        )
        self.product.refresh_from_db()
        mirror.refresh_from_db()
        self.assertEqual(self.product.business_entity_id, self.owner.id)
        self.assertEqual(mirror.business_entity_id, self.seller.id)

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

    def test_catalog_import_that_waits_out_a_swap_gives_the_old_source_no_stock(self) -> None:
        mirror = self._mirror()
        ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse=self.warehouse, physical_qty=10
        )
        rows = [
            VariantRow(
                self.product.sku_code,
                f"SHIRT-{size}",
                "",
                "Shirt",
                "",
                "",
                size,
                Decimal(0),
                Decimal(0),
                3,
            )
            for size in ("S", "L")
        ]

        with patch(
            "apps.finance.services.period_service.lock_company_entities",
            side_effect=before_entity_lock(partial(move_product, self.product, self.seller.id)),
        ):
            CatalogImportService().import_master_data(
                self.company,
                [MasterSkuRow(self.product.sku_code, "SEG", "Shirt", "")],
                rows,
                warehouse_name=self.warehouse.name,
            )

        added = mirror.variants.get(sku_variant_code="SHIRT-L")
        self.assertIsNone(added.mirror_of)
        self.assertEqual(self.product.variants.get(sku_variant_code="SHIRT-L").mirror_of, added)
        self.assertFalse(
            ProductVariantWarehouse.objects.filter(product_variant__product=self.product).exists()
        )
        self.assertCountEqual(
            ProductVariantWarehouse.objects.values_list("product_variant", "physical_qty"),
            [(mirror.variants.get(sku_variant_code="SHIRT-S").pk, 10), (added.pk, 3)],
        )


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

    def test_a_mirrors_entity_cannot_be_changed(self) -> None:
        third = BusinessEntityFactory(company=self.company)

        for entity_id in (third.id, self.owner.id, None):
            with self.subTest(entity_id=entity_id):
                response = self._move(self.mirror, entity_id)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.mirror.refresh_from_db()
        self.assertEqual(self.mirror.business_entity_id, self.seller.id)

    def test_the_entity_of_a_mirrored_source_cannot_be_cleared(self) -> None:
        response = self._move(self.product, None)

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


_STOCK_FIGURES = (
    "total_incoming_qty",
    "total_outgoing_qty",
    "total_available_qty",
    "current_cogs",
)
_PRICE_FIELDS = (
    "last_unit_price_foreign",
    "last_currency",
    "last_discounted_unit_price_foreign",
    "price_updated_at",
)


class SwapSourceTestCase(MirroredProductTestCase):
    """The source has two sizes, one running mirror (seller) and one stopped mirror (third)."""

    def setUp(self) -> None:
        super().setUp()
        profile = UserProfileFactory(
            company=self.company, user=UserFactory(is_staff=True), role="admin"
        )
        self.client.force_authenticate(user=profile.user)
        Product.objects.filter(pk=self.product.pk).update(
            variant_options={"size": ["S", "M"]},
            dim1_options=["S", "M"],
            total_qty=11,
            total_cogs=47,
        )
        self.product.refresh_from_db()
        ProductVariant.objects.filter(pk=self.variant.pk).update(total_outgoing_qty=1)
        self.variant_m = ProductVariantFactory(
            product=self.product,
            name="M",
            sku_variant_code="SHIRT-M",
            variant_values={"size": "M"},
            base_price=Decimal("120.00"),
            current_cogs=Decimal("55.00"),
            total_available_qty=4,
            total_incoming_qty=1,
            total_outgoing_qty=2,
        )
        for variant, price in ((self.variant, "10"), (self.variant_m, "20")):
            ProductVariant.objects.filter(pk=variant.pk).update(
                last_unit_price_foreign=Decimal(price),
                last_currency="CNY",
                last_discounted_unit_price_foreign=Decimal(price) - 1,
                price_updated_at=timezone.now(),
            )
        self.mirror = self._mirror()
        self.third = BusinessEntityFactory(company=self.company)
        self.third_mirror = create_mirror_of(self.product, self.third)
        Product.objects.filter(pk=self.third_mirror.pk).update(is_active=False)

    def _swap(self, **changes: Any) -> Response:
        response = self._move(self.product, self.seller.id, **changes)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response

    def _fresh(self, product: Product) -> Product:
        return Product.objects.get(pk=product.pk)

    def _of(self, product: Product, original: ProductVariant) -> ProductVariant:
        return ProductVariant.objects.get(
            product=product, sku_variant_code=original.sku_variant_code
        )

    def _state(self) -> dict[str, list]:
        """Everything a swap may touch."""
        return {
            "products": list(
                Product.objects.order_by("pk").values_list(
                    "pk", "mirror_of", "business_entity", "is_active", "total_qty", "total_cogs"
                )
            ),
            "variants": list(
                ProductVariant.objects.order_by("pk").values_list(
                    "pk", "mirror_of", *_STOCK_FIGURES, *_PRICE_FIELDS
                )
            ),
            "stock": list(
                ProductVariantWarehouse.objects.order_by("pk").values_list(
                    "pk", "product_variant", "physical_qty", "incoming_qty"
                )
            ),
            "layers": list(
                ProductCogs.objects.order_by("pk").values_list(
                    "pk", "product_variant", "buying_entity", "remaining_qty", "remaining_cost"
                )
            ),
            "movements": list(
                StockMovement.objects.order_by("pk").values_list("pk", "product_variant")
            ),
            "lines": list(
                PurchaseOrderDetail.objects.order_by("pk").values_list("pk", "product_variant")
            ),
            "suppliers": list(
                ProductSupplier.objects.order_by("product", "supplier").values_list(
                    "product", "supplier", "supplier_link"
                )
            ),
        }

    def _post_order(self, variant: ProductVariant, buyer: object, qty: int = 10) -> Response:
        return self.client.post(
            "/purchase-order/",
            {
                "warehouse_id": str(self.warehouse.id),
                "buying_entity_id": str(getattr(buyer, "id")),
                "exchange_rate": "1",
                "order_details": [
                    {
                        "product_variant_id": str(variant.id),
                        "ordered_qty": qty,
                        "unit_price_foreign": "100",
                    }
                ],
            },
            format="json",
        )

    def _patch_order(self, order: PurchaseOrder, data: dict) -> None:
        response = self.client.patch(f"/purchase-order/{order.id}/", data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def _open_order(
        self, variant: ProductVariant | None = None, buyer: object = None
    ) -> tuple[PurchaseOrder, PurchaseOrderDetail]:
        """An ordered, not yet received, purchase of 10: by default the owner's, of S."""
        response = self._post_order(variant or self.variant, buyer or self.owner)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        order = PurchaseOrder.objects.get(pk=response.data["id"])
        # What the status steps up to COMPLETED require, attachments included.
        PurchaseOrder.objects.filter(pk=order.pk).update(
            currency="CNY",
            purchase_order_invoice_file="po.pdf",
            invoice_number="INV-1",
            invoice_date=timezone.localdate(),
            commission_fee_pct=0,
            delivery_fee=0,
            forwarder_name="Forwarder",
            supplier_name="Supplier",
            shop_services="Service",
            delivery_order_number="DO-1",
            delivery_order_file="do.pdf",
            delivery_order_invoice_file="do-invoice.pdf",
            shipping_fee_per_cbm=Decimal("1"),
            cbm=Decimal("1"),
            weight=Decimal("1"),
        )
        self._patch_order(order, {"status": "ORDERED"})
        return order, order.order_details.get()

    def _ship_and_deliver(self, order: PurchaseOrder, line: PurchaseOrderDetail, qty: int) -> None:
        self._patch_order(order, {"status": "SHIPPED"})
        self._patch_order(
            order,
            {"status": "DELIVERED", "order_details": [{"id": str(line.id), "received_qty": qty}]},
        )

    def _receive(self, order: PurchaseOrder, line: PurchaseOrderDetail, qty: int) -> None:
        self._patch_order(order, {"order_details": [{"id": str(line.id), "received_qty": qty}]})


class SwapSourceApiTest(SwapSourceTestCase):
    def test_the_mirror_becomes_the_source_and_every_other_side_follows_it(self) -> None:
        before = {
            v.sku_variant_code: tuple(getattr(v, name) for name in _STOCK_FIGURES)
            for v in ProductVariant.objects.filter(product=self.product)
        }
        prices = {
            row[0]: row[1:]
            for row in ProductVariant.objects.filter(product=self.product).values_list(
                "sku_variant_code", *_PRICE_FIELDS
            )
        }
        self.assertNotIn(None, [value for row in prices.values() for value in row])

        response = self._swap()

        self.assertEqual(response.data["business_entity"], str(self.owner.id))
        self.assertEqual(response.data["mirror_of"]["id"], str(self.mirror.id))
        self.assertEqual(response.data["mirrors"], [])
        source = self._fresh(self.mirror)
        self.assertEqual(
            (source.mirror_of, source.business_entity_id, source.total_qty, source.total_cogs),
            (None, self.seller.id, 11, 47),
        )
        for product in (self.product, self.third_mirror):
            stored = self._fresh(product)
            self.assertEqual(
                (stored.mirror_of, stored.total_qty, stored.total_cogs), (source, 0, 0)
            )
        for original in (self.variant, self.variant_m):
            new_source = self._of(self.mirror, original)
            self.assertIsNone(new_source.mirror_of)
            self.assertEqual(
                tuple(getattr(new_source, name) for name in _STOCK_FIGURES),
                before[original.sku_variant_code],
            )
            self.assertEqual(
                tuple(getattr(new_source, name) for name in _PRICE_FIELDS),
                prices[original.sku_variant_code],
            )
            for product in (self.product, self.third_mirror):
                copy = self._of(product, original)
                self.assertEqual(copy.mirror_of, new_source)
                self.assertEqual(
                    tuple(getattr(copy, name) for name in _STOCK_FIGURES), (0, 0, 0, 0)
                )
                self.assertEqual({getattr(copy, name) for name in _PRICE_FIELDS}, {None})

    def test_ownership_money_and_total_stock_are_the_same_after_a_swap_and_back(self) -> None:
        order, line = self._open_order()
        self._ship_and_deliver(order, line, 10)
        sale = SalesOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            sales_channel=MarketplaceConnectionFactory(
                company=self.company, business_entity=self.seller
            ),
        )
        SalesOrderItemFactory(
            sales_order=sale,
            product_variant=self._of(self.mirror, self.variant),
            business_entity=self.seller,
            quantity=3,
        )
        confirmed = self.client.post(f"/sales-orders/{sale.id}/confirm/")
        self.assertEqual(confirmed.status_code, status.HTTP_200_OK, confirmed.data)
        supplier, shared = SupplierFactory.create_batch(2, company=self.company)
        ProductSupplierFactory(product=self.product, supplier=supplier, supplier_link=None)
        ProductSupplierFactory(product=self.product, supplier=shared, supplier_link=None)
        ProductSupplierFactory(
            product=self.mirror, supplier=shared, supplier_link="https://example.com/own"
        )

        def money() -> tuple:
            reports = []
            for entity in (self.owner, self.seller):
                response = self.client.get(
                    "/finance/reports/financial-position/",
                    {
                        "scope": f"entity:{entity.pk}",
                        "period": period_for(self.company, timezone.now()),
                    },
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                reports.append(
                    [response.data[k] for k in ("assets", "liabilities_equity", "ledger_blocks")]
                )
            return (
                reports,
                list(StockValueEntry.objects.order_by("pk").values()),
                list(
                    ProductCogs.objects.order_by("pk").values_list(
                        "pk", "buying_entity", "remaining_qty", "remaining_cost"
                    )
                ),
                ProductVariantWarehouse.objects.aggregate(total=Sum("physical_qty"))["total"],
            )

        start, money_before = self._state(), money()
        inventory = {row["key"]: row["amount"] for row in money_before[0][0][0]}["inventory"]
        self.assertGreater(Decimal(inventory), 0)
        self.assertEqual(money_before[3], 7)

        self._swap()

        self.assertEqual(money(), money_before)
        self.assertFalse(
            ProductVariantWarehouse.objects.filter(product_variant__product=self.product).exists()
        )
        self.assertFalse(ProductCogs.objects.filter(product_variant__product=self.product).exists())
        self.assertFalse(
            StockMovement.objects.filter(product_variant__product=self.product).exists()
        )
        line.refresh_from_db()
        self.assertEqual(line.product_variant, self._of(self.mirror, self.variant))
        self.assertCountEqual(
            ProductSupplier.objects.filter(product=self.mirror).values_list(
                "supplier", "supplier_link"
            ),
            [(supplier.pk, None), (shared.pk, "https://example.com/own")],
        )

        back = self._move(self.mirror, self.owner.id)

        self.assertEqual(back.status_code, status.HTTP_200_OK, back.data)
        self.assertEqual(self._state(), start)
        self.assertEqual(money(), money_before)

    def test_a_size_without_a_partner_and_an_inactive_size_move_with_their_stock(self) -> None:
        # Added past save_variants, so no mirror has a copy of it yet.
        variant_l = ProductVariantFactory(
            product=self.product,
            name="L",
            sku_variant_code="SHIRT-L",
            variant_values={"size": "L"},
        )
        ProductVariant.objects.filter(pk=self.variant_m.pk).update(is_active=False)
        for variant, qty in ((variant_l, 3), (self.variant_m, 5)):
            ProductVariantWarehouseFactory(
                product_variant=variant, warehouse=self.warehouse, physical_qty=qty
            )
            ProductCogsFactory(
                company=self.company,
                warehouse=self.warehouse,
                product_variant=variant,
                buying_entity=self.owner,
                original_qty=qty,
                remaining_qty=qty,
            )

        self._swap()

        for original, qty, active in ((variant_l, 3, True), (self.variant_m, 5, False)):
            new_source = self._of(self.mirror, original)
            self.assertEqual((new_source.mirror_of, new_source.is_active), (None, active))
            for product in (self.product, self.third_mirror):
                self.assertEqual(self._of(product, original).mirror_of, new_source)
            self.assertEqual(
                list(new_source.warehouse_stocks.values_list("physical_qty", flat=True)), [qty]
            )
            self.assertEqual(
                list(
                    ProductCogs.objects.filter(product_variant=new_source).values_list(
                        "remaining_qty", flat=True
                    )
                ),
                [qty],
            )
        self.assertFalse(
            ProductVariantWarehouse.objects.filter(product_variant__product=self.product).exists()
        )

    def test_one_sizes_stock_in_two_warehouses_moves_completely(self) -> None:
        for warehouse, qty in ((self.warehouse, 4), (WarehouseFactory(company=self.company), 6)):
            ProductVariantWarehouseFactory(
                product_variant=self.variant, warehouse=warehouse, physical_qty=qty
            )
            ProductCogsFactory(
                company=self.company,
                warehouse=warehouse,
                product_variant=self.variant,
                buying_entity=self.owner,
                original_qty=qty,
                remaining_qty=qty,
            )
        stock = ProductVariantWarehouse.objects.order_by("pk").values_list(
            "pk", "warehouse", "physical_qty"
        )
        layers = ProductCogs.objects.order_by("pk").values_list("pk", "warehouse", "remaining_qty")
        before = list(stock), list(layers)

        self._swap()

        self.assertEqual((list(stock.all()), list(layers.all())), before)
        copy = self._of(self.mirror, self.variant)
        for rows in (ProductVariantWarehouse.objects, ProductCogs.objects):
            self.assertEqual(set(rows.values_list("product_variant", flat=True)), {copy.pk})

    def test_a_name_in_the_same_patch_is_saved_on_the_old_source(self) -> None:
        self._swap(name="Renamed")

        self.assertEqual(self._fresh(self.product).name, "Renamed")
        self.assertEqual(self._fresh(self.mirror).name, "Shirt")

    def test_a_stopped_link_swaps_and_stops_the_side_that_is_not_the_buyer(self) -> None:
        response = self.client.patch(
            f"/product/{self.mirror.id}/mirror/", {"is_active": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        # The product form sends every field, the old is_active included.
        response = self._swap(
            is_active=True,
            name="Shirt",
            description="",
            dim1_key="size",
            dim1_options=["S", "M"],
            dim2_key="",
            dim2_options=[],
        )

        self.assertFalse(response.data["is_active"])
        self.assertFalse(self._fresh(self.product).is_active)
        self.assertTrue(self._fresh(self.mirror).is_active)
        self.assertFalse(self._fresh(self.third_mirror).is_active)

    def test_a_patch_without_a_swap_still_stops_the_product(self) -> None:
        response = self._move(self.product, self.owner.id, is_active=False)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self._fresh(self.product).is_active)

    def test_a_normal_move_keeps_the_mirrors_on_the_source_and_honours_is_active(self) -> None:
        fourth = BusinessEntityFactory(company=self.company)

        response = self._move(self.product, fourth.id, is_active=False)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        source = self._fresh(self.product)
        self.assertEqual(
            (source.business_entity_id, source.mirror_of, source.is_active),
            (fourth.id, None, False),
        )
        self.assertEqual(self._fresh(self.mirror).mirror_of, source)
        self.assertEqual(self._of(self.mirror, self.variant).stock_variant, self.variant)

    def test_a_size_change_in_the_same_patch_saves_nothing(self) -> None:
        start = self._state()

        response = self._move(
            self.product, self.seller.id, dim1_options=["S", "M", "L"], is_active=False
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual(self._state(), start)

    def test_a_mirror_added_while_saving_is_refused_and_nothing_changes(self) -> None:
        fourth = BusinessEntityFactory(company=self.company)
        start = self._state()
        lock_products = Product.objects.select_for_update
        added = False

        def add_mirror_then_lock(*args: Any, **kwargs: Any) -> Any:
            nonlocal added
            if not added:
                added = True  # first: making a mirror locks products too
                create_mirror_of(self.product, fourth)
            return lock_products(*args, **kwargs)

        with patch.object(Product.objects, "select_for_update", side_effect=add_mirror_then_lock):
            response = self._move(self.product, fourth.id)

        self.assertTrue(added)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn("just added", str(response.data["business_entity"]))
        self.assertEqual(self._state(), start)

    def test_an_order_line_added_while_the_swap_waits_is_refused_until_saved_again(self) -> None:
        self._open_order()
        order = PurchaseOrderFactory(
            company=self.company, warehouse=self.warehouse, buying_entity=self.owner
        )
        add_line = partial(
            PurchaseOrderDetailFactory,
            company=self.company,
            purchase_order=order,
            product_variant=self.variant,
        )
        start = self._state()

        with patch(
            "apps.finance.services.period_service.lock_company_entities",
            side_effect=before_entity_lock(add_line),
        ) as lock:
            response = self._move(self.product, self.seller.id)

        lock.assert_called_once()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn("just added", str(response.data["business_entity"]))
        self.assertEqual(self._state(), start)

        # The refusal rolls back the test's own line, which a real request would have committed.
        line = add_line()
        self._swap()

        line.refresh_from_db()
        self.assertEqual(line.product_variant, self._of(self.mirror, self.variant))

    def test_another_companys_entity_or_user_is_not_found(self) -> None:
        start = self._state()

        foreign = self._move(self.product, BusinessEntityFactory().id)
        profile = UserProfileFactory(company=CompanyFactory(), user=UserFactory(is_staff=True))
        self.client.force_authenticate(user=profile.user)
        outsider = self._move(self.product, self.seller.id)

        self.assertEqual(foreign.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(outsider.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self._state(), start)

    @patch("apps.marketplace.shopee.product_push.ShopeeClient")
    @patch("apps.marketplace.shopee.stock_sync.ShopeeClient")
    def test_shop_links_stay_and_both_get_the_one_pools_stock(
        self, client: MagicMock, _push_client: MagicMock
    ) -> None:
        client.return_value.update_stock.return_value = {}
        warehouse = WarehouseFactory(company=self.company, is_marketplace_visible=True)
        ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse=warehouse, physical_qty=12
        )
        shop = ShopeeShopFactory(company=self.company, marketplace=MarketplaceFactory())
        MarketplaceConnectionFactory(company=self.company, shopee_shop=shop)
        listings = [
            ProductVariantMarketplaceFactory(
                product_variant=variant,
                marketplace=shop.marketplace,
                company=self.company,
                shopee_item_id=item,
                shopee_model_id=item,
            )
            for item, variant in enumerate(
                (self.variant, self._of(self.mirror, self.variant)), start=1
            )
        ]

        with self.captureOnCommitCallbacks(execute=True):
            self._swap()

        self.assertCountEqual(
            [call.args for call in client.return_value.update_stock.call_args_list],
            [(item, [{"model_id": item, "normal_stock": 12}]) for item in (1, 2)],
        )
        for listing in listings:
            variant_id = listing.product_variant_id
            listing.refresh_from_db()
            self.assertEqual(listing.product_variant_id, variant_id)

    def test_the_swap_queues_a_stock_push_for_the_new_source(self) -> None:
        with patch.object(PurchaseOrderService, "_trigger_shopee_sync_batch") as push:
            with self.captureOnCommitCallbacks(execute=True):
                self._swap()

        ((variant_ids, company_id),) = [call.args for call in push.call_args_list]
        self.assertCountEqual(
            variant_ids, [str(v.pk) for v in ProductVariant.objects.filter(product=self.mirror)]
        )
        self.assertEqual(company_id, str(self.company.id))


class SwapSourcePurchaseTest(SwapSourceTestCase):
    def test_the_owners_open_order_is_edited_received_and_completed_after_a_swap(self) -> None:
        order, line = self._open_order()
        self._swap()
        copy = self._of(self.mirror, self.variant)

        self._patch_order(
            order,
            {
                "order_details": [
                    {"id": str(line.id), "product_variant_id": str(copy.id), "ordered_qty": 12}
                ]
            },
        )
        self._ship_and_deliver(order, line, 5)
        self._receive(order, line, 4)
        self._receive(order, line, 12)
        self._patch_order(order, {"status": "COMPLETED"})

        order.refresh_from_db()
        self.assertEqual(
            (order.status, order.buying_entity_id),
            (PurchaseOrder.POStatus.COMPLETED, self.owner.id),
        )
        layers = ProductCogs.objects.filter(purchase_order_detail=line)
        self.assertEqual(
            set(layers.values_list("product_variant", "buying_entity")), {(copy.pk, self.owner.pk)}
        )
        self.assertEqual(layers.aggregate(total=Sum("remaining_qty"))["total"], 12)
        stock = ProductVariantWarehouse.objects.get(product_variant=copy)
        self.assertEqual((stock.physical_qty, stock.incoming_qty), (12, 0))
        self.assertFalse(
            ProductVariantWarehouse.objects.filter(product_variant=self.variant).exists()
        )

    def test_after_a_swap_only_the_new_source_entity_can_buy(self) -> None:
        order, line = self._open_order()
        self._swap()
        kept = {"id": str(line.id), "ordered_qty": 10}
        new_line = {
            "product_variant_id": str(self._of(self.mirror, self.variant_m).id),
            "ordered_qty": 1,
        }

        added = self.client.patch(
            f"/purchase-order/{order.id}/", {"order_details": [kept, new_line]}, format="json"
        )

        self.assertEqual(added.status_code, status.HTTP_400_BAD_REQUEST, added.data)
        self.assertEqual(order.order_details.count(), 1)
        copy = self._of(self.mirror, self.variant)
        for variant, buyer, expected in (
            (copy, self.seller, status.HTTP_201_CREATED),
            (copy, self.owner, status.HTTP_400_BAD_REQUEST),
            (self.variant, self.owner, status.HTTP_400_BAD_REQUEST),
            (self.variant, self.seller, status.HTTP_400_BAD_REQUEST),
        ):
            with self.subTest(variant=variant.id, buyer=buyer.id):
                response = self._post_order(variant, buyer)
                self.assertEqual(response.status_code, expected, response.data)


class SwapSourceSaleTest(SwapSourceTestCase):
    def setUp(self) -> None:
        super().setUp()
        ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse=self.warehouse, physical_qty=10
        )
        self.layer = ProductCogsFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.variant,
            buying_entity=self.owner,
            original_qty=10,
            remaining_qty=10,
            original_cost=Decimal("1000"),
            remaining_cost=Decimal("1000"),
        )
        self.channels = {
            entity.pk: MarketplaceConnectionFactory(
                company=self.company, business_entity=entity, display_name=str(entity.pk)
            )
            for entity in (self.owner, self.seller)
        }
        self.copy = self._of(self.mirror, self.variant)

    def _sale(self, variant: ProductVariant, quantity: int) -> SalesOrder:
        entity = variant.product.business_entity
        order = SalesOrderFactory(
            company=self.company, warehouse=self.warehouse, sales_channel=self.channels[entity.pk]
        )
        SalesOrderItemFactory(
            sales_order=order, product_variant=variant, business_entity=entity, quantity=quantity
        )
        return order

    def _confirm(self, order: SalesOrder) -> Response:
        return self.client.post(f"/sales-orders/{order.id}/confirm/")

    def _left(self) -> tuple[int, int]:
        stock = ProductVariantWarehouse.objects.get(warehouse=self.warehouse)
        self.layer.refresh_from_db()
        return stock.physical_qty, self.layer.remaining_qty

    def _debt(self, owner: object = None, seller: object = None) -> Decimal:
        """What `seller` owes `owner`: by default the second entity owes the first."""
        total = IntercompanyFifoPosting.objects.filter(
            owner=owner or self.owner, seller=seller or self.seller
        ).aggregate(total=Sum("amount"))["total"]
        return total or Decimal("0")

    def test_sales_from_both_sides_use_one_pool_and_only_the_non_owner_owes(self) -> None:
        self._swap()

        for variant, quantity in ((self.variant, 2), (self.copy, 3)):
            response = self._confirm(self._sale(variant, quantity))
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.assertEqual(self._left(), (5, 5))
        self.assertEqual(self._debt(), Decimal("300"))

    def test_stock_the_new_source_buys_and_the_old_source_sells_is_owed_back(self) -> None:
        self._swap()
        order, line = self._open_order(self.copy, self.seller)
        self._ship_and_deliver(order, line, 10)
        bought = ProductCogs.objects.get(purchase_order_detail=line)
        self.assertEqual(bought.buying_entity_id, self.seller.id)

        # The owner's older 10 go first, so the last 2 come from the seller's purchase.
        response = self._confirm(self._sale(self.variant, 12))

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self._debt(owner=self.seller, seller=self.owner),
            bought.original_cost * 2 / bought.original_qty,
        )
        self.assertEqual(self._debt(), Decimal("0"))

    def test_sales_pending_at_the_swap_are_confirmed_from_the_one_pool(self) -> None:
        sales = [self._sale(self.variant, 2), self._sale(self.copy, 3)]
        self._swap()

        for order in sales:
            response = self._confirm(order)
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.assertEqual(self._left(), (5, 5))
        self.assertEqual(self._debt(), Decimal("300"))
        self.assertEqual(self._debt(owner=self.seller, seller=self.owner), Decimal("0"))

    def test_sales_made_before_a_swap_can_be_cancelled_and_returned(self) -> None:
        cancelled, returned = self._sale(self.variant, 2), self._sale(self.copy, 1)
        for order in (cancelled, returned):
            self.assertEqual(self._confirm(order).status_code, status.HTTP_200_OK)
        self._swap()
        sales_return = SalesReturnFactory(
            sales_order=returned, status=SalesReturn.ReturnStatus.APPROVED
        )
        SalesReturnItemFactory(sales_return=sales_return, sales_order_item=returned.items.get())

        cancel = self.client.post(f"/sales-orders/{cancelled.id}/cancel/")
        receive = self.client.post(f"/sales-returns/{sales_return.id}/receive/")

        self.assertEqual(cancel.status_code, status.HTTP_200_OK, cancel.data)
        self.assertEqual(receive.status_code, status.HTTP_200_OK, receive.data)
        self.assertEqual(self._left(), (10, 10))
        self.assertEqual(self._debt(), Decimal("0"))
        self.assertEqual(
            ProductVariantWarehouse.objects.get(warehouse=self.warehouse).product_variant, self.copy
        )

    def test_a_stopped_link_refuses_sales_of_the_old_source_only(self) -> None:
        Product.objects.filter(pk=self.mirror.pk).update(is_active=False)
        self._swap(is_active=True)

        refused = self._confirm(self._sale(self.variant, 1))
        accepted = self._confirm(self._sale(self.copy, 1))

        self.assertEqual(refused.status_code, status.HTTP_400_BAD_REQUEST, refused.data)
        self.assertIn("stopped", str(refused.data))
        self.assertEqual(accepted.status_code, status.HTTP_200_OK, accepted.data)

    def test_after_a_normal_move_the_mirror_sells_the_new_sources_stock(self) -> None:
        fourth = BusinessEntityFactory(company=self.company)
        self.assertEqual(self._move(self.product, fourth.id).status_code, status.HTTP_200_OK)

        response = self._confirm(self._sale(self.copy, 3))

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self._left(), (7, 7))
        self.assertEqual(self._debt(), Decimal("300"))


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
