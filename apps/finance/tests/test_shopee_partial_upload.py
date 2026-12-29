from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.response import Response
from rest_framework.test import APIClient

from apps.catalog.models import Product
from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.finance.models import (
    AccountsReceivable,
    HeldShopeeOrder,
    IntercompanyFifoPosting,
    PeriodClose,
    ShopeeIncomeEntry,
)
from apps.finance.tests.factories import CashAccountFactory, PeriodCloseFactory
from apps.finance.tests.shopee_order_workbook import (
    HEADERS,
    orders_workbook,
    post_orders,
)
from apps.inventory.tests.factories import (
    ProductCogsFactory,
    ProductVariantWarehouseFactory,
    create_mirrored_stock,
)
from apps.marketplace.models import MarketplaceConnection
from apps.marketplace.tests.factories import MarketplaceConnectionFactory
from apps.sales.models import SalesOrder, SalesReturn
from core.factories import UserProfileFactory, WarehouseFactory
from core.utils import generate_ulid

RETURN_HEADERS = [*HEADERS, "Status Pembatalan/ Pengembalian", "Returned quantity"]


class Shop:
    def __init__(self) -> None:
        admin = UserProfileFactory(role="admin")
        self.company = admin.company
        self.warehouse = WarehouseFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(
            company=self.company, default_warehouse=self.warehouse
        )
        product = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=self.channel.business_entity,
        )
        self.variant = ProductVariantFactory(
            product=product, company=self.company, total_available_qty=10
        )
        self.empty_variant = ProductVariantFactory(
            product=product, company=self.company, total_available_qty=0
        )
        self.stock = ProductVariantWarehouseFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.variant,
            physical_qty=10,
        )
        ProductVariantWarehouseFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.empty_variant,
            physical_qty=0,
        )
        self.layer = ProductCogsFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.variant,
            original_qty=10,
            remaining_qty=10,
            cogs_amount=50000,
        )
        PeriodCloseFactory(
            company=self.company, business_entity=self.channel.business_entity, period="2025-12"
        )
        self.client = APIClient()
        self.client.force_authenticate(user=admin.user)

    def row(self, number: Any, **values: Any) -> list[Any]:
        cells: dict[str, Any] = {
            "No. Pesanan": number,
            "Status Pesanan": "Perlu Dikirim",
            "Waktu Pesanan Dibuat": "2026-04-02 10:00",
            "Waktu Pembayaran Dilakukan": "2026-04-02 11:00",
            "Waktu Pesanan Selesai": "",
            "SKU Induk": "",
            "Nomor Referensi SKU": self.variant.sku_variant_code,
            "Jumlah": "1",
            "Subtotal Pesanan": "100",
            "Harga Setelah Diskon": "100",
            "Status Pembatalan/ Pengembalian": "",
            "Returned quantity": "0",
        }
        names = {
            "status": "Status Pesanan",
            "ordered": "Waktu Pesanan Dibuat",
            "paid": "Waktu Pembayaran Dilakukan",
            "parent_sku": "SKU Induk",
            "sku": "Nomor Referensi SKU",
            "quantity": "Jumlah",
            "subtotal": "Subtotal Pesanan",
            "price": "Harga Setelah Diskon",
            "return_status": "Status Pembatalan/ Pengembalian",
            "returned": "Returned quantity",
        }
        cells.update({names[key]: value for key, value in values.items()})
        return [cells[name] for name in RETURN_HEADERS]

    def upload(self, *rows: list[Any], headers: list[str] = RETURN_HEADERS) -> Response:
        return post_orders(self.client, str(self.channel.id), orders_workbook(headers, *rows))

    def fix(self, sku: str) -> Response:
        return self.client.post(
            "/finance/held-orders/fix/",
            {"sku": sku, "product": str(self.variant.pk)},
            format="json",
        )

    def quantities(self) -> tuple[int, int]:
        self.stock.refresh_from_db()
        self.layer.refresh_from_db()
        return self.stock.physical_qty, self.layer.remaining_qty


@pytest.fixture
def shop(db: None) -> Shop:
    return Shop()


def _numbers() -> list[str]:
    return sorted(SalesOrder.objects.values_list("marketplace_order_number", flat=True))


RETURNED = {"return_status": "Permintaan Disetujui"}
HUGE = "6.000.000.000.000.000"


@pytest.mark.parametrize(
    ("bad_rows", "reason"),
    [
        pytest.param([{"quantity": "100", "subtotal": "10000"}], "Insufficient stock", id="stock"),
        pytest.param([{}, {"sku": "EMPTY"}], "Insufficient stock", id="one-bad-product"),
        pytest.param(
            [{"ordered": "2026-03-02 10:00", "paid": "2026-03-02 11:00"}],
            "The month is closed.",
            id="closed-month",
        ),
        pytest.param([{"price": "abc"}], "Invalid order amount.", id="unreadable-amount"),
        pytest.param(
            [{"subtotal": HUGE, "price": HUGE}, {"subtotal": HUGE, "price": HUGE}],
            "Order total exceeds the allowed amount.",
            id="too-large-amount",
        ),
        pytest.param([{"paid": "yesterday"}], "Invalid order date.", id="unreadable-date"),
        pytest.param([{"sku": 123}], "Invalid SKU or quantity.", id="unreadable-sku"),
        pytest.param(
            [{"sku": "  ", "parent_sku": "PARENT"}], "Invalid SKU or quantity.", id="blank-sku"
        ),
        pytest.param([{"quantity": "1.5"}], "Invalid SKU or quantity.", id="unreadable-quantity"),
        pytest.param(
            [{**RETURNED, "returned": "x"}], "Invalid returned quantity.", id="unreadable-return"
        ),
        pytest.param([{"status": "Misterius"}], "Unsupported order status.", id="order-status"),
        pytest.param(
            [{"return_status": "Misterius"}], "Unsupported return status.", id="return-status"
        ),
        pytest.param(
            [{}, {"ordered": "2026-04-02 10:30"}], "Inconsistent order rows.", id="rows-disagree"
        ),
        pytest.param(
            [{}, {"price": "90", "subtotal": "90"}], "Duplicate SKU prices differ.", id="prices"
        ),
        pytest.param([{"subtotal": "99"}], "Order subtotal does not match", id="total"),
        pytest.param(
            [{**RETURNED, "returned": "5"}],
            "Returned quantity exceeds sold quantity.",
            id="returned-above-sold",
        ),
    ],
)
def test_a_problem_in_one_order_skips_only_that_order(
    shop: Shop, bad_rows: list[dict[str, Any]], reason: str
) -> None:
    PeriodCloseFactory(
        company=shop.company,
        business_entity=shop.channel.business_entity,
        period="2026-03",
        is_opening=False,
    )
    codes = {"EMPTY": shop.empty_variant.sku_variant_code, "PARENT": shop.variant.sku_variant_code}
    rows = [
        shop.row(
            "BAD",
            **{
                key: codes.get(value, value) if key in ("sku", "parent_sku") else value
                for key, value in values.items()
            },
        )
        for values in bad_rows
    ]

    response = shop.upload(*rows, shop.row("GOOD"))

    assert response.status_code == 200, response.data
    assert response.data["status"] == "PARTIAL"
    assert (response.data["created"], response.data["updated"], response.data["held"]) == (1, 0, 0)
    [skipped] = response.data["skipped"]
    assert skipped["order_number"] == "BAD"
    assert reason in skipped["reason"]
    assert "ErrorDetail" not in skipped["reason"]
    assert _numbers() == ["GOOD"]
    assert shop.quantities() == (9, 9)
    assert AccountsReceivable.objects.get().expected_amount == Decimal("100")
    assert not SalesReturn.objects.exists()
    assert not HeldShopeeOrder.objects.exists()


def test_an_order_on_a_stopped_mirror_is_skipped(shop: Shop) -> None:
    stock, mirror = create_mirrored_stock(
        shop.company, shop.warehouse, shop.channel.business_entity
    )
    Product.objects.filter(pk=mirror.pk).update(is_active=False)

    response = shop.upload(shop.row("BAD", sku="SHIRT-S"), shop.row("GOOD"))

    assert response.status_code == 200, response.data
    [skipped] = response.data["skipped"]
    assert skipped["order_number"] == "BAD"
    assert "stopped" in skipped["reason"]
    assert _numbers() == ["GOOD"]
    stock.refresh_from_db()
    assert stock.physical_qty == 5


@pytest.mark.parametrize(
    ("has_stock_row", "reason"),
    [
        pytest.param(False, "No stock record found for variant", id="no-stock-row"),
        pytest.param(True, "Insufficient COGS layers for variant", id="no-cost-layers"),
    ],
)
def test_a_skip_reason_names_the_product_by_sku_not_by_id(
    shop: Shop, has_stock_row: bool, reason: str
) -> None:
    variant = ProductVariantFactory(
        product=shop.variant.product, company=shop.company, total_available_qty=5
    )
    if has_stock_row:
        ProductVariantWarehouseFactory(
            company=shop.company,
            warehouse=shop.warehouse,
            product_variant=variant,
            physical_qty=5,
        )

    response = shop.upload(shop.row("BAD", sku=variant.sku_variant_code))

    [skipped] = response.data["skipped"]
    assert f"{reason} {variant.sku_variant_code}" in skipped["reason"]
    assert str(variant.pk) not in skipped["reason"]
    assert str(shop.warehouse.pk) not in skipped["reason"]


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        pytest.param({}, {"quantity": "2", "subtotal": "200"}, "differs", id="differs"),
        pytest.param(
            {"status": "Selesai"},
            {"status": "Batal"},
            "requires refund handling",
            id="refund-handling",
        ),
        pytest.param(
            {"status": "Belum Bayar", "paid": "-"},
            {**RETURNED, "returned": "5"},
            "exceeds sold quantity",
            id="confirm-works-return-refused",
        ),
    ],
)
def test_a_refused_update_leaves_the_recorded_order_as_it_was(
    shop: Shop, first: dict[str, Any], second: dict[str, Any], reason: str
) -> None:
    assert shop.upload(shop.row("OLD", **first)).data["skipped"] == []
    order = SalesOrder.objects.values().get()
    receivables = list(AccountsReceivable.objects.values())
    quantities = shop.quantities()

    response = shop.upload(shop.row("OLD", **second), shop.row("GOOD"))

    assert response.status_code == 200, response.data
    assert (response.data["created"], response.data["updated"]) == (1, 0)
    [skipped] = response.data["skipped"]
    assert skipped["order_number"] == "OLD"
    assert reason in skipped["reason"]
    assert SalesOrder.objects.values().get(marketplace_order_number="OLD") == order
    old_receivables = AccountsReceivable.objects.exclude(
        sales_order__marketplace_order_number="GOOD"
    )
    assert list(old_receivables.values()) == receivables
    assert shop.quantities() == (quantities[0] - 1, quantities[1] - 1)
    assert not SalesReturn.objects.exists()


def test_a_skipped_order_leaves_the_debt_between_entities_unchanged(shop: Shop) -> None:
    create_mirrored_stock(shop.company, shop.warehouse, shop.channel.business_entity)
    assert shop.upload(shop.row("GOOD", sku="SHIRT-S")).data["skipped"] == []
    debt = list(IntercompanyFifoPosting.objects.order_by("pk").values())
    assert debt

    # The return is refused after the order is confirmed, so its debt was already posted.
    response = shop.upload(shop.row("BAD", sku="SHIRT-S", **RETURNED, returned="5"))

    [skipped] = response.data["skipped"]
    assert "exceeds sold quantity" in skipped["reason"]
    assert list(IntercompanyFifoPosting.objects.order_by("pk").values()) == debt


def test_a_file_above_the_size_limit_is_refused(shop: Shop) -> None:
    with patch("core.parsers.shopee_order_export.MAX_UPLOAD_BYTES", 1):
        response = shop.upload(shop.row("GOOD"))

    assert response.status_code == 400, response.data
    assert "exceeds 25 MB" in str(response.data["file"])
    assert not SalesOrder.objects.exists()


def test_a_file_with_headers_but_no_orders_is_refused(shop: Shop) -> None:
    response = shop.upload()

    assert response.status_code == 400, response.data
    assert "no orders" in str(response.data["file"])
    assert not SalesOrder.objects.exists()


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"is_active": False}, id="inactive"),
        pytest.param({"platform": "TIKTOK"}, id="not-shopee"),
    ],
)
def test_an_unusable_channel_refuses_the_file(shop: Shop, changes: dict[str, Any]) -> None:
    MarketplaceConnection.objects.filter(pk=shop.channel.pk).update(**changes)

    response = shop.upload(shop.row("GOOD"))

    assert response.status_code == 400, response.data
    assert "active Shopee channel" in str(response.data["channel"])
    assert not SalesOrder.objects.exists()


def test_an_unknown_channel_refuses_the_file(shop: Shop) -> None:
    content = orders_workbook(RETURN_HEADERS, shop.row("GOOD"))

    response = post_orders(shop.client, generate_ulid(), content)

    assert response.status_code == 404, response.data
    assert not SalesOrder.objects.exists()


def test_a_file_with_every_order_skipped_lists_them_in_file_order(shop: Shop) -> None:
    response = shop.upload(shop.row("SYN-2", quantity="0"), shop.row("SYN-1", price="abc"))

    assert response.status_code == 200, response.data
    assert response.data["status"] == "PARTIAL"
    assert (response.data["created"], response.data["updated"], response.data["held"]) == (0, 0, 0)
    assert [entry["order_number"] for entry in response.data["skipped"]] == ["SYN-2", "SYN-1"]
    assert not SalesOrder.objects.exists()


def test_a_file_with_only_held_orders_is_partial(shop: Shop) -> None:
    response = shop.upload(shop.row("HELD", sku="UNKNOWN"))

    assert response.data["status"] == "PARTIAL"
    assert response.data["held"] == 1
    assert response.data["skipped"] == []


def test_uploading_again_after_the_fix_imports_the_skipped_order_once(shop: Shop) -> None:
    close = PeriodCloseFactory(
        company=shop.company,
        business_entity=shop.channel.business_entity,
        period="2026-03",
        is_opening=False,
    )
    rows = (
        shop.row("LATE", ordered="2026-03-02 10:00", paid="2026-03-02 11:00"),
        shop.row("GOOD"),
    )
    assert shop.upload(*rows).data["status"] == "PARTIAL"
    PeriodClose.objects.filter(pk=close.pk).delete()

    response = shop.upload(*rows)

    assert response.data["status"] == "COMPLETE"
    assert (response.data["created"], response.data["updated"]) == (1, 0)
    assert response.data["skipped"] == []
    assert _numbers() == ["GOOD", "LATE"]
    assert shop.quantities() == (8, 8)
    assert AccountsReceivable.objects.count() == 2


def test_a_skipped_order_keeps_its_earlier_hold(shop: Shop) -> None:
    shop.upload(shop.row("HELD", sku="UNKNOWN"))
    hold = HeldShopeeOrder.objects.values().get()

    response = shop.upload(shop.row("HELD", quantity="1.5"))

    assert response.data["skipped"][0]["order_number"] == "HELD"
    assert HeldShopeeOrder.objects.values().get() == hold


@pytest.mark.parametrize("number", [None, "  "])
def test_a_row_without_an_order_number_refuses_the_file(shop: Shop, number: str | None) -> None:
    response = shop.upload(shop.row("GOOD"), shop.row(number))

    assert response.status_code == 400, response.data
    assert not SalesOrder.objects.exists()


def test_a_missing_column_refuses_the_file(shop: Shop) -> None:
    response = shop.upload(shop.row("GOOD"), headers=RETURN_HEADERS[1:])

    assert response.status_code == 400, response.data
    assert not SalesOrder.objects.exists()


def test_missing_openings_refuse_the_file_even_when_every_order_is_bad(shop: Shop) -> None:
    PeriodClose.objects.filter(business_entity=shop.channel.business_entity).delete()

    response = shop.upload(shop.row("BAD", status="Misterius"))

    assert response.status_code == 409, response.data
    assert response.data["code"] == "openings_required"
    assert not SalesOrder.objects.exists()


def test_fixing_held_orders_records_what_it_can_and_keeps_the_rest_held(shop: Shop) -> None:
    shop.upload(
        shop.row("BIG", sku="UNKNOWN", quantity="100", subtotal="10000"),
        shop.row("SMALL", sku="UNKNOWN"),
    )
    hold = HeldShopeeOrder.objects.values().get(marketplace_order_number="BIG")

    response = shop.fix("UNKNOWN")

    assert response.status_code == 200, response.data
    assert response.data["created"] == 1
    assert "status" not in response.data
    [skipped] = response.data["skipped"]
    assert skipped["order_number"] == "BIG"
    assert "Insufficient stock" in skipped["reason"]
    assert _numbers() == ["SMALL"]
    assert shop.quantities() == (9, 9)
    assert HeldShopeeOrder.objects.values().get() == hold


def test_fixing_with_no_held_order_returns_an_empty_skipped_list(shop: Shop) -> None:
    response = shop.fix("UNKNOWN")

    assert response.data == {"created": 0, "skipped": []}


def test_only_an_imported_orders_held_income_is_retried(
    shop: Shop, django_capture_on_commit_callbacks: Any
) -> None:
    shop.channel.cash_account = CashAccountFactory(
        company=shop.company, business_entity=shop.channel.business_entity
    )
    shop.channel.save(update_fields=["cash_account"])
    content = orders_workbook(
        ["No. Pesanan", "Tanggal Dana Dilepaskan", "Harga Produk", "Total Penghasilan"],
        ["OLD", "2026-04-03", 100, 100],
        ["NEW", "2026-04-03", 100, 100],
        title="Penghasilan",
    )
    income = shop.client.post(
        "/finance/uploads/shopee/penghasilan/",
        {
            "channel": str(shop.channel.id),
            "file": SimpleUploadedFile("income.xlsx", content),
        },
        format="multipart",
    )
    assert income.data["held"] == 2, income.data
    # Outside the capture, so OLD is recorded while its income is still held.
    assert shop.upload(shop.row("OLD")).data["skipped"] == []

    with django_capture_on_commit_callbacks(execute=True):
        response = shop.upload(shop.row("OLD", quantity="2", subtotal="200"), shop.row("NEW"))

    assert [entry["order_number"] for entry in response.data["skipped"]] == ["OLD"]
    assert ShopeeIncomeEntry.objects.get(order_number="NEW").applied
    old = ShopeeIncomeEntry.objects.get(order_number="OLD")
    assert not old.applied
    assert old.hold_details[0]["type"] == "unknown_order"
