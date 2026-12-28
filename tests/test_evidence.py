import json
from types import SimpleNamespace as NS

import pytest

from app import sources
from app.gateway.providers import AnthropicProvider, ModelRequest, WebSearchConfig
from tests.test_runtime import work
from tests.test_runtime_web import SEARCH, SearchProvider, begin
from tests.test_task_run import use_fake_role
from tests.test_web_search import BASE_RESULT, _start_researcher_task

URL = "https://www.census.gov/reports/2025?a=2"
CLAIM = "The sample included 42 companies."
SOURCE = {"url": URL, "title": "Survey", "excerpt": CLAIM, "page_age": "2025-02-03"}


def answer(basis=URL, claim=CLAIM):
    return {**BASE_RESULT, "findings": [{"type": "FACT", "claim": claim, "basis": basis}]}


def test_provider_extracts_only_native_citations():
    message = NS(stop_reason="end_turn", model="m", usage=NS(input_tokens=2, output_tokens=3,
                 cache_creation_input_tokens=0, cache_read_input_tokens=0, server_tool_use=NS(web_search_requests=1)),
                 content=[NS(type="web_search_tool_result", content=[NS(url=URL, title="Survey", page_age="2025-02-03")]),
                          NS(type="text", text=json.dumps(answer()), citations=[
                              NS(type="web_search_result_location", url=URL, title="Survey", cited_text=CLAIM),
                              NS(type="other", url=URL, cited_text="Ignore me")])])
    provider = AnthropicProvider()
    provider._client = NS(messages=NS(create=lambda **_: message))
    response = provider.complete(ModelRequest("m", "s", "u", 200, web_search=WebSearchConfig(1)))
    assert response.sources == [SOURCE]


@pytest.mark.parametrize("url", ["https://person@census.gov/x", "https://census.gov:bad/x",
                                 "https://localhost/x", "https://127.0.0.1/x", "https://bad..gov/x",
                                 "https://census.gov\\foo/x", "https://census.gov/%XX"])
def test_invalid_links_are_never_clickable(url):
    report = sources.review(CLAIM, url, [{**SOURCE, "url": url}])
    assert report["status"] == "invalid_url" and not report["links"]


@pytest.mark.parametrize("basis,observed,reason", [
    (URL, [], "not_observed"),
    (URL, [{**SOURCE, "url": URL + "0"}], "not_observed"),
    (URL, [{"url": URL, "title": CLAIM}], "no_excerpt"),
    (URL, [{**SOURCE, "excerpt": "The sample included 420 companies."}], "conflict"),
    (URL, [{**SOURCE, "excerpt": "It is false that " + CLAIM}], "mismatch"),
    (URL + "#table " + URL, [SOURCE], "supported"),
    (URL, [SOURCE, {**SOURCE, "excerpt": "The sample included 41 companies."}], "conflict"),
])
def test_review_preserves_path_query_and_claim_meaning(basis, observed, reason):
    report = sources.review(CLAIM, basis, observed)
    assert report["status"] == reason
    assert len(report["links"]) == 1


def test_direct_output_only_accepts_provider_evidence(client, session_factory, project):
    pid, tid = _start_researcher_task(client, session_factory, project)
    data = answer()
    data["evidence"] = {"reviews": [{"status": "supported"}]}
    data["findings"].append({"claim": "Another claim", "basis": URL, "type": "FACT"})
    fake = use_fake_role(client, session_factory, "research", [data])
    complete = fake.complete
    def with_evidence(request):
        result = complete(request)
        result.sources = [SOURCE]
        return result
    fake.complete = with_evidence
    response = client.post(f"/projects/{pid}/tasks/{tid}/run")
    output = response.json()["task"]["output"]
    assert [f["type"] for f in output["findings"]] == ["FACT", "INFERENCE"]
    assert [r["status"] for r in output["evidence"]["reviews"]] == ["supported", "mismatch"]
    assert output["evidence"]["checked_at"]


@pytest.mark.parametrize("include_search", [True, False])
def test_bounded_run_uses_its_own_tool_evidence(client, session_factory, project, include_search):
    pid, tid, _ = begin(client, session_factory, project)
    class Provider(SearchProvider):
        def complete(self, request):
            result = super().complete(request)
            if request.web_search:
                result.sources = [SOURCE]
            return result
    finish = {"action": "finish", "result": answer(), "reason": "done"}
    fake = Provider(replies=[SEARCH, finish] if include_search else [finish])
    work(session_factory, fake)
    output = client.get(f"/projects/{pid}/tasks/{tid}").json()["output"]
    assert output["findings"][0]["type"] == ("FACT" if include_search else "INFERENCE")
    review = output["evidence"]["reviews"][0]
    assert review["status"] == ("supported" if include_search else "not_observed")
    if include_search:
        assert review["links"][0]["excerpt"] == CLAIM
        assert review["links"][0]["page_age"] == SOURCE["page_age"]
