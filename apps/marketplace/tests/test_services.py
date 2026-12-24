from django.test import TestCase
from rest_framework.exceptions import NotFound

from apps.marketplace.selectors import get_company_channel
from apps.marketplace.tests.factories import BrandFactory, MarketplaceConnectionFactory
from core.factories import CompanyFactory


class TestBrand(TestCase):
    def test_brand_displays_as_its_name(self):
        self.assertEqual(str(BrandFactory(name="Acme")), "Acme")


class TestGetCompanyChannel(TestCase):
    def test_returns_own_channel_and_hides_another_companys(self):
        company = CompanyFactory()
        own = MarketplaceConnectionFactory(company=company)
        foreign = MarketplaceConnectionFactory(company=CompanyFactory())

        self.assertEqual(get_company_channel(company, str(own.id)), own)
        with self.assertRaises(NotFound):
            get_company_channel(company, str(foreign.id))
