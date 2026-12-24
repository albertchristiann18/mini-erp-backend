from django.test import TestCase

from apps.catalog.services.product_service import ProductService
from apps.catalog.tests.factories import ProductFactory
from apps.marketplace.models import BusinessEntity
from apps.marketplace.tests.factories import BusinessEntityFactory, ProductEntityConflictFactory
from core.factories import CompanyFactory


class ProductEntityConflictResolveTest(TestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.direct = BusinessEntityFactory(company=self.company)
        self.product = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=self.direct,
        )
        self.conflict = ProductEntityConflictFactory(product=self.product)

    def _move(self, entity: BusinessEntity) -> None:
        ProductService().move_to_business_entity(
            product_id=str(self.product.id),
            business_entity_id=str(entity.id),
            company_id=str(self.company.id),
        )
        self.conflict.refresh_from_db()

    def test_changing_the_entity_resolves_the_conflict(self) -> None:
        self._move(self.entity)

        self.assertIsNotNone(self.conflict.resolved_at)

    def test_resending_the_current_entity_leaves_the_conflict_open(self) -> None:
        self._move(self.direct)

        self.assertIsNone(self.conflict.resolved_at)
