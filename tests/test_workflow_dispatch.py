"""An approved workflow must survive staging, queueing and actual gateway dispatch."""

import pytest

from app.models import Agent, ModelCall, Run
from tests.test_runtime import FINISH, work
from tests.test_task_run import RUN_RESULT, use_fake_role
from tests.test_workflow import approve, make_project, new_workflow, run, save, two_agents


def stage(client, session_factory, *, override=False):
    graph = two_agents()
    if override:
        graph["nodes"].append({"id": "m", "type": "model", "role": "cheap"})
        graph["edges"].append({
            "id": "me", "kind": "model", "from": {"node": "m", "port": "out"},
            "to": {"node": "a", "port": "model"},
        })
    draft = save(client, new_workflow(client), graph).json()
    assert draft["issues"] == []
    workflow = approve(client, draft).json()
    pid = make_project(client, client.get("/auth/me").json()["id"])["id"]
    tid = run(client, workflow, pid).json()["task_ids"][0]
    root = f"/projects/{pid}"
    assert tid in client.post(root + "/plan/approve").json()["ready_task_ids"]
    task = root + f"/tasks/{tid}"
    assert client.post(task + "/transition", json={"status": "RUNNING"}).is_success
    fake = use_fake_role(client, session_factory, "research", [])
    route = {"provider": "fake", "model": "claude-sonnet-5"}
    assert client.put("/settings/global/0", json={"models": {"research": route, "cheap": route}}).is_success
    return task, fake


@pytest.mark.parametrize("endpoint", ["run", "runs"])
def test_version_changed_since_approval(client, session_factory, endpoint):
    task, fake = stage(client, session_factory)
    with session_factory() as db:
        db.query(Agent).filter_by(name="researcher").update({"version": 9})
        db.commit()
    response = client.post(f"{task}/{endpoint}")
    assert response.status_code == 409
    assert response.json()["code"] == "agent_version_changed"
    assert not fake.requests


@pytest.mark.parametrize("change", [{"version": 9}, {"instructions": "Changed under the same version"}])
def test_worker_rechecks_pin_after_queueing(client, session_factory, change):
    task, fake = stage(client, session_factory)
    rid = client.post(task + "/runs").json()["id"]
    with session_factory() as db:
        db.query(Agent).filter_by(name="researcher").update(change)
        db.commit()
    assert work(session_factory, fake)
    result = client.get(f"{task}/runs/{rid}").json()
    assert (result["state"], result["reason"]) == ("stopped", "agent_version_changed")
    assert not fake.requests


@pytest.mark.parametrize("endpoint", ["run", "runs"])
@pytest.mark.parametrize("override, expected", [(True, "cheap"), (False, "research")])
def test_dispatch_uses_approved_role(client, session_factory, endpoint, override, expected):
    task, fake = stage(client, session_factory, override=override)
    fake.replies.append(FINISH if endpoint == "runs" else RUN_RESULT)
    response = client.post(f"{task}/{endpoint}")
    assert response.is_success, response.text
    if endpoint == "runs":
        with session_factory() as db:
            assert db.get(Run, response.json()["id"]).model_role == expected
        assert work(session_factory, fake)
    with session_factory() as db:
        assert db.query(ModelCall).one().role == expected
    assert client.get(task).json()["status"] == "COMPLETED"
