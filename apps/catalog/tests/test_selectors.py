from django.test import TestCase

from apps.catalog.models import ProductVariant
from apps.catalog.selectors import products_by_sku, variants_by_sku
from apps.catalog.tests.test_sku_lookups import TwoEntityTestMixin


class VariantsBySkuTest(TwoEntityTestMixin, TestCase):
    def test_a_code_in_two_entities_is_ambiguous_company_wide(self) -> None:
        self.assertEqual(variants_by_sku(self.company.pk, ["VAR-1"]), ({}, {"VAR-1"}))

    def test_the_entity_filter_returns_only_that_entitys_variant(self) -> None:
        result = variants_by_sku(self.company.pk, ["VAR-1"], business_entity_id=self.entity.pk)

        self.assertEqual(result, ({"VAR-1": self.ours}, set()))

    def test_the_preferred_entity_wins(self) -> None:
        result = variants_by_sku(
            self.company.pk, ["VAR-1"], preferred_entity_id=self.other_entity.pk
        )

        self.assertEqual(result, ({"VAR-1": self.theirs}, set()))

    def test_the_preferred_entity_does_not_limit_the_search(self) -> None:
        only = self._variant(self.other_entity, code="VAR-2", sku="SEG-002")

        result = variants_by_sku(self.company.pk, ["VAR-2"], preferred_entity_id=self.entity.pk)

        self.assertEqual(result, ({"VAR-2": only}, set()))

    def test_another_companys_code_is_not_returned(self) -> None:
        ProductVariant.objects.filter(pk=self.foreign.pk).update(sku_variant_code="FOREIGN")

        self.assertEqual(variants_by_sku(self.company.pk, ["FOREIGN"]), ({}, set()))

    def test_an_inactive_twin_counts_towards_ambiguity(self) -> None:
        ProductVariant.objects.filter(pk=self.theirs.pk).update(is_active=False)

        result = variants_by_sku(self.company.pk, ["VAR-1"], active_only=True)

        self.assertEqual(result, ({}, {"VAR-1"}))

    def test_a_single_inactive_match_is_left_out_only_when_active_only(self) -> None:
        ProductVariant.objects.filter(pk=self.ours.pk).update(is_active=False)

        active = variants_by_sku(
            self.company.pk, ["VAR-1"], business_entity_id=self.entity.pk, active_only=True
        )
        every = variants_by_sku(self.company.pk, ["VAR-1"], business_entity_id=self.entity.pk)

        self.assertEqual(active, ({}, set()))
        self.assertEqual(every, ({"VAR-1": self.ours}, set()))


class ProductsBySkuTest(TwoEntityTestMixin, TestCase):
    def test_a_code_in_two_entities_is_ambiguous_unless_one_is_preferred(self) -> None:
        self.assertEqual(products_by_sku(self.company.pk, ["SEG-001"]), ({}, {"SEG-001"}))
        self.assertEqual(
            products_by_sku(self.company.pk, ["SEG-001"], preferred_entity_id=self.entity.pk),
            ({"SEG-001": self.ours.product}, set()),
        )
