from typing import Any
from unittest.mock import patch

from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.catalog.models import Product
from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.inventory.tests.factories import ProductVariantWarehouseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory
from core.permissions import IsStaffOrReadOnly

_real_staff_permission = IsStaffOrReadOnly.has_permission


class ProductEntityAssignmentApiTest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.old_entity = BusinessEntityFactory(company=self.company)
        self.new_entity = BusinessEntityFactory(company=self.company)
        self.warehouse = WarehouseFactory(company=self.company)
        self.product = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=self.old_entity,
        )
        self.variant = ProductVariantFactory(product=self.product)
        self.url = f"/product/{self.product.id}/"
        profile = UserProfileFactory(company=self.company, user=UserFactory(is_staff=True))
        self.client.force_authenticate(user=profile.user)

    def _patch(self, data: dict[str, Any]) -> Response:
        return self.client.patch(self.url, data, format="json")

    def _assert_entity(self, entity_id: object) -> None:
        self.product.refresh_from_db()
        self.assertEqual(self.product.business_entity_id, entity_id)

    def test_product_shows_its_entity_id_or_null(self) -> None:
        self.assertEqual(self.client.get(self.url).data["business_entity"], str(self.old_entity.id))

        Product.objects.filter(pk=self.product.pk).update(business_entity=None)

        self.assertIsNone(self.client.get(self.url).data["business_entity"])

    def test_entity_and_another_field_change_together(self) -> None:
        response = self._patch({"business_entity": str(self.new_entity.id), "name": "Renamed"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["business_entity"], str(self.new_entity.id))
        self.assertEqual(response.data["name"], "Renamed")
        self._assert_entity(self.new_entity.id)
        self.assertEqual(self.product.name, "Renamed")

    def test_product_cannot_move_to_a_switched_off_entity(self) -> None:
        self.new_entity.is_active = False
        self.new_entity.save()

        response = self._patch({"business_entity": str(self.new_entity.id), "name": "Renamed"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(), {"business_entity": ["This business entity is switched off."]}
        )
        self._assert_entity(self.old_entity.id)
        self.assertEqual(self.product.name, "Test Product")

    def test_product_of_a_switched_off_entity_can_still_be_edited(self) -> None:
        self.old_entity.is_active = False
        self.old_entity.save()

        response = self._patch({"business_entity": str(self.old_entity.id), "name": "Renamed"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self._assert_entity(self.old_entity.id)
        self.assertEqual(self.product.name, "Renamed")

    def test_omitted_entity_stays_unchanged(self) -> None:
        response = self._patch({"name": "Renamed"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self._assert_entity(self.old_entity.id)

    def test_stock_and_cost_totals_cannot_be_overwritten(self) -> None:
        Product.objects.filter(pk=self.product.pk).update(total_qty=4, total_cogs=100)

        response = self._patch({"total_qty": 99, "total_cogs": 1, "name": "Renamed"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.product.refresh_from_db()
        self.assertEqual(
            (self.product.name, self.product.total_qty, self.product.total_cogs),
            ("Renamed", 4, 100),
        )

    def test_refused_clear_changes_no_field(self) -> None:
        ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse=self.warehouse, physical_qty=1
        )

        response = self._patch({"business_entity": None, "name": "Renamed"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("business_entity", response.data)
        self._assert_entity(self.old_entity.id)
        self.assertEqual(self.product.name, "Test Product")

    def test_full_update_without_entity_keeps_it(self) -> None:
        response = self.client.put(self.url, {"name": "Renamed"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self._assert_entity(self.old_entity.id)
        self.assertEqual(self.product.name, "Renamed")

    def test_another_companys_or_unknown_entity_is_not_found(self) -> None:
        for entity_id in (str(BusinessEntityFactory().id), "not-an-id"):
            with self.subTest(entity_id=entity_id):
                response = self._patch({"business_entity": entity_id, "name": "Renamed"})

                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
                self._assert_entity(self.old_entity.id)
                self.assertEqual(self.product.name, "Test Product")

    def test_another_companys_product_is_not_found(self) -> None:
        other = ProductFactory()

        response = self.client.patch(
            f"/product/{other.id}/",
            {"business_entity": str(self.new_entity.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        other.refresh_from_db()
        self.assertIsNone(other.business_entity_id)

    def test_non_staff_cannot_change_the_entity(self) -> None:
        profile = UserProfileFactory(company=self.company)
        self.client.force_authenticate(user=profile.user)

        with patch.object(IsStaffOrReadOnly, "has_permission", _real_staff_permission):
            response = self._patch({"business_entity": str(self.new_entity.id)})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self._assert_entity(self.old_entity.id)
