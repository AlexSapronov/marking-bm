import json
from hashlib import sha256

import pytest
from conftest import GTIN, TN, advance, sign_all

from marking_bm.codes import GS, with_quantity
from marking_bm.config import fixed_report_quantities
from marking_bm.service import Conflict

FIXED = ("04670553901947", "04640638347571", "04640638347533")


def test_fixed_report_config(monkeypatch):
    monkeypatch.setenv("BM_REPORT_FIXED_QUANTITIES", ",".join(g + "=1" for g in FIXED))
    assert fixed_report_quantities() == dict.fromkeys(FIXED, 1)
    for bad in ("123=1", GTIN + "=0", GTIN + "=1," + GTIN + "=2"):
        monkeypatch.setenv("BM_REPORT_FIXED_QUANTITIES", bad)
        with pytest.raises(ValueError):
            fixed_report_quantities()


def test_preserve_crypto_and_check_nominal(env):
    _, service, _ = env
    service.settings.report_fixed_quantities = {FIXED[0]: 30}
    raw = "01" + FIXED[0] + "21" + "30" * 10 + GS + "913030" + GS + "92" + "30" * 22
    assert service.report_code(with_quantity(raw, 30)) == raw
    assert service.report_code(raw) == raw
    with pytest.raises(Conflict, match=FIXED[0]):
        service.report_code(with_quantity(raw, 1))


@pytest.mark.parametrize("state", ["new", "rejected", "partial"])
def test_mixed_report(env, state):
    app, service, registry = env
    doc = service.create("alice", "LED", "Supplier")
    lines = [["LED" + str(i), g, 1, 1, TN] for i, g in enumerate((*FIXED, GTIN))]
    preview = service.preview(doc, "alice", lines)
    service.save_lines(doc, "alice", lines, 0, preview["fingerprint"])
    service.order(doc, "alice")
    advance(app)
    service.transferred(doc, "alice", 1)
    fixed = dict.fromkeys(FIXED, 1)
    if state == "new":
        service.settings.report_fixed_quantities = fixed
    service.batch("alice", [doc], "2026-01-01")
    query = (
        "SELECT * FROM operations WHERE doc_id=? AND kind='report' ORDER BY rowid DESC"
    )
    if state != "new":
        sign_all(service)
        app.state.worker.tick()
        old = service.store.one(query, (doc,))
        original = json.loads(old["payload"])["sntins"]
        assert all(raw.endswith(GS + "301") for raw in original)
        if state == "partial":
            registry.partial_report[old["external_id"]] = {original[0][:38]}
        else:
            registry.fail_report.add(old["external_id"])
        app.state.worker.tick()
        service.settings.report_fixed_quantities = fixed
        service.retry_rejected_report(old["id"], "alice")
        assert (
            service.store.one(
                "SELECT payload FROM operations WHERE id=?", (old["id"],)
            )["payload"]
            == old["payload"]
        )
    op = service.store.one(query, (doc,))
    assert sha256(op["payload"].encode()).hexdigest() == op["sha256"]
    codes = json.loads(op["payload"])["sntins"]
    assert len(codes) == (3 if state == "partial" else 4)
    if state == "partial":
        assert original[0][:38] not in [raw[:38] for raw in codes]
    for raw in codes:
        assert raw[38:] == GS + "93dGVz" + (GS + "301" if raw[2:16] == GTIN else "")


def test_three_fixed_codes_after_partial_correction(env):
    app, service, registry = env
    doc = service.create("alice", "LED-3", "Supplier")
    lines = [
        ["LED" + str(i), g, n, 1, TN]
        for i, (g, n) in enumerate(zip(FIXED, (30, 40, 60), strict=True))
    ]
    lines.append(["OTHER", GTIN, 1, 2, TN])
    preview = service.preview(doc, "alice", lines)
    service.save_lines(doc, "alice", lines, 0, preview["fingerprint"])
    service.order(doc, "alice")
    advance(app)
    service.transferred(doc, "alice", 1)
    service.batch("alice", [doc], "2026-01-01")
    sign_all(service)
    app.state.worker.tick()
    op = service.store.one(
        "SELECT * FROM operations WHERE doc_id=? AND kind='report'", (doc,)
    )
    codes = service.store.all("SELECT * FROM codes WHERE doc_id=?", (doc,))
    registry.partial_report[op["external_id"]] = {
        c["cis"] for c in codes if c["gtin"] == GTIN
    }
    app.state.worker.tick()
    actor = "administrator"
    plan = service.correction_plan(doc, actor, True)
    d = service.return_for_correction(doc, actor, plan["fingerprint"], True)
    service.cancel_correction(doc, actor, d["revision"], True)
    pending = [c for c in codes if c["gtin"] in FIXED]
    result = service.retry_rejected_report(
        op["id"], actor, True, fixed_ids=[c["id"] for c in pending]
    )
    report = service.store.one(
        "SELECT payload FROM operations WHERE id=?", (result["id"],)
    )
    assert result["codes_for_retry"] == 3
    assert set(json.loads(report["payload"])["sntins"]) == {c["raw"] for c in pending}
    advance(app)
    assert service.get(doc, actor, True)["status"] == "done"


def test_rejected_subset_after_partial_allows_verified_retry_once(env):
    from conftest import client

    app, service, registry = env
    actor = "administrator"
    admin = client(app, actor, True)
    doc = service.create("alice", "LED-REJECTED", "Supplier")
    lines = [
        ["LED" + str(i), g, n, 1, TN]
        for i, (g, n) in enumerate(zip(FIXED, (30, 40, 60), strict=True))
    ]
    lines.append(["OTHER", GTIN, 1, 2, TN])
    preview = service.preview(doc, "alice", lines)
    service.save_lines(doc, "alice", lines, 0, preview["fingerprint"])
    service.order(doc, "alice")
    advance(app)
    service.transferred(doc, "alice", 1)
    service.batch("alice", [doc], "2026-01-01")
    codes = service.store.all("SELECT * FROM codes WHERE doc_id=?", (doc,))
    pending = [c for c in codes if c["gtin"] in FIXED]

    def process(partial=False):
        sign_all(service)
        app.state.worker.tick()
        op = service.store.one(
            "SELECT * FROM operations WHERE doc_id=? AND kind='report' ORDER BY rowid DESC LIMIT 1",
            (doc,),
        )
        if partial:
            registry.partial_report[op["external_id"]] = {
                c["cis"] for c in codes if c["gtin"] == GTIN
            }
        else:
            registry.fail_report.add(op["external_id"])
        app.state.worker.tick()
        return op

    original = process(True)
    service.retry_rejected_report(original["id"], actor, True)
    rejected = process()
    issue = service.get(doc, actor, True)["report_issue"]
    assert issue["state"] == "rejected" and issue["can_omit_ai30"]
    assert len(json.loads(rejected["payload"])["sntins"]) == 3
    url = f"/api/admin/operations/{rejected['id']}/retry-without-ai30"
    body = {"code_ids": [c["id"] for c in pending]}
    first = registry.codes[pending[0]["cis"]]
    for key, wrong in (
        ("status", "APPLIED"),
        ("ownerInn", "0000000000"),
        ("parent", "ATK"),
    ):
        old = first[key]
        first[key] = wrong
        assert admin.post(url, json=body).status_code == 409
        first[key] = old
    response = admin.post(url, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["codes_for_retry"] == 3
    clean = process()
    assert set(json.loads(clean["payload"])["sntins"]) == {c["raw"] for c in pending}
    issue = service.get(doc, actor, True)["report_issue"]
    assert issue["already_without_ai30"] and not issue["can_omit_ai30"]
    assert (
        admin.post(
            f"/api/admin/operations/{clean['id']}/retry-without-ai30", json=body
        ).status_code
        == 409
    )
    service.retry_rejected_report(clean["id"], actor, True)
    advance(app)
    assert service.get(doc, actor, True)["status"] == "done"
