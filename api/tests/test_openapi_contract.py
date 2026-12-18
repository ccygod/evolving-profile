"""The committed OpenAPI spec (and so the generated TypeScript client) must match the API code.

The spec lags the code easily: a new query parameter or response field that is not exported leaves
the generated client without it, and its consumers fall back to hand-written ``fetch`` calls. These
tests pin the EP 7.0 surface (host attribution, lifecycle view, synthetic filter, paged mental
models, recall ``as_of`` / ``coverage``) and fail when ``evolving-client/openapi`` is stale.
Regenerate with ``npm run generate:spec`` in ``evolving-client``.
"""

import json
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import pytest_asyncio

from evolving_profile_api.api import create_app
from evolving_profile_api.api.http import create_app as create_http_app

SPEC_PATH = Path(__file__).resolve().parents[2] / "evolving-client" / "openapi" / "evolving-profile-api.json"


def _fresh_spec() -> dict:
    import importlib.util

    script = Path(__file__).resolve().parents[2] / "evolving-client" / "scripts" / "export-openapi.py"
    if not script.exists():
        pytest.skip("export-openapi.py not present in this checkout")
    spec_def = importlib.util.spec_from_file_location("export_openapi", script)
    mod = importlib.util.module_from_spec(spec_def)
    spec_def.loader.exec_module(mod)
    return mod.normalize(create_http_app(MagicMock(), initialize_memory=False).openapi())


def _params(spec: dict, path: str, method: str = "get") -> set[str]:
    return {p["name"] for p in spec["paths"][path][method].get("parameters", [])}


def _response_ref(spec: dict, path: str, method: str = "get") -> str | None:
    schema = spec["paths"][path][method]["responses"]["200"].get("content", {}).get("application/json", {}).get("schema", {})
    return schema.get("$ref")


def test_code_exports_the_ep7_surface_with_declared_response_models():
    spec = _fresh_spec()
    base = "/v1/default/banks/{bank_id}"
    assert "include_superseded" in _params(spec, f"{base}/memories/list")
    assert "include_superseded" in _params(spec, f"{base}/graph")
    assert "synthetic" in _params(spec, f"{base}/audit-logs")
    assert {"operation", "period"} <= _params(spec, f"{base}/llm-requests/by-host")
    assert _response_ref(spec, f"{base}/llm-requests/by-host") == "#/components/schemas/LLMRequestByHostResponse"
    pages = f"{base}/mental-models/{{mental_model_id}}/pages"
    assert "page" in _params(spec, pages)
    assert _response_ref(spec, pages) == "#/components/schemas/MentalModelPagesResponse"
    schemas = spec["components"]["schemas"]
    assert {"as_of", "include_superseded", "allow_query_rewrite", "time_budget_seconds"} <= set(schemas["RecallRequest"]["properties"])
    assert "coverage" in schemas["RecallResponse"]["properties"]
    assert {"toc", "page", "markdown", "page_entries"} <= set(schemas["MentalModelPagesResponse"]["properties"])


def test_committed_spec_is_not_behind_the_code():
    if not SPEC_PATH.exists():
        pytest.skip("evolving-client spec not present in this checkout")
    committed = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    fresh = json.loads(json.dumps(_fresh_spec()))
    assert committed == fresh, "evolving-client/openapi is stale: run `npm run generate:spec` and regenerate the client"


@pytest_asyncio.fixture
async def api_client(memory):
    app = create_app(memory, initialize_memory=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_mental_model_pages_endpoint_keeps_its_wire_shape(api_client, memory, request_context):
    """The response model must not add null keys: toc XOR page/markdown/page_entries, as before."""
    bank = f"openapi_pages_{uuid.uuid4().hex[:8]}"
    try:
        await memory.get_bank_profile(bank, request_context=request_context)
        mm = await memory.create_mental_model(
            bank,
            name="Pond notes",
            source_query="what about the pond",
            content="## Pond\n\n- The pond is fictional\n- It has twelve fish\n",
            mental_model_id="mm-pages",
            request_context=request_context,
        )
        base = f"/v1/default/banks/{bank}/mental-models/{mm['id']}/pages"
        toc = (await api_client.get(base)).json()
        assert {"id", "name", "total_pages", "total_chars", "entries", "toc"} <= set(toc)
        assert "page" not in toc and "markdown" not in toc and "page_entries" not in toc
        assert toc["toc"][0]["page"] == 1 and toc["entries"]["entries"] >= 1
        page = (await api_client.get(base, params={"page": 1})).json()
        assert "toc" not in page and page["page"] == 1 and page["markdown"] and "page_entries" in page
        assert (await api_client.get(base, params={"page": 99})).status_code == 404
    finally:
        await memory.delete_bank(bank, request_context=request_context)
