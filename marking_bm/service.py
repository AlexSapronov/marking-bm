from collections import Counter, defaultdict
from datetime import date
from calendar import monthrange
from hashlib import sha256
from io import BytesIO
import json
import re
import zipfile
from pypdf import PdfReader, PdfWriter
from .db import now, uid, dumps, audit
from .excel import validate_rows, xlsx
from .codes import GS, with_quantity, parse
from .supplier_xls import codes_xls
from .labels import render_label


class Conflict(ValueError):
    def __init__(self, message, detail=None):
        super().__init__(message)
        self.detail = detail


def safe_name(value, limit=170):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .") or "file"
    if len(s.encode()) > limit:
        end = "-" + sha256(value.encode()).hexdigest()[:12]
        s = s.encode()[: limit - len(end)].decode("utf-8", "ignore") + end
    return s


def rows(db, sql, args=()):
    return [dict(r) for r in db.execute(sql, args)]


def one(db, sql, args=()):
    r = db.execute(sql, args).fetchone()
    return dict(r) if r else None


class Service:
    def __init__(self, store, gateway, settings):
        self.store, self.gateway, self.settings = store, gateway, settings

    def config(self):
        result = {
            "organization": "",
            "inn": "",
            "oms_id": "",
            "oms_connection": "",
            "template_id": 36,
            "kpp": "",
            "fias_id": "",
        }
        result.update(
            {
                r["key"]: json.loads(r["value"])
                for r in self.store.all("SELECT * FROM settings")
            }
        )
        return result

    def document_stopped(self, db, doc_id):
        return (
            one(
                db,
                "SELECT * FROM document_stops WHERE doc_id=? AND resumed_at IS NULL",
                (doc_id,),
            )
            if doc_id
            else None
        )

    def group_stopped(self, db, group_id):
        return (
            one(
                db,
                "SELECT d.number,s.doc_id FROM group_stops h JOIN document_stops s ON s.doc_id=h.doc_id JOIN documents d ON d.id=s.doc_id WHERE h.group_id=? AND s.resumed_at IS NULL LIMIT 1",
                (group_id,),
            )
            if group_id
            else None
        )

    def operation_stopped(self, db, op):
        if op.get("kind") == "disaggregate":
            if op.get("state") == "done":
                return False
            # This operation is intentionally allowed after the stop, but only
            # while every source document for this aggregate remains stopped.
            atk_id = (op.get("op_key") or "").removeprefix("disaggregate:")
            a = one(db, "SELECT id FROM atks WHERE id=?", (atk_id,))
            owners = rows(db, "SELECT DISTINCT doc_id FROM codes WHERE atk_id=?", (atk_id,))
            if one(db, "SELECT doc_id FROM cargo_reworks WHERE group_id IN (SELECT batch_id||':'||supplier_id FROM atks WHERE id=?)", (atk_id,)):
                return bool(one(db, "SELECT r.doc_id FROM receipt_deliveries r JOIN cargo_reworks c ON c.doc_id=r.doc_id WHERE c.group_id IN (SELECT batch_id||':'||supplier_id FROM atks WHERE id=?) AND r.state!='revoked' AND (? OR r.warehouse_id IS NOT NULL)", (atk_id, bool(self.settings.receipt_bridge_url))))
            return not a or not owners or any(
                not self.document_stopped(db, x["doc_id"]) for x in owners
            )
        return bool(
            (op.get("kind") == "introduce" and one(db, "SELECT i.doc_id FROM introduction_documents i JOIN document_stops s ON s.doc_id=i.doc_id WHERE i.op_id=? AND s.resumed_at IS NULL LIMIT 1", (op.get("id"),)))
            or self.document_stopped(db, op.get("doc_id"))
            or (
                op.get("kind")
                not in ("report", "order", "fetch", "auth_true", "auth_oms")
                and self.group_stopped(db, op.get("group_id"))
            )
            or one(
                db,
                "SELECT h.op_id FROM operation_stops h JOIN document_stops s ON s.doc_id=h.doc_id WHERE h.op_id=? AND s.resumed_at IS NULL LIMIT 1",
                (op.get("id"),),
            )
        )

    def require_operation_active(self, db, op):
        if op.get("kind") != "disaggregate" and op.get("group_id") and one(db, "SELECT doc_id FROM cargo_reworks WHERE group_id=?", (op["group_id"],)):
            raise Conflict("Идёт исправление состава груза")
        if self.operation_stopped(db, op):
            raise Conflict(
                "Обработка остановлена. Вернуть накладную из архива может только администратор"
            )

    def stop_document(self, doc_id, number, actor, admin=False):
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, admin)
            if d["status"] == "cargo_edit" and admin:
                if number != d["number"]:
                    raise Conflict("Номер не совпадает. Введите точный номер накладной")
                if (one(db, "SELECT id FROM lines WHERE doc_id=?", (doc_id,))
                    or one(db, "SELECT id FROM codes WHERE doc_id=?", (doc_id,))
                    or one(db, "SELECT doc_id FROM batch_docs WHERE doc_id=?", (doc_id,))
                    or one(db, "SELECT id FROM operations WHERE doc_id=? AND state NOT IN ('done','rejected','cancelled')", (doc_id,))):
                    raise Conflict("Архивировать можно только пустую накладную без активных операций")
                stamp = now()
                db.execute(
                    "INSERT INTO document_stops VALUES(?,?,?,?,NULL,NULL) ON CONFLICT(doc_id) DO UPDATE SET actor=excluded.actor,created=excluded.created,previous_status=excluded.previous_status,resumed_at=NULL,resumed_by=NULL",
                    (doc_id, actor, stamp, d["status"]),
                )
                db.execute("UPDATE documents SET status='archive',revision=revision+1,updated=? WHERE id=?", (stamp, doc_id))
                audit(db, actor, "Пустая накладная после исправления груза убрана в архив", doc_id)
                return {"id": doc_id, "status": "archive", "stopped": True}
            if d["status"] in ("cargo_breakup", "cargo_edit"):
                raise Conflict("Завершите исправление состава груза перед архивированием")
            if number != d["number"]:
                raise Conflict("Номер не совпадает. Введите точный номер накладной")
            if self.document_stopped(db, doc_id):
                return {"id": doc_id, "status": "archive", "stopped": True}
            stamp = now()
            # Holds describe the current pause cycle. Historical dependencies are
            # retained in audit, not reactivated after later composition changes.
            db.execute("DELETE FROM operation_stops WHERE doc_id=?", (doc_id,))
            db.execute("DELETE FROM group_stops WHERE doc_id=?", (doc_id,))
            db.execute(
                "INSERT INTO document_stops VALUES(?,?,?,?,NULL,NULL) ON CONFLICT(doc_id) DO UPDATE SET actor=excluded.actor,created=excluded.created,previous_status=excluded.previous_status,resumed_at=NULL,resumed_by=NULL",
                (doc_id, actor, stamp, d["status"]),
            )
            groups = {
                r["batch_id"] + ":" + r["supplier_id"]
                for r in rows(
                    db,
                    "SELECT batch_id,supplier_id FROM batch_docs WHERE doc_id=?",
                    (doc_id,),
                )
            }
            groups.update(
                r["batch_id"] + ":" + r["supplier_id"]
                for r in rows(
                    db,
                    "SELECT DISTINCT a.batch_id,a.supplier_id FROM atks a JOIN codes c ON c.atk_id=a.id WHERE c.doc_id=?",
                    (doc_id,),
                )
            )
            own_codes = {
                r["id"]
                for r in rows(db, "SELECT id FROM codes WHERE doc_id=?", (doc_id,))
            }
            for t in rows(
                db,
                "SELECT t.code_ids,a.batch_id,a.supplier_id FROM transformations t JOIN atks a ON a.id=t.atk_id WHERE t.state IN ('approval','approved','processing')",
            ):
                if own_codes.intersection(json.loads(t["code_ids"])):
                    groups.add(t["batch_id"] + ":" + t["supplier_id"])
            for group in groups:
                db.execute(
                    "INSERT OR IGNORE INTO group_stops VALUES(?,?,?)",
                    (group, doc_id, stamp),
                )
            affected = []
            for op in rows(
                db, "SELECT * FROM operations WHERE state NOT IN ('done','rejected')"
            ):
                if op["doc_id"] != doc_id and not (
                    op["kind"] in ("atk", "transform") and op["group_id"] in groups
                    or op["kind"] == "introduce" and one(db, "SELECT doc_id FROM introduction_documents WHERE doc_id=? AND op_id=?", (doc_id, op["id"]))
                ):
                    continue
                db.execute(
                    "INSERT OR IGNORE INTO operation_stops VALUES(?,?,?)",
                    (op["id"], doc_id, stamp),
                )
                affected.append(
                    {
                        "id": op["id"],
                        "state": op["state"],
                        "external_id": op["external_id"],
                    }
                )
                if (
                    op["state"] in ("signing", "leased", "queued", "preflight_blocked")
                    and not op["external_id"]
                ):
                    db.execute(
                        "UPDATE operations SET state='cancelled',lease=NULL,error='Накладная остановлена пользователем',updated=? WHERE id=?",
                        (stamp, op["id"]),
                    )
            db.execute(
                "UPDATE documents SET status='archive',updated=? WHERE id=?",
                (stamp, doc_id),
            )
            # For shared aggregates, only the LAST stopped invoice can queue a
            # disaggregation. Existing files and code assignments remain intact
            # until True API confirms the signed operation and detached children.
            breakup_jobs = []
            affected_atks = rows(db,
                "SELECT DISTINCT a.* FROM atks a JOIN atk_versions v "
                "ON v.atk_id=a.id AND v.version=a.version "
                "JOIN json_each(v.composition) j JOIN codes c ON c.id=j.value "
                "WHERE c.doc_id=?", (doc_id,))
            for a in affected_atks:
                if a["state"] != "done" or not a["code"]:
                    continue
                composition = rows(db,
                    "SELECT c.id,c.doc_id,c.atk_id,c.external_status "
                    "FROM atk_versions v JOIN json_each(v.composition) j "
                    "JOIN codes c ON c.id=j.value "
                    "WHERE v.atk_id=? AND v.version=?", (a["id"], a["version"]))
                if not composition or any(
                    not self.document_stopped(db, c["doc_id"])
                    or c["atk_id"] != a["id"] or c["external_status"] != "APPLIED"
                    for c in composition
                ):
                    continue
                if one(db, "SELECT atk_id FROM introduction_atks WHERE atk_id=?", (a["id"],)):
                    continue
                if one(db, "SELECT id FROM transformations WHERE atk_id=? "
                           "AND state IN ('approval','approved','processing')", (a["id"],)):
                    continue
                group = a["batch_id"] + ":" + a["supplier_id"]
                if one(db, "SELECT id FROM operations WHERE group_id=? "
                           "AND kind IN ('atk','transform','introduce') "
                           "AND state NOT IN ('done','rejected','cancelled')", (group,)):
                    continue
                job = self.queue(db, "disaggregate", "disaggregate:" + a["id"],
                    {"trade_participant_inn": self.config()["inn"],
                     "products_list": [{"atk": a["code"]}]}, doc_id=doc_id)
                breakup_jobs.append({"atk": a["code"], "operation": job})
            audit(
                db,
                actor,
                "Обработка накладной остановлена. Перемещено в архив",
                doc_id,
                {
                    "confirmed_number": number,
                    "previous_status": d["status"],
                    "groups": sorted(groups),
                    "operations": affected,
                    "disaggregation_jobs": breakup_jobs,
                },
            )
            return {"id": doc_id, "status": "archive", "stopped": True,
                    "disaggregation_jobs": breakup_jobs}

    def restore_document(self, doc_id, actor, reason):
        if not reason.strip():
            raise ValueError("Укажите причину возврата")
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, admin=True)
            if d["status"] != "archive":
                raise Conflict("Накладная уже находится вне архива")
            if one(db,
                "SELECT o.id FROM operations o JOIN atks a "
                "ON o.op_key='disaggregate:'||a.id "
                "JOIN atk_versions v ON v.atk_id=a.id "
                "JOIN json_each(v.composition) j JOIN codes c ON c.id=j.value "
                "WHERE o.kind='disaggregate' AND c.doc_id=? LIMIT 1", (doc_id,)):
                raise Conflict("По накладной запущено расформирование АТК. "
                               "Возврат требует отдельной сверки КМ в ГИС МТ")
            if one(
                db, "SELECT id FROM audit WHERE entity=? "
                    "AND action='КМ перенесены из архивной накладной' LIMIT 1", (doc_id,)
            ):
                raise Conflict("КМ этой накладной уже перенесены из архива. "
                               "Вернуть старый документ нельзя без сверки")
            stopped = self.document_stopped(db, doc_id)
            operations = (
                rows(
                    db,
                    "SELECT o.* FROM operations o JOIN operation_stops h ON h.op_id=o.id WHERE h.doc_id=?",
                    (doc_id,),
                )
                if stopped
                else []
            )
            if any(o["state"] in ("dispatching", "checking") for o in operations):
                raise Conflict(
                    "Дождитесь завершения текущего запроса ЧЗ перед возвратом накладной"
                )
            stamp = now()
            previous = stopped["previous_status"] if stopped else "done"
            target = "done" if previous == "archive" else previous
            if stopped:
                db.execute(
                    "UPDATE document_stops SET resumed_at=?,resumed_by=? WHERE doc_id=?",
                    (stamp, actor, doc_id),
                )
                for op in operations:
                    if self.operation_stopped(db, op):
                        continue  # Another stopped invoice still holds this shared operation.
                    if op["state"] == "cancelled" and not op["external_id"]:
                        state = "queued" if op["kind"] == "fetch" else "signing"
                        db.execute(
                            "UPDATE operations SET state=?,signature=NULL,lease=NULL,error=NULL,updated=? WHERE id=?",
                            (state, stamp, op["id"]),
                        )
                    elif op["state"] not in ("done", "rejected", "unknown"):
                        db.execute(
                            "UPDATE operations SET state='blocked',error='Возврат из архива: проверьте результат ранее отправленной операции',updated=? WHERE id=?",
                            (stamp, op["id"]),
                        )
            db.execute(
                "UPDATE documents SET status=?,completed=CASE WHEN ?='done' THEN ? ELSE completed END,updated=? WHERE id=?",
                (target, target, stamp, stamp, doc_id),
            )
            audit(
                db,
                actor,
                "Накладная возвращена из архива",
                doc_id,
                {
                    "reason": reason,
                    "restored_status": target,
                    "previous_completed": d["completed"],
                },
            )
            return {"id": doc_id, "status": target}

    def document(self, db, doc_id, actor, admin=False):
        d = one(
            db,
            "SELECT d.*,s.name supplier,s.codes_xls supplier_codes_xls FROM documents d JOIN suppliers s ON s.id=d.supplier_id WHERE d.id=?",
            (doc_id,),
        )
        if not d or (not admin and d["owner"] != actor):
            raise PermissionError("Документ недоступен")
        return d

    def reassign_document(self, doc_id, username, actor):
        # Keep documents, codes, artifacts and in-flight operations intact.
        # Only the owner changes; all historical actors remain in the audit log.
        with self.store.transaction() as db:
            doc = one(db, "SELECT id,number,owner FROM documents WHERE id=?", (doc_id,))
            if not doc:
                raise ValueError("Накладная не найдена")
            user = one(
                db,
                "SELECT username FROM users WHERE username=? AND enabled=1 AND role='manager'",
                (username,),
            )
            if not user:
                raise ValueError("Выберите активного пользователя с ролью Бренд-менеджер")
            if doc["owner"] == username:
                raise Conflict("Этот сотрудник уже назначен ответственным")
            stamp = now()
            db.execute(
                "UPDATE documents SET owner=?,updated=?,revision=revision+1 WHERE id=?",
                (username, stamp, doc_id),
            )
            audit(
                db,
                actor,
                "Переназначен ответственный за накладную",
                doc_id,
                {"number": doc["number"], "previous_owner": doc["owner"], "new_owner": username},
            )
            return {
                "id": doc_id,
                "number": doc["number"],
                "previous_owner": doc["owner"],
                "owner": username,
            }

    def get(self, doc_id, actor, admin=False):
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, admin)
            d["stop"] = self.document_stopped(db, doc_id)
            d["stopped"] = bool(d["stop"])
            lineage_ids = self._document_lineage_ids(db, doc_id)
            related_groups = sorted(self._document_related_groups(db, doc_id))
            d["group_stop"] = next(
                (
                    held
                    for group in related_groups
                    if (held := self.group_stopped(db, group))
                ),
                None,
            )
            if not d["group_stop"]:
                for ancestor_id in lineage_ids[1:]:
                    if self.document_stopped(db, ancestor_id):
                        ancestor = one(
                            db, "SELECT number FROM documents WHERE id=?", (ancestor_id,)
                        )
                        d["group_stop"] = {
                            "doc_id": ancestor_id,
                            "number": ancestor["number"] if ancestor else ancestor_id,
                        }
                        break
            d["lines"] = rows(
                db, "SELECT * FROM lines WHERE doc_id=? ORDER BY id", (doc_id,)
            )
            d["codes"] = rows(
                db,
                "SELECT id,cis,gtin,pn,quantity,tnved,external_status,local_state,atk_id FROM codes WHERE doc_id=?",
                (doc_id,),
            )
            d["operations"] = rows(
                db,
                "SELECT id,kind,state,external_id,error,created,updated FROM operations WHERE doc_id=? ORDER BY created,rowid",
                (doc_id,),
            )
            for operation in d["operations"]:
                operation["stopped"] = self.operation_stopped(
                    db, {**operation, "doc_id": doc_id}
                )
            # The persistent workflow stage stays "reporting" for safe retries;
            # expose a separate presentation status for the latest report only.
            latest_report = next(
                (op for op in reversed(d["operations"]) if op["kind"] == "report"),
                None,
            )
            d["report_issue"] = (
                {"id": latest_report["id"], "state": latest_report["state"],
                 "error": latest_report["error"]}
                if d["status"] == "reporting"
                and not d["stopped"]
                and not d["group_stop"]
                and latest_report
                and latest_report["state"] in ("rejected", "partial")
                and not latest_report["stopped"]
                else None
            )
            if admin and d["report_issue"] and latest_report["external_id"]:
                # Only expose eligibility flags, never return the signed payload or crypto tails.
                saved = one(db, "SELECT payload FROM operations WHERE id=?", (latest_report["id"],))
                try:
                    sent = [parse(raw) for raw in json.loads(saved["payload"])["sntins"]]
                except (KeyError, TypeError, ValueError):
                    # An unreadable historical report must not prevent opening the invoice.
                    sent = []
                pending = {c["cis"] for c in d["codes"] if c["external_status"] == "EMITTED"}
                with_ai30 = {c.cis for c in sent if c.quantity is not None}
                d["report_issue"]["can_omit_ai30"] = bool(pending and pending <= with_ai30 and (
                    latest_report["state"] == "partial" or len(sent) == len(pending)
                ))
                d["report_issue"]["already_without_ai30"] = bool(sent and not with_ai30)
            d["display_status"] = "report_error" if d["report_issue"] else d["status"]
            d["waiting_for_oms_auth"] = (
                d["status"] == "receiving"
                and any(op["kind"] == "order" and op["state"] == "queued"
                        for op in d["operations"])
                and not self.gateway.token_ready("oms")
            )
            d["artifacts"] = rows(
                db,
                "SELECT id,name,kind,version,created FROM artifacts WHERE doc_id=? ORDER BY version DESC",
                (doc_id,),
            )
            d["history"] = rows(
                db,
                "SELECT actor,action,detail,created FROM audit WHERE entity=? ORDER BY id DESC LIMIT 100",
                (doc_id,),
            )
            if related_groups:
                group_placeholders = ",".join("?" for _ in related_groups)
                group_args = tuple(related_groups)
                d["atks"] = rows(
                    db,
                    "SELECT DISTINCT a.* FROM atks a "
                    f"WHERE a.batch_id || ':' || a.supplier_id IN ({group_placeholders}) "
                    "ORDER BY a.tnved,a.id",
                    group_args,
                )
                for atk in d["atks"]:
                    atk["disaggregation"] = one(
                        db,
                        "SELECT state,error,external_id FROM operations WHERE op_key=?",
                        ("disaggregate:" + atk["id"],),
                    )
                d["exports"] = rows(
                    db,
                    "SELECT DISTINCT f.id,f.name,f.kind,f.version,f.created "
                    f"FROM artifacts f WHERE f.group_id IN ({group_placeholders}) "
                    "ORDER BY f.created DESC",
                    group_args,
                )
            else:
                d["atks"] = []
                d["exports"] = []
            correction = one(db, "SELECT snapshot FROM document_corrections WHERE doc_id=?", (doc_id,))
            d["has_correction"] = bool(correction)
            d["correction_lines"] = json.loads(correction["snapshot"])["lines"] if correction and admin and d["status"] == "correction" else []
            d["required"] = sum(l["labels"] for l in d["lines"])
            d["units"] = sum(l["labels"] * l["quantity"] for l in d["lines"])
            d["supplier_codes_xls_available"] = bool(
                d["supplier_codes_xls"] and not d["stopped"] and not d["group_stop"]
                and d["status"] in ("ready", "transferred", "reporting", "reported", "aggregating", "done", "archive")
                and d["required"] > 0 and len(d["codes"]) == d["required"]
                and any(f["kind"] == "labels" and f["version"] == d["current_version"]
                        for f in d["artifacts"])
            )
            return d

    def supplier_codes_file(self, doc_id, actor, admin=False, expected_version=None):
        """Export only the current label assignment, never the pool/old versions."""
        with self.store.read() as db:
            d = self.document(db, doc_id, actor, admin)
            if not d["supplier_codes_xls"]:
                raise Conflict("Выгрузка КМ в XLS отключена для поставщика")
            if expected_version is not None and expected_version != d["current_version"]:
                raise Conflict("Версия этикеток изменилась. Обновите накладную и скачайте актуальный файл")
            if self.document_stopped(db, doc_id) or any(
                self.group_stopped(db, r["batch_id"] + ":" + r["supplier_id"])
                for r in rows(db, "SELECT batch_id,supplier_id FROM batch_docs WHERE doc_id=?", (doc_id,))
            ):
                raise Conflict("Обработка накладной остановлена")
            artifact = one(db, "SELECT snapshot FROM artifacts WHERE doc_id=? AND version=? AND kind='labels'",
                           (doc_id, d["current_version"]))
            if not artifact or d["status"] not in ("ready", "transferred", "reporting", "reported", "aggregating", "done", "archive"):
                raise Conflict("Дождитесь готовности актуального комплекта этикеток")
            snapshot = json.loads(artifact["snapshot"])
            codes = {c["id"]: c for c in rows(db, "SELECT * FROM codes WHERE doc_id=?", (doc_id,))}
            required = one(db, "SELECT SUM(labels) n FROM lines WHERE doc_id=?", (doc_id,))["n"]
            if (not snapshot or len(snapshot) != required or len(codes) != required
                    or {item["id"] for item in snapshot} != set(codes)):
                raise Conflict("Состав КМ изменился. Дождитесь формирования новой версии этикеток")
            items = []
            for item in snapshot:
                c = codes[item["id"]]
                if (any(c[k] != item[k] for k in ("cis", "pn", "gtin", "quantity", "tnved"))
                        or with_quantity(c["raw"], c["quantity"]) != item["full"]):
                    raise Conflict("КМ не соответствуют актуальной версии этикеток")
                # The reference contains the original SUZ payload, without AI 30.
                items.append({"raw": c["raw"], "gtin": c["gtin"], "pn": c["pn"]})
            name = safe_name(d["number"] + "-" + d["supplier"], 240) + ".xls"
        return name, codes_xls(items)

    def check_legacy_codes(self, parsed):
        """Read-only True API check. Every exact CIS must be confirmed EMITTED."""
        items = parsed["items"]
        remote = self.gateway.info([item["cis"] for item in items])
        own_inn = str(self.config()["inn"]).strip()
        if not own_inn:
            raise ValueError("Укажите ИНН организации перед проверкой КМ")
        failures, counts = [], Counter()
        for item in items:
            data = remote[item["cis"]]
            status = data.get("status")
            status_ex = data.get("statusEx")
            name = status if isinstance(status, str) else "UNKNOWN"
            counts[name] += 1
            if status == "APPLIED":
                reason = "КМ уже нанесён. Повторный импорт запрещён"
            elif status in ("INTRODUCED", "IN_CIRCULATION", "IN_CIRCULATION_WAREHOUSE"):
                reason = "КМ уже введён в оборот. Повторный импорт запрещён"
            elif status_ex in ("INTRODUCED", "IN_CIRCULATION", "APPLIED"):
                reason = "КМ уже нанесён или введён в оборот"
            elif status != "EMITTED":
                reason = "Нужен статус EMITTED. В ЧЗ: " + name[:80]
            elif str(data.get("ownerInn") or "").strip() != own_inn:
                reason = "Не подтверждена принадлежность КМ нашей организации"
            elif data.get("gtin") not in (None, "", item["gtin"]):
                reason = "GTIN КМ не совпадает с данными ЧЗ"
            else:
                reason = None
            if reason:
                failures.append({
                    "cis": item["cis"], "gtin": item["gtin"],
                    "pn": item["pn"], "status": name, "reason": reason,
                })
        return {
            "allowed": not failures,
            "checked": len(items),
            "status_counts": dict(counts),
            "errors_count": len(failures),
            "errors": failures[:100],
        }

    def legacy_archive_candidates(self, db, parsed):
        """Find transferable archived CIS, including definitively rejected reports.

        The independent True API check still requires each CIS to be EMITTED
        and owned by our organization at preview and import.
        """
        current = rows(
            db, "SELECT id FROM documents WHERE number=? COLLATE NOCASE "
                "AND status!='archive'", (parsed["number"],)
        )
        source = {}
        for offset in range(0, len(parsed["items"]), 400):
            part = [r["cis"] for r in parsed["items"][offset:offset + 400]]
            for c in rows(
                db, "SELECT c.*,d.status source_status,d.number source_number,"
                    "a.doc_id active_doc FROM codes c "
                    "LEFT JOIN documents d ON d.id=c.doc_id "
                    "LEFT JOIN assignments a ON a.code_id=c.id AND a.active=1 "
                    "WHERE c.cis IN (" + ",".join("?" for _ in part) + ")",
                part,
            ):
                source[c["cis"]] = c

        archive_checks = {}
        def archive_reason(doc_id):
            if doc_id not in archive_checks:
                ops = rows(
                    db, "SELECT kind,state,external_id FROM operations "
                        "WHERE doc_id=?", (doc_id,)
                )
                reports = [o for o in ops if o["kind"] == "report"]
                unsafe = any(
                    o["state"] not in ("done", "rejected", "partial", "cancelled")
                    or (o["state"] == "cancelled" and o["external_id"])
                    for o in ops
                )
                accepted = any(o["state"] == "done" for o in reports)
                unconfirmed = any(
                    o["state"] not in ("rejected", "partial")
                    or not o["external_id"]
                    for o in reports
                )
                no_report_batch = not reports and bool(
                    one(db, "SELECT batch_id FROM batch_docs WHERE doc_id=?", (doc_id,))
                )
                if unsafe or unconfirmed:
                    reason = "Есть незавершённая или неподтверждённая операция"
                elif accepted:
                    reason = "В архиве есть успешно обработанный отчёт"
                elif no_report_batch:
                    reason = "Пакет обработки не имеет окончательного результата"
                else:
                    reason = None
                archive_checks[doc_id] = {
                    "reason": reason,
                    "terminal_report": bool(reports) and not unconfirmed,
                }
            return archive_checks[doc_id]

        transferable, blocked = {}, []
        for item in parsed["items"]:
            old = source.get(item["cis"])
            if not old:
                continue
            if old["source_status"] != "archive":
                reason = "КМ находится в действующей накладной"
            elif old["active_doc"] != old["doc_id"]:
                reason = "Активное назначение КМ не принадлежит архивной накладной"
            elif old["external_status"] != "EMITTED":
                reason = "Локальный статус КМ: " + str(old["external_status"])
            elif old["atk_id"] is not None or old["reuse_allowed"] != 1:
                reason = "КМ участвует в агрегации или запрещён к повторному использованию"
            elif old["raw"] != item["raw"] or old["gtin"] != item["gtin"]:
                reason = "Криптохвост или GTIN отличается от сохранённого"
            elif old["local_state"] not in ("reserved", "reporting"):
                reason = "Локальный этап КМ: " + str(old["local_state"])
            else:
                check = archive_reason(old["doc_id"])
                reason = check["reason"]
                if not reason and old["local_state"] == "reporting" and not check["terminal_report"]:
                    reason = "Отчёт о нанесении не имеет подтверждённого отказа"
            if reason:
                blocked.append({
                    "cis": item["cis"], "gtin": item["gtin"],
                    "pn": item["pn"], "source_number": old["source_number"] or "—",
                    "reason": reason,
                })
            else:
                transferable[item["cis"]] = old
        return {
            "duplicate_invoice": bool(current),
            "archived_codes": len(transferable),
            "blocked_codes": len(blocked),
            "blocked_examples": [r["cis"] for r in blocked[:25]],
            "blocked_details": blocked[:50],
            "transferable": transferable,
        }

    def import_legacy_pack(self, actor, owner, supplier, filename, content, parsed):
        # Mandatory second read-only True API verification before any DB writes.
        verification = self.check_legacy_codes(parsed)
        if not verification["allowed"]:
            first = verification["errors"][0]
            raise Conflict(
                "Импорт запрещён: " + str(verification["errors_count"]) +
                " КМ не прошли проверку. GTIN " + first["gtin"] +
                ": " + first["reason"] + " (" + first["status"] + ")."
            )
        # One atomic transaction; no remote requests, KM emission or label rendering.
        if not isinstance(supplier, str) or not 1 <= len(supplier.strip()) <= 160:
            raise ValueError("Укажите поставщика")
        number = parsed["number"]
        if not parsed["items"] or not parsed["lines"]:
            raise ValueError("Нет строк для импорта")
        with self.store.transaction() as db:
            manager = one(
                db, "SELECT username FROM users WHERE username=? AND enabled=1 AND role='manager'",
                (owner,),
            )
            if not manager:
                raise ValueError("Ответственный должен быть активным бренд-менеджером")
            review = self.legacy_archive_candidates(db, parsed)
            if review["duplicate_invoice"]:
                raise Conflict("Накладная уже есть среди активных документов")
            if review["blocked_codes"]:
                problem = review["blocked_details"][0]
                raise Conflict(
                    "Импорт запрещён: " + str(review["blocked_codes"]) +
                    " КМ не прошли проверку ERP. Архивная накладная " +
                    problem["source_number"] + ": " + problem["reason"]
                )
            transfer = review["transferable"]
            supplier_name = supplier.strip()
            supplier_row = one(
                db, "SELECT * FROM suppliers WHERE name=?", (supplier_name,)
            )
            if supplier_row and supplier_row["merged_into"]:
                supplier_row = one(
                    db, "SELECT * FROM suppliers WHERE id=?", (supplier_row["merged_into"],)
                )
            if not supplier_row:
                supplier_row = {"id": uid()}
                db.execute(
                    "INSERT INTO suppliers(id,name) VALUES(?,?)",
                    (supplier_row["id"], supplier_name),
                )
            for line in parsed["lines"]:
                known = one(db, "SELECT tnved FROM catalog WHERE gtin=?", (line["gtin"],))
                if known and known["tnved"] != line["tnved"]:
                    raise Conflict(
                        "GTIN " + line["gtin"] + " уже привязан к другому ТН ВЭД. "
                        "Проверьте справочник перед импортом"
                    )
            doc_id = uid()
            stamp = now()
            db.execute(
                "INSERT INTO documents(id,number,supplier_id,owner,status,revision,created,updated,"
                "current_version,transferred_version) VALUES(?,?,?,?,'transferred',1,?,?,0,0)",
                (doc_id, number, supplier_row["id"], owner, stamp, stamp),
            )
            for line in parsed["lines"]:
                db.execute(
                    "INSERT OR IGNORE INTO catalog VALUES(?,?)",
                    (line["gtin"], line["tnved"]),
                )
                db.execute(
                    "INSERT OR IGNORE INTO pn_map VALUES(?,?)",
                    (line["gtin"], line["pn"]),
                )
                db.execute(
                    "INSERT INTO lines(doc_id,pn,gtin,quantity,labels,tnved) VALUES(?,?,?,?,?,?)",
                    (doc_id, line["pn"], line["gtin"], line["quantity"],
                     line["labels"], line["tnved"]),
                )
            moved_from = Counter()
            for item in parsed["items"]:
                old = transfer.get(item["cis"])
                if old:
                    code_id = old["id"]
                    db.execute(
                        "UPDATE assignments SET active=0,ended=? WHERE code_id=? AND active=1",
                        (stamp, code_id),
                    )
                    result = db.execute(
                        "UPDATE codes SET doc_id=?,pn=?,quantity=?,tnved=?,checked=?,"
                        "local_state='reserved' WHERE id=? AND doc_id=? "
                        "AND external_status='EMITTED' AND local_state IN ('reserved','reporting') "
                        "AND atk_id IS NULL AND reuse_allowed=1",
                        (doc_id, item["pn"], item["quantity"], item["tnved"],
                         stamp, code_id, old["doc_id"]),
                    )
                    if result.rowcount != 1:
                        raise Conflict("КМ изменился во время переноса из архива")
                    moved_from[old["doc_id"]] += 1
                else:
                    code_id = uid()
                    db.execute(
                        "INSERT INTO codes(id,raw,cis,gtin,serial,source_op,external_status,checked,"
                        "local_state,doc_id,pn,quantity,tnved) "
                        "VALUES(?,?,?,?,?,?,'EMITTED',?,'reserved',?,?,?,?)",
                        (code_id, item["raw"], item["cis"], item["gtin"], item["serial"],
                         "legacy:" + doc_id, stamp, doc_id, item["pn"], item["quantity"], item["tnved"]),
                    )
                db.execute(
                    "INSERT INTO assignments(code_id,doc_id,pn,quantity,tnved,active,created) "
                    "VALUES(?,?,?,?,?,1,?)",
                    (code_id, doc_id, item["pn"], item["quantity"], item["tnved"], stamp),
                )
            for old_doc_id, amount in moved_from.items():
                audit(db, actor, "КМ перенесены из архивной накладной", old_doc_id,
                      {"to": doc_id, "number": number, "codes": amount})
            self.artifact(
                db, filename, content, "source", doc_id=doc_id, version=1,
                snapshot={"legacy_import": True, "code_count": parsed["codes_count"]},
            )
            audit(
                db, actor, "Импортирована историческая накладная", doc_id,
                {"number": number, "supplier": supplier_name, "owner": owner,
                 "codes": parsed["codes_count"], "units": parsed["units"],
                 "no_labels_generated": True, "verified_emitted": verification["checked"],
                 "transferred_from_archive": sum(moved_from.values()),
                 "archive_source_ids": list(moved_from),
                 "status_source": "True API"},
            )
        return {"id": doc_id, "number": number, "owner": owner, "status": "transferred",
                "codes": parsed["codes_count"], "units": parsed["units"]}

    def add_legacy_pdf(self, actor, doc_id, filename, content):
        if not content.startswith(b"%PDF-"):
            raise ValueError("Загруженный файл не является PDF")
        if len(content) > 20 * 1024 * 1024:
            raise ValueError("PDF больше 20 МБ")
        try:
            reader = PdfReader(BytesIO(content), strict=True)
            if not reader.pages:
                raise ValueError("PDF не содержит страниц")
        except Exception as exc:
            raise ValueError("Невозможно прочитать исходный PDF маркировки") from exc
        with self.store.transaction() as db:
            document = self.document(db, doc_id, actor, admin=True)
            if document["status"] not in ("transferred", "ready"):
                raise Conflict("Добавление исходных PDF доступно до отправки отчёта")
            previous = one(
                db, "SELECT MAX(version) AS version FROM artifacts WHERE doc_id=? AND kind='legacy_pdf'",
                (doc_id,),
            )
            version = (previous["version"] or 0) + 1
            file_id = self.artifact(
                db, filename, content, "legacy_pdf", doc_id=doc_id, version=version,
                snapshot={"legacy_pdf": True},
            )
            audit(db, actor, "Добавлен исходный PDF старой маркировки", doc_id,
                  {"artifact": file_id, "filename": filename, "version": version})
        return {"id": file_id, "version": version}

    def create(self, actor, number, supplier, parent_id=None, admin=False):
        if not isinstance(number, str) or not 1 <= len(number.strip()) <= 120:
            raise ValueError("Заполните номер накладной")
        if not isinstance(supplier, str) or not 1 <= len(supplier.strip()) <= 160:
            raise ValueError("Заполните поставщика")
        with self.store.transaction() as db:
            if parent_id:
                parent = self.document(db, parent_id, actor, admin)
                if self.document_stopped(db, parent_id):
                    raise Conflict(
                        "Сначала администратор должен вернуть исходную накладную из архива"
                    )
                if parent["status"] not in ("done", "archive", "reported"):
                    raise ValueError("Дополнение создаётся к оформленному документу")
                supplier = parent["supplier"]
            s = one(db, "SELECT * FROM suppliers WHERE name=?", (supplier.strip(),))
            if s and s["merged_into"]:
                s = one(db, "SELECT * FROM suppliers WHERE id=?", (s["merged_into"],))
            if not s:
                s = {"id": uid()}
                db.execute(
                    "INSERT INTO suppliers(id,name) VALUES(?,?)",
                    (s["id"], supplier.strip()),
                )
            i = uid()
            db.execute(
                "INSERT INTO documents(id,number,supplier_id,owner,created,updated,parent_id) VALUES(?,?,?,?,?,?,?)",
                (i, number.strip(), s["id"], actor, now(), now(), parent_id),
            )
            audit(db, actor, "Создана накладная", i, {"parent": parent_id})
            return i

    def preview(self, doc_id, actor, raw_rows, admin=False):
        result = validate_rows(raw_rows)
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, admin)
            if self.document_stopped(db, doc_id):
                raise Conflict("Обработка накладной остановлена")
            old = Counter()
            for l in rows(db, "SELECT * FROM lines WHERE doc_id=?", (doc_id,)):
                old[l["pn"]] += l["quantity"] * l["labels"]
            new = Counter()
            for l in result["lines"]:
                new[l["pn"]] += l["quantity"] * l["labels"]
                cat = one(db, "SELECT tnved FROM catalog WHERE gtin=?", (l["gtin"],))
                if cat and cat["tnved"] != l["tnved"]:
                    result["errors"].append(
                        {
                            "row": 0,
                            "message": f"GTIN {l['gtin']}: в справочнике другой ТН ВЭД",
                        }
                    )
                known = rows(db, "SELECT pn FROM pn_map WHERE gtin=?", (l["gtin"],))
                if known and l["pn"] not in [x["pn"] for x in known]:
                    result["warnings"].append(f"GTIN {l['gtin']}: новый PN {l['pn']}")
            result["changes"] = (
                [
                    {
                        "pn": pn,
                        "before": old[pn],
                        "after": new[pn],
                        "difference": new[pn] - old[pn],
                    }
                    for pn in sorted(old.keys() | new.keys())
                    if old[pn] != new[pn]
                ]
                if old
                else []
            )
            result["revision"] = d["revision"]
            result["fingerprint"] = sha256(
                dumps(
                    {
                        "lines": result["lines"],
                        "changes": result["changes"],
                        "warnings": result["warnings"],
                        "revision": d["revision"],
                    }
                ).encode()
            ).hexdigest()
            return result

    def save_lines(
        self,
        doc_id,
        actor,
        raw_rows,
        revision,
        confirmation=None,
        admin=False,
        source=None,
    ):
        preview = self.preview(doc_id, actor, raw_rows, admin)
        if preview["errors"]:
            raise Conflict("Исправьте ошибки строк", preview)
        if (preview["changes"] or preview["warnings"]) and confirmation != preview[
            "fingerprint"
        ]:
            raise Conflict("Подтвердите изменения количества и предупреждения", preview)
        # Recheck all assigned/free candidates against True API before changing reservations.
        codes = self.store.all("SELECT * FROM codes WHERE doc_id=?", (doc_id,))
        if codes:
            self.gateway.verify(codes, "EMITTED")
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, admin)
            if d["revision"] != revision or preview["revision"] != revision:
                raise Conflict("Документ изменился. Обновите страницу")
            if d["status"] not in ("draft", "ready", "transferred", "label_error") or one(db, "SELECT doc_id FROM document_corrections WHERE doc_id=?", (doc_id,)):
                raise Conflict("Изменение состава на этой стадии запрещено")
            if any(x["external_status"] != "EMITTED" for x in codes):
                raise Conflict("Нанесённые КМ изменять нельзя")
            db.execute("DELETE FROM lines WHERE doc_id=?", (doc_id,))
            for l in preview["lines"]:
                cat = one(db, "SELECT tnved FROM catalog WHERE gtin=?", (l["gtin"],))
                if cat and cat["tnved"] != l["tnved"]:
                    raise Conflict("Привязка ТН ВЭД изменилась")
                db.execute(
                    "INSERT OR IGNORE INTO catalog VALUES(?,?)", (l["gtin"], l["tnved"])
                )
                known = rows(db, "SELECT pn FROM pn_map WHERE gtin=?", (l["gtin"],))
                if (
                    known
                    and l["pn"] not in [x["pn"] for x in known]
                    and confirmation != preview["fingerprint"]
                ):
                    raise Conflict(
                        "Появилось новое соответствие PN; повторите подтверждение"
                    )
                db.execute(
                    "INSERT OR IGNORE INTO pn_map VALUES(?,?)", (l["gtin"], l["pn"])
                )
                db.execute(
                    "INSERT INTO lines(doc_id,pn,gtin,quantity,labels,tnved) VALUES(?,?,?,?,?,?)",
                    (
                        doc_id,
                        l["pn"],
                        l["gtin"],
                        l["quantity"],
                        l["labels"],
                        l["tnved"],
                    ),
                )
            db.execute(
                "UPDATE documents SET revision=revision+1,transferred_version=NULL,status=?,updated=? WHERE id=?",
                ("draft" if d["status"] == "draft" else "repack", now(), doc_id),
            )
            audit(
                db,
                actor,
                "Изменён состав",
                doc_id,
                {
                    "lines": preview["lines"],
                    "changes": preview["changes"],
                    "previous_version": d["current_version"],
                },
            )
            if source:
                self.artifact(
                    db,
                    "import.xlsx",
                    source,
                    "source",
                    doc_id=doc_id,
                    version=revision + 1,
                    snapshot=preview["lines"],
                )
            if d["status"] != "draft":
                self.release(db, doc_id)
        if d["status"] != "draft":
            self.order(doc_id, actor, admin, repack=True)
        return self.get(doc_id, actor, admin)

    def release(self, db, doc_id):
        assigned = rows(db, "SELECT * FROM codes WHERE doc_id=?", (doc_id,))
        if any(
            c["external_status"] != "EMITTED" or c["local_state"] != "reserved"
            for c in assigned
        ):
            raise Conflict("Нельзя освободить КМ")
        db.execute(
            "UPDATE assignments SET active=0,ended=? WHERE doc_id=? AND active=1",
            (now(), doc_id),
        )
        db.execute(
            "UPDATE codes SET doc_id=NULL,pn=NULL,quantity=NULL,local_state='free' WHERE doc_id=?",
            (doc_id,),
        )

    def report_code(self, raw):
        code = parse(raw)
        expected = self.settings.report_fixed_quantities.get(code.gtin)
        if expected is None or code.quantity is None:
            return raw
        if code.quantity != expected:
            raise Conflict(
                f"GTIN {code.gtin}: в КМ {code.quantity} шт., фиксированное количество {expected}. "
                "Сверьте накладную и карточку товара"
            )
        # parse validated the final AI 30 after the fixed-length crypto tail.
        return raw[:raw.rindex(GS + "30")]

    def queue(self, db, kind, key, payload, doc_id=None, group_id=None):
        if kind == "disaggregate":
            if not doc_id or not (self.document_stopped(db, doc_id) or one(db, "SELECT doc_id FROM cargo_reworks WHERE doc_id=?", (doc_id,))):
                raise Conflict("Расформирование АТК допускается только при остановке накладной")
        else:
            self.require_operation_active(
                db, {"kind": kind, "doc_id": doc_id, "group_id": group_id}
            )
        existing = one(db, "SELECT * FROM operations WHERE op_key=?", (key,))
        if existing:
            return existing["id"]
        if kind == "report" and self.settings.report_fixed_quantities:
            payload = {**payload, "sntins": [self.report_code(raw) for raw in payload["sntins"]]}
        op = uid()
        body = dumps(payload)
        db.execute(
            "INSERT INTO operations(id,kind,doc_id,group_id,op_key,payload,sha256,state,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                op,
                kind,
                doc_id,
                group_id,
                key,
                body,
                sha256(body.encode()).hexdigest(),
                "queued" if kind == "fetch" else "signing",
                now(),
                now(),
            ),
        )
        return op

    def order(self, doc_id, actor, admin=False, repack=False):
        existing = self.get(doc_id, actor, admin)
        if existing["stopped"]:
            raise Conflict("Обработка накладной остановлена")
        if existing["status"] in ("ordering", "receiving", "ready", "transferred"):
            return existing
        config = self.config()
        for key in ("inn", "oms_id", "oms_connection"):
            if not config[key]:
                raise ValueError(
                    "Администратору нужно настроить организацию и доступ к СУЗ"
                )
        # Verify candidates outside transaction; CAS in the transaction prevents double assignment.
        needed_gtins = {
            l["gtin"]
            for l in self.store.all("SELECT gtin FROM lines WHERE doc_id=?", (doc_id,))
        }
        candidates = [
            c
            for c in self.store.all(
                "SELECT * FROM codes WHERE doc_id IS NULL AND local_state='free' AND external_status='EMITTED'"
            )
            if c["gtin"] in needed_gtins
        ]
        verified = self.gateway.verify(candidates, "EMITTED") if candidates else {}
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, admin)
            if d["status"] in ("ordering", "receiving", "ready", "transferred"):
                return d
            if d["status"] not in ("draft", "repack"):
                raise Conflict("Заказ на этой стадии запрещён")
            ls = rows(db, "SELECT * FROM lines WHERE doc_id=? ORDER BY id", (doc_id,))
            if not ls:
                raise ValueError("Сначала заполните состав")
            for l in ls:
                cat = one(db, "SELECT * FROM catalog WHERE gtin=?", (l["gtin"],))
                if cat["tnved"] != l["tnved"]:
                    raise Conflict("Изменился ТН ВЭД в справочнике. Проверьте состав")
            need = Counter()
            for l in ls:
                need[l["gtin"]] += l["labels"]
            for gtin, n in need.items():
                n -= one(db, "SELECT COUNT(*) n FROM codes WHERE doc_id=? AND gtin=?", (doc_id, gtin))["n"]
                available = rows(
                    db,
                    "SELECT * FROM codes WHERE gtin=? AND doc_id IS NULL AND local_state='free' AND external_status='EMITTED' ORDER BY id",
                    (gtin,),
                )
                if any(c["cis"] not in verified for c in available):
                    raise Conflict(
                        "Пул КМ изменился. Повторите резервирование: новая эмиссия ещё не отправлена"
                    )
                allocated = 0
                for c in available:
                    if c["cis"] not in verified or allocated >= n:
                        continue
                    db.execute(
                        "UPDATE codes SET doc_id=?,local_state='reserved',checked=? WHERE id=? AND doc_id IS NULL",
                        (doc_id, now(), c["id"]),
                    )
                    allocated += 1
                deficit = n - allocated
                if deficit:
                    payload = {
                        "productGroup": "radio",
                        "products": [
                            {
                                "gtin": gtin,
                                "quantity": deficit,
                                "serialNumberType": "OPERATOR",
                                "templateId": config["template_id"],
                                "cisType": "UNIT",
                            }
                        ],
                        "attributes": {
                            "releaseMethodType": "IMPORT",
                            "paymentType": 1,
                            "productionOrderId": f"{doc_id}-{d['revision']}-{gtin}",
                        },
                    }
                    self.queue(
                        db,
                        "order",
                        f"order:{doc_id}:{d['revision']}:{gtin}",
                        payload,
                        doc_id,
                    )
            db.execute(
                "UPDATE documents SET status='receiving',updated=? WHERE id=?",
                (now(), doc_id),
            )
            audit(
                db,
                actor,
                "Заказаны КМ",
                doc_id,
                {"required": dict(need), "revision": d["revision"]},
            )
            self.prepare_labels(db, doc_id)
        return self.get(doc_id, actor, admin)

    def artifact(
        self,
        db,
        name,
        content,
        kind,
        *,
        doc_id=None,
        group_id=None,
        version=1,
        snapshot=None,
    ):
        i = uid()
        db.execute(
            "INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                i,
                doc_id,
                group_id,
                version,
                kind,
                name,
                content,
                sha256(content).hexdigest(),
                dumps(snapshot or {}),
                now(),
            ),
        )
        return i

    def retry_labels(self, doc_id, actor, admin=False):
        """Retry only the read-only GIS MT verification and local PDF generation.

        Existing KMs and their order/fetch operations are not modified or
        resubmitted. In particular a stale ZIP is never promoted to current.
        """
        with self.store.read() as db:
            d = self.document(db, doc_id, actor, admin)
            if self.document_stopped(db, doc_id):
                raise Conflict("Накладная остановлена")
            if d["status"] != "label_error":
                raise Conflict("Повторная проверка доступна только при ошибке этикеток")
            codes = rows(db, "SELECT * FROM codes WHERE doc_id=? ORDER BY id", (doc_id,))
            required = one(
                db, "SELECT COALESCE(SUM(labels),0) n FROM lines WHERE doc_id=?",
                (doc_id,),
            )["n"]
            if not required or len(codes) != required:
                raise Conflict("Комплект КМ неполный. Повторите проверку после получения всех кодов")
            correction = one(db, "SELECT doc_id FROM document_corrections WHERE doc_id=?", (doc_id,))
            if any(c["external_status"] not in (("EMITTED", "APPLIED") if correction else ("EMITTED",)) for c in codes):
                raise Conflict("Недопустимый статус КМ. Проверьте накладную")
            original = [(c["id"], c["raw"], c["cis"], c["gtin"]) for c in codes]

        # External call is read-only. A failed response must not create more
        # orders, free any KMs, or replace the last confirmed label archive.
        for status in (("EMITTED", "APPLIED") if correction else ("EMITTED",)):
            subset = [c for c in codes if c["external_status"] == status]
            if subset:
                self.gateway.verify(subset, status)
        try:
            with self.store.transaction() as db:
                d = self.document(db, doc_id, actor, admin)
                if self.document_stopped(db, doc_id) or d["status"] != "label_error":
                    raise Conflict("Состояние накладной изменилось. Обновите страницу")
                current = rows(
                    db, "SELECT id,raw,cis,gtin FROM codes WHERE doc_id=? ORDER BY id",
                    (doc_id,),
                )
                if [(c["id"], c["raw"], c["cis"], c["gtin"]) for c in current] != original:
                    raise Conflict("Состав КМ изменился. Обновите страницу")
                self.prepare_labels(db, doc_id)
                if one(db, "SELECT status FROM documents WHERE id=?", (doc_id,))["status"] != "ready":
                    raise Conflict("Комплект КМ изменился. Повторите проверку")
                audit(db, actor, "Повторная проверка КМ и создание PDF без заказа новых кодов",
                      doc_id, {"codes": len(codes)})
        except ValueError as exc:
            if not isinstance(exc, Conflict):
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE documents SET last_error=?,updated=? "
                        "WHERE id=? AND status='label_error'",
                        (str(exc), now(), doc_id),
                    )
            raise
        return self.get(doc_id, actor, admin)

    def prepare_labels(self, db, doc_id, *, exact_assignments=False, applied=False):
        if self.document_stopped(db, doc_id):
            return
        d = one(db, "SELECT * FROM documents WHERE id=?", (doc_id,))
        ls = rows(db, "SELECT * FROM lines WHERE doc_id=? ORDER BY id", (doc_id,))
        cs = rows(db, "SELECT * FROM codes WHERE doc_id=? ORDER BY gtin,id", (doc_id,))
        if len(cs) != sum(l["labels"] for l in ls):
            return
        correction = one(db, "SELECT doc_id FROM document_corrections WHERE doc_id=?", (doc_id,))
        if any(c["external_status"] not in (("EMITTED", "APPLIED") if correction or applied else ("EMITTED",)) for c in cs):
            raise Conflict("Недопустимый статус КМ")
        if correction or applied:
            exact_assignments = True
        buckets = defaultdict(list)
        for c in cs:
            key = (
                (c["pn"], c["gtin"], c["quantity"], c["tnved"])
                if exact_assignments else c["gtin"]
            )
            if correction and c["pn"] is None:
                key = (None, c["gtin"], None, None)
            buckets[key].append(c)
        snapshot = []
        files = {}
        used = set()
        for l in ls:
            writer = PdfWriter()
            for _ in range(l["labels"]):
                key = (
                    (l["pn"], l["gtin"], l["quantity"], l["tnved"])
                    if exact_assignments else l["gtin"]
                )
                if not buckets[key] and correction:
                    fresh_key = (None, l["gtin"], None, None)
                    if buckets[fresh_key]:
                        buckets[key].append(buckets[fresh_key].pop(0))
                if not buckets[key]:
                    raise Conflict("КМ не соответствуют строкам накладной. Формирование этикеток отменено")
                c = buckets[key].pop(0)
                full = with_quantity(c["raw"], l["quantity"])
                writer.add_page(
                    PdfReader(
                        BytesIO(render_label(full, l["pn"], l["quantity"]))
                    ).pages[0]
                )
                item = {
                    "id": c["id"],
                    "cis": c["cis"],
                    "full": full,
                    "pn": l["pn"],
                    "quantity": l["quantity"],
                    "tnved": l["tnved"],
                    "gtin": l["gtin"],
                }
                snapshot.append(item)
                if c["external_status"] == "APPLIED":
                    continue
                db.execute(
                    "UPDATE assignments SET active=0,ended=? WHERE code_id=? AND active=1", (now(), c["id"]))
                db.execute(
                    "UPDATE codes SET pn=?,quantity=?,tnved=? WHERE id=?",
                    (l["pn"], l["quantity"], l["tnved"], c["id"]),
                )
                db.execute(
                    "INSERT INTO assignments(code_id,doc_id,pn,quantity,tnved,active,created) VALUES(?,?,?,?,?,1,?)",
                    (c["id"], doc_id, l["pn"], l["quantity"], l["tnved"], now()),
                )
            name = safe_name(l["pn"], 100) + f" - {l['quantity']} - {l['gtin']}.pdf"
            # Preserve required basename; isolate sanitization collisions in deterministic folders.
            path = (
                name
                if name.casefold() not in used
                else sha256(l["pn"].encode()).hexdigest()[:12] + "/" + name
            )
            used.add(name.casefold())
            buf = BytesIO()
            writer.write(buf)
            files[path] = buf.getvalue()
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, content in files.items():
                z.writestr(name, content)
        version = d["current_version"] + 1
        self.artifact(
            db,
            safe_name(d["number"]) + f"-v{version}.zip",
            buf.getvalue(),
            "labels",
            doc_id=doc_id,
            version=version,
            snapshot=snapshot,
        )
        db.execute(
            "UPDATE documents SET status='ready',current_version=?,transferred_version=NULL,last_error=NULL,updated=? WHERE id=?",
            (version, now(), doc_id),
        )
        audit(
            db,
            "system",
            "Этикетки готовы",
            doc_id,
            {"version": version, "labels": len(snapshot)},
        )

    @staticmethod
    def _line_key(item):
        return (item["pn"], item["gtin"], item["quantity"], item["tnved"])

    def _check_number(self, number):
        number = number.strip()
        if not number or len(number) > 120:
            raise ValueError("Укажите номер накладной до 120 символов")
        return number

    def _ensure_unique_number(self, db, doc_id, number):
        # There is no uniqueness constraint on documents.number in the schema,
        # so the rename guard enforces it explicitly to prevent the OBM and
        # administrator flows from colliding with an existing invoice number.
        if one(
            db, "SELECT id FROM documents WHERE number=? AND id!=?", (number, doc_id)
        ):
            raise Conflict("Накладная с таким номером уже существует")

    def _document_lineage_ids(self, db, doc_id):
        """Return this invoice and every ancestor, stopping safely on cycles."""
        lineage = []
        seen = set()
        current = doc_id
        while current and current not in seen:
            seen.add(current)
            lineage.append(current)
            source = one(
                db, "SELECT parent_id FROM documents WHERE id=?", (current,)
            )
            if not source:
                break
            current = source["parent_id"]
        return lineage

    def _document_related_groups(self, db, doc_id):
        """Supplier groups whose ATK state or stop state can affect this invoice.

        Include the invoice's own batch and every ancestor batch: supplements
        may be nested, and their codes ultimately join the original invoice's
        ATK. Also include groups whose ATK already contains this invoice's
        codes, or whose pending ADDING/REMOVING transformation references them.
        The latter matters because a code can be transformed into an unrelated
        same-supplier ATK, not only the ATK of its parent invoice.
        """
        lineage = self._document_lineage_ids(db, doc_id)
        placeholders = ",".join("?" for _ in lineage)
        groups = {
            r["batch_id"] + ":" + r["supplier_id"]
            for r in rows(
                db,
                "SELECT batch_id,supplier_id FROM batch_docs "
                f"WHERE doc_id IN ({placeholders})",
                tuple(lineage),
            )
        }
        groups.update(
            r["batch_id"] + ":" + r["supplier_id"]
            for r in rows(
                db,
                "SELECT DISTINCT a.batch_id,a.supplier_id "
                "FROM atks a JOIN codes c ON c.atk_id=a.id "
                "WHERE c.doc_id=?",
                (doc_id,),
            )
        )
        groups.update(
            r["batch_id"] + ":" + r["supplier_id"]
            for r in rows(
                db,
                "SELECT DISTINCT a.batch_id,a.supplier_id "
                "FROM transformations t "
                "JOIN atks a ON a.id=t.atk_id "
                "JOIN json_each(t.code_ids) j "
                "JOIN codes c ON c.id=j.value "
                "WHERE c.doc_id=? "
                "AND t.state IN ('approval','approved','processing')",
                (doc_id,),
            )
        )
        return groups

    def rename_document(self, doc_id, number, revision, actor):
        number = self._check_number(number)
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, True)
            if d["revision"] != revision:
                raise Conflict("Накладная изменилась. Обновите страницу")
            if d["status"] not in ("draft", "ready", "transferred", "cargo_edit", "done"):
                raise Conflict("Дождитесь завершения текущей операции")
            if self.document_stopped(db, doc_id):
                raise Conflict("Накладная остановлена")
            batch = one(db, "SELECT * FROM batch_docs WHERE doc_id=?", (doc_id,))
            related_groups = []
            if d["status"] == "done":
                if not batch:
                    raise Conflict("Не найдена партия накладной")
                related_groups = sorted(self._document_related_groups(db, doc_id))
                for group in related_groups:
                    self.require_operation_active(db, {"group_id": group})
                    batch_id, supplier_id = group.split(":")
                    atks = rows(
                        db,
                        "SELECT id,state FROM atks WHERE batch_id=? AND supplier_id=?",
                        (batch_id, supplier_id),
                    )
                    for atk in atks:
                        if atk["state"] != "done":
                            raise Conflict(
                                "Дождитесь завершения всех связанных АТК перед изменением номера"
                            )
                        self.require_atk_not_introducing(db, atk["id"])
                    if one(
                        db,
                        "SELECT id FROM operations WHERE group_id=? "
                        "AND state NOT IN ('done','rejected','cancelled')",
                        (group,),
                    ):
                        raise Conflict("Дождитесь завершения операций группы")
            if number == d["number"]:
                return {"ok": True}
            self._ensure_unique_number(db, doc_id, number)
            db.execute("UPDATE documents SET number=?,revision=revision+1,updated=? WHERE id=?", (number, now(), doc_id))
            if d["status"] == "done":
                for group in related_groups:
                    batch_id, supplier_id = group.split(":")
                    self.exports(db, batch_id, supplier_id)
            audit(db, actor, "Изменён номер накладной", doc_id, {"before": d["number"], "after": number})
        return {"ok": True}

    def manager_rename_document(self, doc_id, number, revision, actor):
        """Self-service rename for a brand-manager on their own invoice.

        Allowed only while ATK formation has not begun for the invoice's
        supplier group. The gate is not derived from the status name alone:
        even for a "reported" invoice it refuses the change if an ATK already
        exists for the group or an ATK operation is in any non-terminal state
        (queued, signed, dispatched, unknown, blocked, ...). Both the status
        check and the ATK probe run inside a single BEGIN IMMEDIATE
        transaction together with the number write, so a concurrent worker
        tick that starts ATK formation can never interleave: every ATK row /
        ATK operation is created atomically with the status moving to
        "aggregating", and either the service sees it and refuses, or the
        service commits first and the ATK is built with the new number.
        """
        number = self._check_number(number)
        with self.store.transaction() as db:
            # admin=False enforces owner == actor (ownership check on the server).
            d = self.document(db, doc_id, actor)
            if d["revision"] != revision:
                raise Conflict("Накладная изменилась. Обновите страницу")
            if d["status"] not in ("draft", "ready", "transferred", "reporting", "reported"):
                raise Conflict("Номер можно изменить только до начала формирования АТК")
            if self.document_stopped(db, doc_id):
                raise Conflict("Накладная остановлена")
            # A stopped ancestor must also freeze this supplement, even if
            # that ancestor has no batch group of its own. The related-group
            # set additionally covers every ancestor batch and any ATK group
            # containing this invoice's codes (including pending transforms).
            lineage_ids = self._document_lineage_ids(db, doc_id)
            for ancestor_id in lineage_ids[1:]:
                if self.document_stopped(db, ancestor_id):
                    raise Conflict(
                        "Исходная накладная остановлена. Изменить номер нельзя"
                    )
            # Keep the ATK/status probes and the number write in this same
            # BEGIN IMMEDIATE transaction. A worker tick cannot interleave.
            for group in sorted(self._document_related_groups(db, doc_id)):
                if self.group_stopped(db, group):
                    raise Conflict(
                        "Обработка общей группы остановлена. Изменить номер нельзя"
                    )
                batch_id, supplier_id = group.split(":")
                if one(
                    db,
                    "SELECT id FROM atks WHERE batch_id=? AND supplier_id=?",
                    (batch_id, supplier_id),
                ) or one(
                    db,
                    "SELECT id FROM operations WHERE group_id=? AND kind='atk' "
                    "AND state NOT IN ('done','rejected','cancelled')",
                    (group,),
                ):
                    raise Conflict("Формирование АТК уже начато. Изменить номер нельзя")
            if number == d["number"]:
                return {"ok": True, "revision": d["revision"]}
            self._ensure_unique_number(db, doc_id, number)
            db.execute("UPDATE documents SET number=?,revision=revision+1,updated=? WHERE id=?", (number, now(), doc_id))
            stored = one(db, "SELECT revision FROM documents WHERE id=?", (doc_id,))
            new_revision = (stored or {}).get("revision") or d["revision"] + 1
            audit(db, actor, "Изменён номер накладной", doc_id, {"before": d["number"], "after": number})
        return {"ok": True, "revision": new_revision}

    def cargo_rework(self, doc_id, number, actor):
        """Disaggregate the entire batch/supplier group; never undo application."""
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, True)
            if d["number"] != number or d["status"] != "done":
                raise Conflict("Проверьте номер и готовность накладной")
            b = one(db, "SELECT * FROM batch_docs WHERE doc_id=?", (doc_id,))
            if not b:
                raise Conflict("Партия накладной не найдена")
            group = b["batch_id"] + ":" + b["supplier_id"]
            docs = rows(db, "SELECT d.* FROM documents d JOIN batch_docs b ON b.doc_id=d.id WHERE b.batch_id=? AND b.supplier_id=?", (b["batch_id"], b["supplier_id"]))
            atks = rows(db, "SELECT * FROM atks WHERE batch_id=? AND supplier_id=?", (b["batch_id"], b["supplier_id"]))
            ids = {x["id"] for x in docs}
            if not atks or any(x["status"] != "done" or x["parent_id"] or self.document_stopped(db, x["id"]) for x in docs):
                raise Conflict("Все накладные общей группы должны быть готовы и активны, без дополнений")
            if one(db, "SELECT id FROM operations WHERE group_id=? AND state NOT IN ('done','rejected','cancelled')", (group,)):
                raise Conflict("Есть незавершённые операции группы")
            for a in atks:
                self.require_atk_not_introducing(db, a["id"])
                if a["state"] != "done" or one(db, "SELECT id FROM transformations WHERE atk_id=?", (a["id"],)):
                    raise Conflict("АТК не готов или имеет трансформации; требуется отдельная сверка")
                cs = rows(db, "SELECT * FROM codes WHERE atk_id=?", (a["id"],))
                if not cs or any(c["doc_id"] not in ids or c["external_status"] != "APPLIED" for c in cs):
                    raise Conflict("Состав АТК выходит за пределы группы")
            if any(c["atk_id"] not in {a["id"] for a in atks} for x in docs for c in rows(db, "SELECT atk_id FROM codes WHERE doc_id=?", (x["id"],))):
                raise Conflict("Есть КМ вне АТК группы")
            for x in docs:
                db.execute("INSERT INTO cargo_reworks VALUES(?,?)", (x["id"], group))
                db.execute("UPDATE documents SET status='cargo_breakup',revision=revision+1,updated=? WHERE id=?", (now(), x["id"]))
                from .receipt_bridge import enqueue, enqueue_revoke
                if not one(db, "SELECT doc_id FROM receipt_deliveries WHERE doc_id=?", (x["id"],)):
                    enqueue(db, self.config(), [x], rows(db, "SELECT * FROM codes WHERE doc_id=?", (x["id"],)))
                enqueue_revoke(db, x["id"])
                audit(db, actor, "Запрошено исправление состава груза", x["id"], {"group": group, "documents": sorted(ids)})
            jobs = [self.queue(db, "disaggregate", "disaggregate:" + a["id"], {"trade_participant_inn": self.config()["inn"], "products_list": [{"atk": a["code"]}]}, doc_id=doc_id) for a in atks]
            return {"documents": [{"id": x["id"], "number": x["number"]} for x in docs], "operations": jobs}

    def finish_cargo_breakup(self, db, a):
        group = a["batch_id"] + ":" + a["supplier_id"]
        if not one(db, "SELECT doc_id FROM cargo_reworks WHERE group_id=?", (group,)):
            return
        if one(db, "SELECT id FROM atks WHERE batch_id=? AND supplier_id=? AND state!='disaggregated'", (a["batch_id"], a["supplier_id"])):
            return
        if self.settings.receipt_bridge_url and one(db, "SELECT r.doc_id FROM receipt_deliveries r JOIN cargo_reworks c ON c.doc_id=r.doc_id WHERE c.group_id=? AND r.state!='revoked'", (group,)):
            return
        for x in rows(db, "SELECT doc_id FROM cargo_reworks WHERE group_id=?", (group,)):
            db.execute("DELETE FROM batch_docs WHERE doc_id=?", (x["doc_id"],))
            db.execute("UPDATE documents SET status='cargo_edit',completed=NULL,updated=? WHERE id=?", (now(), x["doc_id"]))
            audit(db, "system", "АТК расформированы; разрешён перенос целых строк", x["doc_id"], {"group": group})

    def rebuild_cargo(self, doc_id, actor):
        with self.store.read() as db:
            d = self.document(db, doc_id, actor, True)
            cs = rows(db, "SELECT * FROM codes WHERE doc_id=?", (doc_id,))
        if d["status"] != "cargo_edit" or not cs:
            raise Conflict("Выберите исправленную накладную с КМ")
        self.gateway.verify(cs, "APPLIED", aggregate=True)
        with self.store.transaction() as db:
            current = self.document(db, doc_id, actor, True)
            if current["status"] != "cargo_edit" or current["revision"] != d["revision"]:
                raise Conflict("Состав изменился. Повторите действие")
            current_codes = rows(db, "SELECT * FROM codes WHERE doc_id=?", (doc_id,))
            expected = Counter()
            for line in rows(db, "SELECT * FROM lines WHERE doc_id=?", (doc_id,)):
                expected[self._line_key(line)] += line["labels"]
            if (Counter(self._line_key(c) for c in current_codes) != expected
                or {c["id"] for c in cs} != {c["id"] for c in current_codes}
                or any(c["external_status"] != "APPLIED" or c["local_state"] != "applied"
                       or c["atk_id"] is not None or not c["reuse_allowed"] for c in current_codes)):
                raise Conflict("КМ не совпадают со строками или недоступны для агрегации")
            batch = uid()
            db.execute("INSERT INTO batches VALUES(?,?,?)", (batch, now(), actor))
            db.execute("INSERT INTO batch_docs VALUES(?,?,?)", (batch, doc_id, d["supplier_id"]))
            db.execute("DELETE FROM cargo_reworks WHERE doc_id=?", (doc_id,))
            db.execute("UPDATE documents SET status='reported',updated=? WHERE id=?", (now(), doc_id))
            self.create_atks(db)
            audit(db, actor, "Повторное формирование АТК без отчёта о нанесении", doc_id, {"batch": batch, "codes": len(cs)})
        return {"ok": True}

    def move_line_targets(self, source_id, actor, admin=False):
        with self.store.read() as db:
            src = self.document(db, source_id, actor, admin)
            query = (
                "SELECT d.id,d.number,d.status,d.owner,d.revision FROM documents d "
                "WHERE d.supplier_id=? AND d.id!=? AND d.status IN "
                "('draft','ready','transferred','cargo_edit') ORDER BY d.number,d.id"
            )
            candidates = rows(db, query, (src["supplier_id"], source_id))
            allowed = ("draft", "cargo_edit") if admin and src["status"] == "cargo_edit" else ("draft", "ready", "transferred")
            candidates = [d for d in candidates if d["status"] in allowed]
            if not admin:
                candidates = [d for d in candidates if d["owner"] == actor]
            return candidates

    def _line_move_plan(self, db, source_id, target_id, line_ids, actor, admin):
        if source_id == target_id or not line_ids or len(line_ids) != len(set(line_ids)):
            raise ValueError("Выберите строки и другую накладную-получатель")
        if len(line_ids) > 500:
            raise ValueError("За один перенос можно выбрать до 500 строк")
        src = self.document(db, source_id, actor, admin)
        dst = self.document(db, target_id, actor, admin)
        if src["supplier_id"] != dst["supplier_id"]:
            raise Conflict("Перенос допускается только между накладными одного поставщика")
        if src["parent_id"] or dst["parent_id"]:
            raise Conflict("Дополнения к накладным требуют отдельного процесса")
        cargo = src["status"] == "cargo_edit"
        if cargo and not admin:
            raise PermissionError("Исправление состава груза доступно только администратору")
        if src["status"] not in ("ready", "transferred", "cargo_edit"):
            raise Conflict("Накладная-источник должна быть на этапе этикеток или нанесения")
        if dst["status"] not in (("draft", "cargo_edit") if cargo else ("draft", "ready", "transferred")):
            raise Conflict("Получатель уже находится в обработке")
        for document in (src, dst):
            if self.document_stopped(db, document["id"]):
                raise Conflict("Одна из накладных остановлена или архивирована")
            if one(db, "SELECT doc_id FROM batch_docs WHERE doc_id=?", (document["id"],)):
                raise Conflict("По накладной уже создана партия для отчёта/АТК")
            ops = rows(db, "SELECT kind,state,external_id FROM operations WHERE doc_id=?", (document["id"],))
            if any(
                (not cargo and o["kind"] in ("report", "atk", "transform"))
                or o["state"] not in ("done", "cancelled")
                or (o["state"] == "cancelled" and o["external_id"])
                for o in ops
            ):
                raise Conflict("Есть операция ЧЗ или СУЗ, не допускающая перенос строк")
        src_lines = rows(db, "SELECT * FROM lines WHERE doc_id=? ORDER BY id", (source_id,))
        dst_lines = rows(db, "SELECT * FROM lines WHERE doc_id=? ORDER BY id", (target_id,))
        selected = [l for l in src_lines if l["id"] in set(line_ids)]
        if len(selected) != len(line_ids):
            raise Conflict("Строки источника изменились. Откройте перенос заново")
        if dst["status"] == "draft" and dst_lines:
            raise Conflict("Получатель-черновик должен быть пустым. Иначе сперва завершите получение КМ")
        codes_by_doc = {}
        for document, lines in ((src, src_lines), (dst, dst_lines)):
            codes = rows(
                db, "SELECT * FROM codes WHERE doc_id=? ORDER BY id", (document["id"],)
            )
            if len(codes) != sum(l["labels"] for l in lines):
                raise Conflict("Количество КМ не совпадает с составом одной из накладных")
            active_count = one(
                db, "SELECT COUNT(*) n FROM assignments "
                    "WHERE doc_id=? AND active=1", (document["id"],)
            )["n"]
            if active_count != len(codes):
                raise Conflict("В накладной найдены лишние или отсутствующие назначения КМ")
            by_tuple = Counter(self._line_key(c) for c in codes)
            lines_by_tuple = Counter()
            for l in lines:
                lines_by_tuple[self._line_key(l)] += l["labels"]
            if by_tuple != lines_by_tuple:
                raise Conflict("Назначения КМ не соответствуют PN, GTIN, количеству и ТН ВЭД")
            if any(
                c["external_status"] != ("APPLIED" if cargo else "EMITTED")
                or c["local_state"] != ("applied" if cargo else "reserved")
                or c["atk_id"] is not None
                or c["reuse_allowed"] != 1
                for c in codes
            ):
                raise Conflict("Есть нанесённые, агрегированные или недоступные для переноса КМ")
            for code in codes:
                assignment = one(
                    db, "SELECT doc_id,pn,quantity,tnved FROM assignments "
                        "WHERE code_id=? AND active=1", (code["id"],)
                )
                if not assignment or any(
                    assignment[key] != value
                    for key, value in (
                        ("doc_id", document["id"]),
                        ("pn", code["pn"]),
                        ("quantity", code["quantity"]),
                        ("tnved", code["tnved"]),
                    )
                ):
                    raise Conflict("История назначений КМ требует сверки перед переносом")
            codes_by_doc[document["id"]] = codes

        # Full selected rows only. With matching signatures, move an exact
        # number of codes, not an arbitrary number of codes sharing a GTIN.
        chosen = Counter()
        for line in selected:
            chosen[self._line_key(line)] += line["labels"]
        moved_ids = []
        for code in codes_by_doc[source_id]:
            key = self._line_key(code)
            if chosen[key] > 0:
                moved_ids.append(code["id"])
                chosen[key] -= 1
        if any(chosen.values()):
            raise Conflict("Не найдены КМ выбранных строк")
        remaining = [l for l in src_lines if l["id"] not in set(line_ids)]
        combined = dst_lines + selected
        counts = Counter()
        for l in combined:
            counts[self._line_key(l)] += l["labels"]
        target_lines = [
            {"pn": key[0], "gtin": key[1], "quantity": key[2],
             "tnved": key[3], "labels": count}
            for key, count in counts.items()
        ]
        # This must obey the same PN/GTIN rules as ordinary row editing.
        check = validate_rows([
            [l["pn"], l["gtin"], l["quantity"], l["labels"], l["tnved"]]
            for l in target_lines
        ])
        if check["errors"]:
            raise Conflict("Итоговый состав получателя не прошёл проверку", check)
        plan = {
            "cargo": cargo,
            "source": {"id": src["id"], "number": src["number"],
                       "revision": src["revision"]},
            "target": {"id": dst["id"], "number": dst["number"],
                       "revision": dst["revision"]},
            "lines": [
                {"id": l["id"], "pn": l["pn"], "gtin": l["gtin"],
                 "quantity": l["quantity"], "labels": l["labels"],
                 "tnved": l["tnved"]}
                for l in selected
            ],
            "code_ids": moved_ids,
            "all_codes": {
                doc_id: [(c["id"], c["cis"], c["external_status"], c["local_state"])
                         for c in codes]
                for doc_id, codes in codes_by_doc.items()
            },
            "remaining": remaining,
            "target_lines": target_lines,
            "target_original_rows": len(dst_lines),
            "codes_for_verification": sum(codes_by_doc.values(), []),
        }
        plan["fingerprint"] = sha256(
            dumps({
                "source": plan["source"], "target": plan["target"],
                "lines": plan["lines"], "all_codes": plan["all_codes"],
            }).encode()
        ).hexdigest()
        return plan

    def move_lines_preview(self, source_id, target_id, line_ids, actor, admin=False):
        with self.store.read() as db:
            plan = self._line_move_plan(db, source_id, target_id, line_ids, actor, admin)
        def totals(lines):
            return {
                "lines": len(lines),
                "codes": sum(line["labels"] for line in lines),
                "units": sum(line["labels"] * line["quantity"] for line in lines),
            }

        moved_units = sum(line["labels"] * line["quantity"] for line in plan["lines"])
        moved_codes = len(plan["code_ids"])
        source_before = totals(plan["remaining"] + plan["lines"])
        source_after = totals(plan["remaining"])
        target_after = totals(plan["target_lines"])
        target_before = {
            "lines": plan["target_original_rows"],
            "codes": target_after["codes"] - moved_codes,
            "units": target_after["units"] - moved_units,
        }
        return {
            "source": plan["source"], "target": plan["target"],
            "lines": plan["lines"], "codes": moved_codes,
            "units": moved_units,
            "impact": {
                "source": {"before": source_before, "after": source_after},
                "target": {"before": target_before, "after": target_after},
            },
            "remaining_lines": len(plan["remaining"]),
            "fingerprint": plan["fingerprint"],
            "warning": ("Переносятся целые строки с нанесёнными КМ. Количество и фасовка КМ не меняются. После переноса сформируйте АТК для каждой накладной." if plan["cargo"] else "Пересоздаются версии этикеток обеих накладных. "
                       "Ранее переданные поставщику PDF становятся неактуальными. "
                       "После переноса подтвердите передачу новых этикеток."),
        }

    def move_lines(self, source_id, target_id, line_ids, fingerprint, actor, admin=False):
        with self.store.read() as db:
            initial = self._line_move_plan(db, source_id, target_id, line_ids, actor, admin)
        if fingerprint != initial["fingerprint"]:
            raise Conflict("Состав накладных изменился. Повторите предпросмотр")
        # Read-only external verification before write lock, no new emissions.
        if initial["codes_for_verification"]:
            self.gateway.verify(initial["codes_for_verification"], "APPLIED" if initial["cargo"] else "EMITTED", aggregate=initial["cargo"])
        with self.store.transaction() as db:
            plan = self._line_move_plan(db, source_id, target_id, line_ids, actor, admin)
            if plan["fingerprint"] != fingerprint:
                raise Conflict("КМ или строки изменились во время проверки ЧЗ. Повторите перенос")
            if plan["cargo"]:
                return self._move_applied_lines(db, plan, source_id, target_id, line_ids, actor)
            selected_ids = set(line_ids)
            stamp = now()
            moved_codes = set(plan["code_ids"])
            # Retire active assignments for both documents. prepare_labels
            # creates a new immutable assignment history on both sides.
            for doc_id in (source_id, target_id):
                db.execute(
                    "UPDATE assignments SET active=0,ended=? WHERE doc_id=? AND active=1",
                    (stamp, doc_id),
                )
            for code_id in moved_codes:
                result = db.execute(
                    "UPDATE codes SET doc_id=? WHERE id=? AND doc_id=? "
                    "AND local_state='reserved' AND external_status='EMITTED' "
                    "AND atk_id IS NULL",
                    (target_id, code_id, source_id),
                )
                if result.rowcount != 1:
                    raise Conflict("КМ был занят другим процессом. Перенос отменён")
            db.execute(
                "DELETE FROM lines WHERE doc_id=? AND id IN ("
                + ",".join("?" for _ in selected_ids) + ")",
                (source_id, *selected_ids),
            )
            db.execute("DELETE FROM lines WHERE doc_id=?", (target_id,))
            for line in plan["target_lines"]:
                db.execute(
                    "INSERT INTO lines(doc_id,pn,gtin,quantity,labels,tnved) "
                    "VALUES(?,?,?,?,?,?)",
                    (target_id, line["pn"], line["gtin"], line["quantity"],
                     line["labels"], line["tnved"]),
                )
            for doc_id in (source_id, target_id):
                db.execute(
                    "UPDATE documents SET revision=revision+1,updated=?,"
                    "transferred_version=NULL,last_error=NULL WHERE id=?",
                    (stamp, doc_id),
                )
            if plan["remaining"]:
                self.prepare_labels(db, source_id, exact_assignments=True)
            else:
                db.execute(
                    "UPDATE documents SET status='draft' WHERE id=?", (source_id,)
                )
            self.prepare_labels(db, target_id, exact_assignments=True)
            summary = {
                "from": source_id, "from_number": plan["source"]["number"],
                "to": target_id, "to_number": plan["target"]["number"],
                "lines": plan["lines"], "codes_count": len(moved_codes),
                "units": sum(l["labels"] * l["quantity"] for l in plan["lines"]),
                "code_ids": sorted(moved_codes),
            }
            audit(db, actor, "Строки и КМ переданы в другую накладную", source_id, summary)
            audit(db, actor, "Получены строки и КМ из другой накладной", target_id, summary)
        return {"ok": True, "source_id": source_id, "target_id": target_id,
                "codes": len(moved_codes), "lines": len(line_ids)}

    def _move_applied_lines(self, db, plan, source_id, target_id, line_ids, actor):
        # A short-lived permit narrows the DB exception to these exact codes.
        db.execute("UPDATE documents SET status='cargo_edit' WHERE id=?", (target_id,))
        for code_id in plan["code_ids"]:
            db.execute("INSERT INTO cargo_move_permits VALUES(?,?)", (code_id, target_id))
            db.execute("UPDATE codes SET doc_id=? WHERE id=?", (target_id, code_id))
            db.execute("DELETE FROM cargo_move_permits WHERE code_id=?", (code_id,))
            c = one(db, "SELECT * FROM codes WHERE id=?", (code_id,))
            db.execute("UPDATE assignments SET active=0,ended=? WHERE code_id=? AND active=1", (now(), code_id))
            db.execute("INSERT INTO assignments(code_id,doc_id,pn,quantity,tnved,active,created) VALUES(?,?,?,?,?,1,?)", (code_id, target_id, c["pn"], c["quantity"], c["tnved"], now()))
        for line_id in line_ids:
            db.execute("UPDATE lines SET doc_id=? WHERE id=? AND doc_id=?", (target_id, line_id, source_id))
        for i in (source_id, target_id):
            if one(db, "SELECT id FROM codes WHERE doc_id=? LIMIT 1", (i,)):
                self.prepare_labels(db, i, exact_assignments=True, applied=True)
            else:
                db.execute("UPDATE documents SET current_version=current_version+1 WHERE id=?", (i,))
            db.execute("UPDATE documents SET status='cargo_edit',revision=revision+1,updated=? WHERE id=?", (now(), i))
            audit(db, actor, "Перенесены целые строки с нанесёнными КМ", i, {"from": source_id, "to": target_id, "code_ids": plan["code_ids"], "lines": line_ids})
        return {"ok": True, "source_id": source_id, "target_id": target_id, "codes": len(plan["code_ids"]), "lines": len(line_ids)}

    def transferred(self, doc_id, actor, version, admin=False):
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, admin)
            if (
                d["status"] not in ("ready", "transferred")
                or version != d["current_version"]
            ):
                raise Conflict("Передайте актуальную версию этикеток")
            db.execute(
                "UPDATE documents SET status='transferred',transferred_version=?,updated=? WHERE id=?",
                (version, now(), doc_id),
            )
            audit(db, actor, "Передано поставщику", doc_id, {"version": version})

    def batch(self, actor, doc_ids, production_date, admin=False):
        if not doc_ids or len(doc_ids) != len(set(doc_ids)):
            raise ValueError("Выберите уникальные накладные")
        try:
            if date.fromisoformat(production_date) > date.today():
                raise ValueError()
        except (ValueError, TypeError):
            raise ValueError("Укажите фактическую дату производства не в будущем")
        with self.store.transaction() as db:
            docs = [self.document(db, i, actor, admin) for i in sorted(doc_ids)]
            if any(d["parent_id"] for d in docs) and not all(
                d["parent_id"] for d in docs
            ):
                raise Conflict("Обрабатывайте дополнения отдельно от обычных накладных")
            existing = rows(
                db,
                "SELECT * FROM batch_docs WHERE doc_id IN ("
                + ",".join("?" * len(doc_ids))
                + ")",
                doc_ids,
            )
            if existing:
                ids = {x["batch_id"] for x in existing}
                if len(existing) == len(doc_ids) and len(ids) == 1:
                    batch_id = next(iter(ids))
                    for d in docs:
                        if d["status"] != "transferred" or d["transferred_version"] != d["current_version"]:
                            continue
                        if not one(db, "SELECT doc_id FROM document_corrections WHERE doc_id=?", (d["id"],)):
                            continue
                        self.require_operation_active(db, {"kind": "report", "doc_id": d["id"], "group_id": batch_id + ":" + d["supplier_id"]})
                        cs = rows(db, "SELECT * FROM codes WHERE doc_id=? AND external_status='EMITTED'", (d["id"],))
                        attrs = {"productionDate": production_date, "kpp": d["kpp"]}
                        if d["fias_id"]:
                            attrs["fiasId"] = d["fias_id"]
                        self.queue(db, "report", f"report:correction:{d['id']}:{d['revision']}",
                                   {"productGroup": "radio", "sntins": [with_quantity(c["raw"], c["quantity"]) for c in cs], "attributes": attrs},
                                   d["id"], batch_id + ":" + d["supplier_id"])
                        db.execute("UPDATE documents SET status='reporting',updated=? WHERE id=?", (now(), d["id"]))
                        audit(db, actor, "Создан отчёт после исправления GTIN", d["id"], {"codes": len(cs)})
                    return batch_id
                raise Conflict("Часть документов уже обрабатывается в другой партии")
            if any(
                d["status"] != "transferred"
                or d["transferred_version"] != d["current_version"]
                for d in docs
            ):
                raise Conflict(
                    "Отметьте передачу актуальных этикеток для всех накладных"
                )
            # Snapshot the administrator's current location in the same transaction
            # as the immutable report payload. Never accept location overrides from UI.
            location = {
                r["key"]: json.loads(r["value"])
                for r in rows(
                    db, "SELECT key,value FROM settings WHERE key IN ('kpp','fias_id')"
                )
            }
            kpp = location.get("kpp", "")
            fias_id = location.get("fias_id", "")
            if not isinstance(kpp, str) or not re.fullmatch("[0-9]{9}", kpp):
                raise ValueError(
                    "Администратор должен указать КПП места деятельности (9 цифр) "
                    "в разделе «Организация» админки"
                )
            if fias_id:
                from uuid import UUID

                try:
                    UUID(fias_id)
                except (ValueError, TypeError, AttributeError):
                    raise ValueError(
                        "Администратор должен исправить ФИАС места деятельности "
                        "в разделе «Организация» админки"
                    )
            batch = uid()
            db.execute("INSERT INTO batches VALUES(?,?,?)", (batch, now(), actor))
            for d in docs:
                db.execute(
                    "INSERT INTO batch_docs VALUES(?,?,?)",
                    (batch, d["id"], d["supplier_id"]),
                )
                art = one(
                    db,
                    "SELECT * FROM artifacts WHERE doc_id=? AND version=? AND kind='labels'",
                    (d["id"], d["current_version"]),
                )
                if art:
                    snapshot = json.loads(art["snapshot"])
                elif d["current_version"] == 0 and d["transferred_version"] == 0:
                    # Imported historical packs have no generated label PDF.
                    # Assemble the immutable report from exact imported KMs.
                    imported = rows(
                        db, "SELECT * FROM codes WHERE doc_id=? ORDER BY id", (d["id"],)
                    )
                    if len(imported) != sum(
                        line["labels"] for line in rows(
                            db, "SELECT labels FROM lines WHERE doc_id=?", (d["id"],)
                        )
                    ) or not imported:
                        raise Conflict("Состав исторических КМ не соответствует накладной")
                    if any(x["external_status"] != "EMITTED" for x in imported):
                        raise Conflict("Импортированные КМ изменили статус, требуется проверка")
                    snapshot = [
                        {"full": with_quantity(c["raw"], c["quantity"])}
                        for c in imported
                    ]
                else:
                    raise Conflict("Нет действующей версии этикеток. Проверьте файлы")
                payload = {
                    "productGroup": "radio",
                    "sntins": [c["full"] for c in snapshot],
                    "attributes": {"productionDate": production_date, "kpp": kpp},
                }
                if fias_id:
                    payload["attributes"]["fiasId"] = fias_id
                self.queue(
                    db,
                    "report",
                    "report:" + d["id"],
                    payload,
                    d["id"],
                    batch + ":" + d["supplier_id"],
                )
                db.execute(
                    "UPDATE codes SET local_state='reporting' WHERE doc_id=?",
                    (d["id"],),
                )
                db.execute(
                    "UPDATE documents SET status='reporting',production_date=?,kpp=?,fias_id=?,updated=? WHERE id=?",
                    (production_date, kpp, fias_id, now(), d["id"]),
                )
                audit(
                    db,
                    actor,
                    "Подтверждено нанесение. Отчёт поставлен в очередь",
                    d["id"],
                    {"batch": batch, "version": d["current_version"]},
                )
            return batch

    def correction_guard(self, db, doc_id):
        batch = one(db, "SELECT * FROM batch_docs WHERE doc_id=?", (doc_id,))
        if (not batch or self.document_stopped(db, doc_id)
            or self.group_stopped(db, batch["batch_id"] + ":" + batch["supplier_id"])
            or one(db, "SELECT id FROM atks WHERE batch_id=? AND supplier_id=?", (batch["batch_id"], batch["supplier_id"]))
            or one(db, "SELECT id FROM operations WHERE doc_id=? AND kind IN ('report','order','fetch') AND state NOT IN ('done','rejected','partial','cancelled')", (doc_id,))):
            raise Conflict("Возврат запрещён: есть незавершённые операции, остановка или АТК")

    def correction_plan(self, doc_id, actor, admin=False):
        if not admin:
            raise PermissionError("Возврат доступен только администратору")
        with self.store.read() as db:
            d = self.document(db, doc_id, actor, True)
            op = one(db, "SELECT * FROM operations WHERE doc_id=? AND kind='report' ORDER BY rowid DESC LIMIT 1", (doc_id,))
            if d["status"] != "reporting" or not op or op["state"] not in ("rejected", "partial") or not op["external_id"]:
                raise Conflict("Сначала получите подтверждённый отказ или частичный результат отчёта")
            self.require_operation_active(db, op)
            self.correction_guard(db, doc_id)
            cs = rows(db, "SELECT * FROM codes WHERE doc_id=? ORDER BY id", (doc_id,))
            ls = rows(db, "SELECT * FROM lines WHERE doc_id=? ORDER BY id", (doc_id,))
        remote = self.gateway.info([c["cis"] for c in cs])
        if not cs or set(remote) != {c["cis"] for c in cs} or any(
            remote[c["cis"]].get("status") not in ("EMITTED", "APPLIED")
            or remote[c["cis"]].get("ownerInn") != self.config()["inn"]
            or remote[c["cis"]].get("parent") or c["atk_id"]
            or (c["external_status"] == "APPLIED" and remote[c["cis"]]["status"] != "APPLIED")
            for c in cs
        ):
            raise Conflict("Статусы, владелец или отсутствие АТК не подтверждены ЧЗ")
        for c in cs:
            c["verified_status"] = remote[c["cis"]]["status"]
        for line in ls:
            items = [c for c in cs if self._line_key(c) == self._line_key(line)]
            if len(items) != line["labels"]:
                raise Conflict("Состав КМ не совпадает со строками")
            line["applied"] = sum(c["verified_status"] == "APPLIED" for c in items)
            line["emitted"] = len(items) - line["applied"]
            line["editable"] = line["applied"] == 0
        plan = {"doc_id": doc_id, "revision": d["revision"], "operation": op["id"],
                "state": op["state"], "lines": ls, "codes": cs}
        plan["fingerprint"] = sha256(dumps(plan).encode()).hexdigest()
        return plan

    def return_for_correction(self, doc_id, actor, fingerprint, admin=False):
        plan = self.correction_plan(doc_id, actor, admin)
        if plan["fingerprint"] != fingerprint:
            raise Conflict("Состояние изменилось. Повторите сверку")
        if not any(l["editable"] for l in plan["lines"]):
            raise Conflict("Нет целиком ненанесённых позиций для замены GTIN")
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, True)
            latest = one(db, "SELECT id,state FROM operations WHERE doc_id=? AND kind='report' ORDER BY rowid DESC LIMIT 1", (doc_id,))
            if d["status"] != "reporting" or d["revision"] != plan["revision"] or latest != {"id": plan["operation"], "state": plan["state"]}:
                raise Conflict("Накладная изменилась. Повторите сверку")
            self.correction_guard(db, doc_id)
            current_codes = rows(db, "SELECT * FROM codes WHERE doc_id=? ORDER BY id", (doc_id,))
            if current_codes != [{k: v for k, v in c.items() if k != "verified_status"} for c in plan["codes"]]:
                raise Conflict("Состав КМ изменился. Повторите сверку")
            for c in plan["codes"]:
                db.execute("UPDATE codes SET external_status=?,local_state=?,checked=? WHERE id=?",
                           (c["verified_status"], "applied" if c["verified_status"] == "APPLIED" else "reserved", now(), c["id"]))
            db.execute("INSERT OR REPLACE INTO document_corrections VALUES(?,?)", (doc_id, dumps(plan)))
            db.execute("UPDATE documents SET status='correction',revision=revision+1,transferred_version=NULL,updated=? WHERE id=?", (now(), doc_id))
            audit(db, actor, "Возвращено на исправление GTIN после сверки ЧЗ", doc_id, plan)
        return self.get(doc_id, actor, True)

    def cancel_correction(self, doc_id, actor, revision, admin=False):
        if not admin:
            raise PermissionError("Отмена исправления доступна только администратору")
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, True)
            if d["status"] != "correction" or d["revision"] != revision:
                raise Conflict("Накладная изменилась. Обновите страницу")
            self.correction_guard(db, doc_id)
            saved = one(db, "SELECT snapshot FROM document_corrections WHERE doc_id=?", (doc_id,))
            op = one(db, "SELECT * FROM operations WHERE doc_id=? AND kind='report' ORDER BY rowid DESC LIMIT 1", (doc_id,))
            if not saved or not op or not op["external_id"] or op["state"] not in ("partial", "rejected"):
                raise Conflict("Нет подтверждённого отчёта для возврата")
            self.require_operation_active(db, op)
            plan = json.loads(saved["snapshot"])
            if (plan["doc_id"] != doc_id or plan["revision"] + 1 != revision
                    or plan["operation"] != op["id"] or plan["state"] != op["state"]):
                raise Conflict("Отчёт изменился. Требуется сверка")
            lines = rows(db, "SELECT * FROM lines WHERE doc_id=? ORDER BY id", (doc_id,))
            codes = rows(db, "SELECT * FROM codes WHERE doc_id=? ORDER BY id", (doc_id,))
            if (lines != [{k: v for k, v in line.items() if k not in ("applied", "emitted", "editable")}
                          for line in plan["lines"]]
                    or len(codes) != len(plan["codes"])
                    or any(c["atk_id"] or c["external_status"] != old["verified_status"]
                           or any(c[k] != old[k] for k in ("id", "raw", "cis", "gtin", "pn", "quantity", "tnved"))
                           for c, old in zip(codes, plan["codes"], strict=True))):
                raise Conflict("Состав или статус КМ изменился. Требуется сверка")
            db.execute("DELETE FROM document_corrections WHERE doc_id=?", (doc_id,))
            db.execute("UPDATE documents SET status='reporting',transferred_version=current_version,"
                       "revision=revision+1,updated=? WHERE id=?", (now(), doc_id))
            audit(db, actor, "Отменено несохранённое исправление GTIN", doc_id, {"operation": op["id"]})
        return {"status": "reporting"}

    def save_correction(self, doc_id, actor, replacements, admin=False):
        if not admin:
            raise PermissionError("Исправление доступно только администратору")
        if not replacements:
            raise Conflict("Укажите новый GTIN хотя бы одной позиции")
        # Confirm retained codes again before replacing any reservations.
        cs = self.store.all("SELECT * FROM codes WHERE doc_id=?", (doc_id,))
        remote = self.gateway.info([c["cis"] for c in cs])
        if any(remote.get(c["cis"], {}).get("status") != c["external_status"]
               or remote[c["cis"]].get("ownerInn") != self.config()["inn"]
               or remote[c["cis"]].get("parent") for c in cs):
            raise Conflict("Статусы КМ изменились. Нужна повторная сверка")
        with self.store.transaction() as db:
            d = self.document(db, doc_id, actor, True)
            if d["status"] != "correction" or self.document_stopped(db, doc_id):
                raise Conflict("Накладная не находится на этапе исправления")
            self.correction_guard(db, doc_id)
            current_codes = rows(db, "SELECT * FROM codes WHERE doc_id=?", (doc_id,))
            if current_codes != cs:
                raise Conflict("Состав КМ изменился. Повторите сверку")
            correction = one(db, "SELECT snapshot FROM document_corrections WHERE doc_id=?", (doc_id,))
            plan = json.loads(correction["snapshot"])
            allowed = {str(l["id"]): l for l in plan["lines"] if l["editable"]}
            if not set(replacements).issubset(allowed):
                raise Conflict("Нанесённые или частично нанесённые позиции менять нельзя")
            changes = []
            for line_id, gtin in replacements.items():
                line = allowed[line_id]
                validated = validate_rows([[line["pn"], gtin, line["quantity"], line["labels"], line["tnved"]]])
                if validated["errors"] or not re.fullmatch(r"[0-9]{14}", gtin) or gtin == line["gtin"]:
                    raise Conflict("Укажите корректный новый GTIN")
                cat = one(db, "SELECT tnved FROM catalog WHERE gtin=?", (gtin,))
                if cat and cat["tnved"] != line["tnved"]:
                    raise Conflict("У нового GTIN другой ТН ВЭД")
                for c in cs:
                    if self._line_key(c) != self._line_key(line):
                        continue
                    if c["external_status"] != "EMITTED" or c["atk_id"]:
                        raise Conflict("КМ уже нанесён")
                    db.execute("UPDATE assignments SET active=0,ended=? WHERE code_id=? AND active=1", (now(), c["id"]))
                    db.execute("UPDATE codes SET doc_id=NULL,pn=NULL,quantity=NULL,local_state='retired',reuse_allowed=0 WHERE id=?", (c["id"],))
                db.execute("UPDATE lines SET gtin=? WHERE id=? AND doc_id=?", (gtin, int(line_id), doc_id))
                db.execute("INSERT OR IGNORE INTO catalog VALUES(?,?)", (gtin, line["tnved"]))
                db.execute("INSERT OR IGNORE INTO pn_map VALUES(?,?)", (gtin, line["pn"]))
                changes.append({"pn": line["pn"], "before": line["gtin"], "after": gtin})
            current_lines = rows(db, "SELECT * FROM lines WHERE doc_id=?", (doc_id,))
            checked = validate_rows([[l["pn"], l["gtin"], l["quantity"], l["labels"], l["tnved"]] for l in current_lines])
            if checked["errors"]:
                raise Conflict("Исправьте соответствия PN и GTIN", checked)
            db.execute("UPDATE documents SET status='repack',revision=revision+1,updated=? WHERE id=?", (now(), doc_id))
            audit(db, actor, "Исправлен GTIN; прежние КМ исключены из использования", doc_id, changes)
        return self.order(doc_id, actor, True, repack=True)

    def retry_rejected_report(self, op_id, actor, admin=False, *, fixed_ids=None):
        if fixed_ids is not None and not admin:
            raise PermissionError("Разовый повтор без AI 30 доступен только администратору")
        # A new signed report is allowed only after an explicit terminal result.
        # PARTIALLY requires a read-only lookup of EACH CIS first: never replay
        # codes that the registry already considers applied.
        op = self.store.one("SELECT * FROM operations WHERE id=?", (op_id,))
        if not op or op["kind"] != "report" or op["state"] not in ("rejected", "partial") or not op["external_id"]:
            raise Conflict("Повторная отправка доступна после подтверждённого отказа или частичной обработки СУЗ")
        if fixed_ids is not None and not fixed_ids:
            raise Conflict("Нужен подтверждённый список КМ")
        payload = json.loads(op["payload"])
        originals = {parse(raw).cis: raw for raw in payload["sntins"]}
        if len(originals) != len(payload["sntins"]):
            raise Conflict("В отчёте повторяются КМ. Требуется сверка")
        remote = None
        if op["state"] == "partial" or fixed_ids is not None:
            # Never hold a write transaction while making an external HTTP call.
            remote = self.gateway.info(list(originals))
            inn = self.config()["inn"]
            if any(
                remote[cis].get("status") not in ("EMITTED", "APPLIED")
                or remote[cis].get("ownerInn") != inn
                for cis in originals
            ):
                raise Conflict("Статусы или владельцы отдельных КМ не подтверждены ГИС МТ. Нужна сверка")
            failed_cises = {cis for cis in originals if remote[cis]["status"] == "EMITTED"}
            successful_cises = set(originals) - failed_cises
            if op["state"] == "rejected" and successful_cises:
                raise Conflict("ГИС МТ уже подтверждает нанесение части отклонённого отчёта. Нужна сверка")
            if op["state"] == "partial" and (not failed_cises or not successful_cises):
                raise Conflict("Сведения ГИС МТ не подтверждают частичную обработку. Сверьте отчёт в ЛК СУЗ")
        else:
            failed_cises = set(originals)
            successful_cises = set()
        with self.store.transaction() as db:
            latest = one(
                db, "SELECT id FROM operations WHERE kind='report' AND doc_id=? "
                    "ORDER BY rowid DESC LIMIT 1", (op["doc_id"],)
            )
            current = one(db, "SELECT * FROM operations WHERE id=?", (op_id,))
            if not latest or latest["id"] != op_id or not current or current["state"] != op["state"]:
                raise Conflict("Отчёт изменился. Обновите страницу и проверьте состояние")
            self.require_operation_active(db, current)
            document = one(db, "SELECT status,owner FROM documents WHERE id=?", (op["doc_id"],))
            if not document or (not admin and document["owner"] != actor):
                raise PermissionError("Документ недоступен")
            if document["status"] != "reporting":
                raise Conflict("Накладная уже перешла на другой этап. Проверьте состояние")
            codes = rows(
                db, "SELECT cis,external_status FROM codes WHERE doc_id=?", (op["doc_id"],)
            )
            owned = {c["cis"]: c["external_status"] for c in codes}
            if not set(originals).issubset(owned):
                raise Conflict("Исходный состав КМ изменился. Нужна сверка")
            if any(owned[cis] != "EMITTED" for cis in failed_cises):
                raise Conflict("Часть КМ уже нанесена или изменила статус. Повторная отправка запрещена")
            if fixed_ids is not None:
                self.correction_guard(db, op["doc_id"])
                pending = rows(db, "SELECT * FROM codes WHERE doc_id=? AND external_status='EMITTED'", (op["doc_id"],))
                if (len(pending) != len(fixed_ids) or {c["id"] for c in pending} != set(fixed_ids)
                        or {c["cis"] for c in pending} != failed_cises
                        or any(status not in ("APPLIED", "EMITTED") for status in owned.values())
                        or any(remote[cis].get("parent") for cis in originals)):
                    raise Conflict("Список ненанесённых КМ не совпал со сверкой ГИС МТ. Отчёт не создан")
                for c in pending:
                    raw = originals[c["cis"]]
                    if (c["atk_id"] or parse(raw).gtin != c["gtin"]
                            or with_quantity(c["raw"], c["quantity"]) != raw):
                        raise Conflict("КМ или значение AI 30 не соответствует исходному отчёту")
            if remote is not None:
                if any(owned[cis] not in ("EMITTED", "APPLIED") for cis in successful_cises):
                    raise Conflict("Неожиданный локальный статус КМ")
                # Record only successes explicitly confirmed by True API.
                for cis in successful_cises:
                    db.execute(
                        "UPDATE codes SET external_status='APPLIED',local_state='applied',checked=? "
                        "WHERE doc_id=? AND cis=?",
                        (now(), op["doc_id"], cis),
                    )
            retry_payload = dict(payload)
            retry_payload["sntins"] = [
                raw for raw in payload["sntins"] if parse(raw).cis in failed_cises
            ]
            if fixed_ids is not None:
                bases = {c["cis"]: c["raw"] for c in pending}
                retry_payload["sntins"] = [bases[parse(raw).cis] for raw in retry_payload["sntins"]]
            new_id = self.queue(
                db, "report", "report:retry:" + uid(),
                retry_payload, op["doc_id"], op["group_id"]
            )
            audit(
                db, actor, "Повторная отправка отклонённого или частично принятого отчёта",
                op["doc_id"],
                {"previous_operation": op_id, "new_operation": new_id,
                 "external_id": op["external_id"], "codes_for_retry": len(failed_cises),
                 "codes_already_applied": len(successful_cises), "without_ai30": fixed_ids is not None},
            )
            return {"id": new_id, "previous_id": op_id, "state": "signing",
                    "codes_for_retry": len(failed_cises),
                    "codes_already_applied": len(successful_cises)}

    def create_atks(self, db):
        groups = rows(db, "SELECT DISTINCT batch_id,supplier_id FROM batch_docs")
        for g in groups:
            if self.group_stopped(db, g["batch_id"] + ":" + g["supplier_id"]):
                continue
            ds = rows(
                db,
                "SELECT d.* FROM documents d JOIN batch_docs b ON b.doc_id=d.id WHERE b.batch_id=? AND b.supplier_id=?",
                (g["batch_id"], g["supplier_id"]),
            )
            if any(
                d["status"] not in ("reported", "aggregating", "done", "archive")
                for d in ds
            ):
                continue
            # Supplements await an approved ADDING transformation into the original ATK.
            if all(d["parent_id"] for d in ds):
                continue
            cs = rows(
                db,
                "SELECT c.* FROM codes c JOIN batch_docs b ON b.doc_id=c.doc_id WHERE b.batch_id=? AND b.supplier_id=?",
                (g["batch_id"], g["supplier_id"]),
            )
            buckets = defaultdict(list)
            for c in cs:
                buckets[c["tnved"]].append(c)
            for tnved, items in buckets.items():
                if one(
                    db,
                    "SELECT id FROM atks WHERE batch_id=? AND supplier_id=? AND tnved=?",
                    (g["batch_id"], g["supplier_id"], tnved),
                ):
                    continue
                group = g["batch_id"] + ":" + g["supplier_id"]
                payload = {
                    "trade_participant_inn": self.config()["inn"],
                    "products_list": [{"ki": c["cis"]} for c in items],
                }
                op = self.queue(
                    db, "atk", "atk:" + group + ":" + tnved, payload, group_id=group
                )
                atk = uid()
                db.execute(
                    "INSERT INTO atks(id,supplier_id,tnved,batch_id,op_id,state) VALUES(?,?,?,?,?,?)",
                    (atk, g["supplier_id"], tnved, g["batch_id"], op, "processing"),
                )
                db.execute(
                    "INSERT INTO atk_versions VALUES(?,?,?,?)",
                    (atk, 1, dumps([c["id"] for c in items]), now()),
                )
            for d in ds:
                if d["status"] == "reported":
                    db.execute(
                        "UPDATE documents SET status='aggregating',updated=? WHERE id=?",
                        (now(), d["id"]),
                    )

    def exports(self, db, batch, supplier):
        if self.group_stopped(db, batch + ":" + supplier):
            return
        atks = rows(
            db,
            "SELECT * FROM atks WHERE batch_id=? AND supplier_id=?",
            (batch, supplier),
        )
        if not atks or any(a["state"] != "done" for a in atks):
            return
        docs = rows(
            db,
            "SELECT d.* FROM documents d JOIN batch_docs b ON b.doc_id=d.id WHERE b.batch_id=? AND b.supplier_id=? ORDER BY d.number,d.id",
            (batch, supplier),
        )
        s = one(
            db,
            "SELECT * FROM suppliers WHERE id=?",
            (self.canonical_supplier(db, supplier),),
        )
        group = batch + ":" + supplier
        ver = 1 + max(
            [
                x["version"]
                for x in rows(
                    db,
                    "SELECT version FROM artifacts WHERE group_id=? AND kind='atk'",
                    (group,),
                )
            ]
            or [0]
        )
        ids = []
        for a in atks:
            ids += json.loads(
                one(
                    db,
                    "SELECT composition FROM atk_versions WHERE atk_id=? AND version=?",
                    (a["id"], a["version"]),
                )["composition"]
            )
        codes = [one(db, "SELECT * FROM codes WHERE id=?", (i,)) for i in ids]
        extra_ids = {c["doc_id"] for c in codes} - {d["id"] for d in docs}
        docs.extend(
            one(db, "SELECT * FROM documents WHERE id=?", (i,))
            for i in sorted(extra_ids)
        )
        if any(self.document_stopped(db, d["id"]) for d in docs):
            return
        docs.sort(key=lambda d: (d["number"], d["id"]))
        title = safe_name(s["name"] + "-" + "-".join(d["number"] for d in docs))
        meta = [
            ["Поставщик", s["name"]],
            ["Номера накладных", ", ".join(d["number"] for d in docs)],
            ["Внутренние ID", ", ".join(d["id"] for d in docs)],
            ["Версия", ver],
        ]
        summary = [
            ["ТН ВЭД", "АТК", "Количество штук (сумма переменной характеристики)"]
        ]
        result = [
            ["Полный КМ с крипточастью", "PN", "Количество штук (AI 30)", "ТН ВЭД"]
        ]
        for a in atks:
            summary.append(
                [
                    a["tnved"],
                    a["code"],
                    sum(c["quantity"] for c in codes if c["atk_id"] == a["id"]),
                ]
            )
        for c in codes:
            result.append(
                [
                    with_quantity(c["raw"], c["quantity"]),
                    c["pn"],
                    c["quantity"],
                    c["tnved"],
                ]
            )
        for kind, prefix, data in [
            ("atk", "АТК", summary),
            ("result", "RESULT", result),
        ]:
            self.artifact(
                db,
                prefix + "-" + title + ".xlsx",
                xlsx({"Данные": data, "Накладные": meta}),
                kind,
                group_id=group,
                version=ver,
                snapshot={"documents": [d["id"] for d in docs], "codes": ids},
            )
        from .receipt_bridge import enqueue
        enqueue(db, self.config(), docs, codes)
        for d in docs:
            db.execute(
                "UPDATE documents SET status=CASE WHEN status='archive' THEN status ELSE 'done' END,completed=COALESCE(completed,?),updated=? WHERE id=?",
                (now(), now(), d["id"]),
            )
            audit(
                db,
                "system",
                "Сформированы итоговые файлы",
                d["id"],
                {"version": ver, "group": group},
            )

    def canonical_supplier(self, db, supplier_id):
        s = one(db, "SELECT * FROM suppliers WHERE id=?", (supplier_id,))
        return s["merged_into"] or s["id"]

    def can_reaggregate_after_stop(self, db, code):
        """Allow archived donor codes only after verified external disaggregation.

        Archived invoices stay stopped and cannot resume ordering/reporting;
        their APPLIED children may, however, be added to another valid ATK.
        A normal removal or a merely queued disaggregation never qualifies.
        """
        if one(db, "SELECT id FROM documents WHERE id=? AND status IN ('cargo_breakup','cargo_edit')", (code["doc_id"],)):
            return False
        if not self.document_stopped(db, code["doc_id"]):
            return True
        if (code["atk_id"] is not None or code["local_state"] != "applied"
                or code["external_status"] != "APPLIED"
                or not code["reuse_allowed"]):
            return False
        return bool(one(
            db,
            "SELECT a.id FROM atks a "
            "JOIN operations o ON o.kind='disaggregate' "
            "AND o.op_key='disaggregate:'||a.id AND o.state='done' "
            "JOIN atk_versions v ON v.atk_id=a.id "
            "JOIN json_each(v.composition) j ON j.value=? "
            "WHERE a.state='disaggregated' LIMIT 1",
            (code["id"],),
        ))

    def candidate_codes(self, atk_id, actor, admin=False):
        with self.store.transaction() as db:
            a = self.atk_access(db, atk_id, actor, admin)
            canonical = self.canonical_supplier(db, a["supplier_id"])
            candidates = rows(
                db,
                "SELECT c.id,c.cis,c.pn,c.quantity,c.tnved,c.doc_id,c.local_state,"
                "c.atk_id,c.external_status,c.reuse_allowed FROM codes c "
                "JOIN documents d ON d.id=c.doc_id "
                "WHERE d.supplier_id=? AND c.tnved=? AND c.external_status='APPLIED' "
                "AND c.atk_id IS NULL AND c.reuse_allowed=1 "
                "AND d.status IN ('reported','done','archive') AND (? OR d.owner=?)",
                (canonical, a["tnved"], admin, actor),
            )
            return [
                {key: c[key] for key in ("id", "cis", "pn", "quantity", "tnved")}
                for c in candidates if self.can_reaggregate_after_stop(db, c)
            ]

    def atk_access(self, db, atk_id, actor, admin=False):
        a = one(db, "SELECT * FROM atks WHERE id=?", (atk_id,))
        if not a:
            raise PermissionError("АТК недоступен")
        if not admin:
            owners = rows(
                db,
                "SELECT d.owner FROM documents d JOIN batch_docs b ON b.doc_id=d.id "
                "WHERE b.batch_id=? AND b.supplier_id=? "
                "UNION SELECT d.owner FROM codes c JOIN documents d ON d.id=c.doc_id WHERE c.atk_id=? "
                "UNION SELECT d.owner FROM atk_versions v JOIN json_each(v.composition) j "
                "JOIN codes c ON c.id=j.value JOIN documents d ON d.id=c.doc_id WHERE v.atk_id=?",
                (a["batch_id"], a["supplier_id"], atk_id, atk_id),
            )
            if not owners or any(d["owner"] != actor for d in owners):
                raise PermissionError(
                    "АТК со смешанным составом доступен администратору группы"
                )
        return a

    def transform(self, atk_id, kind, code_ids, actor, admin=False):
        if (
            kind not in ("ADDING", "REMOVING")
            or not code_ids
            or len(code_ids) != len(set(code_ids))
        ):
            raise ValueError("Неверная заявка")
        with self.store.transaction() as db:
            a = self.atk_access(db, atk_id, actor, admin)
            self.require_atk_not_introducing(db, atk_id)
            self.require_operation_active(
                db, {"group_id": a["batch_id"] + ":" + a["supplier_id"]}
            )
            if a["state"] != "done":
                raise Conflict("АТК ещё не готов")
            for i in code_ids:
                c = one(
                    db,
                    "SELECT c.*,d.supplier_id,d.owner FROM codes c JOIN documents d ON d.id=c.doc_id WHERE c.id=?",
                    (i,),
                )
                if c and not self.can_reaggregate_after_stop(db, c):
                    raise Conflict("КМ остановленной накладной доступен только после подтверждённого расформирования АТК")
                if c and not admin and c["owner"] != actor:
                    raise PermissionError(
                        "Нельзя включать КМ другого сотрудника в заявку"
                    )
                if (
                    not c
                    or self.canonical_supplier(db, c["supplier_id"])
                    != self.canonical_supplier(db, a["supplier_id"])
                    or c["tnved"] != a["tnved"]
                    or c["external_status"] != "APPLIED"
                ):
                    raise Conflict("КМ не подходит для этого АТК")
                if (
                    kind == "ADDING"
                    and (c["atk_id"] is not None or not c["reuse_allowed"])
                ) or (kind == "REMOVING" and c["atk_id"] != atk_id):
                    raise Conflict("Состав КМ не соответствует операции")
                # Do not allow the same code to be claimed by competing approved requests.
                for t in rows(
                    db,
                    "SELECT code_ids FROM transformations WHERE state IN ('approval','approved','processing')",
                ):
                    if i in json.loads(t["code_ids"]):
                        raise Conflict("КМ уже включён в другую заявку")
            if kind == "REMOVING":
                count = one(
                    db, "SELECT COUNT(*) n FROM codes WHERE atk_id=?", (atk_id,)
                )["n"]
                if len(code_ids) >= count:
                    raise Conflict(
                        "Нельзя изъять весь состав АТК. Расформирование не поддерживается"
                    )
            t = uid()
            db.execute(
                "INSERT INTO transformations(id,atk_id,kind,code_ids,actor,state,created) VALUES(?,?,?,?,?,?,?)",
                (t, atk_id, kind, dumps(code_ids), actor, "approval", now()),
            )
            audit(
                db,
                actor,
                "Заявка на трансформацию",
                atk_id,
                {"request": t, "kind": kind, "codes": code_ids},
            )
            return t

    def review(self, request_id, approve, reason, actor):
        if not reason or len(reason) > 1000:
            raise ValueError("Укажите причину решения")
        with self.store.transaction() as db:
            t = one(db, "SELECT * FROM transformations WHERE id=?", (request_id,))
            if not t:
                raise ValueError("Заявка не найдена")
            if t["state"] != "approval":
                return t
            a = one(db, "SELECT * FROM atks WHERE id=?", (t["atk_id"],))
            op = None
            if approve:
                self.require_atk_not_introducing(db, a["id"])
                self.require_operation_active(
                    db, {"group_id": a["batch_id"] + ":" + a["supplier_id"]}
                )
                items = [
                    one(db, "SELECT * FROM codes WHERE id=?", (i,))
                    for i in json.loads(t["code_ids"])
                ]
                if any(not self.can_reaggregate_after_stop(db, c) for c in items):
                    raise Conflict("Заявка содержит КМ без подтверждённого расформирования АТК")
                if any(
                    c["external_status"] != "APPLIED"
                    or (
                        t["kind"] == "ADDING"
                        and (c["atk_id"] or not c["reuse_allowed"])
                    )
                    or (t["kind"] == "REMOVING" and c["atk_id"] != a["id"])
                    for c in items
                ):
                    raise Conflict("Изменился состав или разрешения КМ")
                payload = {
                    "trade_participant_inn": self.config()["inn"],
                    "atk": a["code"],
                    "transformation_type": t["kind"],
                    "products_list": [{"ki": c["cis"]} for c in items],
                }
                op = self.queue(
                    db,
                    "transform",
                    "transform:" + request_id,
                    payload,
                    group_id=a["batch_id"] + ":" + a["supplier_id"],
                )
            db.execute(
                "UPDATE transformations SET state=?,reason=?,reviewer=?,op_id=? WHERE id=?",
                ("approved" if approve else "rejected", reason, actor, op, request_id),
            )
            audit(
                db,
                actor,
                "Одобрена трансформация" if approve else "Отклонена трансформация",
                a["id"],
                {"request": request_id, "reason": reason},
            )

    def archive(self, today=None):
        today = today or date.today()
        with self.store.transaction() as db:
            for d in rows(db, "SELECT * FROM documents WHERE status='done' AND NOT EXISTS (SELECT 1 FROM introduction_documents i WHERE i.doc_id=documents.id)"):
                dt = date.fromisoformat(d["completed"][:10])
                m = dt.month + 6
                y = dt.year + (m - 1) // 12
                m = (m - 1) % 12 + 1
                due = date(y, m, min(dt.day, monthrange(y, m)[1]))
                if today >= due:
                    db.execute(
                        "UPDATE documents SET status='archive' WHERE id=?", (d["id"],)
                    )
                    audit(db, "system", "Перемещено в архив", d["id"])

    def logistics_atks(
        self,
        *,
        q="",
        supplier="",
        status="",
        tnved="",
        date_from="",
        date_to="",
        archive=False,
    ):
        """Cross-owner ATK registry. Deliberately omits invoice payloads and full crypto."""
        result = []
        with self.store.read() as db:
            atks = rows(
                db,
                "SELECT a.*,b.created created,o.state operation_state,o.error operation_error,o.updated updated FROM atks a JOIN batches b ON b.id=a.batch_id JOIN operations o ON o.id=a.op_id WHERE a.state!='disaggregated' ORDER BY b.created DESC,a.id",
            )
            for a in atks:
                item = self._logistics_summary(db, a)
                if item["archived"] != archive:
                    continue
                if supplier and item["supplier_id"] != supplier:
                    continue
                if status and item["status"] != status:
                    continue
                if tnved and tnved not in item["tnved"]:
                    continue
                if date_from and item["created"][:10] < date_from:
                    continue
                if date_to and item["created"][:10] > date_to:
                    continue
                if (
                    q
                    and q.casefold()
                    not in " ".join([item["code"] or "", *item["invoices"]]).casefold()
                ):
                    continue
                result.append(item)
        return result

    def _logistics_summary(self, db, a, retry_id=None):
        canonical = self.canonical_supplier(db, a["supplier_id"])
        supplier = one(db, "SELECT name FROM suppliers WHERE id=?", (canonical,))
        docs = rows(
            db,
            "SELECT d.id,d.number,d.owner,d.status FROM documents d JOIN batch_docs b ON b.doc_id=d.id WHERE b.batch_id=? AND b.supplier_id=? ORDER BY d.number,d.id",
            (a["batch_id"], a["supplier_id"]),
        )
        # A supplier export can also contain applied supplements from other batches.
        group = a["batch_id"] + ":" + a["supplier_id"]
        files = rows(
            db,
            "SELECT id,name,kind,version,created,snapshot FROM artifacts WHERE group_id=? AND kind IN ('atk','result') ORDER BY version DESC,kind",
            (group,),
        )
        latest = max([f["version"] for f in files] or [0])
        current = [
            {k: v for k, v in f.items() if k != "snapshot"}
            for f in files
            if f["version"] == latest
        ]
        known = {d["id"] for d in docs}
        if files:
            for i in json.loads(files[0]["snapshot"]).get("documents", []):
                if i not in known:
                    d = one(
                        db,
                        "SELECT id,number,owner,status FROM documents WHERE id=?",
                        (i,),
                    )
                    if d:
                        docs.append(d)
                        known.add(i)
        stats = one(
            db,
            "SELECT COUNT(*) labels,COALESCE(SUM(c.quantity),0) units FROM atk_versions v JOIN json_each(v.composition) j JOIN codes c ON c.id=j.value WHERE v.atk_id=? AND v.version=?",
            (a["id"], a["version"]),
        )
        op = one(
            db, "SELECT state,error,updated FROM operations WHERE id=?", (a["op_id"],)
        )
        transform = one(
            db,
            "SELECT t.state,t.created,o.state operation_state,o.error FROM transformations t LEFT JOIN operations o ON o.id=t.op_id WHERE t.atk_id=? AND t.state IN ('approval','approved','processing') ORDER BY t.created DESC LIMIT 1",
            (a["id"],),
        )
        held = self.group_stopped(db, group)
        rework = one(db, "SELECT doc_id FROM cargo_reworks WHERE group_id=?", (group,))
        error = (
            ("Обработка остановлена: накладная " + held["number"])
            if held
            else ((transform["error"] if transform else None) or op["error"])
        )
        state = (
            "stopped"
            if held
            else "attention"
            if error
            else (
                "transforming"
                if transform
                else ("done" if a["state"] == "done" else "processing")
            )
        )
        if rework or a["state"] == "disaggregated":
            state = "stopped"
            current = []
        group_pending = one(
            db,
            "SELECT x.id FROM atks x JOIN operations o ON o.id=x.op_id "
            "WHERE x.batch_id=? AND x.supplier_id=? AND (x.state!='done' OR o.state!='done' "
            "OR COALESCE(o.error,'')!='' OR EXISTS (SELECT 1 FROM transformations t "
            "WHERE t.atk_id=x.id AND t.state IN ('approval','approved','processing'))) LIMIT 1",
            (a["batch_id"], a["supplier_id"]),
        )
        introduction = one(db, "SELECT o.id,o.state,o.error,o.updated FROM introduction_atks i JOIN operations o ON o.id=i.op_id WHERE i.atk_id=?", (a["id"],))
        if introduction and introduction["id"] != retry_id and not held:
            op = introduction
            error = introduction["error"]
            state = "attention" if error else "done" if introduction["state"] == "done" else "processing"
        batch = one(db, "SELECT created FROM batches WHERE id=?", (a["batch_id"],))
        return {
            "id": a["id"],
            "code": a["code"],
            "supplier_id": canonical,
            "supplier": supplier["name"],
            "tnved": a["tnved"],
            "version": a["version"],
            "status": state,
            "operation_state": (transform["operation_state"] or transform["state"])
            if transform
            else op["state"],
            "error": error,
            "created": batch["created"],
            "updated": op["updated"],
            "labels": stats["labels"],
            "units": stats["units"],
            "documents": [
                {
                    **d,
                    "stopped": bool(self.document_stopped(db, d["id"])),
                    "introduction": one(db, "SELECT o.id,o.state,o.error,o.external_id FROM introduction_documents i JOIN operations o ON o.id=i.op_id WHERE i.doc_id=?", (d["id"],)),
                    "can_complete": not one(db, "SELECT op_id FROM introduction_documents WHERE doc_id=? AND op_id IS NOT ?", (d["id"], retry_id)) and d["status"] == "done"
                    and state == "done"
                    and not group_pending
                    and op["state"] == "done"
                    and {"atk", "result"}.issubset({f["kind"] for f in current}),
                }
                for d in docs
            ],
            "invoices": [d["number"] for d in docs],
            "owners": sorted({d["owner"] for d in docs}),
            "archived": bool(docs) and all(d["status"] == "archive" for d in docs),
            "files": current,
            "group_id": group,
            "download_ready": any(f["kind"] == "atk" for f in current)
            and any(f["kind"] == "result" for f in current),
        }

    def logistics_complete(self, doc_id, actor):
        raise Conflict("Для завершения накладной выполните ввод в оборот «Импорт с ФТС»")

    def introduction_scope(self, db, doc_id, retry_id=None):
        if not one(db, "SELECT id FROM documents WHERE id=?", (doc_id,)):
            raise PermissionError("Накладная недоступна")
        # Whole ATKs must be sent as declared to FTS. Include all connected
        # invoices and sibling ATKs, including supplements from other batches.
        doc_ids, selected = {doc_id}, {}
        summaries = [(a, self._logistics_summary(db, a, retry_id)) for a in rows(db, "SELECT * FROM atks WHERE state!='disaggregated'")]
        while True:
            previous = (len(doc_ids), len(selected))
            for a, summary in summaries:
                if doc_ids.intersection(d["id"] for d in summary["documents"]):
                    selected[a["id"]] = (a, summary)
                    doc_ids.update(d["id"] for d in summary["documents"])
            if previous == (len(doc_ids), len(selected)):
                break
        documents = [one(db, "SELECT id,number,status FROM documents WHERE id=?", (i,)) for i in sorted(doc_ids)]
        if not selected or any(d["status"] != "done" or self.document_stopped(db, d["id"]) for d in documents):
            raise Conflict("Для ввода в оборот нужны готовые, действующие накладные с АТК")
        if any(not summary["download_ready"] or summary["status"] != "done" or
               summary["operation_state"] != "done" or
               not all(d["can_complete"] for d in summary["documents"])
               for a, summary in selected.values()):
            raise Conflict("Дождитесь готовности всех АТК и файлов; проверьте операции ввода в оборот")
        codes = []
        atks = []
        for a, summary in selected.values():
            members = rows(db, "SELECT c.* FROM atk_versions v JOIN json_each(v.composition) j JOIN codes c ON c.id=j.value WHERE v.atk_id=? AND v.version=? ORDER BY c.id", (a["id"], a["version"]))
            if not members or any(c["doc_id"] not in doc_ids or c["atk_id"] != a["id"] or c["external_status"] != "APPLIED" for c in members):
                raise Conflict("Состав АТК изменился или содержит неподходящие КМ")
            for c in members:
                if (not re.fullmatch(r"[0-9]{10}", c["tnved"] or "") or c["tnved"] != a["tnved"]
                        or not one(db, "SELECT id FROM lines WHERE doc_id=? AND pn=? AND gtin=? AND quantity=? AND tnved=?",
                                   (c["doc_id"], c["pn"], c["gtin"], c["quantity"], c["tnved"]))):
                    raise Conflict("Каждому КМ должен соответствовать полный 10-значный ТН ВЭД строки накладной и АТК")
            codes.extend(members)
            atks.append({"id": a["id"], "code": a["code"], "version": a["version"]})
        expected = {c["id"] for i in doc_ids for c in rows(db, "SELECT id FROM codes WHERE doc_id=?", (i,))}
        if expected != {c["id"] for c in codes} or len(codes) != len(expected):
            raise Conflict("Не все КМ накладных входят в актуальные АТК")
        lines = {}
        for c in codes:
            key = (c["doc_id"], c["pn"], c["gtin"], c["quantity"], c["tnved"])
            lines.setdefault(key, {"id": c["id"], "doc_id": c["doc_id"], "pn": c["pn"], "gtin": c["gtin"], "quantity": c["quantity"], "tnved": c["tnved"]})
        if retry_id and (
            doc_ids != {d["doc_id"] for d in rows(db, "SELECT doc_id FROM introduction_documents WHERE op_id=?", (retry_id,))}
            or set(selected) != {a["atk_id"] for a in rows(db, "SELECT atk_id FROM introduction_atks WHERE op_id=?", (retry_id,))}
        ):
            raise Conflict("Состав исходной операции изменился. Требуется сверка")
        snapshot = {"documents": documents, "atks": sorted(atks, key=lambda a: a["id"]),
                    "codes": [{k: c[k] for k in ("id", "cis", "doc_id", "pn", "gtin", "atk_id", "tnved")} for c in sorted(codes, key=lambda c: c["id"])]}
        if retry_id:
            snapshot["retry_id"] = retry_id
        return {"documents": documents, "atks": atks, "lines": list(lines.values()),
                "snapshot": sha256(dumps(snapshot).encode()).hexdigest()}, codes

    def introduction_retry_scope(self, db, doc_id, retry_id):
        op = one(db, "SELECT o.* FROM introduction_documents i JOIN operations o ON o.id=i.op_id WHERE i.doc_id=? AND o.id=?", (doc_id, retry_id))
        if not op or op["kind"] != "introduce" or op["state"] not in ("blocked", "preflight_blocked", "rejected"):
            raise Conflict("Исправление доступно только для текущей остановленной или отклонённой операции")
        if not op["external_id"] and not (op["state"] == "preflight_blocked" or
                (op["error"] or "").startswith(("ЧЗ: HTTP 400.", "ЧЗ: HTTP 422."))):
            raise Conflict("Нет подтверждения безопасного повтора. Сверьте операцию в ЛК ЧЗ")
        self.require_operation_active(db, op)
        scope, codes = self.introduction_scope(db, doc_id, retry_id)
        payload = json.loads(op["payload"])
        original = {c["cis"]: (a["atk"], c["tn_ved"], c["production_country_code"])
                    for a in payload["products_list"] for c in a["children"]}
        atks = {a["id"]: a["code"] for a in scope["atks"]}
        if (payload["trade_participant_inn"] != self.config()["inn"] or
                set(original) != {c["cis"] for c in codes} or
                len(original) != sum(len(a["children"]) for a in payload["products_list"]) or
                any(original[c["cis"]][:2] != (atks[c["atk_id"]], c["tnved"]) for c in codes)):
            raise Conflict("Исходные КМ, АТК или ИНН изменились. Требуется сверка")
        by_key = defaultdict(set)
        for c in codes:
            by_key[(c["doc_id"], c["pn"], c["gtin"], c["quantity"], c["tnved"])].add(original[c["cis"]][2])
        scope["previous"] = {"id": op["id"], "error": op["error"], "external_id": op["external_id"],
                             "declaration_number": payload["declaration_number"], "declaration_date": payload["declaration_date"]}
        for line in scope["lines"]:
            values = by_key[(line["doc_id"], line["pn"], line["gtin"], line["quantity"], line["tnved"])]
            line["country"] = next(iter(values)) if len(values) == 1 else ""
        return scope, codes, op

    def introduction_preview(self, doc_id, retry_id=None):
        with self.store.read() as db:
            if retry_id:
                scope, _, _ = self.introduction_retry_scope(db, doc_id, retry_id)
            else:
                scope, _ = self.introduction_scope(db, doc_id)
            return scope

    def introduce(self, doc_id, actor, number, declaration_date, countries, snapshot, retry_id=None):
        number = number.strip()
        try:
            dt = date.fromisoformat(declaration_date)
        except (ValueError, TypeError):
            raise ValueError("Укажите дату ДТ в формате ГГГГ-ММ-ДД")
        if (not re.fullmatch(r"[0-9]{8}/[0-9]{6}/[0-9]{7}", number)
                or number.split("/")[1] != dt.strftime("%d%m%y")
                or not date(2000, 1, 1) <= dt <= date.today()):
            raise ValueError("Проверьте номер ДТ (XXXXXXXX/ДДММГГ/XXXXXXX) и дату регистрации")
        previous = None
        if retry_id:
            with self.store.read() as db:
                scope, _, previous = self.introduction_retry_scope(db, doc_id, retry_id)
            if snapshot != scope["snapshot"]:
                raise Conflict("Состав изменился. Откройте форму исправления заново")
            self.gateway.verify_introduction_retry(previous)
        with self.store.transaction() as db:
            if retry_id:
                scope, codes, current = self.introduction_retry_scope(db, doc_id, retry_id)
                if any(current[k] != previous[k] for k in ("state", "external_id", "updated", "error", "sha256")):
                    raise Conflict("Операция изменилась. Повторите сверку")
            else:
                scope, codes = self.introduction_scope(db, doc_id)
            if snapshot != scope["snapshot"]:
                raise Conflict("Состав изменился. Откройте форму ввода в оборот заново")
            if set(countries) != {line["id"] for line in scope["lines"]}:
                raise ValueError("Укажите страну производства для каждой строки")
            if any(not isinstance(v, str) or not re.fullmatch(r"[0-9]{3}", v) or v == "000" for v in countries.values()):
                raise ValueError("Страна производства: трёхзначный числовой код ОКСМ, например 156 — Китай")
            country_map = {(l["doc_id"], l["pn"], l["gtin"], l["quantity"], l["tnved"]): countries[l["id"]] for l in scope["lines"]}
            payload = {"trade_participant_inn": self.config()["inn"],
                       "declaration_number": number, "declaration_date": dt.isoformat(),
                       "products_list": [{"atk": a["code"], "children": [
                           {"cis": c["cis"], "tn_ved": c["tnved"], "production_country_code": country_map[(c["doc_id"], c["pn"], c["gtin"], c["quantity"], c["tnved"])]}
                           for c in codes if c["atk_id"] == a["id"]]} for a in scope["atks"]]}
            if not payload["trade_participant_inn"]:
                raise ValueError("Настройте ИНН организации перед отправкой")
            retry_key = (f"introduce:retry:{retry_id}:" if retry_id else "introduce:") + uid()
            op = self.queue(db, "introduce", retry_key, payload, doc_id)
            if retry_id:
                # Preserve the signed original and its error, but retire it from all queues.
                db.execute("UPDATE operations SET state='cancelled',updated=? WHERE id=?", (now(), retry_id))
                db.execute("DELETE FROM introduction_documents WHERE op_id=?", (retry_id,))
                db.execute("DELETE FROM introduction_atks WHERE op_id=?", (retry_id,))
                audit(db, actor, "Исправление отклонённого ввода в оборот", doc_id,
                      {"previous_operation": retry_id, "new_operation": op, "previous_external_id": previous["external_id"],
                       "previous_error": previous["error"], "previous_payload_sha": previous["sha256"]})
            for d in scope["documents"]:
                db.execute("INSERT INTO introduction_documents VALUES(?,?)", (d["id"], op))
                audit(db, actor, "Подготовлен ввод в оборот. Импорт с ФТС", d["id"],
                      {"operation": op, "declaration_number": number, "declaration_date": dt.isoformat(), "documents": scope["documents"]})
            for a in scope["atks"]:
                db.execute("INSERT INTO introduction_atks VALUES(?,?)", (a["id"], op))
            return {"id": op, "state": "signing"}

    def require_atk_not_introducing(self, db, atk_id):
        if one(db, "SELECT op_id FROM introduction_atks WHERE atk_id=?", (atk_id,)):
            raise Conflict("АТК закреплён за вводом в оборот; изменение состава запрещено")

    def logistics_atk(self, atk_id):
        with self.store.read() as db:
            a = one(db, "SELECT * FROM atks WHERE id=?", (atk_id,))
            if not a:
                raise PermissionError("АТК недоступен")
            result = self._logistics_summary(db, a)
            result["codes"] = rows(
                db,
                "SELECT c.cis,c.pn,c.quantity,c.tnved FROM atk_versions v JOIN json_each(v.composition) j JOIN codes c ON c.id=j.value WHERE v.atk_id=? AND v.version=? ORDER BY c.pn,c.cis",
                (atk_id, a["version"]),
            )
            result["history_files"] = rows(
                db,
                "SELECT id,name,kind,version,created FROM artifacts WHERE group_id=? AND kind IN ('atk','result') ORDER BY version DESC,kind",
                (result["group_id"],),
            )
            return result

    def logistics_download(self, atk_ids, *, with_filename=False):
        if not atk_ids or len(atk_ids) > 200:
            raise ValueError("Выберите от 1 до 200 АТК")
        groups = {}
        invoice_numbers = set()
        # Capture complete file selection and invoice numbers in one DB snapshot.
        with self.store.read() as db:
            for atk_id in sorted(set(atk_ids)):
                a = one(db, "SELECT * FROM atks WHERE id=?", (atk_id,))
                if not a:
                    raise PermissionError("АТК недоступен")
                summary = self._logistics_summary(db, a)
                if not summary["download_ready"]:
                    raise Conflict("Не все выбранные АТК имеют готовый комплект файлов")
                group = summary["group_id"]
                if group not in groups:
                    groups[group] = [
                        (
                            f["name"],
                            one(
                                db,
                                "SELECT content FROM artifacts WHERE id=?",
                                (f["id"],),
                            )["content"],
                        )
                        for f in summary["files"]
                    ]
                    # Shared ATK/RESULT files can cover several invoices.
                    invoice_numbers.update(summary["invoices"])
        if not invoice_numbers:
            raise Conflict("Для комплекта АТК не найдены номера накладных")
        filename = safe_name(
            "АТК-и-RESULT-" + "-".join(sorted(invoice_numbers)), limit=165
        ) + ".zip"
        buf = BytesIO()
        filenames = set()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            for files in groups.values():
                # Flat archive: two Excel workbooks per supplier group.
                # If two groups have identically named exports, preserve BOTH.
                for name, content in files:
                    clean_name = safe_name(name, limit=240)
                    unique_name = clean_name
                    suffix = 2
                    while unique_name in filenames:
                        stem, ext = clean_name.rsplit(".", 1)
                        unique_name = safe_name(f"{stem}-{suffix}.{ext}")
                        suffix += 1
                    filenames.add(unique_name)
                    archive.writestr(unique_name, content)
        return (buf.getvalue(), filename) if with_filename else buf.getvalue()


