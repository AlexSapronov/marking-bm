"""Live clients only. Injectable HTTP transport is used by tests, never runtime modes."""

import base64
import json
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID
import httpx
from .db import dumps


class RemoteError(Exception):
    def __init__(self, message, uncertain=False, status_code=None):
        super().__init__(message)
        self.uncertain = uncertain
        self.status_code = status_code


class ReportRejected(ValueError):
    """SÚZ explicitly rejected a report; a new report ID is required for retry."""


class ReportPartiallyProcessed(ValueError):
    """SÚZ completed a report with mixed results; reconcile CIS before retry."""


def report_rejection_message(response):
    # Read only bounded text from a known rejected report status. Never echo
    # arbitrary upstream bodies, which may contain confidential fields.
    fragments = []
    def walk(value, depth=0):
        if depth > 6 or len(fragments) >= 60:
            return
        if isinstance(value, str):
            fragments.append(value[:2000])
        elif isinstance(value, dict):
            for key in ("error", "errors", "message", "errorMessage",
                        "bufferErrors", "buffers", "reportErrors", "description"):
                if key in value:
                    walk(value[key], depth + 1)
            for value2 in list(value.values())[:15]:
                if isinstance(value2, (dict, list)):
                    walk(value2, depth + 1)
        elif isinstance(value, list):
            for item in value[:25]:
                walk(item, depth + 1)
    walk(response)
    details = " ".join(fragments).lower()
    if ("не найдена карточка товара" in details
            or "отсутствует карточка товара" in details
            or ("буфер для gtin" in details and "нет прав" in details)):
        gtins = sorted(set(re.findall(r"(?<!\d)\d{14}(?!\d)", details)))[:10]
        suffix = " GTIN: " + ", ".join(gtins) + "." if gtins else ""
        return (
            "Карточка в Национальном каталоге ещё не готова или нет прав "
            "на этот GTIN. Попробуйте сформировать отчёт позже "
            "или свяжитесь с ответственным." + suffix
        )
    return "Отчёт отклонён СУЗ. Проверьте причину в ЛК ЧЗ перед повторной отправкой."


def missing_fts_response_error(document):
    """Match the explicit terminal CRPT error for a missing FTS response."""
    fragments = []

    def walk(value, depth=0):
        if depth > 6 or len(fragments) >= 60:
            return
        if isinstance(value, str):
            fragments.append(value[:2000])
        elif isinstance(value, dict):
            for child in list(value.values())[:20]:
                if isinstance(child, (dict, list, str)):
                    walk(child, depth + 1)
        elif isinstance(value, list):
            for child in value[:25]:
                walk(child, depth + 1)

    if isinstance(document, dict):
        for key in ("errors", "commonErrors", "error", "errorMessage", "message", "description"):
            if key in document:
                walk(document[key])
    details = re.sub(r"\s+", " ", " ".join(fragments)).casefold()
    return re.search(r"отсутствует\s+ответ\s+от\s+фтс", details) is not None


class Gateway:
    def __init__(self, settings, config, transport=None):
        self.settings, self.config, self.transport = settings, config, transport

    def token_ready(self, kind, *, margin=300):
        """Only send requests when a saved access token remains valid.

        Absent/invalid expiry metadata is treated as expired rather than
        attempting a potentially costly mutation with an invalid token.
        """
        entry = self.settings.secrets().get(kind) or {}
        if not entry.get("token"):
            return False
        try:
            expires = entry.get("expires")
            limit = (
                datetime.fromisoformat(expires.replace("Z", "+00:00"))
                if expires else
                datetime.fromisoformat(entry["acquired"].replace("Z", "+00:00"))
                + timedelta(hours=9)
            )
            if limit.tzinfo is None:
                limit = limit.replace(tzinfo=timezone.utc)
            return limit > datetime.now(timezone.utc) + timedelta(seconds=margin)
        except (ValueError, TypeError, KeyError, AttributeError):
            return False

    def request(
        self,
        method,
        url,
        *,
        body=None,
        params=None,
        oms=False,
        mutating=False,
        signature=None,
        auth=False,
    ):
        headers = {"Accept": "application/json"}
        if not auth:
            kind = "oms" if oms else "true"
            token = self.settings.secrets().get(kind, {}).get("token")
            if not token:
                raise ValueError(
                    "Обновите доступ к " + ("СУЗ" if oms else "ГИС МТ") + " в админке"
                )
            headers["clientToken" if oms else "Authorization"] = (
                token if oms else "Bearer " + token
            )
        if body is not None:
            headers["Content-Type"] = "application/json;charset=UTF-8"
        if signature:
            headers["X-Signature"] = signature
        if oms:
            params = {"omsId": self.config()["oms_id"], **(params or {})}
        if mutating and not self.settings.send_enabled:
            raise ValueError("Отправка операций отключена администратором сервера")
        try:
            with httpx.Client(
                timeout=httpx.Timeout(40, connect=10),
                transport=self.transport,
                follow_redirects=False,
            ) as client:
                r = client.request(
                    method, url, content=body, params=params, headers=headers
                )
        except httpx.HTTPError as e:
            raise RemoteError(
                "Нет подтверждения от ЧЗ" if mutating else "ЧЗ недоступен", mutating
            ) from e
        if r.status_code not in (200, 201):
            # Do not echo external messages: responses may contain signatures/tokens.
            raise RemoteError(
                f"ЧЗ: HTTP {r.status_code}. Проверьте права и состояние операции в ЛК.",
                mutating and (r.status_code >= 500 or r.status_code in (408, 409, 429)),
                status_code=r.status_code,
            )
        try:
            return r.json()
        except ValueError:
            if re.fullmatch(r"[0-9a-fA-F-]{36}", r.text.strip()):
                return r.text.strip()
            raise RemoteError("Нераспознанный ответ ЧЗ", mutating)

    def oms(self, path, **kwargs):
        return self.request(
            "POST" if kwargs.get("body") is not None else "GET",
            self.settings.oms_url + "/api/v3/" + path,
            oms=True,
            **kwargs,
        )

    def info(self, cises):
        result = {}
        for i in range(0, len(cises), 1000):
            expected = cises[i : i + 1000]
            r = self.request(
                "POST",
                self.settings.true_url + "/api/v3/true-api/cises/info",
                body=dumps(expected).encode(),
                params={"pg": "radio"},
            )
            if not isinstance(r, list):
                raise ValueError("Неверный ответ проверки КМ")
            for item in r:
                if (
                    not isinstance(item, dict)
                    or item.get("errorCode")
                    or item.get("errorMessage")
                ):
                    raise ValueError("ЧЗ не подтвердил сведения обо всех КМ")
                ci = item.get("cisInfo", {})
                cis = ci.get("requestedCis", ci.get("cis"))
                if cis not in expected or cis in result:
                    raise ValueError("ЧЗ вернул другой или повторный КМ")
                result[cis] = ci
            if not all(c in result for c in expected):
                raise ValueError("ЧЗ не вернул все запрошенные КМ")
        return result

    def verify(self, codes, status, *, aggregate=False, parent=None, allow_tnved_mismatch=False):
        info = self.info([c["cis"] for c in codes])
        for code in codes:
            ci = info[code["cis"]]
            if ci.get("status") != status or ci.get("ownerInn") != self.config()["inn"]:
                raise ValueError(
                    "Статус или собственник КМ в ЧЗ не соответствует операции"
                )
            if aggregate:
                if ci.get("emissionType") != "FOREIGN" or ci.get("statusEx") not in (
                    None,
                    "EMPTY",
                    "FTS_RESPOND_NOT_OK",
                ):
                    raise ValueError("ЧЗ не разрешает включение КМ в АТК")
                if ci.get("parent") not in (None, "", parent):
                    raise ValueError("КМ уже входит в другой агрегат")
                if not allow_tnved_mismatch and ci.get("tnVedEaes") != code["tnved"]:
                    actual = ci.get("tnVedEaes")
                    if actual is None or actual == "":
                        received = "не заполнен (ЧЗ не вернул полный код)"
                    elif isinstance(actual, str):
                        received = repr(actual[:80])
                    else:
                        received = f"{str(actual)[:80]} (тип {type(actual).__name__})"
                    raise ValueError(
                        "ЧЗ не подтвердил полный ТН ВЭД для КМ. "
                        f"PN: {code.get('pn') or 'не указан'}; GTIN: {code['gtin']}; "
                        f"в накладной: {code['tnved']}; в ЧЗ: {received}. "
                        "Сверьте ТН ВЭД карточки товара и конкретного КМ в ЧЗ. "
                        "После исправления повторите предпроверку; новый заказ КМ не требуется."
                    )
        return info

    @staticmethod
    def mutation_id(value):
        # The request already reached the external API. Invalid response IDs do
        # not prove rejection and must never turn into a retryable validation error.
        if not isinstance(value, str):
            raise RemoteError("ЧЗ не подтвердил ID отправленной операции. Нужна сверка с ЛК", True)
        try:
            return str(UUID(value))
        except (ValueError, TypeError, AttributeError) as error:
            raise RemoteError("ЧЗ вернул некорректный ID отправленной операции. Нужна сверка с ЛК", True) from error

    def submit(self, op):
        kind = op["kind"]
        payload = op["payload"].encode()
        sig = op.get("signature")
        if kind in ("auth_true", "auth_oms"):
            challenge = json.loads(op["payload"])
            path = "/api/v3/true-api/auth/simpleSignIn"
            if kind == "auth_oms":
                path += "/" + self.config()["oms_connection"]
            body = {"uuid": challenge["uuid"], "data": sig, "inn": self.config()["inn"]}
            if kind == "auth_true":
                body["unitedToken"] = True
            r = self.request(
                "POST",
                self.settings.true_url + path,
                body=dumps(body).encode(),
                auth=True,
                mutating=True,
            )
            token = (
                r.get("token" if kind == "auth_oms" else "uuidToken")
                if isinstance(r, dict)
                else None
            )
            if not token:
                raise RemoteError("ЧЗ не выдал токен", True)
            self.settings.save_token(
                "oms" if kind == "auth_oms" else "true", token, r.get("expireDate")
            )
            return {
                "id": op["id"],
                "complete": True,
                "receipt": {"authorized": True, "expires": r.get("expireDate")},
            }
        if kind == "order":
            r = self.oms("order", body=payload, signature=sig, mutating=True)
            key = "orderId"
        elif kind == "report":
            r = self.oms("utilisation", body=payload, signature=sig, mutating=True)
            key = "reportId"
        elif kind == "fetch":
            r = self.oms("codes", params=json.loads(op["payload"]), mutating=True)
            if (
                not isinstance(r, dict)
                or not r.get("blockId")
                or not isinstance(r.get("codes"), list)
            ):
                raise RemoteError("Не подтверждено получение блока КМ", True)
            return {"id": r["blockId"], "complete": True, "receipt": r}
        elif kind in ("atk", "transform", "disaggregate", "introduce"):
            body = {
                "document_format": "MANUAL",
                "product_document": base64.b64encode(payload).decode(),
                "type": {"atk": "ATK_AGGREGATION", "transform": "ATK_TRANSFORMATION",
                         "disaggregate": "ATK_DISAGGREGATION", "introduce": "LP_FTS_INTRODUCE"}[kind],
                "signature": sig,
            }
            r = self.request(
                "POST",
                self.settings.true_url + "/api/v3/true-api/lk/documents/create",
                body=dumps(body).encode(),
                params={"pg": "radio"},
                mutating=True,
            )
            if not isinstance(r, str):
                raise RemoteError("Не подтверждён ID документа ГИС МТ", True)
            return {"id": self.mutation_id(r), "complete": False}
        else:
            raise ValueError("Недопустимый тип операции")
        if not isinstance(r, dict) or not r.get(key):
            raise RemoteError("ЧЗ не подтвердил ID операции", True)
        return {"id": self.mutation_id(r[key]), "complete": False}

    def verify_introduction_retry(self, op, *, check_codes=True):
        """Verify the source document and, optionally, the unchanged original code set."""
        payload = json.loads(op["payload"])
        products = payload["products_list"]
        cises = [c["cis"] for a in products for c in a["children"]]
        terminal = None
        allow_fts_control = False
        if op["external_id"]:
            ext = op["external_id"]
            r = self.request("GET", self.settings.true_url + f"/api/v4/true-api/doc/{ext}/info",
                             params={"pg": "radio", "body": "true", "content": "true"})
            if not isinstance(r, list) or len(r) != 1 or r[0].get("number") != ext:
                raise ValueError("ЧЗ не подтвердил исходный документ; повтор запрещён")
            document = r[0]
            terminal = document.get("status")
            if terminal not in ("CHECKED_NOT_OK", "PARSE_ERROR", "CHECKED_OK"):
                raise ValueError("ЧЗ не подтвердил завершение обработки исходного документа")
            # FTS_CONTROL is retryable only when ЧЗ has terminally rejected this
            # exact document because the response from ФТС was absent.
            allow_fts_control = (
                terminal == "CHECKED_NOT_OK"
                and missing_fts_response_error(document)
            )
        # The worker calls this again immediately before dispatch, but current
        # code statuses are checked separately by worker.preflight(). Avoid
        # requiring the previous statusEx snapshot to remain unchanged.
        if not check_codes:
            return allow_fts_control
        info = self.info(cises + [a["atk"] for a in products])
        inn = self.config()["inn"]
        allowed_status_ex = (None, "EMPTY", "FTS_RESPOND_NOT_OK")
        if allow_fts_control:
            allowed_status_ex += ("FTS_CONTROL",)
        if any(ci.get("status") != "APPLIED" or ci.get("ownerInn") != inn
               or ci.get("statusEx") not in allowed_status_ex for ci in info.values()):
            raise ValueError("Не все КМ и АТК готовы к повторному вводу. Возможен ввод через ЛК ЧЗ или ожидание ФТС; требуется сверка")
        if any(info[c["cis"]].get("parent") != a["atk"] or info[c["cis"]].get("emissionType") != "FOREIGN"
               for a in products for c in a["children"]):
            raise ValueError("Состав АТК в ЧЗ изменился; повтор запрещён")
        if terminal == "CHECKED_OK" and not any(info[cis].get("statusEx") == "FTS_RESPOND_NOT_OK" for cis in cises):
            raise ValueError("Документ принят, отрицательное решение ФТС не подтверждено; повтор запрещён")
        return allow_fts_control

    def poll(self, op):
        ext = op["external_id"]
        kind = op["kind"]
        if kind == "order":
            r = self.oms("order/status", params={"orderId": ext})
            if not isinstance(r, list):
                raise ValueError("Неверный ответ статуса заказа")
            if any(x.get("bufferStatus") == "REJECTED" for x in r):
                raise ValueError("Заказ отклонён СУЗ")
            return {"complete": False, "buffers": r, "receipt": r}
        if kind == "report":
            r = self.oms("report/info", params={"reportId": ext})
            if r.get("reportId") != ext:
                raise ValueError("Ответ относится к другому отчёту")
            status = r.get("reportStatus")
            # OMS v3 uses ERROR/FAILED for a fully rejected report, and PARTIALLY
            # when only some codes were applied. REJECTED is retained for
            # compatibility with older installations.
            if status in ("ERROR", "FAILED", "REJECTED"):
                raise ReportRejected(report_rejection_message(r))
            if status in ("PARTIALLY", "PARTIALLY_PROCESSED"):
                raise ReportPartiallyProcessed(
                    "Отчёт обработан частично: часть КМ нанесена, часть отклонена. "
                    "Проверьте результаты в СУЗ и повторите только отклонённые КМ "
                    "после проверки карточек в НК."
                )
            if status in ("IN_PROCESS", "PENDING", "SENT", "CHECK", "PROCESSING"):
                return {"complete": False, "receipt": r}
            if status != "SUCCESS":
                raise ValueError(
                    "СУЗ вернула неизвестный статус отчёта: "
                    + str(status)[:40] + ". Нужна сверка в ЛК ЧЗ."
                )
            rec = self.oms("receipts/receipt", params={"resultDocId": ext})
            results = rec.get("results", [])
            if not results or any(
                x.get("resultDocId") != ext
                or x.get("state") != "SUCCESS"
                or x.get("code") != 0
                for x in results
            ):
                raise ValueError("Нет окончательной успешной квитанции отчёта")
            return {"complete": True, "receipt": rec}
        if kind in ("atk", "transform", "disaggregate", "introduce"):
            r = self.request(
                "GET",
                self.settings.true_url + f"/api/v4/true-api/doc/{ext}/info",
                params={"pg": "radio", "body": "true", "content": "true"},
            )
            if not isinstance(r, list) or len(r) != 1 or r[0].get("number") != ext:
                raise ValueError("ЧЗ не подтвердил документ")
            doc = r[0]
            if (
                doc.get("errors")
                or doc.get("commonErrors")
                or doc.get("status") in ("CHECKED_NOT_OK", "PARSE_ERROR")
            ):
                raise ValueError("Документ ГИС МТ обработан с ошибкой")
            if doc.get("status") != "CHECKED_OK":
                return {"complete": False, "receipt": r}
            return {"complete": True, "receipt": r}
        raise ValueError("Проверка для данного типа не предусмотрена")

    def blocks(self, payload):
        r = self.oms(
            "order/codes/blocks",
            params={"orderId": payload["orderId"], "gtin": payload["gtin"]},
        )
        if (
            not isinstance(r, dict)
            or r.get("orderId") != payload["orderId"]
            or r.get("gtin") != payload["gtin"]
            or not isinstance(r.get("blocks"), list)
        ):
            raise ValueError("ЧЗ не подтвердил список блоков заказа")
        return r["blocks"]

    def recover_block(self, block_id):
        r = self.oms("order/codes/retry", params={"blockId": block_id})
        if (
            not isinstance(r, dict)
            or r.get("blockId") != block_id
            or not isinstance(r.get("codes"), list)
        ):
            raise ValueError("ЧЗ не подтвердил восстановленный блок")
        return r

    def challenge(self):
        r = self.request(
            "GET", self.settings.true_url + "/api/v3/true-api/auth/key", auth=True
        )
        if (
            not isinstance(r, dict)
            or not isinstance(r.get("uuid"), str)
            or not isinstance(r.get("data"), str)
        ):
            raise ValueError("Неверный ответ авторизации")
        return r
