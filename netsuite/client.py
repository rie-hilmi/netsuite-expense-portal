"""
Thin client over NetSuite REST Web Services (record + SuiteQL) and RESTlets.

Use `get_client()` to obtain the active account's client (its NetSuite connection).
With AUTH_MODE="mock" a self-contained in-memory fake is returned so the
portal can be developed and demoed without a NetSuite account.
"""
import itertools
import logging
import re
import time
from urllib.parse import quote, urlencode

import requests
from django.conf import settings

from .auth import OAuth2ClientCredentials, account_host, token_based_auth
from .exceptions import NetSuiteError
from .integration_log import record_call

logger = logging.getLogger("netsuite")


class NetSuiteClient:
    PAGE_SIZE = 1000

    def __init__(self, account_id, auth, timeout=60):
        host = account_host(account_id)
        self.rest_base = f"https://{host}.suitetalk.api.netsuite.com/services/rest"
        self.restlet_base = f"https://{host}.restlets.api.netsuite.com/app/site/hosting/restlet.nl"
        self.session = requests.Session()
        self.session.auth = auth
        self.session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
        self.timeout = timeout

    # -- low level ----------------------------------------------------------
    def _request(self, method, url, **kwargs):
        """Every call to NetSuite goes through here and is written to IntegrationLog."""
        kwargs.setdefault("timeout", self.timeout)
        endpoint = url + ("?" + urlencode(kwargs["params"]) if kwargs.get("params") else "")
        started = time.monotonic()
        resp, error = None, ""
        try:
            resp = self.session.request(method, url, **kwargs)
            if resp.status_code >= 400:
                err = self._error_from_response(resp)
                error = str(err)
                raise err
            return resp
        except requests.RequestException as exc:
            error = f"Could not reach NetSuite: {exc}"
            raise NetSuiteError(error) from exc
        finally:
            location = resp.headers.get("Location", "") if resp is not None else ""
            match = re.search(r"/(\d+)$", location)
            record_call(
                direction="outbound", method=method, endpoint=endpoint, payload=kwargs.get("json"),
                response_status=resp.status_code if resp is not None else None,
                response_body=(resp.text if resp is not None else "") or (f"Location: {location}" if location else ""),
                success=resp is not None and resp.status_code < 400,
                error=error, duration_ms=int((time.monotonic() - started) * 1000),
                ns_record_id=match.group(1) if match else "",
            )

    @staticmethod
    def _error_from_response(resp):
        details = []
        message = f"NetSuite returned HTTP {resp.status_code}"
        try:
            body = resp.json()
            details = body.get("o:errorDetails", [])
            if details:
                message += ": " + "; ".join(d.get("detail", "") for d in details)
            elif "title" in body:
                message += f": {body['title']}"
        except ValueError:
            message += f": {resp.text[:500]}"
        return NetSuiteError(message, status_code=resp.status_code, details=details)

    # -- SuiteQL --------------------------------------------------------------
    def suiteql(self, query: str):
        """Yield every row of a SuiteQL query, following pagination."""
        url = f"{self.rest_base}/query/v1/suiteql"
        for offset in itertools.count(0, self.PAGE_SIZE):
            resp = self._request(
                "POST",
                url,
                params={"limit": self.PAGE_SIZE, "offset": offset},
                json={"q": query},
                headers={"Prefer": "transient"},
            )
            data = resp.json()
            yield from data.get("items", [])
            if not data.get("hasMore"):
                break

    # -- Records --------------------------------------------------------------
    def upsert_record(self, record_type: str, external_id: str, body: dict, replace_sublists=()):
        """Create or update a record identified by external ID. Returns its internal ID."""
        url = f"{self.rest_base}/record/v1/{record_type}/eid:{quote(external_id, safe='')}"
        params = {"replace": ",".join(replace_sublists)} if replace_sublists else None
        resp = self._request("PUT", url, json=body, params=params)
        location = resp.headers.get("Location", "")
        match = re.search(r"/(\d+)$", location)
        if match:
            return match.group(1)
        record = self.get_record(record_type, f"eid:{external_id}", fields=["id"])
        internal_id = str(record.get("id") or "")
        if not internal_id.isdigit():
            raise NetSuiteError(f"NetSuite did not return an internal ID for {record_type} {external_id}.")
        return internal_id

    def patch_record(self, record_type: str, record_id: str, body: dict):
        """Update some fields of an existing record."""
        url = f"{self.rest_base}/record/v1/{record_type}/{quote(str(record_id), safe=':')}"
        self._request("PATCH", url, json=body)

    def get_record(self, record_type: str, record_id: str, fields=None):
        url = f"{self.rest_base}/record/v1/{record_type}/{quote(str(record_id), safe=':')}"
        params = {"fields": ",".join(fields)} if fields else None
        return self._request("GET", url, params=params).json()

    # -- Metadata -----------------------------------------------------------
    SCHEMA = {"Accept": "application/schema+json"}

    def record_fields(self, record_type="expensereport"):
        """
        Custom fields of a record type, from NetSuite's metadata catalog:
        {"header": [{"id", "label", "type"}], "line": [...]} (line = the expense sublist).
        """
        url = f"{self.rest_base}/record/v1/metadata-catalog/{record_type}"
        schema = self._request("GET", url, headers=self.SCHEMA).json()
        props = schema.get("properties", {})
        items = props.get("expense", {}).get("properties", {}).get("items", {}).get("items", {})
        if "$ref" in items:   # the sublist line is described separately
            items = self._request("GET", items["$ref"], headers=self.SCHEMA).json()
        return {"header": _custom_props(props, "custbody"),
                "line": _custom_props(items.get("properties", {}), "custcol")}

    # -- RESTlet ------------------------------------------------------------
    def call_restlet(self, script_id: str, deploy_id: str, payload: dict):
        resp = self._request(
            "POST", self.restlet_base, params={"script": script_id, "deploy": deploy_id}, json=payload
        )
        return resp.json()


def _ns_type(prop: dict) -> str:
    """NetSuite JSON-schema property -> portal custom field type."""
    kind, fmt = prop.get("type"), prop.get("format", "")
    if kind == "boolean":
        return "checkbox"
    if kind in ("number", "integer"):
        return "number"
    if kind == "object" or "$ref" in prop:
        return "list"
    if fmt in ("date", "date-time"):
        return "date"
    return "text"


def _custom_props(props: dict, prefix: str):
    return sorted(({"id": k, "label": v.get("title") or k, "type": _ns_type(v)}
                   for k, v in props.items() if k.startswith(prefix)), key=lambda f: f["label"].lower())


class MockNetSuiteClient:
    """In-memory stand-in for NetSuite used in development, demos and tests."""

    REFERENCE = {
        "currency": [
            {"id": "1", "name": "US Dollar", "symbol": "USD", "isinactive": "F"},
            {"id": "2", "name": "Euro", "symbol": "EUR", "isinactive": "F"},
            {"id": "3", "name": "Indonesian Rupiah", "symbol": "IDR", "isinactive": "F"},
        ],
        # 1 transactioncurrency = exchangerate basecurrency
        "currencyrate": [
            {"id": "501", "basecurrency": "1", "transactioncurrency": "2", "exchangerate": "1.08",
             "effectivedate": "2026-01-01"},
            {"id": "502", "basecurrency": "1", "transactioncurrency": "2", "exchangerate": "1.0950",
             "effectivedate": "2026-11-01"},
            {"id": "503", "basecurrency": "1", "transactioncurrency": "3", "exchangerate": "0.0000632",
             "effectivedate": "2026-01-01"},
            {"id": "504", "basecurrency": "3", "transactioncurrency": "1", "exchangerate": "15820",
             "effectivedate": "2026-01-01"},
            {"id": "505", "basecurrency": "3", "transactioncurrency": "2", "exchangerate": "17310",
             "effectivedate": "2026-01-01"},
        ],
        "customlist_cost_center": [
            {"id": "1", "name": "Head Office", "isinactive": "F"},
            {"id": "2", "name": "Sales East", "isinactive": "F"},
            {"id": "3", "name": "Sales West", "isinactive": "F"},
            {"id": "4", "name": "Old Branch", "isinactive": "T"},
        ],
        "customrecord_project": [
            {"id": "11", "name": "PRJ-104 ERP rollout", "isinactive": "F"},
            {"id": "12", "name": "PRJ-118 Jakarta warehouse", "isinactive": "F"},
        ],
        "customrecord_exp_txn_type": [
            {"id": "1", "name": "Reimbursement", "custrecord_exp_ett_kind": "reimbursement", "isinactive": "F"},
            {"id": "2", "name": "Petty Cash", "custrecord_exp_ett_kind": "petty_cash", "isinactive": "F"},
            {"id": "3", "name": "Cash Advance", "custrecord_exp_ett_kind": "cash_advance", "isinactive": "F"},
        ],
        "accountingperiod": [
            {"id": "301", "periodname": "Sep 2026", "startdate": "2026-09-01", "enddate": "2026-09-30",
             "closed": "T", "aplocked": "T", "alllocked": "T"},
            {"id": "302", "periodname": "Oct 2026", "startdate": "2026-10-01", "enddate": "2026-10-31",
             "closed": "F", "aplocked": "T", "alllocked": "F"},
            {"id": "303", "periodname": "Nov 2026", "startdate": "2026-11-01", "enddate": "2026-11-30",
             "closed": "F", "aplocked": "F", "alllocked": "F"},
            {"id": "304", "periodname": "Dec 2026", "startdate": "2026-12-01", "enddate": "2026-12-31",
             "closed": "F", "aplocked": "F", "alllocked": "F"},
        ],
        "subsidiary": [
            {"id": "1", "name": "Parent Company", "currency": "1", "tranprefix": "PC", "isinactive": "F"},
            {"id": "2", "name": "Indonesia Operations", "parent": "1", "currency": "3", "tranprefix": "ID", "isinactive": "F"},
        ],
        "department": [
            {"id": "1", "name": "Sales", "isinactive": "F"},
            {"id": "2", "name": "Engineering", "isinactive": "F"},
            {"id": "3", "name": "Finance", "isinactive": "F"},
            {"id": "4", "name": "Sales East", "parent": "1", "isinactive": "F"},
            {"id": "5", "name": "Sales West", "parent": "1", "isinactive": "F"},
        ],
        "classification": [
            {"id": "1", "name": "Product A", "isinactive": "F"},
            {"id": "2", "name": "Services", "isinactive": "F"},
        ],
        "location": [
            {"id": "1", "name": "Headquarters", "tranprefix": "HQ", "isinactive": "F"},
            {"id": "2", "name": "Jakarta Office", "tranprefix": "JKT", "isinactive": "F"},
            {"id": "3", "name": "Jakarta Warehouse", "parent": "2", "tranprefix": "JKW", "isinactive": "F"},
        ],
        "expensecategory": [
            {"id": "1", "name": "Airfare", "description": "Flights", "isinactive": "F"},
            {"id": "2", "name": "Lodging", "description": "Hotels", "isinactive": "F"},
            {"id": "3", "name": "Meals", "description": "Meals & entertainment", "isinactive": "F"},
            {"id": "4", "name": "Ground Transport", "description": "Taxi, train, rental car", "isinactive": "F"},
            {"id": "5", "name": "Mileage", "description": "Personal vehicle mileage", "isinactive": "F"},
        ],
        "employee": [
            {"id": "10", "entityid": "Alex Manager", "firstname": "Alex", "lastname": "Manager",
             "email": "manager@example.com", "subsidiary": "1", "department": "3", "class": None,
             "location": "1", "supervisor": None, "isinactive": "F"},
            {"id": "11", "entityid": "Sam Employee", "firstname": "Sam", "lastname": "Employee",
             "email": "employee@example.com", "subsidiary": "1", "department": "1", "class": "1",
             "location": "1", "supervisor": "10", "isinactive": "F"},
            {"id": "14", "entityid": "Rina Staff", "firstname": "Rina", "lastname": "Staff",
             "email": "staff@example.com", "subsidiary": "1", "department": "1", "class": "1",
             "location": "1", "supervisor": "11", "isinactive": "F"},
            # Same person, second employee record for the Indonesian subsidiary
            {"id": "13", "entityid": "Sam Employee (ID)", "firstname": "Sam", "lastname": "Employee",
             "email": "employee@example.com", "subsidiary": "2", "department": "1", "class": "2",
             "location": "2", "supervisor": "10", "isinactive": "F"},
        ],
    }

    BASE = "mock://netsuite/services/rest"

    def __init__(self):
        self.records = {}
        self.files = []
        self._ids = itertools.count(1000)

    def _log(self, method, endpoint, payload=None, response=None, ns_record_id=""):
        import json
        record_call(direction="outbound", method=method, endpoint=endpoint, payload=payload, response_status=200,
                    response_body=json.dumps(response, default=str) if response is not None else "",
                    success=True, duration_ms=0, ns_record_id=ns_record_id)

    def suiteql(self, query: str):
        match = re.search(r"\bFROM\s+(\w+)", query, re.IGNORECASE)
        table = match.group(1).lower() if match else ""
        rows = [dict(row) for row in self.REFERENCE.get(table, [])]
        self._log("POST", f"{self.BASE}/query/v1/suiteql?limit=1000&offset=0", {"q": query},
                  {"items": rows, "hasMore": False})
        yield from rows

    def upsert_record(self, record_type, external_id, body, replace_sublists=()):
        key = (record_type, external_id)
        existing = self.records.get(key)
        internal_id = existing["id"] if existing else str(next(self._ids))
        self.records[key] = {"id": internal_id, "tranId": f"EXP{internal_id}", **body}
        logger.info("[mock] upserted %s %s -> %s", record_type, external_id, internal_id)
        replace = f"?replace={','.join(replace_sublists)}" if replace_sublists else ""
        self._log("PUT", f"{self.BASE}/record/v1/{record_type}/eid:{external_id}{replace}", body, None,
                  ns_record_id=internal_id)
        return internal_id

    def get_record(self, record_type, record_id, fields=None):
        for (rtype, ext), rec in self.records.items():
            if rtype == record_type and (rec["id"] == str(record_id) or f"eid:{ext}" == record_id):
                fields_q = f"?fields={','.join(fields)}" if fields else ""
                self._log("GET", f"{self.BASE}/record/v1/{record_type}/{record_id}{fields_q}", None,
                          {k: rec[k] for k in (fields or ["id"]) if k in rec}, ns_record_id=rec["id"])
                return rec
        raise NetSuiteError("Record not found", status_code=404)

    def patch_record(self, record_type, record_id, body):
        for rec in self.records.values():
            if rec["id"] == str(record_id):
                rec.update(body)
                break
        else:
            raise NetSuiteError("Record not found", status_code=404)
        self._log("PATCH", f"{self.BASE}/record/v1/{record_type}/{record_id}", body, None, ns_record_id=str(record_id))

    FIELDS = {
        "header": [
            {"id": "custbody_cost_center", "label": "Cost Center", "type": "list"},
            {"id": "custbody_project_code", "label": "Project Code", "type": "text"},
            {"id": "custbody_trip_end", "label": "Trip End Date", "type": "date"},
            {"id": "custbody_billable", "label": "Billable to Customer", "type": "checkbox"},
        ],
        "line": [
            {"id": "custcol_attendees", "label": "Attendees", "type": "number"},
            {"id": "custcol_cost_center", "label": "Cost Center", "type": "list"},
            {"id": "custcol_customer_ref", "label": "Customer Reference", "type": "text"},
        ],
    }

    def record_fields(self, record_type="expensereport"):
        self._log("GET", f"{self.BASE}/record/v1/metadata-catalog/{record_type}", None, self.FIELDS)
        return {k: [dict(f) for f in v] for k, v in self.FIELDS.items()}

    def call_restlet(self, script_id, deploy_id, payload):
        file_id = str(next(self._ids))
        self.files.append({"id": file_id, **{k: v for k, v in payload.items() if k != "contents"}})
        self._log("POST", f"mock://netsuite/app/site/hosting/restlet.nl?script={script_id}&deploy={deploy_id}",
                  payload, {"fileId": file_id}, ns_record_id=payload.get("expenseReportId", ""))
        return {"fileId": file_id}


# Per account: mock clients keep their simulated records, real clients keep their OAuth token.
_clients = {}


def reset_clients():
    """Forget cached clients (tests; after a account's NetSuite settings change they are rebuilt anyway)."""
    _clients.clear()


def get_client():
    """The NetSuite client for the active account, built from its NetSuite connection."""
    from tenants.netsuite import ns_config

    cfg = ns_config()
    mode = cfg["AUTH_MODE"].lower()
    key = (mode, cfg["CACHE_KEY"]) if mode != "mock" else ("mock", cfg["CACHE_KEY"][0])
    if key in _clients:
        return _clients[key]
    if mode == "mock":
        client = MockNetSuiteClient()
    elif mode == "oauth2":
        auth = OAuth2ClientCredentials(
            cfg["ACCOUNT_ID"], cfg["CLIENT_ID"], cfg["CERTIFICATE_ID"], cfg.get("PRIVATE_KEY_PATH", ""),
            algorithm=cfg["JWT_ALGORITHM"], timeout=cfg["TIMEOUT"], private_key=cfg.get("PRIVATE_KEY", ""),
        )
        client = NetSuiteClient(cfg["ACCOUNT_ID"], auth, timeout=cfg["TIMEOUT"])
    elif mode == "tba":
        auth = token_based_auth(
            cfg["ACCOUNT_ID"], cfg["CONSUMER_KEY"], cfg["CONSUMER_SECRET"], cfg["TOKEN_ID"], cfg["TOKEN_SECRET"]
        )
        client = NetSuiteClient(cfg["ACCOUNT_ID"], auth, timeout=cfg["TIMEOUT"])
    else:
        raise NetSuiteError(f"Unknown NetSuite sign-in mode '{mode}' (expected mock, oauth2 or tba)")
    _clients[key] = client
    return client
