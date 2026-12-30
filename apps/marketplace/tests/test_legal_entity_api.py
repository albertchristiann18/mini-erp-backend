from typing import Any
from unittest.mock import patch

from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.catalog.tests.factories import ProductFactory
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from apps.marketplace.services import business_entity_service
from apps.marketplace.tests.factories import (
    BrandFactory,
    BusinessEntityFactory,
    MarketplaceConnectionFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory
from core.models import UserProfile

URL = "/legal-entities/"
BRAND_URL = "/business-entities/"
RESPONSE_KEYS = {"id", "name", "brand_id", "brand_name", "is_active", "cdate", "udate"}
NAME_TAKEN = {"name": ["A business entity with this name already exists."]}
CHANNEL_NAME_TAKEN = {
    "name": ["A manual sales channel with this name already exists. Choose another name."]
}
BRAND_NAME_TAKEN = {"error": "Brand with this name already exists for this company"}
BRAND_LOCKED = {"brand_id": ["The brand cannot be changed after creation."]}


class LegalEntityApiTestCase(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.brand = BrandFactory(company=self.company, name="Acme")
        self._log_in(UserProfile.ROLE_ADMIN)

    def _log_in(self, role: str, is_staff: bool = False) -> None:
        profile = UserProfileFactory(
            company=self.company, user=UserFactory(is_staff=is_staff), role=role
        )
        self.client.force_authenticate(user=profile.user)

    def _create(self, name: str = "PT Alpha", **extra: Any) -> Response:
        data = {"name": name, "brand_id": str(self.brand.id), **extra}
        return self.client.post(URL, data, format="json")

    def _created(self, name: str = "PT Alpha") -> BusinessEntity:
        response = self._create(name)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        return BusinessEntity.objects.get(pk=response.data["id"])

    def _patch(self, entity: BusinessEntity, data: dict[str, Any]) -> Response:
        return self.client.patch(f"{URL}{entity.id}/", data, format="json")

    def _channel_names(self, entity: BusinessEntity) -> list[str]:
        channels = MarketplaceConnection.objects.filter(business_entity=entity)
        return sorted(channels.values_list("display_name", flat=True))

    def assertRefused(self, response: Response, errors: dict[str, Any]) -> None:
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, errors)


class LegalEntityReadTest(LegalEntityApiTestCase):
    def test_list_is_ordered_searchable_and_limited_to_own_company(self) -> None:
        BusinessEntityFactory(company=self.company, brand=self.brand, name="PT Zulu")
        BusinessEntityFactory(company=self.company, brand=self.brand, name="CV Alpha")
        BusinessEntityFactory(name="PT Foreign")

        response = self.client.get(URL)
        searched = self.client.get(URL, {"search": "zul"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([r["name"] for r in response.data["results"]], ["CV Alpha", "PT Zulu"])
        self.assertEqual(set(response.data["results"][0]), RESPONSE_KEYS)
        self.assertEqual(response.data["results"][0]["brand_id"], str(self.brand.id))
        self.assertEqual(response.data["results"][0]["brand_name"], "Acme")
        self.assertEqual([r["name"] for r in searched.data["results"]], ["PT Zulu"])

    def test_list_is_paged(self) -> None:
        BusinessEntityFactory.create_batch(21, company=self.company, brand=self.brand)

        response = self.client.get(URL)

        self.assertEqual(response.data["count"], 21)
        self.assertEqual(len(response.data["results"]), 20)

    def test_search_text_is_cut_at_the_name_length(self) -> None:
        BusinessEntityFactory(company=self.company, brand=self.brand, name="x" * 255)

        response = self.client.get(URL, {"search": "x" * 256})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([r["name"] for r in response.data["results"]], ["x" * 255])

    def test_non_admin_reads_one_entity(self) -> None:
        entity = BusinessEntityFactory(company=self.company, brand=self.brand)
        self._log_in("viewer")

        response = self.client.get(f"{URL}{entity.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(set(response.data), RESPONSE_KEYS)

    def test_another_companys_entity_is_not_found(self) -> None:
        foreign = BusinessEntityFactory(name="PT Foreign")

        read = self.client.get(f"{URL}{foreign.id}/")
        written = self._patch(foreign, {"name": "PT Taken Over"})

        self.assertEqual(read.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(written.status_code, status.HTTP_404_NOT_FOUND)
        foreign.refresh_from_db()
        self.assertEqual(foreign.name, "PT Foreign")

    def test_entities_cannot_be_replaced_or_deleted(self) -> None:
        entity = BusinessEntityFactory(company=self.company, brand=self.brand)

        for method in (self.client.put, self.client.delete):
            with self.subTest(method=method.__name__):
                response = method(f"{URL}{entity.id}/")
                self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)


class LegalEntityCreateTest(LegalEntityApiTestCase):
    def test_new_entity_starts_active_with_its_manual_channel(self) -> None:
        response = self._create("  PT Alpha  ", is_active=False)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(set(response.data), RESPONSE_KEYS)
        self.assertEqual(response.data["name"], "PT Alpha")
        self.assertTrue(response.data["is_active"])
        channel = MarketplaceConnection.objects.get(business_entity_id=response.data["id"])
        self.assertEqual(
            (channel.company, channel.platform, channel.display_name, channel.is_active),
            (self.company, "MANUAL", "PT Alpha", True),
        )

    def test_new_entity_can_be_chosen_on_a_product(self) -> None:
        self._log_in(UserProfile.ROLE_ADMIN, is_staff=True)
        entity = self._created()
        product = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=BusinessEntityFactory(company=self.company, brand=self.brand),
        )

        response = self.client.patch(
            f"/product/{product.id}/", {"business_entity": str(entity.id)}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        product.refresh_from_db()
        self.assertEqual(product.business_entity_id, entity.id)

    def test_blank_missing_or_too_long_name_is_refused(self) -> None:
        brand_id = str(self.brand.id)
        for data in ({"name": "   "}, {}, {"name": "x" * 256}):
            with self.subTest(data=data):
                response = self.client.post(URL, {**data, "brand_id": brand_id}, format="json")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(list(response.data), ["name"])

    def test_brand_must_be_an_active_brand_of_the_company(self) -> None:
        inactive = BrandFactory(company=self.company, is_active=False)
        foreign = BrandFactory()
        unknown = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
        for brand_id in (None, str(foreign.id), str(inactive.id), unknown, "nonsense"):
            with self.subTest(brand_id=brand_id):
                data = {"name": "PT Alpha"} | ({"brand_id": brand_id} if brand_id else {})
                response = self.client.post(URL, data, format="json")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(list(response.data), ["brand_id"])
        self.assertFalse(BusinessEntity.objects.exists())

    def test_duplicate_entity_name_is_refused(self) -> None:
        self._created()

        self.assertRefused(self._create(), NAME_TAKEN)

    def test_taken_manual_channel_name_is_refused(self) -> None:
        MarketplaceConnectionFactory(
            company=self.company, platform="MANUAL", display_name="PT Alpha"
        )

        self.assertRefused(self._create(), CHANNEL_NAME_TAKEN)

    def test_marketplace_channel_with_the_same_name_does_not_block(self) -> None:
        MarketplaceConnectionFactory(
            company=self.company, platform="SHOPEE", display_name="PT Alpha"
        )

        self._created()

    def test_name_taken_by_a_concurrent_create_is_refused(self) -> None:
        BusinessEntityFactory(company=self.company, brand=self.brand, name="PT Alpha")
        real_check = business_entity_service._check_name_free
        calls: list[str] = []

        def blind_first_check(company: Any, name: str) -> None:
            calls.append(name)
            if len(calls) > 1:
                real_check(company, name)

        with patch.object(business_entity_service, "_check_name_free", blind_first_check):
            response = self._create()

        self.assertRefused(response, NAME_TAKEN)

    def test_no_entity_is_saved_when_its_channel_fails(self) -> None:
        with patch.object(MarketplaceConnection.objects, "create", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self._create()

        self.assertFalse(BusinessEntity.objects.exists())


class LegalEntityUpdateTest(LegalEntityApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.entity = self._created()
        self.channel = MarketplaceConnection.objects.get(business_entity=self.entity)

    def test_rename_renames_the_manual_channel(self) -> None:
        response = self._patch(self.entity, {"name": "  PT Beta "})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(set(response.data), RESPONSE_KEYS)
        self.assertEqual(response.data["name"], "PT Beta")
        before = (self.entity.udate, self.channel.udate)
        self.entity.refresh_from_db()
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.display_name, "PT Beta")
        self.assertGreater(self.entity.udate, before[0])
        self.assertGreater(self.channel.udate, before[1])

    def test_rename_renames_an_inactive_manual_channel(self) -> None:
        MarketplaceConnection.objects.filter(pk=self.channel.pk).update(is_active=False)

        self._patch(self.entity, {"name": "PT Beta"})

        self.assertEqual(self._channel_names(self.entity), ["PT Beta"])

    def test_rename_leaves_a_user_renamed_channel_alone(self) -> None:
        MarketplaceConnection.objects.filter(pk=self.channel.pk).update(display_name="Walk-in")

        response = self._patch(self.entity, {"name": "PT Beta"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._channel_names(self.entity), ["Walk-in"])

    def test_unchanged_name_is_accepted(self) -> None:
        response = self._patch(self.entity, {"name": "PT Alpha"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._channel_names(self.entity), ["PT Alpha"])

    def test_rename_to_another_entitys_name_is_refused(self) -> None:
        BusinessEntityFactory(company=self.company, brand=self.brand, name="PT Beta")

        self.assertRefused(self._patch(self.entity, {"name": "PT Beta"}), NAME_TAKEN)

    def test_rename_to_a_taken_manual_channel_name_is_refused(self) -> None:
        MarketplaceConnectionFactory(
            company=self.company, platform="MANUAL", display_name="PT Beta"
        )

        self.assertRefused(self._patch(self.entity, {"name": "PT Beta"}), CHANNEL_NAME_TAKEN)

    def test_switching_off_and_on_leaves_channels_unchanged(self) -> None:
        for is_active in (False, True):
            with self.subTest(is_active=is_active):
                response = self._patch(self.entity, {"is_active": is_active})

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["is_active"], is_active)
                self.channel.refresh_from_db()
                self.assertTrue(self.channel.is_active)
                self.assertEqual(self.channel.display_name, "PT Alpha")

    def test_form_encoded_rename_keeps_the_entity_active(self) -> None:
        response = self.client.patch(
            f"{URL}{self.entity.id}/", {"name": "PT Beta"}, format="multipart"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.name, "PT Beta")
        self.assertTrue(self.entity.is_active)

    def test_brand_cannot_change(self) -> None:
        other = BrandFactory(company=self.company)
        for brand_id in (str(other.id), "nonsense"):
            with self.subTest(brand_id=brand_id):
                self.assertRefused(self._patch(self.entity, {"brand_id": brand_id}), BRAND_LOCKED)

    def test_same_brand_is_accepted_even_when_now_inactive(self) -> None:
        self.brand.is_active = False
        self.brand.save()

        response = self._patch(self.entity, {"brand_id": str(self.brand.id)})

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_old_name_is_free_again_after_rename_and_switch_off(self) -> None:
        self._patch(self.entity, {"name": "PT Beta", "is_active": False})

        self._created("PT Alpha")

    def test_failed_rename_keeps_the_channel_name(self) -> None:
        with patch.object(BusinessEntity, "save", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self._patch(self.entity, {"name": "PT Beta"})

        self.assertEqual(self._channel_names(self.entity), ["PT Alpha"])


class OrganizationWritePermissionTest(LegalEntityApiTestCase):
    def test_role_decides_over_staff_flag(self) -> None:
        entity = BusinessEntityFactory(company=self.company, brand=self.brand)
        self._log_in("viewer", is_staff=True)

        responses = [
            self._create(),
            self._patch(entity, {"name": "PT Beta"}),
            self.client.post(BRAND_URL, {"name": "New"}, format="json"),
            self.client.patch(f"{BRAND_URL}{self.brand.id}/", {"name": "New"}, format="json"),
        ]

        self.assertEqual([r.status_code for r in responses], [status.HTTP_403_FORBIDDEN] * 4)

    def test_admin_without_staff_flag_writes(self) -> None:
        entity = self._created()

        responses = [
            self._patch(entity, {"name": "PT Beta"}),
            self.client.post(BRAND_URL, {"name": "New"}, format="json"),
            self.client.patch(f"{BRAND_URL}{self.brand.id}/", {"name": "Newer"}, format="json"),
        ]

        self.assertEqual([r.status_code for r in responses], [200, 201, 200])

    def test_non_admin_reads_brands(self) -> None:
        self._log_in("viewer")

        self.assertEqual(self.client.get(BRAND_URL).status_code, status.HTTP_200_OK)

    def test_brands_cannot_be_deleted(self) -> None:
        response = self.client.delete(f"{BRAND_URL}{self.brand.id}/")

        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_creating_a_duplicate_brand_is_refused(self) -> None:
        response = self.client.post(BRAND_URL, {"name": "Acme"}, format="json")

        self.assertRefused(response, BRAND_NAME_TAKEN)

    def test_renaming_to_a_duplicate_brand_is_refused(self) -> None:
        other = BrandFactory(company=self.company)

        response = self.client.patch(f"{BRAND_URL}{other.id}/", {"name": "Acme"}, format="json")

        self.assertRefused(response, BRAND_NAME_TAKEN)
