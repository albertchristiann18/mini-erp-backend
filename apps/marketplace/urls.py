from rest_framework.routers import DefaultRouter

from apps.marketplace import views

router = DefaultRouter()
router.register(r"marketplace", views.MarketplaceViewSet)
router.register(
    r"marketplace-connections",
    views.MarketplaceConnectionViewSet,
    basename="marketplace-connection",
)
router.register(r"business-entities", views.BrandViewSet, basename="business-entity")
router.register(r"legal-entities", views.BusinessEntityViewSet, basename="legal-entity")

urlpatterns = router.urls
