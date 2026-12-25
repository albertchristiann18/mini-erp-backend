from django.db import IntegrityError, transaction
from django.test import TestCase
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.catalog.models import Product, ProductVariant
from apps.catalog.tests.factories import CategoryFactory, ProductFactory, ProductVariantFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class SkuUniquePerEntityTest(TestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.other_entity = BusinessEntityFactory(company=self.company)

    def _product(self, entity: object, sku: str = "SKU-1", company: object = None) -> Product:
        return ProductFactory(company=company or self.company, business_entity=entity, sku_code=sku)

    def _variant(self, product: Product, sku: str = "VAR-1") -> ProductVariant:
        return ProductVariantFactory(product=product, sku_variant_code=sku)

    def test_two_entities_can_use_the_same_codes(self) -> None:
        self._variant(self._product(self.entity))
        self._variant(self._product(self.other_entity))

        self.assertEqual(Product.objects.filter(sku_code="SKU-1").count(), 2)
        self.assertEqual(ProductVariant.objects.filter(sku_variant_code="VAR-1").count(), 2)

    def test_one_entity_cannot_use_a_product_code_twice(self) -> None:
        self._product(self.entity)

        with self.assertRaises(IntegrityError), transaction.atomic():
            self._product(self.entity)

    def test_one_entity_cannot_use_a_variant_code_twice(self) -> None:
        self._variant(self._product(self.entity, "SKU-1"))

        with self.assertRaises(IntegrityError), transaction.atomic():
            self._variant(self._product(self.entity, "SKU-2"))

    def test_products_without_entity_clash_within_a_company_only(self) -> None:
        other_company = CompanyFactory()
        self._variant(self._product(None))
        self._variant(self._product(None, company=other_company))

        with self.assertRaises(IntegrityError), transaction.atomic():
            self._product(None)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._variant(self._product(None, "SKU-2"))

    def test_variant_gets_its_products_entity_also_in_bulk(self) -> None:
        product = self._product(self.entity)

        single = self._variant(product)
        ProductVariant.objects.bulk_create(
            [ProductVariant(product=product, company=self.company, sku_variant_code="VAR-2")]
        )

        single.refresh_from_db()
        bulk = ProductVariant.objects.get(sku_variant_code="VAR-2")
        self.assertEqual(single.business_entity_id, self.entity.id)
        self.assertEqual(bulk.business_entity_id, self.entity.id)

    def test_moving_a_product_moves_its_variants_and_a_stale_save_keeps_them(self) -> None:
        product = self._product(self.entity)
        stale = self._variant(product)
        stale.refresh_from_db()

        Product.objects.filter(pk=product.pk).update(business_entity=self.other_entity)
        stale.name = "Renamed"
        stale.save()

        stale.refresh_from_db()
        self.assertEqual(stale.business_entity_id, self.other_entity.id)

    def test_relinking_a_variant_takes_the_new_products_entity(self) -> None:
        variant = self._variant(self._product(self.entity))
        target = self._product(self.other_entity, "SKU-2")

        ProductVariant.objects.filter(pk=variant.pk).update(product=target)

        variant.refresh_from_db()
        self.assertEqual(variant.business_entity_id, self.other_entity.id)


class SkuClashApiTest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.other_entity = BusinessEntityFactory(company=self.company)
        self.category = CategoryFactory(company=self.company, category_code="CLS")
        self.product = self._product(self.entity, "SKU-1")
        self.variant = ProductVariantFactory(product=self.product, sku_variant_code="VAR-1")
        profile = UserProfileFactory(company=self.company, user=UserFactory(is_staff=True))
        self.client.force_authenticate(user=profile.user)

    def _product(self, entity: object, sku: str) -> Product:
        return ProductFactory(
            company=self.company, category=self.category, business_entity=entity, sku_code=sku
        )

    def _assert_refused(self, response: Response, code: str) -> None:
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn(code, str(response.data))

    def _assert_entity(self, product: Product, entity_id: object) -> None:
        product.refresh_from_db()
        self.assertEqual(product.business_entity_id, entity_id)

    def _assign(self, product: Product, entity: object) -> Response:
        data = {"business_entity": str(entity.id) if entity else None, "name": "Renamed"}
        return self.client.patch(f"/product/{product.id}/", data, format="json")

    def _save_variants(self, *variants: dict) -> Response:
        return self.client.post(
            f"/product/{self.product.id}/save_variants/",
            {"variant_options": {}, "variants": list(variants)},
            format="json",
        )

    def test_assigning_an_entity_that_has_the_product_code_is_refused(self) -> None:
        incoming = self._product(self.other_entity, "SKU-1")

        self._assert_refused(self._assign(incoming, self.entity), "SKU-1")

        self._assert_entity(incoming, self.other_entity.id)
        self.assertEqual(incoming.name, "Test Product")

    def test_assigning_an_entity_that_has_a_variant_code_is_refused(self) -> None:
        incoming = self._product(self.other_entity, "SKU-2")
        ProductVariantFactory(product=incoming, sku_variant_code="VAR-1")

        self._assert_refused(self._assign(incoming, self.entity), "VAR-1")

        self._assert_entity(incoming, self.other_entity.id)

    def test_clearing_the_entity_onto_a_taken_code_is_refused(self) -> None:
        self._product(None, "SKU-1")

        self._assert_refused(self._assign(self.product, None), "SKU-1")

        self._assert_entity(self.product, self.entity.id)

    def test_save_variants_with_a_code_of_another_product_is_refused(self) -> None:
        other = self._product(self.entity, "SKU-2")
        ProductVariantFactory(product=other, sku_variant_code="TAKEN")

        response = self._save_variants({"id": str(self.variant.id), "sku_variant_code": "TAKEN"})

        self._assert_refused(response, "TAKEN")
        self.assertEqual(list(response.data), ["error"])
        self.assertIsInstance(response.data["error"], str)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.sku_variant_code, "VAR-1")

    def test_save_variants_with_a_code_of_an_inactive_variant_is_refused(self) -> None:
        ProductVariantFactory(product=self.product, sku_variant_code="OLD", is_active=False)

        self._assert_refused(self._save_variants({"sku_variant_code": "OLD"}), "OLD")

    def test_save_variants_with_the_same_code_twice_is_refused(self) -> None:
        response = self._save_variants({"sku_variant_code": "NEW"}, {"sku_variant_code": "NEW"})

        self._assert_refused(response, "NEW")
        self.assertFalse(ProductVariant.objects.filter(sku_variant_code="NEW").exists())

    def test_save_variants_keeps_its_own_code(self) -> None:
        response = self._save_variants({"id": str(self.variant.id), "sku_variant_code": "VAR-1"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_save_variants_swapping_two_codes_is_refused_not_a_server_error(self) -> None:
        second = ProductVariantFactory(product=self.product, sku_variant_code="VAR-2")

        response = self._save_variants(
            {"id": str(self.variant.id), "sku_variant_code": "VAR-2"},
            {"id": str(second.id), "sku_variant_code": "VAR-1"},
        )

        self._assert_refused(response, "SKU")

    def test_new_product_with_two_identical_variant_codes_is_refused(self) -> None:
        data = {
            "category_id": str(self.category.id),
            "name": "New",
            "description": "A description that is long enough to pass.",
            "variants": [{"variant_values": {"size": "S"}}, {"variant_values": {"size": "M"}}],
        }
        for url, payload in (("/product/", data), ("/product/bulk_create/", [data])):
            self._assert_refused(self.client.post(url, payload, format="json"), "-VAR")

        self.assertFalse(Product.objects.filter(name="New").exists())
