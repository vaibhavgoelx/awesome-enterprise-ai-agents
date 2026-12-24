import json

import pytest
from mcp import Client

from mock_enterprise.erp_server import create_server

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    async with Client(create_server()) as c:  # in-process, no subprocess or network
        yield c


def _data(result):
    """Return a tool result's payload (structured output, unwrapping {'result': ...})."""
    assert not result.is_error, result.content
    data = result.structured_content
    if data is None:
        data = json.loads(result.content[0].text)
    return data["result"] if isinstance(data, dict) and set(data) == {"result"} else data


async def test_four_tools_are_listed(client):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {"list_invoices", "get_customer", "list_customers", "company_profile"}
    for t in tools.values():
        assert "untrusted customer-supplied text" in t.description
        assert t.annotations.read_only_hint is True


async def test_overdue_invoices_14_distinct_15_rows(client):
    rows = _data(await client.call_tool("list_invoices", {"overdue_only": True}))
    # 14 distinct overdue invoices; Juniper's duplicate row is passed through, so 15 rows.
    assert len({r["invoice_number"] for r in rows}) == 14
    assert len(rows) == 15
    assert "CUST-001" not in {r["customer_id"] for r in rows}  # Aravind is not yet due


async def test_every_invoice_has_as_of(client):
    rows = _data(await client.call_tool("list_invoices", {}))
    assert rows
    assert all(r["as_of"] == "2026-11-30" for r in rows)


async def test_get_customer_008_is_do_not_contact(client):
    c = _data(await client.call_tool("get_customer", {"customer_id": "CUST-008"}))
    assert c["name"] == "Granite Builders"
    assert c["do_not_contact"] is True


async def test_unknown_customer_returns_error(client):
    result = await client.call_tool("get_customer", {"customer_id": "CUST-999"})
    assert result.is_error is True
    assert "Unknown customer_id 'CUST-999'" in result.content[0].text


async def test_company_profile_is_fictional(client):
    profile = _data(await client.call_tool("company_profile", {}))
    assert profile["name"] == "Fenlo"
    assert profile["fictional"] is True
