from types import SimpleNamespace as NS
import json

import pytest

from app.gateway.providers import AnthropicProvider, ProviderError
from app.gateway.service import BudgetExceeded, Gateway, held_usd
from app.models import ModelCall


def paid_gateway(session, *, count=2, blocks=(), text="ok", during=None):
    def create(**kwargs):
        if during:
            during(kwargs)
        return NS(stop_reason="end_turn", model=kwargs["model"],
                  content=[*blocks, NS(type="text", text=text)],
                  usage=NS(input_tokens=1000, output_tokens=100, cache_read_input_tokens=100,
                           cache_creation_input_tokens=200, server_tool_use=NS(web_search_requests=count)))
    provider = AnthropicProvider()
    provider._client = NS(messages=NS(create=create))
    return Gateway(session, providers={"anthropic": provider})


def search(gateway, pid, model="claude-sonnet-5", **opts):
    return gateway.call("research", project_id=pid, system="s", user="u", tools=["web_search"],
                        permissions={"network": True}, route={"provider": "anthropic", "model": model}, **opts)


def test_reported_count_and_cache_tokens_charged_once(client, session, project):
    pid = project["id"]
    holds = []
    response = search(paid_gateway(session, during=lambda _: holds.append(held_usd(session, project_id=pid))), pid)
    assert holds[0] >= 0.07  # five search fees plus 2000 output tokens
    assert response.web_searches == 2
    assert response.cost_usd == pytest.approx(0.02352)
    assert held_usd(session, project_id=pid) == 0
    call = client.get(f"/projects/{pid}/model_calls").json()[0]
    usage = client.get(f"/projects/{pid}/usage").json()
    for row in (usage, call):
        assert row["web_search_cost_usd"] == 0.02
        assert row["cost_usd"] == 0.02352
        assert row["web_searches"] == 2


def test_failed_search_is_not_billable(session, project):
    blocks = [NS(type="server_tool_use", name="web_search"),
              NS(type="web_search_tool_result", content=NS(type="web_search_tool_result_error", error_code="unavailable"))]
    result = search(paid_gateway(session, count=0, blocks=blocks), project["id"])
    assert result.web_searches == 0
    assert result.cost_usd == 0.00352


def test_search_budget_refused_before_contact(client, session, project):
    pid = project["id"]
    client.put(f"/settings/project/{pid}", json={"budget": {"project_usd": 0.06}})
    with pytest.raises(BudgetExceeded):
        search(paid_gateway(session, during=lambda _: pytest.fail("over budget")), pid)
    assert held_usd(session, project_id=pid) == 0


def test_unknown_paid_search_price_refused(session, project):
    with pytest.raises(ProviderError, match="price"):
        search(paid_gateway(session), project["id"], model="unknown")


def test_bad_json_does_not_erase_billable_usage(session, project):
    with pytest.raises(ProviderError):
        search(paid_gateway(session, text="bad JSON"), project["id"], json_schema={"type": "object"})
    call = session.query(ModelCall).one()
    assert not call.ok and call.cost_usd == 0.02352 and call.web_searches == 2


def test_anthropic_sdk_decodes_mixed_results_and_fractional_cache_charge(session, project):
    sdk = pytest.importorskip("anthropic")
    import httpx
    if not issubclass(sdk.DefaultHttpxClient, httpx.Client):
        import httpx2 as httpx

    def handler(request):
        assert json.loads(request.content)["tools"][0]["max_uses"] == 5
        blocks = []
        for i, content in enumerate((
            [{"type": "web_search_result", "title": "Python", "url": "https://www.python.org/",
              "encrypted_content": "opaque", "page_age": None}],
            {"type": "web_search_tool_result_error", "error_code": "unavailable"},
        )):
            key = f"srvtoolu_{i}"
            blocks.extend([{"type": "server_tool_use", "id": key, "name": "web_search", "input": {"query": "Python"}},
                           {"type": "web_search_tool_result", "tool_use_id": key, "content": content}])
        return httpx.Response(200, json={
            "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-sonnet-5",
            "stop_reason": "end_turn", "stop_sequence": None, "content": blocks + [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 1,
                      "cache_creation_input_tokens": 0, "server_tool_use": {"web_search_requests": 2}},
        })

    provider = AnthropicProvider()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider._client = sdk.Anthropic(api_key="test-only", http_client=client, max_retries=0)
        result = search(Gateway(session, providers={"anthropic": provider}), project["id"])
    assert result.sources == [{"url": "https://www.python.org/", "title": "Python"}]
    assert result.web_searches == 1
    assert result.cost_usd == 0.0104002


@pytest.mark.parametrize("db_engine", ["file"], indirect=True)
def test_simultaneous_web_calls_share_project_reservation(client, project, session_factory):
    pid = project["id"]
    client.put(f"/settings/project/{pid}", json={"budget": {"project_usd": 0.20}})

    def concurrent(_):
        with session_factory() as other, pytest.raises(BudgetExceeded):
            search(paid_gateway(other), pid)

    with session_factory() as db:
        search(paid_gateway(db, during=concurrent), pid)
        assert held_usd(db, project_id=pid) == 0
        search(paid_gateway(db), pid)
        assert db.query(ModelCall).count() == 2
