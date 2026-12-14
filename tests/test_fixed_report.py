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
