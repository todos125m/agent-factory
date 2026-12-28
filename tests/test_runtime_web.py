"""The worker takes a real gateway path. Only the provider's network boundary is replaced."""
import os
from types import SimpleNamespace as NS

import pytest

from app import worker
from app.gateway.providers import FakeProvider, ModelResponse, Usage
from app.gateway.service import BudgetExceeded, Gateway
from tests.test_runtime import FINISH, get_run, respond, start, work
from tests.test_web_search import _start_researcher_task
from tests.test_search_billing import paid_gateway


SEARCH = {"action": "tool", "tool": "web_search", "input": {"query": "Python downloads"},
          "reason": "Find the official page"}


def begin(client, session_factory, project, *, policy="milestone", limit=2):
    pid, tid = _start_researcher_task(client, session_factory, project)
    settings = {"interaction_policy": policy, "budget": {"max_web_searches": limit},
                "models": {"research": {"provider": "fake", "model": "claude-sonnet-5"}}}
    assert client.put(f"/settings/project/{pid}", json=settings).is_success
    return pid, tid, start(client, pid, tid)["id"]


class SearchProvider(FakeProvider):
    def complete(self, request):
        if request.web_search:
            self.requests.append(request)
            return ModelResponse("Download at https://www.python.org/downloads/", Usage(), request.model,
                                 web_searches=1, cost_usd=0)
        return super().complete(request)


def test_search_requires_approval_and_returns_evidence(client, session_factory, project):
    ids = begin(client, session_factory, project, policy="step_by_step")
    fake = SearchProvider(replies=[SEARCH, FINISH])
    work(session_factory, fake)
    pending = get_run(client, *ids)
    assert pending["state"] == "waiting" and pending["pending"]["input"] == SEARCH["input"]
    assert len(fake.requests) == 1 and not fake.requests[0].web_search
    assert respond(client, *ids, approve=True).is_success
    work(session_factory, fake)
    result = get_run(client, *ids)
    assert result["state"] == "completed" and result["tool_calls"] == 1
    assert result["tool_executions"][0]["state"] == "succeeded"
    assert fake.requests[1].web_search.max_uses == 1
    assert fake.requests[1].user == "Python downloads"
    assert "python.org/downloads" in fake.requests[2].user and not fake.requests[2].web_search


def test_denied_search_never_calls_search_provider(client, session_factory, project):
    ids = begin(client, session_factory, project, policy="step_by_step")
    fake = SearchProvider(replies=[SEARCH, FINISH])
    work(session_factory, fake)
    assert respond(client, *ids, approve=False).is_success
    work(session_factory, fake)
    assert not any(r.web_search for r in fake.requests)
    assert get_run(client, *ids)["tool_calls"] == 0


def test_disabled_while_waiting_for_approval(client, session_factory, project):
    ids = begin(client, session_factory, project, policy="step_by_step")
    fake = SearchProvider(replies=[SEARCH, FINISH])
    work(session_factory, fake)
    assert client.put(f"/settings/task/{ids[1]}", json={"budget": {"max_web_searches": 0}}).is_success
    assert respond(client, *ids, approve=True).is_success
    work(session_factory, fake)
    assert get_run(client, *ids)["tool_calls"] == 0
    assert not any(req.web_search for req in fake.requests)


@pytest.mark.parametrize("args", [{"query": " "}, {"query": "x" * 301}, {"query": "x", "url": "ignored"}])
def test_invalid_web_input_is_rejected(client, session_factory, project, args):
    ids = begin(client, session_factory, project)
    fake = SearchProvider(replies=[{**SEARCH, "input": args}, FINISH])
    work(session_factory, fake)
    state = get_run(client, *ids)
    assert state["tool_calls"] == 0
    assert any(s["payload"].get("refused") == "invalid_input" for s in state["steps"])


def test_no_search_without_network_permission(client, session_factory, project):
    from tests.test_runtime import setup
    pid = project["id"]
    task = setup(client, pid, tools=["web_search"])
    rid = start(client, pid, task["id"])["id"]
    fake = SearchProvider(replies=[SEARCH, FINISH])
    work(session_factory, fake)
    result = get_run(client, pid, task["id"], rid)
    assert result["tool_calls"] == 0
    assert any(s["payload"].get("refused") == "permission_denied" for s in result["steps"])


def test_unverified_result_is_not_returned_as_web_evidence(client, session_factory, project):
    ids = begin(client, session_factory, project)
    fake = FakeProvider(replies=[SEARCH, "made up result", FINISH])
    work(session_factory, fake)
    result = get_run(client, *ids)
    assert result["tool_executions"][0]["state"] == "failed"
    assert "made up result" not in fake.requests[-1].user


def test_tool_budget_exhaustion_stops_the_run(client, session_factory, project):
    ids = begin(client, session_factory, project)
    fake = FakeProvider(replies=[SEARCH])

    class Limited(Gateway):
        def call(self, role, **opts):
            if opts.get("search_only"):
                raise BudgetExceeded("test")
            return super().call(role, **opts)

    worker.work_once(session_factory, "limited", lambda db: Limited(db, providers={"fake": fake}))
    result = get_run(client, *ids)
    assert result["reason"] == "budget_exhausted" and result["state"] == "stopped"
    assert result["tool_executions"][0]["state"] == "failed"


@pytest.mark.parametrize("limit", [0, 1])
def test_web_limit_across_steps(client, session_factory, project, limit):
    ids = begin(client, session_factory, project, limit=limit)
    fake = SearchProvider(replies=[SEARCH, SEARCH, FINISH])
    work(session_factory, fake)
    result = get_run(client, *ids)
    assert result["state"] == "completed"
    assert sum(bool(r.web_search) for r in fake.requests) == limit
    assert any(s["payload"].get("refused") == "search_limit" for s in result["steps"])


def test_worker_paid_search_uses_gateway_and_preserves_source(client, session_factory, project):
    ids = begin(client, session_factory, project)
    fake = FakeProvider(replies=[SEARCH, FINISH])
    seen = []

    def gateway(db):
        block = NS(type="web_search_tool_result", content=[NS(url="https://www.python.org/", title="Python")])
        paid = paid_gateway(db, count=1, blocks=[block], during=seen.append)
        class Router(Gateway):
            def call(self, role, **opts):
                if opts.get("search_only"):
                    return paid.call(role, route={"provider": "anthropic", "model": "claude-sonnet-5"}, **opts)
                return super().call(role, **opts)
        return Router(db, providers={"fake": fake})

    assert worker.work_once(session_factory, "web", gateway)
    assert get_run(client, *ids)["state"] == "completed"
    assert seen and seen[0]["tools"][0]["max_uses"] == 1
    assert "https://www.python.org/" in fake.requests[-1].user
    calls = client.get(f"/projects/{ids[0]}/model_calls").json()
    assert len(calls) == 3 and calls[1]["task_id"] == ids[1]
    assert calls[1]["web_search_cost_usd"] == 0.01 and calls[1]["cost_usd"] == 0.01352


@pytest.mark.skipif(os.getenv("FACTORY_LIVE_SEARCH") != "1", reason="opt-in Claude subscription smoke test")
def test_live_public_search(client, session_factory, project):
    """The two planning steps are deterministic. Only the approved public query goes to Claude Code."""
    ids = begin(client, session_factory, project, policy="step_by_step")
    fake = FakeProvider(replies=[SEARCH, FINISH])
    work(session_factory, fake)
    assert respond(client, *ids, approve=True).is_success

    class LiveSearch(Gateway):
        def call(self, role, **opts):
            if opts.get("search_only"):
                route = {"provider": "claude_account", "model": "sonnet"}
                return Gateway(self.session).call(role, route=route, **opts)
            return super().call(role, **opts)

    worker.work_once(session_factory, "live", lambda db: LiveSearch(db, providers={"fake": fake}))
    result = get_run(client, *ids)
    observation = next(s["payload"]["result"] for s in result["steps"] if s["kind"] == "observation")
    assert observation.get("searches", 0) > 0, observation.get("error", "no search")
    assert observation["cost_usd"] == 0
    assert "python.org" in observation["summary"].lower()
    assert result["state"] == "completed"
