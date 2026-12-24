from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Product
from apps.catalog.services.product_service import ProductService
from apps.catalog.tests.factories import ProductFactory
from apps.marketplace.models import (
    Brand,
    BusinessEntity,
    ProductBusinessEntity,
    ProductEntityConflict,
)
from apps.marketplace.services.product_entity_mapping_service import (
    MappingCounts,
    map_product_entities,
)
from apps.marketplace.tests.factories import (
    BrandFactory,
    BusinessEntityFactory,
    ProductBusinessEntityFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class ProductEntityMappingTest(TestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)

    def _product(self, *brands: Brand, business_entity: BusinessEntity | None = None) -> Product:
        product = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=business_entity,
        )
        for brand in brands:
            ProductBusinessEntityFactory(product=product, business_entity=brand)
        return product

    def _entity_id(self, product: Product) -> object:
        product.refresh_from_db()
        return product.business_entity_id

    def _staff_client(self) -> APIClient:
        profile = UserProfileFactory(company=self.company, user=UserFactory(is_staff=True))
        client = APIClient()
        client.force_authenticate(user=profile.user)
        return client

    def _move(self, product: Product, entity: BusinessEntity) -> None:
        ProductService().move_to_business_entity(
            product_id=str(product.id),
            business_entity_id=str(entity.id),
            company_id=str(self.company.id),
        )

    def test_single_candidate_is_assigned_and_the_link_is_kept(self) -> None:
        product = self._product(self.entity.brand)

        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(assigned=1))
        self.assertEqual(self._entity_id(product), self.entity.id)
        self.assertEqual(ProductBusinessEntity.objects.filter(product=product).count(), 1)

    def test_direct_assignment_among_candidates_is_kept(self) -> None:
        sibling = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        product = self._product(self.entity.brand, business_entity=sibling)

        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(already_assigned=1))
        self.assertEqual(self._entity_id(product), sibling.id)
        self.assertFalse(ProductEntityConflict.objects.exists())

    def test_direct_assignment_outside_candidates_is_kept_and_recorded(self) -> None:
        direct = BusinessEntityFactory(company=self.company)
        product = self._product(self.entity.brand, business_entity=direct)

        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(conflicts=1))
        self.assertEqual(self._entity_id(product), direct.id)
        conflict = ProductEntityConflict.objects.get(product=product)
        self.assertEqual(conflict.reason, ProductEntityConflict.Reason.DIRECT_MISMATCH)
        self.assertEqual(conflict.candidate_entity_ids, [str(self.entity.id)])

    def test_several_candidates_are_recorded_once_across_reruns(self) -> None:
        other = BusinessEntityFactory(company=self.company)
        product = self._product(self.entity.brand, other.brand)

        map_product_entities(self.company)
        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(conflicts=1))
        self.assertIsNone(self._entity_id(product))
        conflict = ProductEntityConflict.objects.get()
        self.assertEqual(conflict.reason, ProductEntityConflict.Reason.MULTIPLE_ENTITIES)
        self.assertEqual(
            conflict.candidate_entity_ids, sorted([str(self.entity.id), str(other.id)])
        )
        self.assertIsNone(conflict.resolved_at)

    def test_open_conflict_is_updated_then_deleted_as_links_change(self) -> None:
        direct = BusinessEntityFactory(company=self.company)
        product = self._product(self.entity.brand, business_entity=direct)
        map_product_entities(self.company)
        other = BusinessEntityFactory(company=self.company)
        ProductBusinessEntityFactory(product=product, business_entity=other.brand)

        map_product_entities(self.company)

        conflict = ProductEntityConflict.objects.get()
        self.assertEqual(
            conflict.candidate_entity_ids, sorted([str(self.entity.id), str(other.id)])
        )
        self.assertIsNone(conflict.resolved_at)

        ProductBusinessEntityFactory(product=product, business_entity=direct.brand)
        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(already_assigned=1))
        self.assertEqual(self._entity_id(product), direct.id)
        self.assertFalse(ProductEntityConflict.objects.exists())

    def test_conflict_left_with_one_candidate_is_assigned_and_deleted(self) -> None:
        other = BusinessEntityFactory(company=self.company)
        product = self._product(self.entity.brand, other.brand)
        map_product_entities(self.company)
        ProductBusinessEntity.objects.filter(product=product, business_entity=other.brand).delete()

        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(assigned=1))
        self.assertEqual(self._entity_id(product), self.entity.id)
        self.assertFalse(ProductEntityConflict.objects.exists())

    def test_admin_decision_resolves_the_conflict_and_is_not_reopened(self) -> None:
        direct = BusinessEntityFactory(company=self.company)
        product = self._product(self.entity.brand, business_entity=direct)
        map_product_entities(self.company)

        ProductEntityConflict.objects.update(resolved_at=timezone.now())  # keep current
        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(skipped_resolved=1))
        self.assertEqual(self._entity_id(product), direct.id)
        self.assertIsNotNone(ProductEntityConflict.objects.get().resolved_at)

    def test_one_brand_with_two_entities_is_a_conflict(self) -> None:
        BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        product = self._product(self.entity.brand)

        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(conflicts=1))
        self.assertIsNone(self._entity_id(product))
        self.assertEqual(
            ProductEntityConflict.objects.get().reason,
            ProductEntityConflict.Reason.MULTIPLE_ENTITIES,
        )

    def test_only_the_brand_with_an_entity_provides_the_assignment(self) -> None:
        product = self._product(self.entity.brand, BrandFactory(company=self.company))

        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(assigned=1))
        self.assertEqual(self._entity_id(product), self.entity.id)

    def test_changing_the_entity_resolves_the_conflict(self) -> None:
        direct = BusinessEntityFactory(company=self.company)
        product = self._product(self.entity.brand, business_entity=direct)
        map_product_entities(self.company)

        self._move(product, self.entity)

        self.assertIsNotNone(ProductEntityConflict.objects.get().resolved_at)

    def test_resending_the_current_entity_leaves_the_conflict_open(self) -> None:
        direct = BusinessEntityFactory(company=self.company)
        product = self._product(self.entity.brand, business_entity=direct)
        map_product_entities(self.company)

        self._move(product, direct)

        self.assertIsNone(ProductEntityConflict.objects.get().resolved_at)

    def test_removing_all_links_deletes_the_open_conflict(self) -> None:
        direct = BusinessEntityFactory(company=self.company)
        product = self._product(self.entity.brand, business_entity=direct)
        map_product_entities(self.company)
        ProductBusinessEntity.objects.filter(product=product).delete()

        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts())
        self.assertFalse(ProductEntityConflict.objects.exists())

    def test_conflict_that_returns_is_recorded_again(self) -> None:
        other = BusinessEntityFactory(company=self.company)
        product = self._product(self.entity.brand, business_entity=other)
        map_product_entities(self.company)
        link = ProductBusinessEntityFactory(product=product, business_entity=other.brand)
        map_product_entities(self.company)
        self.assertFalse(ProductEntityConflict.objects.exists())
        link.delete()

        map_product_entities(self.company)

        self.assertIsNone(ProductEntityConflict.objects.get(product=product).resolved_at)

    def test_rerun_after_assignment_changes_nothing(self) -> None:
        self._product(self.entity.brand)
        map_product_entities(self.company)

        self.assertEqual(map_product_entities(self.company), MappingCounts(already_assigned=1))

    def test_brand_without_entity_is_unmapped_and_unlinked_product_is_ignored(self) -> None:
        unmapped = self._product(BrandFactory(company=self.company))
        unlinked = self._product()

        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(unmapped=1))
        self.assertIsNone(self._entity_id(unmapped))
        self.assertIsNone(self._entity_id(unlinked))

    def test_other_companies_links_brands_and_entities_are_ignored(self) -> None:
        foreign_brand = BrandFactory()
        BusinessEntityFactory(company=foreign_brand.company, brand=foreign_brand)
        with_foreign_brand = self._product(foreign_brand)
        BusinessEntityFactory(brand=self.entity.brand)  # foreign entity on our brand
        ours = self._product(self.entity.brand)
        foreign_link = self._product()
        ProductBusinessEntityFactory(
            product=foreign_link, business_entity=self.entity.brand, company=CompanyFactory()
        )

        counts = map_product_entities(self.company)

        self.assertEqual(counts, MappingCounts(assigned=1))
        self.assertEqual(self._entity_id(ours), self.entity.id)
        self.assertIsNone(self._entity_id(with_foreign_brand))
        self.assertIsNone(self._entity_id(foreign_link))

    def test_command_prints_the_counts(self) -> None:
        self._product(self.entity.brand)
        out = StringIO()

        call_command("map_product_entities", company=str(self.company.id), stdout=out)

        self.assertIn(
            "Assigned: 1, already assigned: 0, conflicts: 0, unmapped: 0, skipped resolved: 0",
            out.getvalue(),
        )

    def test_command_rejects_an_unknown_company(self) -> None:
        for company_id in ("01ARZ3NDEKTSV4RRFFQ69G5FAV", "not-an-id"):
            with self.subTest(company_id=company_id), self.assertRaises(CommandError):
                call_command("map_product_entities", company=company_id)

    def test_legacy_attach_and_detach_leave_the_product_entity_alone(self) -> None:
        product = self._product(business_entity=self.entity)
        brand = BusinessEntityFactory(company=self.company).brand
        client = self._staff_client()

        attached = client.post(
            "/product-business-entities/",
            {"product_id": str(product.id), "business_entity_id": str(brand.id)},
            format="json",
        )

        self.assertEqual(attached.status_code, status.HTTP_201_CREATED)
        self.assertEqual(self._entity_id(product), self.entity.id)

        detached = client.delete(f"/product-business-entities/{attached.data['id']}/")

        self.assertEqual(detached.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(self._entity_id(product), self.entity.id)
