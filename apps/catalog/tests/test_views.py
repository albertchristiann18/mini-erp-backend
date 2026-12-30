from decimal import Decimal
from io import BytesIO
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APITestCase
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.tokens import AccessToken

from apps.catalog.models import (
    Category,
    Product,
    ProductDimensionImage,
    ProductPhoto,
    ProductVariant,
)
from apps.catalog.tests.factories import (
    CategoryFactory,
    ProductDimensionImageFactory,
    ProductFactory,
    ProductPhotoFactory,
    ProductVariantFactory,
)
from apps.catalog.views import ProductViewSet
from apps.inventory.models import ProductCogs
from apps.inventory.services.inventory_service import InventoryService
from apps.inventory.tests.factories import ProductCogsFactory
from apps.purchasing.models import ProductSupplier
from apps.purchasing.tests.factories import ProductSupplierFactory, SupplierFactory
from core import settings as backend_settings
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory
from core.permissions import IsStaffOrReadOnly as StaffPerm

_real_staff_perm = StaffPerm.has_permission


def _png_bytes(color: str = "white") -> bytes:
    buffer = BytesIO()
    with Image.new("RGB", (2, 2), color) as image:
        image.save(buffer, format="PNG")
    return buffer.getvalue()


class InventoryAPITest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        profile = UserProfileFactory(company=self.company, user__is_staff=True)
        self.client.force_authenticate(user=profile.user)
        self.category = CategoryFactory(company=self.company)
        self.base_payload = [
            {
                "company_id": str(self.company.id),
                "category_id": str(self.category.id),
                "name": "Kemeja Batik Pria Premium",
                "description": "Batik Slimfit bahan katun halus, nyaman untuk kerja maupun acara formal.",
                "variant_options": {"warna": ["Navy"], "size": ["L", "XL"]},
                "specifications": {
                    "Merek": "Tidak ada merek",
                    "Bahan": ["Katun", "Bulu Domba"],
                    "Motif": ["Batik", "Kotak-kotak"],
                    "Negara_Asal": "Indonesia",
                },
                "weight": 300,
                "length": 25,
                "width": 20,
                "height": 3,
                "variants": [
                    {
                        "variant_values": {"warna": "Navy", "size": "L"},
                        "sku_variant_code": "NAVY-L",
                        "base_price": 180000,
                    },
                    {
                        "variant_values": {"warna": "Navy", "size": "XL"},
                        "sku_variant_code": "NAVY-XL",
                        "base_price": 185000,
                    },
                ],
            }
        ]

    def _bulk_create(self, *items: dict[str, Any]) -> Response:
        return self.client.post("/product/bulk_create/", list(items), format="json")

    def _sku_item(self, sku: str, *codes: str) -> dict[str, Any]:
        item = dict(self.base_payload[0], variants=[])
        for size, code in enumerate(codes):
            item["variants"].append(
                {"variant_values": {"size": str(size)}, "sku_variant_code": code}
            )
        if sku:
            item["sku"] = sku
        return item

    def _variant_codes(self, product: Product) -> set[str]:
        return set(product.variants.values_list("sku_variant_code", flat=True))

    def test_bulk_create_keeps_submitted_skus(self):
        response = self._bulk_create(self._sku_item("PARENT-001", "PARENT-001-100", "OTHER-110"))

        self.assertEqual(response.status_code, 201)
        product = Product.objects.get(sku_code="PARENT-001")
        self.assertEqual(self._variant_codes(product), {"PARENT-001-100", "OTHER-110"})

    def test_bulk_create_treats_a_null_sku_as_missing(self) -> None:
        item = self._sku_item("", "")
        item["sku"] = None

        response = self._bulk_create(item)

        self.assertEqual(response.status_code, 201)
        product = Product.objects.get()
        self.assertTrue(product.sku_code.startswith(self.category.category_code))
        self.assertEqual(self._variant_codes(product), {f"{product.sku_code}-VAR"})

    def test_bulk_create_refuses_a_used_sku_and_saves_nothing(self):
        self.assertEqual(self._bulk_create(self._sku_item("USED", "USED-1")).status_code, 201)
        cases = [
            ("USED", [self._sku_item("NEW", "NEW-1"), self._sku_item("USED", "NEW-2")]),
            ("TWICE", [self._sku_item("TWICE", "T-1"), self._sku_item("TWICE", "T-2")]),
            ("USED-1", [self._sku_item("NEW", "USED-1")]),
            ("SAME", [self._sku_item("NEW", "SAME", "SAME")]),
        ]
        for code, items in cases:
            with self.subTest(code=code):
                response = self._bulk_create(*items)
                self.assertEqual(response.status_code, 400)
                self.assertIn(f"'{code}'", str(response.data["error"]))
                self.assertEqual(Product.objects.count(), 1)

    def test_bulk_create_refuses_a_sku_that_does_not_fit(self):
        for item in (
            self._sku_item("P" * 101, "A"),
            self._sku_item("P", "V" * 101),
            self._sku_item("P" * 100, ""),
            self._sku_item("P" * 100),
        ):
            self.assertEqual(self._bulk_create(item).status_code, 400)
        self.assertFalse(Product.objects.exists())

    def test_single_create_still_generates_skus(self):
        response = self.client.post("/product/", self._sku_item("PARENT-003", "L"), format="json")

        self.assertEqual(response.status_code, 201)
        product = Product.objects.get()
        self.assertTrue(product.sku_code.startswith(self.category.category_code))
        self.assertEqual(self._variant_codes(product), {f"{product.sku_code}-L"})

    def test_create_product(self):
        response = self.client.post("/product/", self.base_payload, format="json")
        # Verify result
        self.assertEqual(response.status_code, 201)

        # Check if the mock actually worked
        product = Product.objects.last()
        variants = ProductVariant.objects.filter(product=product)
        self.assertTrue(product.sku_code.startswith(self.category.category_code))
        for v in variants:
            self.assertEqual(v.product_id, product.id)
            self.assertIn("NAVY", v.sku_variant_code)

    def test_create_multiple_product(self):
        payload = self.base_payload + [
            {
                "company_id": str(self.company.id),
                "category_id": str(self.category.id),
                "name": "Kemeja Batik Pria Premium B",
                "description": "Batik Slimfit bahan katun halus, nyaman untuk kerja maupun acara formal.",
                "variant_options": {"warna": ["Blue"], "size": ["L", "XL"]},
                "specifications": {
                    "Merek": "Tidak ada merek",
                    "Bahan": ["Katun", "Bulu Domba"],
                    "Motif": ["Batik", "Kotak-kotak"],
                    "Negara_Asal": "Indonesia",
                },
                "weight": 300,
                "length": 25,
                "width": 20,
                "height": 3,
                "variants": [
                    {
                        "variant_values": {"warna": "Blue", "size": "L"},
                        "sku_variant_code": "BLUE-L",
                        "base_price": 180000,
                    },
                    {
                        "variant_values": {"warna": "Blue", "size": "XL"},
                        "sku_variant_code": "BLUE-XL",
                        "base_price": 185000,
                    },
                ],
            }
        ]
        response = self.client.post("/product/", payload, format="json")
        # Verify result
        self.assertEqual(response.status_code, 201)

        # 1. Verify Database Counts (The most important bulk check)
        self.assertEqual(Product.objects.count(), 2)
        self.assertEqual(ProductVariant.objects.count(), 4)

        # 2. Verify First Product Relationship
        product_a = Product.objects.get(name="Kemeja Batik Pria Premium")
        variants_a = ProductVariant.objects.filter(product=product_a).order_by("name")
        self.assertEqual(variants_a.count(), 2)
        # Check that the SKU correctly combined Parent SKU + Variant values
        self.assertIn(product_a.sku_code, variants_a[0].sku_variant_code)

        # 3. Verify Second Product Relationship (The Global Index Test)
        product_b = Product.objects.get(name="Kemeja Batik Pria Premium B")
        variants_b = ProductVariant.objects.filter(product=product_b).order_by("name")
        self.assertEqual(variants_b.count(), 2)

        # Verify that the variant for Product B is NOT linked to Product A
        # This confirms your global counter logic worked!
        for v in variants_b:
            self.assertEqual(v.product_id, product_b.id)
            self.assertIn("BLUE", v.sku_variant_code)

    def test_create_multiple_products_with_nested_variants_and_listings(self):
        """
        Tests that 2 products with multiple variants
        are correctly mapped and saved in bulk.
        """
        # setup_data would be a fixture or dictionary containing your payload
        payload = self.base_payload + [
            {
                "company_id": str(self.company.id),
                "category_id": str(self.category.id),
                "name": "Kemeja Batik Pria Premium B",
                "description": "Batik Slimfit bahan katun halus, nyaman untuk kerja maupun acara formal.",
                "variant_options": {"warna": ["Blue"], "size": ["L", "XL"]},
                "specifications": {
                    "Merek": "Tidak ada merek",
                    "Bahan": ["Katun", "Bulu Domba"],
                    "Motif": ["Batik", "Kotak-kotak"],
                    "Negara_Asal": "Indonesia",
                },
                "weight": 300,
                "length": 25,
                "width": 20,
                "height": 3,
                "variants": [
                    {
                        "variant_values": {"warna": "Blue", "size": "L"},
                        "sku_variant_code": "BLUE-L",
                        "base_price": 180000,
                    },
                    {
                        "variant_values": {"warna": "Blue", "size": "XL"},
                        "sku_variant_code": "BLUE-XL",
                        "base_price": 185000,
                    },
                ],
            }
        ]
        response = self.client.post("/product/", payload, format="json")
        # 1. Basic Response Check
        assert response.status_code == 201
        # 2. Verify Database Integrity (Counts)
        assert Product.objects.count() == 2
        assert ProductVariant.objects.count() == 4

        # 3. Verify Specific Mapping (Global Indexing Check)
        # Fetch the second product to ensure it didn't get Product A's variants
        prod_b = Product.objects.get(name="Kemeja Batik Pria Premium B")
        variants_b = ProductVariant.objects.filter(product=prod_b)

        assert variants_b.count() == 2
        for variant in variants_b:
            # Verify the variant names match the 'Blue' logic in payload B
            assert "Blue" in variant.name

    def test_create_product_returns_id_and_variant_ids(self):
        """POST /product/ returns {id, name, variants: [{id, name, sku_variant_code}]}"""
        payload = {
            "company_id": str(self.company.id),
            "category_id": str(self.category.id),
            "name": "Test Product Quick",
            "description": "Test Product Quick (created via PO - update description later)",
            "variant_options": {"color": ["Blue"]},
            "variants": [
                {
                    "variant_values": {"color": "Blue"},
                    "sku_variant_code": "BLU-M",
                    "base_price": 50000,
                }
            ],
        }
        response = self.client.post("/product/", payload, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertIn("id", response.data)
        self.assertEqual(len(response.data["variants"]), 1)
        product = Product.objects.get(name="Test Product Quick")
        self.assertEqual(
            response.data["variants"][0]["sku_variant_code"], f"{product.sku_code}-BLU-M"
        )
        self.assertEqual(response.data["variants"][0]["name"], "Blue")

    def test_create_product_sets_sku_variant_code_in_db(self):
        """sku_variant_code from request is saved to the ProductVariant record with sku_code prefix."""
        payload = {
            "company_id": str(self.company.id),
            "category_id": str(self.category.id),
            "name": "SKU Test Product",
            "description": "SKU Test Product (created via PO - update description later)",
            "variants": [
                {
                    "variant_values": {"color": "red"},
                    "sku_variant_code": "RED-L",
                    "base_price": 75000,
                }
            ],
        }
        response = self.client.post("/product/", payload, format="json")
        self.assertEqual(response.status_code, 201)
        variant_id = response.data["variants"][0]["id"]
        variant = ProductVariant.objects.get(id=variant_id)
        product = Product.objects.get(name="SKU Test Product")
        self.assertEqual(variant.sku_variant_code, f"{product.sku_code}-RED-L")


class UpdateVariantPriceTest(APITestCase):
    """Tests for PATCH /product/{id}/update_variant_price/{variant_id}/"""

    def setUp(self):
        self.company = CompanyFactory()
        self.other_company = CompanyFactory()
        self.staff_user = User.objects.create_user(
            username="staff", password="password", is_staff=True
        )
        self.non_staff_user = User.objects.create_user(
            username="nonstaff", password="password", is_staff=False
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.staff_user, company=self.company, role="admin")
        UserProfile.objects.create(user=self.non_staff_user, company=self.company, role="viewer")

        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(company=self.company, category=self.category, is_active=True)
        self.variant = ProductVariantFactory(
            product=self.product, company=self.company, is_active=True, base_price=100000
        )

        self.other_category = CategoryFactory(company=self.other_company)
        self.other_product = ProductFactory(
            company=self.other_company, category=self.other_category, is_active=True
        )
        self.other_variant = ProductVariantFactory(
            product=self.other_product, company=self.other_company, is_active=True, base_price=50000
        )

    def _url(self, product, variant):
        return f"/product/{product.id}/update_variant_price/{variant.id}/"

    def test_update_variant_price_success(self):
        """Staff user can update base_price on a variant belonging to their company's product."""
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.patch(
            self._url(self.product, self.variant),
            {"base_price": 150000},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["base_price"], 150000)
        self.assertEqual(response.data["id"], str(self.variant.id))
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.base_price, 150000)

    def test_update_variant_price_wrong_company(self):
        """Variant belongs to different company product — expect 404."""
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.patch(
            self._url(self.other_product, self.other_variant),
            {"base_price": 150000},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_variant_price_missing_field(self):
        """Body without base_price — expect 400."""
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.patch(
            self._url(self.product, self.variant),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_variant_price_negative(self):
        """Body with negative base_price — expect 400."""
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.patch(
            self._url(self.product, self.variant),
            {"base_price": -1},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_variant_price_non_staff(self):
        """Non-staff user — expect 403."""
        with patch.object(StaffPerm, "has_permission", _real_staff_perm):
            self.client.force_authenticate(user=self.non_staff_user)
            response = self.client.patch(
                self._url(self.product, self.variant),
                {"base_price": 150000},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_update_variant_price_cross_variant_isolation(self):
        """Staff user (company A) tries to update a variant from other_company's product
        using their own product ID in the URL — expect 404."""
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.patch(
            self._url(self.product, self.other_variant),
            {"base_price": 150000},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class SaveVariantsTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(
            company=self.company, category=self.category, description="A" * 25
        )
        self.user = User.objects.create_user(
            username="savevars_user", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def _url(self, pk):
        return f"/product/{pk}/save_variants/"

    def test_save_variants_creates_new_variants(self):
        """POST save_variants with no id → creates new variants, returns created=2"""
        payload = {
            "variant_options": {"color": ["Red", "Blue"]},
            "variants": [
                {"variant_values": {"color": "Red"}, "sku_variant_code": "", "base_price": 100000},
                {"variant_values": {"color": "Blue"}, "sku_variant_code": "", "base_price": 110000},
            ],
        }
        resp = self.client.post(self._url(self.product.id), payload, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["created"], 2)
        self.assertEqual(resp.data["updated"], 0)
        self.assertEqual(
            ProductVariant.objects.filter(product=self.product, is_active=True).count(), 2
        )
        variants = ProductVariant.objects.filter(product=self.product, is_active=True).order_by(
            "base_price"
        )
        self.assertEqual(variants[0].name, "Red")
        self.assertEqual(variants[1].name, "Blue")

    def test_save_variants_updates_existing_variant(self):
        """POST save_variants with existing variant id → updates base_price"""
        variant = ProductVariantFactory(
            product=self.product, company=self.company, variant_values={"color": "Red"}
        )
        payload = {
            "variant_options": {"color": ["Red"]},
            "variants": [
                {"id": str(variant.id), "variant_values": {"color": "Red"}, "base_price": 999000},
            ],
        }
        resp = self.client.post(self._url(self.product.id), payload, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["updated"], 1)
        variant.refresh_from_db()
        self.assertEqual(variant.base_price, 999000)

    def test_save_variants_deactivates_stale_without_stock(self):
        """Variants not in payload with no stock → deactivated"""
        v1 = ProductVariantFactory(
            product=self.product, company=self.company, variant_values={"color": "Red"}
        )
        v2 = ProductVariantFactory(
            product=self.product, company=self.company, variant_values={"color": "Blue"}
        )
        payload = {
            "variant_options": {"color": ["Red", "Blue"]},
            "variants": [
                {"id": str(v1.id), "variant_values": {"color": "Red"}, "base_price": 100000},
            ],
        }
        resp = self.client.post(self._url(self.product.id), payload, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(str(v2.id), resp.data["deactivated"])
        v2.refresh_from_db()
        self.assertFalse(v2.is_active)

    def test_save_variants_keeps_stale_with_stock(self):
        """Variants not in payload WITH stock → kept active, in kept_with_stock"""
        v1 = ProductVariantFactory(
            product=self.product, company=self.company, variant_values={"color": "Red"}
        )
        v2 = ProductVariantFactory(
            product=self.product,
            company=self.company,
            variant_values={"color": "Blue"},
        )
        ProductVariant.objects.filter(id=v2.id).update(total_incoming_qty=10, total_available_qty=5)
        v2.refresh_from_db()
        payload = {
            "variant_options": {"color": ["Red", "Blue"]},
            "variants": [
                {"id": str(v1.id), "variant_values": {"color": "Red"}, "base_price": 100000},
            ],
        }
        resp = self.client.post(self._url(self.product.id), payload, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(str(v2.id), resp.data["kept_with_stock"])
        v2.refresh_from_db()
        self.assertTrue(v2.is_active)

    def test_save_variants_updates_variant_options(self):
        """variant_options is persisted on the product"""
        opts = {"size": ["S"]}
        payload = {"variant_options": opts, "variants": []}
        self.client.post(self._url(self.product.id), payload, format="json")
        self.product.refresh_from_db()
        self.assertEqual(self.product.variant_options, opts)

    def test_create_product_without_variants(self):
        """POST /product/ with variants=[] returns 201"""
        payload = {
            "company_id": str(self.company.id),
            "category_id": str(self.category.id),
            "name": "No Variant Product",
            "description": "A" * 25,
            "variants": [],
        }
        resp = self.client.post("/product/", payload, format="json")
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(Product.objects.filter(name="No Variant Product").exists())


class TestVariantFilterBySupplier(APITestCase):
    """Tests for filtering variants by supplier via ProductSupplier"""

    def setUp(self):
        self.company = CompanyFactory()
        self.category = CategoryFactory(company=self.company)
        self.product_a = ProductFactory(category=self.category, company=self.company)
        self.product_b = ProductFactory(category=self.category, company=self.company)
        self.variant_a = ProductVariantFactory(product=self.product_a, company=self.company)
        self.variant_b = ProductVariantFactory(product=self.product_b, company=self.company)
        self.supplier_a = SupplierFactory(company=self.company)
        self.supplier_b = SupplierFactory(company=self.company)
        self.user = User.objects.create_user(
            username="vfilter_test_user", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)
        ProductSupplierFactory(
            product=self.product_a, supplier=self.supplier_a, company=self.company
        )
        ProductSupplierFactory(
            product=self.product_b, supplier=self.supplier_b, company=self.company
        )

    def test_filter_variants_by_supplier(self):
        response = self.client.get(
            "/product-variants/", {"supplier_id": self.supplier_a.id}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [v["id"] for v in response.data["results"]]
        self.assertIn(str(self.variant_a.id), ids)
        self.assertNotIn(str(self.variant_b.id), ids)


class ProductDetailAPITest(APITestCase):
    """Tests for GET /product/{id}/ — variant detail fields"""

    def setUp(self):
        self.company = CompanyFactory()
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(category=self.category, company=self.company)
        self.variant = ProductVariantFactory(
            product=self.product,
            company=self.company,
            current_cogs=50000,
            total_available_qty=120,
            total_incoming_qty=30,
        )
        self.user = User.objects.create_user(
            username="detail_test", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_product_detail_includes_variant_cogs_and_stock_fields(self):
        response = self.client.get(f"/product/{self.product.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        variants = response.data.get("variants", [])
        self.assertGreater(len(variants), 0)
        variant_data = variants[0]
        self.assertIn("current_cogs", variant_data)
        self.assertIn("total_available_qty", variant_data)
        self.assertIn("total_incoming_qty", variant_data)
        # current_cogs is now a DecimalField — per the money serialization contract
        # (MONEY-2), CRUD endpoints return exact decimal strings, not ints.
        self.assertEqual(Decimal(variant_data["current_cogs"]), Decimal("50000"))
        self.assertEqual(variant_data["total_available_qty"], 120)
        self.assertEqual(variant_data["total_incoming_qty"], 30)

    def test_product_detail_shows_cost_of_the_remaining_stock_layers(self) -> None:
        warehouse = WarehouseFactory(company=self.company)
        for cost, remaining in ((Decimal("40000"), 3), (Decimal("50000"), 7)):
            ProductCogsFactory(
                company=self.company,
                product_variant=self.variant,
                warehouse=warehouse,
                cogs_amount=cost,
                remaining_qty=remaining,
            )

        variant_data = self.client.get(f"/product/{self.product.id}/").data["variants"][0]

        self.assertEqual(variant_data["stock_cost_total"], "470000.00")
        self.assertEqual(variant_data["unit_stock_cost"], "47000.00")


class CategoryDeleteTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.category = CategoryFactory(company=self.company)
        self.staff_user = User.objects.create_user(
            username="cat_staff", password="password", is_staff=True
        )
        self.non_staff_user = User.objects.create_user(
            username="cat_user", password="password", is_staff=False
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.staff_user, company=self.company, role="admin")
        UserProfile.objects.create(user=self.non_staff_user, company=self.company, role="viewer")

    def test_delete_category_no_products_succeeds(self):
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.delete(f"/category/{self.category.id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Category.objects.filter(id=self.category.id).exists())

    def test_delete_category_with_products_returns_409(self):
        ProductFactory.create_batch(2, category=self.category, company=self.company)
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.delete(f"/category/{self.category.id}/")
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIn("products", response.data)
        self.assertEqual(len(response.data["products"]), 2)
        for product in response.data["products"]:
            self.assertIn("name", product)
            self.assertIn("sku_code", product)
        self.assertIn(
            response.data["products"][0]["sku_code"],
            [product.sku_code for product in Product.objects.filter(category=self.category)],
        )
        self.assertIn(
            response.data["products"][1]["sku_code"],
            [product.sku_code for product in Product.objects.filter(category=self.category)],
        )
        self.assertTrue(Category.objects.filter(id=self.category.id).exists())

    def test_delete_category_non_staff_forbidden(self):
        with patch.object(StaffPerm, "has_permission", _real_staff_perm):
            self.client.force_authenticate(user=self.non_staff_user)
            response = self.client.delete(f"/category/{self.category.id}/")
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Category.objects.filter(id=self.category.id).exists())


class ProductDeleteTest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        user = UserFactory(is_staff=True)
        UserProfileFactory(user=user, company=self.company, role="admin")
        self.client.force_authenticate(user=user)
        self.product = ProductFactory(company=self.company)
        self.variant = ProductVariantFactory(product=self.product, company=self.company)

    def test_product_with_only_opening_stock_cannot_be_deleted(self) -> None:
        layer = ProductCogsFactory(company=self.company, product_variant=self.variant)

        response = self.client.delete(f"/product/{self.product.id}/")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            response.data, {"error": "Cannot delete product — it has stock cost records"}
        )
        self.assertTrue(ProductCogs.objects.filter(pk=layer.pk).exists())

    def test_product_without_stock_layers_can_be_deleted(self) -> None:
        response = self.client.delete(f"/product/{self.product.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Product.objects.filter(pk=self.product.pk).exists())


class CategoryCompanyScopeTest(APITestCase):
    def setUp(self):
        self.company_a = CompanyFactory()
        self.company_b = CompanyFactory()
        self.category_a1 = CategoryFactory(company=self.company_a)
        self.category_a2 = CategoryFactory(company=self.company_a)
        self.category_b1 = CategoryFactory(company=self.company_b)
        self.category_b2 = CategoryFactory(company=self.company_b)
        self.staff_user = User.objects.create_user(
            username="cat_scope_staff", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.staff_user, company=self.company_a, role="admin")

    def test_category_list_only_returns_own_company(self):
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.get("/category/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 2)

    def test_category_create_stamps_company(self):
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.post(
            "/category/",
            {"name": "New Cat", "category_code": "NC01", "description": "test"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        category = Category.objects.get(id=response.data["id"])
        self.assertEqual(category.company, self.company_a)

    def test_category_delete_own_company_succeeds(self):
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.delete(f"/category/{self.category_a1.id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_switched_off_category_can_be_found_and_switched_on_again(self) -> None:
        self.client.force_authenticate(user=self.staff_user)
        off = CategoryFactory(company=self.company_a, is_active=False)
        foreign = CategoryFactory(company=self.company_b, is_active=False)

        active_only = self.client.get("/category/").data["results"]
        everything = self.client.get("/category/?include_inactive=true").data["results"]
        self.assertNotIn(str(off.id), [c["id"] for c in active_only])
        self.assertIn(str(off.id), [c["id"] for c in everything])
        self.assertNotIn(str(foreign.id), [c["id"] for c in everything])
        self.assertEqual(
            self.client.get(f"/category/{foreign.id}/").status_code, status.HTTP_404_NOT_FOUND
        )

        response = self.client.patch(f"/category/{off.id}/", {"is_active": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        off.refresh_from_db()
        self.assertTrue(off.is_active)

    def test_switched_off_category_cannot_be_deleted(self) -> None:
        self.client.force_authenticate(user=self.staff_user)
        off = CategoryFactory(company=self.company_a, is_active=False)

        for query in ("", "?include_inactive=true"):
            response = self.client.delete(f"/category/{off.id}/{query}")
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        self.assertTrue(Category.objects.filter(pk=off.pk).exists())

    def test_category_delete_other_company_returns_404(self):
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.delete(f"/category/{self.category_b1.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class QCPPhase1Test(APITestCase):
    """Tests for QCP Phase 1 — Variant Photo, Supplier Link, Default Variant."""

    def setUp(self):
        self.company = CompanyFactory()
        self.category = CategoryFactory(company=self.company)
        self.user = User.objects.create_user(
            username="qcp1_user", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_product_variant_photo_field_nullable(self):
        """Variant photo is nullable (None by default)."""
        variant = ProductVariantFactory(company=self.company)
        self.assertFalse(variant.photo)

    def test_variant_serializer_photo_url_none_when_no_photo(self):
        """VariantSerializer returns None photo_url when no photo."""
        from apps.catalog.serializers import VariantSerializer

        variant = ProductVariantFactory(company=self.company)
        annotated = InventoryService.with_stock_cost(ProductVariant.objects.filter(pk=variant.pk))
        serializer = VariantSerializer(annotated.get())
        self.assertIsNone(serializer.data["photo_url"])

    def test_product_photo_url_falls_back_to_product_photo(self):
        """ProductVariantStockSerializer falls back to product photo when variant has none."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.catalog.serializers import ProductVariantStockSerializer

        product = ProductFactory(company=self.company, category=self.category)
        variant = ProductVariantFactory(product=product, company=self.company)
        product.product_photo = SimpleUploadedFile("test.jpg", b"x")
        product.save()
        serializer = ProductVariantStockSerializer(variant)
        photo_url = serializer.data["product_photo_url"]
        self.assertIsNotNone(photo_url)
        self.assertIn("test.jpg", photo_url)

    def test_product_photo_url_uses_variant_photo_when_set(self):
        """ProductVariantStockSerializer uses variant photo when set."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.catalog.serializers import ProductVariantStockSerializer

        product = ProductFactory(company=self.company, category=self.category)
        variant = ProductVariantFactory(product=product, company=self.company)
        variant.photo = SimpleUploadedFile("variant.jpg", b"x")
        variant.save()
        serializer = ProductVariantStockSerializer(variant)
        photo_url = serializer.data["product_photo_url"]
        self.assertIsNotNone(photo_url)
        self.assertIn("variant", photo_url)

    def test_product_supplier_link_returns_none_when_no_supplier(self):
        """product_supplier_link is None when no ProductSupplier exists."""
        from apps.catalog.serializers import ProductVariantStockSerializer

        product = ProductFactory(company=self.company, category=self.category)
        variant = ProductVariantFactory(product=product, company=self.company)
        serializer = ProductVariantStockSerializer(variant)
        self.assertIsNone(serializer.data["product_supplier_link"])

    def test_product_supplier_link_returns_first_supplier_link(self):
        """product_supplier_link returns first ProductSupplier link without supplier_id filter."""
        from apps.catalog.serializers import ProductVariantStockSerializer

        product = ProductFactory(company=self.company, category=self.category)
        variant = ProductVariantFactory(product=product, company=self.company)
        ProductSupplierFactory(
            product=product, company=self.company, supplier_link="https://example.com"
        )
        serializer = ProductVariantStockSerializer(variant)
        self.assertEqual(serializer.data["product_supplier_link"], "https://example.com")

    def test_product_supplier_link_filtered_by_supplier_id(self):
        """product_supplier_link respects supplier_id query param."""
        from apps.catalog.serializers import ProductVariantStockSerializer

        product = ProductFactory(company=self.company, category=self.category)
        variant = ProductVariantFactory(product=product, company=self.company)
        supplier1 = SupplierFactory(company=self.company)
        supplier2 = SupplierFactory(company=self.company)
        ProductSupplierFactory(
            product=product,
            supplier=supplier1,
            company=self.company,
            supplier_link="https://link1.com",
        )
        ProductSupplierFactory(
            product=product,
            supplier=supplier2,
            company=self.company,
            supplier_link="https://link2.com",
        )
        request = self.client.get("/").wsgi_request
        request.query_params = {"supplier_id": str(supplier2.id)}  # type: ignore[attr-defined]
        serializer = ProductVariantStockSerializer(variant, context={"request": request})
        self.assertEqual(serializer.data["product_supplier_link"], "https://link2.com")

    def test_create_product_auto_creates_default_variant(self):
        """POST /product/ with variants=[] creates a Default variant."""
        payload = {
            "company_id": str(self.company.id),
            "category_id": str(self.category.id),
            "name": "Default Variant Product",
            "description": "A" * 25,
            "variant_options": {},
            "variants": [],
        }
        response = self.client.post("/product/", payload, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(response.data["variants"]), 1)
        self.assertEqual(response.data["variants"][0]["name"], "Default")
        product = Product.objects.get(id=response.data["id"])
        self.assertEqual(response.data["sku_code"], product.sku_code)
        self.assertTrue(response.data["variants"][0]["sku_variant_code"].endswith("-DEFAULT"))

    def test_create_product_with_variants_does_not_create_default(self):
        """POST /product/ with explicit variants does not create a Default variant."""
        payload = {
            "company_id": str(self.company.id),
            "category_id": str(self.category.id),
            "name": "Normal Product",
            "description": "A" * 25,
            "variants": [
                {
                    "variant_values": {"size": "L"},
                    "base_price": 100000,
                }
            ],
        }
        response = self.client.post("/product/", payload, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(response.data["variants"]), 1)
        self.assertNotEqual(response.data["variants"][0]["name"], "Default")
        self.assertFalse(response.data["variants"][0]["sku_variant_code"].endswith("-DEFAULT"))

    def test_create_product_with_supplier_creates_product_supplier(self):
        """POST /product/ with supplier_id and supplier_link creates ProductSupplier."""
        supplier = SupplierFactory(company=self.company)
        payload = {
            "company_id": str(self.company.id),
            "category_id": str(self.category.id),
            "name": "Supplier Linked Product",
            "description": "A" * 25,
            "variants": [
                {
                    "variant_values": {"color": "Red"},
                    "base_price": 50000,
                }
            ],
            "supplier_id": str(supplier.id),
            "supplier_link": "https://1688.com/product/123",
        }
        response = self.client.post("/product/", payload, format="json")
        self.assertEqual(response.status_code, 201)
        product_id = response.data["id"]
        self.assertEqual(ProductSupplier.objects.filter(product_id=product_id).count(), 1)
        ps = ProductSupplier.objects.filter(product_id=product_id).first()
        self.assertEqual(ps.supplier_link, "https://1688.com/product/123")
        self.assertEqual(ps.supplier_id, supplier.id)

    def test_create_product_supplier_id_optional(self):
        """POST /product/ without supplier_id does not create ProductSupplier."""
        payload = {
            "company_id": str(self.company.id),
            "category_id": str(self.category.id),
            "name": "No Supplier Product",
            "description": "A" * 25,
            "variants": [
                {
                    "variant_values": {"color": "Blue"},
                    "base_price": 60000,
                }
            ],
        }
        response = self.client.post("/product/", payload, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(ProductSupplier.objects.count(), 0)

    def test_upload_variant_photo(self):
        """POST /product/<pid>/variants/<vid>/photo/ uploads photo."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        product = ProductFactory(company=self.company, category=self.category)
        variant = ProductVariantFactory(product=product, company=self.company)
        image = SimpleUploadedFile("photo.jpg", b"image_data", content_type="image/jpeg")
        response = self.client.post(
            f"/product/{product.id}/variants/{variant.id}/photo/",
            {"image": image},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.data["photo_url"])
        variant.refresh_from_db()
        self.assertTrue(variant.photo)

    def test_delete_variant_photo(self):
        """DELETE /product/<pid>/variants/<vid>/photo/ deletes photo."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        product = ProductFactory(company=self.company, category=self.category)
        variant = ProductVariantFactory(product=product, company=self.company)
        variant.photo = SimpleUploadedFile("photo.jpg", b"x")
        variant.save()
        response = self.client.delete(
            f"/product/{product.id}/variants/{variant.id}/photo/",
        )
        self.assertEqual(response.status_code, 204)
        variant.refresh_from_db()
        self.assertFalse(variant.photo)

    def test_upload_variant_photo_wrong_product(self):
        """Uploading photo to variant that belongs to a different product returns 404."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        product = ProductFactory(company=self.company, category=self.category)
        other_product = ProductFactory(company=self.company, category=self.category)
        variant = ProductVariantFactory(product=other_product, company=self.company)
        image = SimpleUploadedFile("photo.jpg", b"x", content_type="image/jpeg")
        response = self.client.post(
            f"/product/{product.id}/variants/{variant.id}/photo/",
            {"image": image},
            format="multipart",
        )
        self.assertEqual(response.status_code, 404)


class QCPPhase5Test(APITestCase):
    """Tests for QCP Phase 5 — product_photo_url from gallery photos."""

    def setUp(self):
        from core.models import UserProfile

        self.company = CompanyFactory()
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(category=self.category, company=self.company)
        self.user = User.objects.create_user(
            username="qcp5_inv_user", password="password", is_staff=True
        )
        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_variant_stock_photo_url_from_gallery(self):
        """Gallery photo is returned when variant.photo is null."""
        from apps.catalog.tests.factories import ProductPhotoFactory

        variant = ProductVariantFactory(product=self.product, company=self.company)
        ProductPhotoFactory(product=self.product, company=self.company, order=0)
        response = self.client.get("/product-variants/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result = next(r for r in response.data["results"] if r["id"] == str(variant.id))
        photo_url = result["product_photo_url"]
        self.assertIsNotNone(photo_url)
        self.assertIn("test_photo", photo_url)

    def test_variant_stock_photo_url_variant_takes_priority(self):
        """Variant photo takes priority over gallery photo."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.catalog.tests.factories import ProductPhotoFactory

        variant = ProductVariantFactory(product=self.product, company=self.company)
        variant.photo = SimpleUploadedFile("variant.jpg", b"x")
        variant.save()
        ProductPhotoFactory(product=self.product, company=self.company, order=0)
        response = self.client.get("/product-variants/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result = next(r for r in response.data["results"] if r["id"] == str(variant.id))
        photo_url = result["product_photo_url"]
        self.assertIsNotNone(photo_url)
        self.assertIn("variant", photo_url)


class QCPPhase6Test(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.user = User.objects.create_user(username="qcp6", password="pass")
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)
        category = CategoryFactory(company=self.company)
        self.product = ProductFactory(company=self.company, category=category)

    def test_photo_proxy_returns_image_bytes(self):
        """photo-proxy returns image bytes when gallery photo exists."""
        from apps.catalog.tests.factories import ProductPhotoFactory

        ProductPhotoFactory(product=self.product, company=self.company, order=0)
        response = self.client.get(f"/product/{self.product.id}/photo-proxy/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("image", response.get("Content-Type", ""))

    def test_photo_proxy_returns_404_when_no_photo(self):
        """photo-proxy returns 404 when product has no photos."""
        response = self.client.get(f"/product/{self.product.id}/photo-proxy/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_photo_proxy_requires_auth(self):
        """photo-proxy returns 404 when unauthenticated (empty queryset)."""
        self.client.force_authenticate(user=None)
        response = self.client.get(f"/product/{self.product.id}/photo-proxy/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


@override_settings(MEDIA_STORAGE="local")
class LocalProductPhotoAPITest(APITestCase):
    def setUp(self) -> None:
        upload_root = self.enterContext(TemporaryDirectory())
        self.upload_root = Path(upload_root)
        self.enterContext(
            self.settings(
                STORAGES={
                    "default": {
                        "BACKEND": "django.core.files.storage.FileSystemStorage",
                        "OPTIONS": {"location": upload_root},
                    }
                }
            )
        )
        self.company = CompanyFactory()
        self.product = ProductFactory(company=self.company)
        self.profile = UserProfileFactory(company=self.company)
        self.client.force_authenticate(user=self.profile.user)

    def test_gallery_upload_uses_configured_local_directory_without_r2(self) -> None:
        with TemporaryDirectory() as upload_root:
            with patch.dict(
                "os.environ",
                {
                    "MEDIA_STORAGE": "local",
                    "LOCAL_UPLOAD_ROOT": upload_root,
                    "AWS_ACCESS_KEY_ID": "",
                    "AWS_SECRET_ACCESS_KEY": "",
                    "AWS_STORAGE_BUCKET_NAME": "",
                    "AWS_S3_ENDPOINT_URL": "",
                },
            ):
                local_settings = run_path(backend_settings.__file__)

            self.assertEqual(
                local_settings["STORAGES"]["default"]["BACKEND"],
                "django.core.files.storage.FileSystemStorage",
            )
            pixels = _png_bytes()
            image = SimpleUploadedFile("gallery.html", pixels, content_type="text/html")
            with self.settings(STORAGES=local_settings["STORAGES"]):
                response = self.client.post(
                    f"/product/{self.product.id}/photos/", {"image": image}, format="multipart"
                )
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)
                download = self.client.get(response.data["image_url"])
                self.assertEqual(download.status_code, status.HTTP_200_OK)
                self.assertEqual(download["Content-Type"], "image/png")
                self.assertEqual(b"".join(download.streaming_content), pixels)

            (saved,) = (Path(upload_root) / "products/photos").iterdir()
            self.assertNotEqual(saved.stem, "gallery")
            self.assertEqual(saved.suffix, ".png")
            self.assertEqual(saved.read_bytes(), pixels)

    def test_catalog_upload_rejects_non_image_and_over_limit_content(self) -> None:
        self.product.dim1_key = "Color"
        self.product.save()
        variant = ProductVariantFactory(product=self.product)
        root = f"/product/{self.product.id}/"
        bad = b"not image data"
        for route, payload in {
            "photos/": {"image": SimpleUploadedFile("fake.png", bad)},
            f"variants/{variant.id}/photo/": {"image": SimpleUploadedFile("fake.png", bad)},
            "dimension-image/": {
                "dim_key": "Color",
                "dim_value": "Green",
                "photo": SimpleUploadedFile("fake.png", bad),
            },
        }.items():
            with self.subTest(route=route):
                response = self.client.post(f"{root}{route}", payload, format="multipart")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        oversized = SimpleUploadedFile("large.png", _png_bytes() + b"\0" * (10 * 1024 * 1024))
        response = self.client.post(f"{root}photos/", {"image": oversized}, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(any(path.is_file() for path in self.upload_root.rglob("*")))

    def test_new_upload_cannot_repopulate_another_companys_missing_file(self) -> None:
        first = self.client.post(
            f"/product/{self.product.id}/photos/",
            {"image": SimpleUploadedFile("same.png", _png_bytes("white"))},
            format="multipart",
        )
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        (old_path,) = (self.upload_root / "products/photos").iterdir()
        old_path.unlink()

        other_profile = UserProfileFactory()
        other_product = ProductFactory(company=other_profile.company)
        self.client.force_authenticate(user=other_profile.user)
        second = self.client.post(
            f"/product/{other_product.id}/photos/",
            {"image": SimpleUploadedFile("same.png", _png_bytes("black"))},
            format="multipart",
        )
        self.assertEqual(second.status_code, status.HTTP_201_CREATED)

        self.client.force_authenticate(user=self.profile.user)
        missing = self.client.get(first.data["image_url"])
        self.assertEqual(missing.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(old_path.exists())

    def test_photo_proxy_streams_each_selection_with_private_cache_headers(self) -> None:
        self.product.product_photo = SimpleUploadedFile("product.jpg", b"product")
        self.product.save()
        gallery = ProductPhotoFactory(
            product=self.product,
            company=self.company,
            image=SimpleUploadedFile("gallery.jpg", b"gallery"),
        )
        variant = ProductVariantFactory(
            product=self.product,
            company=self.company,
            photo=SimpleUploadedFile("variant.jpg", b"variant"),
        )
        dimension = ProductDimensionImageFactory(
            product=self.product,
            company=self.company,
            dim_key="Color",
            dim_value="Green",
            photo=SimpleUploadedFile("dimension.jpg", b"dimension"),
        )
        selections = {
            "": b"gallery",
            "?dim_key=Color&dim_value=Missing": b"gallery",
            "?dim_key=Color&dim_value=Green": b"dimension",
            "?source=product": b"product",
            f"?source=gallery&id={gallery.id}": b"gallery",
            f"?source=variant&id={variant.id}": b"variant",
            f"?source=dimension&id={dimension.id}": b"dimension",
        }
        for selector, image in selections.items():
            with self.subTest(selector=selector):
                response = self.client.get(f"/product/{self.product.id}/photo-proxy/{selector}")
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response["Content-Type"], "image/jpeg")
                self.assertEqual(response["Cache-Control"], "private, no-store")
                self.assertEqual(b"".join(response.streaming_content), image)

    def test_photo_proxy_requires_a_valid_bearer_token(self) -> None:
        self.client.force_authenticate(user=None)
        ProductPhotoFactory(product=self.product, company=self.company)
        url = f"/product/{self.product.id}/photo-proxy/"
        with (
            patch.object(ProductViewSet, "authentication_classes", [JWTAuthentication]),
            patch.object(StaffPerm, "has_permission", _real_staff_perm),
        ):
            self.assertEqual(self.client.get(url).status_code, status.HTTP_401_UNAUTHORIZED)
            invalid = self.client.get(url, HTTP_AUTHORIZATION="Bearer invalid")
            self.assertEqual(invalid.status_code, status.HTTP_401_UNAUTHORIZED)
            token = AccessToken.for_user(self.profile.user)
            response = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(b"".join(response.streaming_content), b"x")
            no_company_token = AccessToken.for_user(UserFactory())
            response = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {no_company_token}")
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_photo_proxy_rejects_invalid_selectors(self) -> None:
        url = f"/product/{self.product.id}/photo-proxy/"
        for selector in (
            "id=unknown",
            "source=unknown",
            "source=variant",
            "source=gallery&id=",
            "source=product&id=unexpected",
            "source=product&dim_key=Color&dim_value=Green",
            "source=",
            "source=product&source=product",
            "source=variant&id=first&id=second",
            "dim_key=Color",
            "dim_value=Green",
        ):
            with self.subTest(selector=selector):
                response = self.client.get(f"{url}?{selector}")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_photo_proxy_hides_missing_and_unowned_files(self) -> None:
        self.product.product_photo = "products/photos/missing.jpg"
        self.product.save()
        other_product = ProductFactory(company=self.company)
        other_gallery = ProductPhotoFactory(product=other_product, company=self.company)
        other_variant = ProductVariantFactory(product=other_product, company=self.company)
        other_dimension = ProductDimensionImageFactory(product=other_product, company=self.company)
        url = f"/product/{self.product.id}/photo-proxy/"
        for selector in (
            "source=product",
            "source=gallery&id=unknown",
            f"source=gallery&id={other_gallery.id}",
            f"source=variant&id={other_variant.id}",
            f"source=dimension&id={other_dimension.id}",
        ):
            with self.subTest(selector=selector):
                response = self.client.get(f"{url}?{selector}")
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        other_profile = UserProfileFactory()
        self.client.force_authenticate(user=other_profile.user)
        response = self.client.get(
            f"/product/{other_product.id}/photo-proxy/?source=gallery&id={other_gallery.id}"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_catalog_upload_and_read_urls_point_to_the_selected_photo(self) -> None:
        self.product.dim1_key = "Color"
        self.product.save()
        variant = ProductVariantFactory(product=self.product)
        empty_variant = ProductVariantFactory(product=self.product)
        product_url = f"/product/{self.product.id}/"
        photo_url = f"{product_url}photo-proxy/"

        gallery_upload = self.client.post(
            f"{product_url}photos/",
            {"image": SimpleUploadedFile("gallery.png", _png_bytes())},
            format="multipart",
        )
        self.assertEqual(gallery_upload.status_code, status.HTTP_201_CREATED)
        gallery_url = f"{photo_url}?source=gallery&id={gallery_upload.data['id']}"
        self.assertEqual(gallery_upload.data["image_url"], gallery_url)

        variant_upload = self.client.post(
            f"{product_url}variants/{variant.id}/photo/",
            {"image": SimpleUploadedFile("variant.png", _png_bytes())},
            format="multipart",
        )
        self.assertEqual(variant_upload.status_code, status.HTTP_200_OK)
        variant_url = f"{photo_url}?source=variant&id={variant.id}"
        self.assertEqual(variant_upload.data["photo_url"], variant_url)

        dimension_upload = self.client.post(
            f"{product_url}dimension-image/",
            {
                "dim_key": "Color",
                "dim_value": "Green",
                "photo": SimpleUploadedFile("dim.png", _png_bytes()),
            },
            format="multipart",
        )
        self.assertEqual(dimension_upload.status_code, status.HTTP_200_OK)
        dimension_url = f"{photo_url}?source=dimension&id={dimension_upload.data['id']}"
        self.assertEqual(dimension_upload.data["photo_url"], dimension_url)

        detail = self.client.get(product_url)
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertEqual(detail.data["photos"][0]["image_url"], gallery_url)
        urls_by_variant = {row["id"]: row["photo_url"] for row in detail.data["variants"]}
        self.assertEqual(urls_by_variant[str(variant.id)], variant_url)
        self.assertIsNone(urls_by_variant[str(empty_variant.id)])
        self.assertEqual(
            detail.data["dimension_images"][0]["photo_url"], f"http://testserver{dimension_url}"
        )

    def test_stock_photo_uses_a_protected_product_fallback(self) -> None:
        self.product.product_photo = "products/photos/legacy.jpg"
        self.product.save()
        variant = ProductVariantFactory(product=self.product)

        response = self.client.get("/product-variants/")

        row = next(row for row in response.data["results"] if row["id"] == str(variant.id))
        self.assertEqual(
            row["product_photo_url"], f"/product/{self.product.id}/photo-proxy/?source=product"
        )

    def test_catalog_gallery_image_url_still_uses_r2_signing(self) -> None:
        ProductPhotoFactory(product=self.product, image="products/photos/gallery.jpg")
        with self.settings(
            MEDIA_STORAGE="r2",
            STORAGES={
                "default": {
                    "BACKEND": "storages.backends.s3.S3Storage",
                    "OPTIONS": {
                        "access_key": "test",
                        "secret_key": "test",
                        "bucket_name": "catalog",
                        "endpoint_url": "https://storage.example.test",
                    },
                },
            },
        ):
            response = self.client.get(f"/product/{self.product.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        url = urlsplit(response.data["photos"][0]["image_url"])
        self.assertEqual(url.netloc, "storage.example.test")
        self.assertIn("X-Amz-Signature", parse_qs(url.query))


class DimensionImageAPITest(APITestCase):
    def setUp(self):
        from core.models import UserProfile

        self.company = CompanyFactory()
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(
            category=self.category, company=self.company, dim1_key="Warna"
        )
        self.user = User.objects.create_user(
            username="dim_api_user", password="password", is_staff=True
        )
        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_product_dim_fields_default_to_empty_string_and_list(self):
        product = ProductFactory(company=self.company, category=self.category)
        self.assertEqual(product.dim1_key, "")
        self.assertEqual(product.dim2_key, "")
        self.assertEqual(product.dim1_options, [])
        self.assertEqual(product.dim2_options, [])

    def test_dimension_image_upload_creates_record(self):
        photo = SimpleUploadedFile("w.jpg", b"imgdata", content_type="image/jpeg")
        url = f"/product/{self.product.id}/dimension-image/"
        response = self.client.post(
            url,
            {"dim_key": "Warna", "dim_value": "White", "photo": photo},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            ProductDimensionImage.objects.filter(
                product=self.product, dim_key="Warna", dim_value="White"
            ).exists()
        )
        self.assertIn("photo_url", response.data)
        created = ProductDimensionImage.objects.get(
            product=self.product, dim_key="Warna", dim_value="White"
        )
        self.assertEqual(created.company, self.product.company)

    def test_dimension_image_upload_replaces_existing_for_same_key_and_value(self):
        existing = ProductDimensionImageFactory(
            product=self.product, dim_key="Warna", dim_value="White"
        )
        original_pk = existing.pk
        photo = SimpleUploadedFile("w2.jpg", b"newdata", content_type="image/jpeg")
        url = f"/product/{self.product.id}/dimension-image/"
        response = self.client.post(
            url,
            {"dim_key": "Warna", "dim_value": "White", "photo": photo},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            ProductDimensionImage.objects.filter(
                product=self.product, dim_key="Warna", dim_value="White"
            ).count(),
            1,
        )
        updated = ProductDimensionImage.objects.get(
            product=self.product, dim_key="Warna", dim_value="White"
        )
        self.assertEqual(updated.pk, original_pk)
        self.assertEqual(response.data["id"], str(original_pk))
        with updated.photo.open("rb") as saved_photo:
            self.assertEqual(saved_photo.read(), b"newdata")

    def test_dimension_image_delete_removes_record(self):
        ProductDimensionImageFactory(product=self.product, dim_key="Warna", dim_value="White")
        url = f"/product/{self.product.id}/dimension-image/"
        response = self.client.delete(
            url, {"dim_key": "Warna", "dim_value": "White"}, format="json"
        )
        self.assertEqual(response.status_code, 204)
        self.assertFalse(
            ProductDimensionImage.objects.filter(
                product=self.product, dim_key="Warna", dim_value="White"
            ).exists()
        )

    def test_dimension_image_delete_missing_returns_404(self):
        url = f"/product/{self.product.id}/dimension-image/"
        response = self.client.delete(
            url, {"dim_key": "Warna", "dim_value": "NonExistent"}, format="json"
        )
        self.assertEqual(response.status_code, 404)

    def test_photo_proxy_returns_dimension_image_when_dim_key_and_value_provided(self):
        ProductDimensionImageFactory(product=self.product, dim_key="Warna", dim_value="White")
        url = f"/product/{self.product.id}/photo-proxy/?dim_key=Warna&dim_value=White"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_photo_proxy_falls_back_to_gallery_when_no_dimension_image_matches(self):
        from apps.catalog.tests.factories import ProductPhotoFactory

        ProductPhotoFactory(product=self.product, company=self.company, order=0)
        url = f"/product/{self.product.id}/photo-proxy/?dim_key=Warna&dim_value=NonExistent"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_dimension_image_upload_missing_dim_key_returns_400(self):
        photo = SimpleUploadedFile("w.jpg", b"imgdata", content_type="image/jpeg")
        url = f"/product/{self.product.id}/dimension-image/"
        response = self.client.post(url, {"dim_value": "White", "photo": photo}, format="multipart")
        self.assertEqual(response.status_code, 400)

    def test_dimension_image_upload_missing_dim_value_returns_400(self):
        photo = SimpleUploadedFile("w.jpg", b"imgdata", content_type="image/jpeg")
        url = f"/product/{self.product.id}/dimension-image/"
        response = self.client.post(url, {"dim_key": "Warna", "photo": photo}, format="multipart")
        self.assertEqual(response.status_code, 400)

    def test_dimension_image_upload_missing_photo_returns_400(self):
        url = f"/product/{self.product.id}/dimension-image/"
        response = self.client.post(
            url, {"dim_key": "Warna", "dim_value": "White"}, format="multipart"
        )
        self.assertEqual(response.status_code, 400)

    def test_product_detail_response_includes_dim_fields_and_dimension_images(self):
        response = self.client.get(f"/product/{self.product.id}/")
        self.assertEqual(response.status_code, 200)
        for field in ("dim1_key", "dim2_key", "dim1_options", "dim2_options", "dimension_images"):
            self.assertIn(field, response.data)
        self.assertIsInstance(response.data["dimension_images"], list)

    def test_dimension_image_upload_rejected_for_product_from_other_company(self):
        """A user from company A cannot upload a dimension image on a product from company B."""
        other_company = CompanyFactory()
        other_category = CategoryFactory(company=other_company)
        other_product = ProductFactory(company=other_company, category=other_category)
        photo = SimpleUploadedFile("w.jpg", b"imgdata", content_type="image/jpeg")
        url = f"/product/{other_product.id}/dimension-image/"
        response = self.client.post(
            url,
            {"dim_key": "Warna", "dim_value": "White", "photo": photo},
            format="multipart",
        )
        # get_queryset filters by company, so this returns 404 (not 403)
        self.assertEqual(response.status_code, 404)

    def test_dimension_image_upload_rejected_when_dim_key_not_configured_on_product(self):
        photo = SimpleUploadedFile("c.jpg", b"imgdata", content_type="image/jpeg")
        url = f"/product/{self.product.id}/dimension-image/"
        response = self.client.post(
            url,
            {"dim_key": "Color", "dim_value": "White", "photo": photo},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Color", response.data["error"])

    def test_dimension_image_upload_allowed_when_product_has_no_configured_dims(self):
        product_no_dims = ProductFactory(company=self.company, category=self.category)
        photo = SimpleUploadedFile("x.jpg", b"imgdata", content_type="image/jpeg")
        url = f"/product/{product_no_dims.id}/dimension-image/"
        response = self.client.post(
            url,
            {"dim_key": "AnyKey", "dim_value": "AnyValue", "photo": photo},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200)

    def test_dimension_image_delete_strips_whitespace_from_dim_key_and_value(self):
        ProductDimensionImageFactory(product=self.product, dim_key="Warna", dim_value="White")
        url = f"/product/{self.product.id}/dimension-image/"
        response = self.client.delete(
            url, {"dim_key": " Warna ", "dim_value": " White "}, format="json"
        )
        self.assertEqual(response.status_code, 204)
        self.assertFalse(
            ProductDimensionImage.objects.filter(
                product=self.product, dim_key="Warna", dim_value="White"
            ).exists()
        )

    def test_product_detail_dimension_images_returns_proxy_urls(self):
        ProductDimensionImageFactory(product=self.product, dim_key="Warna", dim_value="White")
        response = self.client.get(f"/product/{self.product.id}/")
        self.assertEqual(response.status_code, 200)
        dim_images = response.data["dimension_images"]
        self.assertEqual(len(dim_images), 1)
        photo_url = dim_images[0]["photo_url"]
        self.assertIsNotNone(photo_url)
        self.assertIn("photo-proxy", photo_url)
        self.assertIn("dim_key=Warna", photo_url)
        self.assertIn("dim_value=White", photo_url)

    def test_changing_dimension_keys_removes_orphans_only_for_the_edited_product(self) -> None:
        product = ProductFactory(
            category=self.category, company=self.company, dim1_key="Warna", dim2_key="Size"
        )
        ProductDimensionImageFactory(product=product, dim_key="Warna", dim_value="White")
        ProductDimensionImageFactory(product=product, dim_key="Size", dim_value="Small")
        other_image = ProductDimensionImageFactory(
            product=ProductFactory(company=self.company, dim2_key="Size"),
            dim_key="Size",
            dim_value="Small",
        )
        url = f"/product/{product.id}/"
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                url, {"dim1_key": "Color", "dim2_key": "Length"}, format="json"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(url).data["dimension_images"], [])
        other_detail = self.client.get(f"/product/{other_image.product.id}/")
        self.assertEqual(
            [
                (image["dim_key"], image["dim_value"])
                for image in other_detail.data["dimension_images"]
            ],
            [("Size", "Small")],
        )


class CompanyScopedViewsTest(APITestCase):
    """Tests for company-scoped data isolation in inventory views."""

    def setUp(self):
        self.company_a = CompanyFactory()
        self.company_b = CompanyFactory()
        self.user_a = User.objects.create_user(
            username="user_a", password="password", is_staff=True
        )
        self.user_b = User.objects.create_user(
            username="user_b", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user_a, company=self.company_a, role="admin")
        UserProfile.objects.create(user=self.user_b, company=self.company_b, role="admin")

        self.warehouse_a = WarehouseFactory(company=self.company_a, is_active=True)
        self.warehouse_b = WarehouseFactory(company=self.company_b, is_active=True)

        self.category_a = CategoryFactory(company=self.company_a)
        self.category_b = CategoryFactory(company=self.company_b)

        self.product_a = ProductFactory(
            company=self.company_a, category=self.category_a, is_active=True
        )
        self.product_b = ProductFactory(
            company=self.company_b, category=self.category_b, is_active=True
        )

        self.variant_a = ProductVariantFactory(
            product=self.product_a, company=self.company_a, is_active=True
        )
        self.variant_b = ProductVariantFactory(
            product=self.product_b, company=self.company_b, is_active=True
        )

    def test_product_list_scoped_by_company(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get("/product/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [p["id"] for p in response.data["results"]]
        self.assertIn(str(self.product_a.id), ids)
        self.assertNotIn(str(self.product_b.id), ids)

    def test_product_list_includes_inactive(self):
        """Inactive products are visible in the list so staff can reactivate them"""
        inactive = ProductFactory(
            company=self.company_a, category=self.category_a, is_active=False, description="A" * 25
        )
        self.client.force_authenticate(user=self.user_a)
        resp = self.client.get("/product/")
        self.assertEqual(resp.status_code, 200)
        ids = [p["id"] for p in resp.data["results"]]
        self.assertIn(str(inactive.id), ids)

    def test_product_list_filter_by_category(self):
        self.client.force_authenticate(user=self.user_a)
        cat_other = CategoryFactory(company=self.company_a)
        p_other = ProductFactory(company=self.company_a, category=cat_other)
        resp = self.client.get("/product/", {"category": self.category_a.id})
        self.assertEqual(resp.status_code, 200)
        ids = [p["id"] for p in resp.data["results"]]
        self.assertIn(str(self.product_a.id), ids)
        self.assertNotIn(str(p_other.id), ids)

    def test_product_list_ordering_name(self):
        self.client.force_authenticate(user=self.user_a)
        ProductFactory(company=self.company_a, category=self.category_a, name="B")
        ProductFactory(company=self.company_a, category=self.category_a, name="A")
        ProductFactory(company=self.company_a, category=self.category_a, name="C")
        resp = self.client.get("/product/", {"ordering": "name"})
        self.assertEqual(resp.status_code, 200)
        names = [p["name"] for p in resp.data["results"]]
        self.assertEqual(names, sorted(names))

    def test_product_list_ordering_sku_code(self):
        self.client.force_authenticate(user=self.user_a)
        ProductFactory(company=self.company_a, category=self.category_a)
        ProductFactory(company=self.company_a, category=self.category_a)
        resp = self.client.get("/product/", {"ordering": "sku_code"})
        self.assertEqual(resp.status_code, 200)
        codes = [p["sku_code"] for p in resp.data["results"]]
        self.assertEqual(codes, sorted(codes))

    def test_product_list_ordering_invalid_ignored(self):
        self.client.force_authenticate(user=self.user_a)
        ProductFactory(company=self.company_a, category=self.category_a)
        resp = self.client.get("/product/", {"ordering": "malicious; DROP TABLE"})
        self.assertEqual(resp.status_code, 200)

    def test_variant_stock_list_scoped_by_company(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get("/product-variants/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [v["id"] for v in response.data["results"]]
        self.assertIn(str(self.variant_a.id), ids)
        self.assertNotIn(str(self.variant_b.id), ids)

    def _new_product(self, name: str = "New Product", **overrides: str | None) -> dict[str, Any]:
        return {
            "category_id": str(self.category_a.id),
            "name": name,
            "description": "A" * 25,
            **overrides,
        }

    def _post_both_create_routes(self, *items: dict[str, Any]) -> list[Response]:
        return [
            self.client.post("/product/", list(items), format="json"),
            self.client.post("/product/bulk_create/", list(items), format="json"),
        ]

    def test_create_saves_under_own_company_whatever_the_client_sends(self):
        self.client.force_authenticate(user=self.user_a)
        company_b_id = str(self.company_b.id)
        single = self.client.post(
            "/product/", self._new_product("Single", company_id=company_b_id), format="json"
        )
        bulk = self.client.post(
            "/product/bulk_create/",
            [self._new_product("Bulk", company_id=company_b_id)],
            format="json",
        )
        self.assertEqual([single.status_code, bulk.status_code], [201, 201])
        companies = Product.objects.filter(name__in=["Single", "Bulk"]).values_list(
            "company_id", flat=True
        )
        self.assertEqual([str(c) for c in companies], [str(self.company_a.id)] * 2)

    def test_create_refuses_another_companys_supplier_or_category(self):
        self.client.force_authenticate(user=self.user_a)
        supplier_b = SupplierFactory(company=self.company_b)
        count = Product.objects.count()
        for field, value, message in [
            ("supplier_id", str(supplier_b.id), "Supplier not found"),
            ("category_id", str(self.category_b.id), "Category not found"),
        ]:
            # company_id names the foreign company too, as an attacker would send it
            foreign = self._new_product(company_id=str(self.company_b.id), **{field: value})
            for response in self._post_both_create_routes(self._new_product(), foreign):
                with self.subTest(field=field, path=response.request["PATH_INFO"]):
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.data[1][field], [message])
                    self.assertEqual(Product.objects.count(), count)

    def test_create_links_own_supplier_and_accepts_blank_or_null(self):
        self.client.force_authenticate(user=self.user_a)
        supplier = SupplierFactory(company=self.company_a)
        for case, (supplier_id, links) in enumerate([(str(supplier.id), 1), ("", 0), (None, 0)]):
            single = self._new_product(f"Single {case}", supplier_id=supplier_id)
            bulk = self._new_product(f"Bulk {case}", supplier_id=supplier_id)
            responses = [
                self.client.post("/product/", single, format="json"),
                self.client.post("/product/bulk_create/", [bulk], format="json"),
            ]
            with self.subTest(supplier_id=supplier_id):
                self.assertEqual([r.status_code for r in responses], [201, 201])
                for item in (single, bulk):
                    self.assertEqual(
                        ProductSupplier.objects.filter(product__name=item["name"]).count(), links
                    )

    def test_single_create_refuses_another_companys_supplier_or_category(self):
        self.client.force_authenticate(user=self.user_a)
        supplier_b = SupplierFactory(company=self.company_b)
        count = Product.objects.count()
        for field, value, message in [
            ("supplier_id", str(supplier_b.id), "Supplier not found"),
            ("category_id", str(self.category_b.id), "Category not found"),
        ]:
            with self.subTest(field=field):
                response = self.client.post(
                    "/product/", self._new_product(**{field: value}), format="json"
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data[field], [message])
                self.assertEqual(Product.objects.count(), count)

    def test_create_refuses_staff_without_profile(self):
        self.client.force_authenticate(user=UserFactory(is_staff=True))
        count = Product.objects.count()
        payload = self._new_product(company_id=str(self.company_a.id))
        for response in self._post_both_create_routes(payload):
            self.assertEqual(response.status_code, 403)
        self.assertEqual(Product.objects.count(), count)

    def _two_photos(self) -> tuple[str, str]:
        first = ProductPhotoFactory(product=self.product_a, order=0, is_primary=True)
        second = ProductPhotoFactory(product=self.product_a, order=1)
        return str(first.id), str(second.id)

    def _photo_state(self) -> list[tuple[str, int, bool]]:
        photos = ProductPhoto.objects.filter(product=self.product_a).order_by("order")
        return [(str(p.id), p.order, p.is_primary) for p in photos]

    def test_another_company_cannot_delete_or_reorder_photos(self):
        first, second = self._two_photos()
        before = self._photo_state()
        self.client.force_authenticate(user=self.user_b)
        url = f"/product/{self.product_a.id}/photos/{first}/"
        deleted = self.client.delete(url)
        reordered = self.client.patch(
            f"{url}reorder/", {"photo_ids": [second, first]}, format="json"
        )
        self.assertEqual([deleted.status_code, reordered.status_code], [404, 404])
        self.assertEqual(self._photo_state(), before)

    def test_own_company_can_reorder_and_delete_photos(self):
        first, second = self._two_photos()
        self.client.force_authenticate(user=self.user_a)
        url = f"/product/{self.product_a.id}/photos/{first}/"
        reordered = self.client.patch(
            f"{url}reorder/", {"photo_ids": [second, first]}, format="json"
        )
        self.assertEqual(reordered.status_code, 200)
        self.assertEqual(self._photo_state(), [(second, 0, True), (first, 1, False)])

        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self._photo_state(), [(second, 0, True)])

    def test_reorder_refuses_invalid_photo_ids_and_changes_nothing(self):
        first, second = self._two_photos()
        rest = [str(ProductPhotoFactory(product=self.product_a, order=i).id) for i in range(2, 10)]
        foreign = str(ProductPhotoFactory(product=self.product_b).id)
        before = self._photo_state()
        self.client.force_authenticate(user=self.user_a)
        url = f"/product/{self.product_a.id}/photos/{first}/reorder/"
        for case, photo_ids in {
            "not a list": second,
            "foreign": [second, foreign],
            "malformed": [second, "not-an-id"],
            "duplicate": [second, second],
            "too many": [second, first, *rest],
        }.items():
            with self.subTest(case=case):
                response = self.client.patch(url, {"photo_ids": photo_ids}, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self._photo_state(), before)


class ProductSupplierTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(
            company=self.company, category=self.category, description="A" * 25
        )
        self.supplier = SupplierFactory(company=self.company)
        self.user = User.objects.create_user(username="ps_test", password="pw", is_staff=True)
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_variant_filter_by_supplier_via_product(self):
        """GET /product-variants/?supplier_id=X returns variants whose product is linked to supplier"""
        variant = ProductVariantFactory(product=self.product, company=self.company)
        other_product = ProductFactory(
            company=self.company, category=self.category, description="B" * 25
        )
        other_variant = ProductVariantFactory(product=other_product, company=self.company)
        ProductSupplierFactory(product=self.product, supplier=self.supplier, company=self.company)
        resp = self.client.get("/product-variants/", {"supplier_id": str(self.supplier.id)})
        self.assertEqual(resp.status_code, 200)
        ids = [v["id"] for v in resp.data["results"]]
        self.assertIn(str(variant.id), ids)
        self.assertNotIn(str(other_variant.id), ids)


class QCPPhase7Test(APITestCase):
    """Tests for QCP Phase 7 — variant last price tracking and variant_values."""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(category=self.category, company=self.company)
        self.product_variant = ProductVariantFactory(product=self.product)
        self.user = User.objects.create_user(
            username="qcp7_inv_user", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_variant_stock_serializer_includes_last_price(self):
        self.product_variant.last_unit_price_foreign = Decimal("18.50")
        self.product_variant.last_currency = "CNY"
        self.product_variant.save()
        response = self.client.get("/product-variants/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result = next(
            r for r in response.data["results"] if r["id"] == str(self.product_variant.id)
        )
        self.assertEqual(result["last_unit_price_foreign"], "18.5000")
        self.assertEqual(result["last_currency"], "CNY")
