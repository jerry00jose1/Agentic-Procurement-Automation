import httpx
import pytest
import respx

from procurement_agent.config import Settings
from procurement_agent.erp.client import PAGE_SIZE, ErpNextReadClient
from procurement_agent.erp.records import LazyErpRecords


def _settings(**overrides: object) -> Settings:
    return Settings(
        _env_file=None,
        erpnext_base_url="http://erpnext.test",
        erpnext_site="frontend",
        erpnext_admin_user="Administrator",
        erpnext_admin_password="admin",
        **overrides,  # type: ignore[arg-type]
    )


def test_read_client_paginates_and_retries_5xx() -> None:
    page_1 = [{"name": f"PO-{i}", "supplier": "Supplier X"} for i in range(PAGE_SIZE)]
    page_2 = [{"name": "PO-LAST", "supplier": "Supplier Y"}]
    with respx.mock(base_url="http://erpnext.test") as router:
        login = router.post("/api/method/login").mock(
            return_value=httpx.Response(200, headers={"set-cookie": "sid=test-sid; Path=/"})
        )
        get_list = router.get("/api/method/frappe.client.get_list").mock(
            side_effect=[
                httpx.Response(503, json={"message": "temporarily unavailable"}),
                httpx.Response(200, json={"message": page_1}),
                httpx.Response(200, json={"message": page_2}),
            ]
        )
        with ErpNextReadClient(_settings()) as client:
            rows = client.list_all("Purchase Order", ["name", "supplier"])

    assert login.call_count == 1
    assert get_list.call_count == 3
    assert len(rows) == PAGE_SIZE + 1
    assert rows[-1]["name"] == "PO-LAST"


def test_read_client_uses_api_token_without_login() -> None:
    settings = _settings(erpnext_api_key="key-1", erpnext_api_secret="sec-1")
    with respx.mock(base_url="http://erpnext.test") as router:
        get_list = router.get("/api/method/frappe.client.get_list").mock(
            return_value=httpx.Response(200, json={"message": [{"name": "PO-1", "supplier": "S"}]})
        )
        with ErpNextReadClient(settings) as client:
            rows = client.list_all("Purchase Order", ["name", "supplier"])

    assert get_list.calls.last.request.headers["Authorization"] == "token key-1:sec-1"
    assert len(rows) == 1


def test_read_client_raises_when_child_table_omits_fields() -> None:
    settings = _settings(erpnext_api_key="key-1", erpnext_api_secret="sec-1")
    with respx.mock(base_url="http://erpnext.test") as router:
        router.get("/api/method/frappe.client.get_list").mock(
            return_value=httpx.Response(200, json={"message": [{"name": "LINE-1"}]})
        )
        with (
            ErpNextReadClient(settings) as client,
            pytest.raises(RuntimeError, match="returned only names"),
        ):
            client.list_all("Purchase Order Item", ["name", "item_code"])


def test_lazy_erp_records_fetches_on_demand_and_caches() -> None:
    settings = _settings(erpnext_api_key="key-1", erpnext_api_secret="sec-1")
    with respx.mock(base_url="http://erpnext.test") as router:
        get_list = router.get("/api/method/frappe.client.get_list").mock(
            return_value=httpx.Response(200, json={"message": []})
        )
        with LazyErpRecords(settings) as records:
            assert get_list.call_count == 0
            records.orders_and_items()
            records.orders_and_items()
            assert get_list.call_count == 2
            records.invoices_and_items()
            assert get_list.call_count == 4
