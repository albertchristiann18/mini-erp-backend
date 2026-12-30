"""Warehouse company-scope tests shared by the Shopee and TikTok shop endpoints."""

import factory
from rest_framework import status
from rest_framework.response import Response

from apps.inventory.models import Warehouse
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory


class ShopWarehouseScopeMixin:
    shops_url: str
    warehouse_field: str
    shop_factory: type[factory.django.DjangoModelFactory]

    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.shop = self.shop_factory(company=self.company)
        user = UserFactory(is_staff=True)
        self.client.force_authenticate(
            user=UserProfileFactory(company=self.company, user=user).user
        )

    def _patch_warehouse(self, warehouse_id: str | None) -> Response:
        return self.client.patch(
            f"{self.shops_url}{self.shop.id}/",
            {self.warehouse_field: warehouse_id},
            format="json",
        )

    def _saved_warehouse(self) -> Warehouse | None:
        self.shop.refresh_from_db()
        return getattr(self.shop, self.warehouse_field)

    def _assign_own_warehouse(self) -> Warehouse:
        warehouse = WarehouseFactory(company=self.company)
        setattr(self.shop, self.warehouse_field, warehouse)
        self.shop.save()
        return warehouse

    def test_shop_web_form_offers_only_own_company_warehouses(self) -> None:
        own = WarehouseFactory(company=self.company)
        foreign = WarehouseFactory()

        for url in (self.shops_url, f"{self.shops_url}{self.shop.id}/"):
            with self.subTest(url=url):
                response = self.client.get(url, HTTP_ACCEPT="text/html")

                # Warehouse has no __str__, so options are told apart by their id value.
                self.assertContains(response, f'value="{own.pk}"')
                self.assertNotContains(response, f'value="{foreign.pk}"')

    def test_shop_refuses_another_company_warehouse(self) -> None:
        own = self._assign_own_warehouse()
        foreign = WarehouseFactory()

        response = self._patch_warehouse(str(foreign.pk))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(self.warehouse_field, response.data)
        self.assertEqual(self._saved_warehouse(), own)

    def test_shop_saves_own_company_warehouse(self) -> None:
        own = WarehouseFactory(company=self.company)

        response = self._patch_warehouse(str(own.pk))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._saved_warehouse(), own)

    def test_shop_warehouse_can_be_cleared(self) -> None:
        self._assign_own_warehouse()

        response = self._patch_warehouse(None)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(self._saved_warehouse())
