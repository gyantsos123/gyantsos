#!/usr/bin/env python3
"""Generate Shield-visible activity in the New Shield Org and list what RTEM stored.

Salesforce does not accept inserted ApiEvent / LoginEvent rows. This script
performs real, labeled actions with the existing Salesforce CLI session (a 00D
token, connected app 0H4Ho0000016ZJFKA2). That session is Shield-visible:
REST, SOAP, and Bulk queries emit ApiEvent. Report runs, list-view reads,
file downloads, and permission-set assignments emit their own event objects.


UI-only streams are not attempted:
  LightningUriEvent, UriEvent  — browser page views
  LogoutEvent                  — the user clicks Log Out in the UI
  LoginAsEvent                 — an admin uses Login As

Usage:
  python3 elo-analysis/em_event_generator.py
  python3 elo-analysis/em_event_generator.py --verify-only

Each run writes emgen-<run id>.json and emgen-<run id>.html next to this file.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TARGET_ORG = "New Shield Org"
CLI_CONNECTED_APP_ID = "0H4Ho0000016ZJFKA2"
API_VERSION = "68.0"
ET = timezone(timedelta(hours=-4))
USER_AGENT = "EMEventGenerator/1.0"

# Field lists are trimmed automatically when an org's event object rejects one.
EVENT_FIELDS = {
    "ApiEvent": [
        "EventDate", "EventIdentifier", "Username", "Operation", "ApiType",
        "QueriedEntities", "RowsProcessed", "Query", "AdditionalInfo",
        "ConnectedAppId", "OperationStatus", "Client",
    ],
    "LoginEvent": [
        "EventDate", "EventIdentifier", "Username", "LoginType", "Status",
        "Application", "ApiType", "SourceIp", "UserId",
    ],
    "LogoutEvent": [
        "EventDate", "EventIdentifier", "Username", "SourceIp", "UserId",
    ],
    "ReportEvent": [
        "EventDate", "EventIdentifier", "Username", "Name", "Format",
        "RowsProcessed", "SourceIp", "Operation",
    ],
    "ListViewEvent": [
        "EventDate", "EventIdentifier", "Username", "Name", "QueriedEntities",
        "RowsProcessed", "AppName", "SourceIp",
    ],
    "LightningUriEvent": [
        "EventDate", "EventIdentifier", "Username", "PageUrl", "Operation",
        "AppName", "SourceIp",
    ],
    "UriEvent": [
        "EventDate", "EventIdentifier", "Username", "Name", "Operation",
        "SourceIp",
    ],
    "BulkApiResultEvent": [
        "EventDate", "EventIdentifier", "Username", "Query", "SourceIp",
    ],
    "FileEvent": [
        "EventDate", "EventIdentifier", "Username", "FileName", "FileAction",
        "DocumentId", "VersionId", "SourceIp",
    ],
    "PermissionSetEvent": [
        "EventDate", "EventIdentifier", "Username", "Operation",
        "PermissionType", "ParentNameList", "ImpactedUserIds",
    ],
    "LoginAsEvent": [
        "EventDate", "EventIdentifier", "Username", "DelegatedUsername",
        "SourceIp",
    ],
}

VERIFY_OBJECTS = (
    "ApiEvent", "LoginEvent", "LogoutEvent", "ReportEvent", "ListViewEvent",
    "BulkApiResultEvent", "FileEvent", "PermissionSetEvent",
    "LightningUriEvent", "UriEvent", "LoginAsEvent",
)


def utc_now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def soql_dt(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def show_time(value):
    """Format a Salesforce EventDate for the run report."""
    if not value:
        return ""
    text = str(value).replace("+0000", "Z")
    if text.endswith("+00:00"):
        text = text[:-6] + "Z"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return text
    utc = parsed.astimezone(timezone.utc)
    et = parsed.astimezone(ET)
    return f"{utc.strftime('%Y-%m-%d %H:%M:%S')} UTC  ({et.strftime('%-I:%M:%S %p')} ET)"


def _parse_cli_http(stdout):
    """Split `sf api request --include` output into status and body.

    The CLI prints status and headers, then the body on the next line, with
    no blank line between them.
    """
    idx = (stdout or "").find("HTTP/")
    if idx < 0:
        return 0, stdout or ""
    lines = stdout[idx:].splitlines()
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        status = 0
    body_at = len(lines)
    for i, line in enumerate(lines[1:], start=1):
        if line == "":
            body_at = i + 1
            break
        header_name = line.split(":", 1)[0]
        if ":" not in line or " " in header_name:
            body_at = i
            break
    return status, "\n".join(lines[body_at:])


class OrgSession:
    def __init__(self):
        self.run_id = "EMGEN" + utc_now().strftime("%Y%m%dT%H%M%SZ")
        self.instance_url = ""
        self.username = ""
        self.user_id = ""
        self.actions = []
        self.expected = {}
        self.artifacts = {
            "account_id": None,
            "account_deleted": False,
            "content_version_id": None,
            "content_document_id": None,
            "permission_set_id": None,
            "assignment_id": None,
            "report_id": None,
            "report_name": None,
            "list_view_id": None,
            "list_view_name": None,
            "bulk_job_id": None,
        }

    def log(self, message):
        print(message, flush=True)

    def record(self, kind, ok, detail, **extra):
        row = {
            "at": iso(utc_now()),
            "kind": kind,
            "ok": ok,
            "detail": detail,
        }
        row.update(extra)
        self.actions.append(row)
        mark = "ok" if ok else "FAILED"
        self.log(f"  [{mark}] {kind}: {detail}")

    def connect(self):
        proc = subprocess.run(
            ["sf", "org", "display", "--target-org", TARGET_ORG, "--json"],
            capture_output=True, text=True,
        )
        raw = proc.stdout
        start = raw.find("{")
        if proc.returncode != 0 or start < 0:
            detail = (proc.stderr or proc.stdout or "sf org display failed").strip()
            raise SystemExit(f"Could not reach '{TARGET_ORG}'. {detail[:500]}")
        result = json.loads(raw[start:]).get("result", {})
        self.instance_url = (result.get("instanceUrl") or "").rstrip("/")
        self.username = result.get("username") or ""
        if not self.instance_url or not self.username:
            raise SystemExit("sf org display did not return an instance URL and username.")
        self.log(f"Connected as {self.username}")
        self.log(f"Instance {self.instance_url}")
        self.log(f"Run id {self.run_id}")
        self.log(
            "Calls go through the Salesforce CLI, so ApiEvent rows are stamped "
            f"ConnectedAppId {CLI_CONNECTED_APP_ID}."
        )

    def redact(self, text):
        return "" if text is None else str(text)

    def request(self, method, path, body=None, headers=None, token=None, timeout=120, tag=True, auth=True):
        """Authenticated REST call via the CLI. The session token stays inside sf."""
        del token, auth  # the CLI owns the session
        if path.startswith("http"):
            raise RuntimeError("This generator only calls the org through the CLI.")
        hdrs = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if tag:
            hdrs["x-sfdc-addinfo-emgen"] = self.run_id
        if body is not None and not isinstance(body, (dict, list)):
            hdrs.setdefault("Content-Type", "text/plain")
        if headers:
            hdrs.update(headers)
        cmd = [
            "sf", "api", "request", "rest", path,
            "--target-org", TARGET_ORG,
            "--method", method,
            "--include",
        ]
        for key, value in hdrs.items():
            cmd.extend(["--header", f"{key}:{value}"])
        if body is not None:
            raw_body = json.dumps(body) if isinstance(body, (dict, list)) else str(body)
            cmd.extend(["--body", raw_body])
            if isinstance(body, (dict, list)):
                cmd.extend(["--header", "Content-Type:application/json"])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        status, text = _parse_cli_http(proc.stdout)
        if status == 0:
            status, text = _parse_cli_http(proc.stdout + "\n" + proc.stderr)
        if status == 0:
            text = (proc.stderr or proc.stdout or "sf api request returned no HTTP status")[:500]
        parsed = None
        if text:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = text
        return status, parsed, text

    def delete_record(self, sobject, record_id):
        """Delete through the CLI data command. `sf api request` rejects DELETE with no body."""
        proc = subprocess.run(
            [
                "sf", "data", "delete", "record",
                "--target-org", TARGET_ORG,
                "--sobject", sobject,
                "--record-id", record_id,
                "--json",
            ],
            capture_output=True, text=True, timeout=90,
        )
        raw = proc.stdout
        start = raw.find("{")
        parsed = {}
        if start >= 0:
            try:
                parsed = json.loads(raw[start:])
            except json.JSONDecodeError:
                parsed = {}
        result = parsed.get("result") or {}
        ok = proc.returncode == 0 and result.get("success") is True
        detail = record_id if ok else (proc.stderr or proc.stdout or "delete failed")[:180]
        return ok, detail

    def soql(self, query, tooling=False):
        path = "/tooling" if tooling else ""
        encoded = urllib.parse.quote(query, safe="")
        status, parsed, text = self.request(
            "GET",
            f"/services/data/v{API_VERSION}{path}/query?q={encoded}",
            timeout=60,
        )
        if status != 200:
            raise RuntimeError(self.redact(self._error_text(parsed, text))[:400])
        return parsed

    def _error_text(self, parsed, text):
        if isinstance(parsed, list) and parsed:
            item = parsed[0]
            if isinstance(item, dict):
                return item.get("message") or text
        if isinstance(parsed, dict):
            return parsed.get("message") or parsed.get("error_description") or text
        return text or ""

    def marker_clause(self, field="Name"):
        return f"{field} != '{self.run_id}'"

    # ── actions ────────────────────────────────────────────────────────────

    def generate(self):
        self.log("\nGenerating activity...")
        self._discover_user()
        self._rest_queries()
        self._query_all()
        self._query_more()
        self._composite_query()
        self._tooling_negative_control()
        self._delete_probe()
        self._run_report()
        self._read_list_view()
        self._bulk_query()
        self._file_download()
        self._permission_set_change()
        self.record(
            "login",
            False,
            "not attempted — this run reuses the CLI session. LoginEvent is emitted when a user logs in, not when that session calls the API.",
        )
        self.expected["LoginEvent"] = False
        self.expected["LogoutEvent"] = False

    def _discover_user(self):
        try:
            data = self.soql(
                "SELECT Id, Username FROM User "
                f"WHERE Username = '{self.username}' AND {self.marker_clause('Username')} "
                "LIMIT 1"
            )
            recs = data.get("records") or []
            if recs:
                self.user_id = recs[0]["Id"]
            self.record("user-lookup", bool(self.user_id), self.user_id or "user not found")
        except Exception as exc:
            self.record("user-lookup", False, str(exc))

    def _rest_queries(self):
        statements = [
            ("Account", f"SELECT Id, Name FROM Account WHERE {self.marker_clause()} LIMIT 20"),
            ("Contact", f"SELECT Id, Name, Email FROM Contact WHERE {self.marker_clause()} LIMIT 20"),
            ("Lead", f"SELECT Id, Name, Company FROM Lead WHERE {self.marker_clause()} LIMIT 20"),
            ("Opportunity", f"SELECT Id, Name, StageName FROM Opportunity WHERE {self.marker_clause()} LIMIT 20"),
            ("Case", f"SELECT Id, CaseNumber, Subject FROM Case WHERE {self.marker_clause('Subject')} LIMIT 20"),
            ("Task", f"SELECT Id, Subject FROM Task WHERE {self.marker_clause('Subject')} LIMIT 20"),
        ]
        for entity, query in statements:
            try:
                data = self.soql(query)
                count = data.get("totalSize", 0)
                self.record("rest-query", True, f"{entity} returned {count}", entity=entity)
                self.expected["ApiEvent Query"] = True
            except Exception as exc:
                self.record("rest-query", False, f"{entity}: {exc}", entity=entity)
            time.sleep(0.15)

    def _query_all(self):
        query = f"SELECT Id FROM Account WHERE {self.marker_clause()} LIMIT 10"
        encoded = urllib.parse.quote(query, safe="")
        status, parsed, text = self.request(
            "GET", f"/services/data/v{API_VERSION}/queryAll?q={encoded}"
        )
        ok = status == 200 and isinstance(parsed, dict)
        detail = f"queryAll returned {parsed.get('totalSize', 0)}" if ok else f"HTTP {status}: {self.redact(self._error_text(parsed, text))[:180]}"
        self.record("query-all", ok, detail)
        if ok:
            self.expected["ApiEvent QueryAll"] = True

    def _query_more(self):
        candidates = [
            ("Account", "Name"),
            ("Contact", "Name"),
            ("Lead", "Name"),
            ("Opportunity", "Name"),
            ("Case", "Subject"),
            ("Task", "Subject"),
            ("LoginHistory", "Browser"),
        ]
        chosen = None
        total = 0
        for entity, field in candidates:
            count_query = f"SELECT COUNT() FROM {entity} WHERE {field} != '{self.run_id}'"
            try:
                data = self.soql(count_query)
                total = int(data.get("totalSize") or 0)
                self.record("count", True, f"{entity} count {total}", entity=entity)
                if total > 200:
                    chosen = entity
                    break
            except Exception as exc:
                self.record("count", False, f"{entity}: {exc}", entity=entity)
        if not chosen:
            self.record(
                "query-more",
                False,
                "skipped — no queried object has more than 200 rows, which is the minimum REST batch size",
            )
            self.expected["ApiEvent QueryMore"] = False
            return
        field = dict(candidates)[chosen]
        query = f"SELECT Id FROM {chosen} WHERE {field} != '{self.run_id}'"
        encoded = urllib.parse.quote(query, safe="")
        status, parsed, text = self.request(
            "GET",
            f"/services/data/v{API_VERSION}/query?q={encoded}",
            headers={"Sforce-Query-Options": "batchSize=200"},
        )
        if status != 200 or not isinstance(parsed, dict):
            self.record("query-more", False, f"initial query HTTP {status}")
            self.expected["ApiEvent QueryMore"] = False
            return
        next_url = parsed.get("nextRecordsUrl")
        if not next_url:
            self.record("query-more", False, f"{chosen} returned {parsed.get('totalSize')} rows but no nextRecordsUrl")
            self.expected["ApiEvent QueryMore"] = False
            return
        status2, parsed2, text2 = self.request("GET", next_url)
        ok = status2 == 200
        self.record(
            "query-more",
            ok,
            f"{chosen} nextRecordsUrl HTTP {status2}" if ok else self.redact(self._error_text(parsed2, text2))[:180],
        )
        self.expected["ApiEvent QueryMore"] = ok

    def _composite_query(self):
        query = f"SELECT Id FROM Contact WHERE {self.marker_clause()} LIMIT 5"
        body = {
            "allOrNone": False,
            "compositeRequest": [{
                "method": "GET",
                "url": f"/services/data/v{API_VERSION}/query?q={urllib.parse.quote(query, safe='')}",
                "referenceId": "emgenContact",
            }],
        }
        status, parsed, text = self.request(
            "POST", f"/services/data/v{API_VERSION}/composite", body=body
        )
        ok = status == 200
        self.record("composite-query", ok, f"HTTP {status}" if ok else self.redact(self._error_text(parsed, text))[:180])
        if ok:
            self.expected["ApiEvent Query"] = True

    def _tooling_negative_control(self):
        query = (
            "SELECT Id, QualifiedApiName FROM EntityDefinition "
            f"WHERE QualifiedApiName = 'Account' AND QualifiedApiName != '{self.run_id}'"
        )
        try:
            data = self.soql(query, tooling=True)
            count = data.get("totalSize", 0)
            self.record(
                "tooling-query",
                True,
                f"EntityDefinition returned {count}. This call should not create an ApiEvent.",
            )
            self.expected["Tooling API has no ApiEvent"] = True
        except Exception as exc:
            self.record("tooling-query", False, str(exc))

    def _delete_probe(self):
        name = f"{self.run_id} Event Generator"
        status, parsed, text = self.request(
            "POST",
            f"/services/data/v{API_VERSION}/sobjects/Account",
            body={"Name": name},
        )
        if status not in (200, 201) or not isinstance(parsed, dict) or not parsed.get("success"):
            self.record("create-account", False, self.redact(self._error_text(parsed, text))[:220])
            self.expected["ApiEvent DeleteSoft"] = False
            return
        account_id = parsed["id"]
        self.artifacts["account_id"] = account_id
        self.record("create-account", True, f"{name} ({account_id})")
        ok, detail = self.delete_record("Account", account_id)
        self.artifacts["account_deleted"] = ok
        self.record("delete-account", ok, f"soft-deleted {account_id}" if ok else detail)
        self.expected["ApiEvent DeleteSoft"] = ok

    def _run_report(self):
        try:
            data = self.soql(
                "SELECT Id, Name, Format FROM Report "
                f"WHERE Name != '{self.run_id}' "
                "ORDER BY LastRunDate DESC NULLS LAST LIMIT 15"
            )
        except Exception as exc:
            self.record("report-run", False, f"could not list reports: {exc}")
            self.expected["ReportEvent"] = False
            return
        reports = data.get("records") or []
        tabular = [r for r in reports if r.get("Format") == "Tabular"]
        ordered = tabular + [r for r in reports if r not in tabular]
        if not ordered:
            self.record("report-run", False, "no reports visible to this user")
            self.expected["ReportEvent"] = False
            return
        last_error = "no report ran"
        for report in ordered[:4]:
            report_id = report["Id"]
            status, parsed, text = self.request(
                "GET",
                f"/services/data/v{API_VERSION}/analytics/reports/{report_id}?includeDetails=true",
                timeout=75,
            )
            if status == 200:
                self.artifacts["report_id"] = report_id
                self.artifacts["report_name"] = report.get("Name")
                self.record("report-run", True, f"{report.get('Name')} ({report_id}, {report.get('Format')})")
                self.expected["ReportEvent"] = True
                return
            last_error = f"{report.get('Name')}: HTTP {status} {self.redact(self._error_text(parsed, text))[:140]}"
        self.record("report-run", False, last_error)
        self.expected["ReportEvent"] = False

    def _read_list_view(self):
        for entity in ("Account", "Contact", "Lead", "Opportunity", "Case"):
            status, parsed, text = self.request(
                "GET", f"/services/data/v{API_VERSION}/sobjects/{entity}/listviews"
            )
            if status != 200 or not isinstance(parsed, dict):
                continue
            views = parsed.get("listviews") or []
            usable = [v for v in views if v.get("id") and v.get("id") != "000000000000000AAA"]
            if not usable:
                continue
            view = usable[0]
            status2, parsed2, text2 = self.request(
                "GET",
                f"/services/data/v{API_VERSION}/sobjects/{entity}/listviews/{view['id']}/results?limit=15",
            )
            if status2 == 200:
                self.artifacts["list_view_id"] = view["id"]
                self.artifacts["list_view_name"] = view.get("label") or view.get("developerName")
                self.record(
                    "list-view",
                    True,
                    f"{entity} / {self.artifacts['list_view_name']} ({view['id']})",
                )
                self.expected["ListViewEvent"] = True
                return
        self.record("list-view", False, "no list view results call succeeded")
        self.expected["ListViewEvent"] = False

    def _bulk_query(self):
        query = f"SELECT Id, Name FROM Account WHERE {self.marker_clause()} LIMIT 30"
        status, parsed, text = self.request(
            "POST",
            f"/services/data/v{API_VERSION}/jobs/query",
            body={"operation": "query", "query": query},
        )
        if status not in (200, 201) or not isinstance(parsed, dict) or not parsed.get("id"):
            self.record("bulk-query", False, self.redact(self._error_text(parsed, text))[:200])
            self.expected["BulkApiResultEvent"] = False
            return
        job_id = parsed["id"]
        self.artifacts["bulk_job_id"] = job_id
        state = parsed.get("state")
        for _ in range(30):
            if state in ("JobComplete", "Failed", "Aborted"):
                break
            time.sleep(2)
            status, parsed, text = self.request(
                "GET", f"/services/data/v{API_VERSION}/jobs/query/{job_id}"
            )
            if status != 200 or not isinstance(parsed, dict):
                self.record("bulk-query", False, f"poll HTTP {status}")
                self.expected["BulkApiResultEvent"] = False
                return
            state = parsed.get("state")
        if state != "JobComplete":
            self.record("bulk-query", False, f"job {job_id} ended {state}")
            self.expected["BulkApiResultEvent"] = False
            return
        status, parsed, text = self.request(
            "GET",
            f"/services/data/v{API_VERSION}/jobs/query/{job_id}/results",
            headers={"Accept": "text/csv"},
        )
        ok = status == 200
        rows = max(text.count("\n") - 1, 0) if ok else 0
        self.record(
            "bulk-result-download",
            ok,
            f"job {job_id} downloaded {rows} rows" if ok else f"HTTP {status}",
        )
        self.expected["BulkApiResultEvent"] = ok

    def _file_download(self):
        payload = {
            "Title": f"{self.run_id} event generator",
            "PathOnClient": f"{self.run_id}.txt",
            "VersionData": base64.b64encode(b"Shield event generator test file.\n").decode(),
        }
        status, parsed, text = self.request(
            "POST",
            f"/services/data/v{API_VERSION}/sobjects/ContentVersion",
            body=payload,
        )
        if status not in (200, 201) or not isinstance(parsed, dict) or not parsed.get("id"):
            self.record("file-upload", False, self.redact(self._error_text(parsed, text))[:200])
            self.expected["FileEvent"] = False
            return
        version_id = parsed["id"]
        self.artifacts["content_version_id"] = version_id
        self.record("file-upload", True, version_id)
        try:
            data = self.soql(
                "SELECT Id, ContentDocumentId, Title FROM ContentVersion "
                f"WHERE Id = '{version_id}' AND Title != '{self.run_id}-missing'"
            )
            recs = data.get("records") or []
            if recs:
                self.artifacts["content_document_id"] = recs[0].get("ContentDocumentId")
        except Exception as exc:
            self.record("file-lookup", False, str(exc))
        status, parsed, text = self.request(
            "GET",
            f"/services/data/v{API_VERSION}/sobjects/ContentVersion/{version_id}/VersionData",
            headers={"Accept": "application/octet-stream"},
        )
        ok = status == 200
        self.record(
            "file-download",
            ok,
            f"VersionData {len(text)} bytes" if ok else f"HTTP {status}: {self.redact(self._error_text(parsed, text))[:160]}",
        )
        self.expected["FileEvent"] = ok
        document_id = self.artifacts["content_document_id"]
        if document_id:
            ok, detail = self.delete_record("ContentDocument", document_id)
            self.record("file-delete", ok, document_id if ok else detail)

    def _permission_set_change(self):
        if not self.user_id:
            self.record("permission-set", False, "skipped — current user id was not found")
            self.expected["PermissionSetEvent"] = False
            return
        name = "EMGEN_" + self.run_id.replace("EMGEN", "")
        status, parsed, text = self.request(
            "POST",
            f"/services/data/v{API_VERSION}/sobjects/PermissionSet",
            body={"Name": name, "Label": name.replace("_", " ")},
        )
        if status not in (200, 201) or not isinstance(parsed, dict) or not parsed.get("id"):
            self.record("permission-set-create", False, self.redact(self._error_text(parsed, text))[:200])
            self.expected["PermissionSetEvent"] = False
            return
        perm_id = parsed["id"]
        self.artifacts["permission_set_id"] = perm_id
        self.record("permission-set-create", True, f"{name} ({perm_id})")
        status, parsed, text = self.request(
            "POST",
            f"/services/data/v{API_VERSION}/sobjects/PermissionSetAssignment",
            body={"AssigneeId": self.user_id, "PermissionSetId": perm_id},
        )
        assigned = status in (200, 201) and isinstance(parsed, dict) and parsed.get("success")
        if assigned:
            self.artifacts["assignment_id"] = parsed.get("id")
        self.record(
            "permission-set-assign",
            assigned,
            self.artifacts["assignment_id"] or self.redact(self._error_text(parsed, text))[:180],
        )
        self._cleanup_permission_set()
        self.expected["PermissionSetEvent"] = assigned

    def _cleanup_permission_set(self):
        assignment_id = self.artifacts.get("assignment_id")
        perm_id = self.artifacts.get("permission_set_id")
        if assignment_id:
            ok, detail = self.delete_record("PermissionSetAssignment", assignment_id)
            self.record("permission-set-unassign", ok, assignment_id if ok else detail)
            if ok:
                self.artifacts["assignment_id"] = None
        if perm_id:
            ok, detail = self.delete_record("PermissionSet", perm_id)
            self.record("permission-set-delete", ok, perm_id if ok else detail)
            if ok:
                self.artifacts["permission_set_id"] = None

    # ── verification ───────────────────────────────────────────────────────

    def query_events(self, since):
        found = {}
        since_literal = soql_dt(since)
        for name in VERIFY_OBJECTS:
            fields = list(EVENT_FIELDS[name])
            rows = None
            error = None
            for _ in range(8):
                soql = (
                    f"SELECT {', '.join(fields)} FROM {name} "
                    f"WHERE EventDate >= {since_literal} "
                    "ORDER BY EventDate DESC LIMIT 200"
                )
                status, parsed, text = self.request(
                    "GET",
                    f"/services/data/v{API_VERSION}/query?q={urllib.parse.quote(soql, safe='')}",
                    tag=False,
                    timeout=60,
                )
                if status == 200 and isinstance(parsed, dict):
                    rows = parsed.get("records") or []
                    error = None
                    break
                message = self.redact(self._error_text(parsed, text))
                missing = _missing_column(message)
                if missing and missing in fields:
                    fields.remove(missing)
                    continue
                rows = []
                error = message[:240]
                break
            found[name] = {"rows": rows or [], "error": error}
        return found

    def attribute(self, name, row):
        blob = " ".join(str(row.get(key) or "") for key in row if key != "attributes")
        username = (row.get("Username") or "").lower()
        mine = username == self.username.lower()
        if name == "ApiEvent":
            query = row.get("Query") or ""
            info = row.get("AdditionalInfo") or ""
            if "FROM EntityDefinition" in query or "QualifiedApiName" in query:
                return "tooling-control"
            if self.run_id in query or self.run_id in str(info):
                return "generator"
            if "FROM EntityDefinition" in query or "/tooling/" in query:
                return "tooling-control"
            if any(obj in query for obj in VERIFY_OBJECTS):
                return "verification"
            if "FROM Organization" in query:
                return "session-probe"
            if row.get("Operation") in ("DeleteSoft", "DeleteHard") and mine and self.artifacts["account_deleted"]:
                return "generator"
            return "other"
        if not mine:
            return "other"
        if name == "ReportEvent" and self.expected.get("ReportEvent"):
            return "generator"
        if name == "ListViewEvent" and self.expected.get("ListViewEvent"):
            label = self.artifacts.get("list_view_name") or ""
            if not label or label.lower() in blob.lower() or (self.artifacts.get("list_view_id") or "")[:15] in blob:
                return "generator"
            return "other"
        if name == "BulkApiResultEvent" and self.expected.get("BulkApiResultEvent"):
            return "generator" if self.run_id in blob or "Account" in blob else "other"
        if name == "FileEvent" and self.expected.get("FileEvent"):
            return "generator" if self.run_id in blob or "event generator" in blob.lower() else "other"
        if name == "PermissionSetEvent" and self.expected.get("PermissionSetEvent"):
            return "generator" if "EMGEN" in blob else "other"
        if name == "LoginEvent":
            return "generator"
        return "other"


def _missing_column(message):
    marker = "No such column '"
    if marker not in message:
        return None
    return message.split(marker, 1)[1].split("'", 1)[0]


def _summarize(name, row):
    if name == "ApiEvent":
        query = (row.get("Query") or "").replace("\n", " ")
        if len(query) > 110:
            query = query[:107] + "..."
        return (
            f"{row.get('Operation') or ''}  {row.get('ApiType') or ''}  "
            f"rows {row.get('RowsProcessed')}  {row.get('QueriedEntities') or ''}  {query}"
        ).strip()
    if name == "LoginEvent":
        return f"{row.get('LoginType') or ''}  {row.get('Status') or ''}  {row.get('Application') or ''}"
    if name == "ReportEvent":
        return f"{row.get('Name') or ''}  {row.get('Format') or ''}  rows {row.get('RowsProcessed')}  {row.get('Operation') or ''}"
    if name == "ListViewEvent":
        return f"{row.get('Name') or ''}  {row.get('QueriedEntities') or ''}  rows {row.get('RowsProcessed')}"
    if name == "BulkApiResultEvent":
        query = (row.get("Query") or "").replace("\n", " ")
        return query[:140]
    if name == "FileEvent":
        return f"{row.get('FileAction') or ''}  {row.get('FileName') or ''}"
    if name == "PermissionSetEvent":
        return f"{row.get('Operation') or ''}  {row.get('PermissionType') or ''}  {row.get('ParentNameList') or ''}"
    if name in ("LightningUriEvent", "UriEvent"):
        return f"{row.get('Operation') or ''}  {row.get('PageUrl') or row.get('Name') or ''}"
    parts = [f"{key}={row.get(key)}" for key in ("Operation", "Name", "Status") if row.get(key)]
    return "  ".join(parts)


def _coverage(session, events):
    lines = []
    generator_rows = events["generator"]
    by_type = {}
    for item in generator_rows:
        by_type.setdefault(item["type"], []).append(item)

    def has_api(operation):
        return any(
            (row.get("Operation") or "") == operation
            for row in by_type.get("ApiEvent", [])
            for row in [row["fields"]]
        )

    checks = [
        ("ApiEvent Query", has_api("Query")),
        ("ApiEvent QueryAll", has_api("QueryAll")),
        ("ApiEvent QueryMore", has_api("QueryMore")),
        ("ApiEvent DeleteSoft", has_api("DeleteSoft")),
        ("ReportEvent", bool(by_type.get("ReportEvent"))),
        ("ListViewEvent", bool(by_type.get("ListViewEvent"))),
        ("BulkApiResultEvent", bool(by_type.get("BulkApiResultEvent"))),
        ("FileEvent", bool(by_type.get("FileEvent"))),
        ("PermissionSetEvent", bool(by_type.get("PermissionSetEvent"))),
        ("LoginEvent", bool(by_type.get("LoginEvent"))),
        ("LogoutEvent", bool(by_type.get("LogoutEvent"))),
    ]
    tooling_queries = [
        item for item in events["tooling"]
    ]
    checks.append(("Tooling API produced no ApiEvent", len(tooling_queries) == 0))
    return checks


def coverage_state(session, buckets, label, ok):
    attempted = session.expected.get(label)
    error = buckets["errors"].get(label, "")
    if attempted is False and not ok:
        return "not produced by the action"
    if ok:
        return "received"
    if "does not support query" in error:
        return "not queryable in this org"
    return "not in the event store yet"


def cleanup_notes(session):
    notes = []
    if session.artifacts.get("account_id") and session.artifacts.get("account_deleted"):
        notes.append(
            f"Account {session.artifacts['account_id']} ({session.run_id} Event Generator) is in the recycle bin."
        )
    if session.artifacts.get("permission_set_id"):
        notes.append(f"Permission set {session.artifacts['permission_set_id']} is still in the org.")
    if session.artifacts.get("content_document_id") and session.actions and not any(
        a["kind"] == "file-delete" and a["ok"] for a in session.actions
    ):
        notes.append(f"File {session.artifacts['content_document_id']} may still be in the org.")
    return notes


def collect_attributed(session, since):
    raw = session.query_events(since)
    buckets = {"generator": [], "verification": [], "other": [], "tooling": [], "errors": {}}
    for name, payload in raw.items():
        if payload["error"]:
            buckets["errors"][name] = payload["error"]
        for row in payload["rows"]:
            kind = session.attribute(name, row)
            item = {
                "type": name,
                "eventDate": row.get("EventDate"),
                "eventIdentifier": row.get("EventIdentifier"),
                "username": row.get("Username"),
                "summary": _summarize(name, row),
                "fields": {k: v for k, v in row.items() if k != "attributes"},
            }
            if kind == "generator":
                buckets["generator"].append(item)
            elif kind == "verification":
                buckets["verification"].append(item)
            elif kind == "tooling-control":
                buckets["tooling"].append(item)
            else:
                buckets["other"].append(item)
    for key in ("generator", "verification", "other", "tooling"):
        buckets[key].sort(key=lambda item: item.get("eventDate") or "")
    return buckets


def print_events(title, rows):
    print(f"\n{title} ({len(rows)})")
    if not rows:
        print("  none")
        return
    for item in rows:
        when = show_time(item.get("eventDate"))
        print(f"  {when}")
        print(f"    {item['type']}  {item['username'] or ''}")
        print(f"    {item['summary']}")


def write_results(session, since, until, buckets, path):
    payload = {
        "runId": session.run_id,
        "org": TARGET_ORG,
        "username": session.username,
        "instanceUrl": session.instance_url,
        "connectedAppId": CLI_CONNECTED_APP_ID,
        "windowStart": iso(since),
        "windowEnd": iso(until),
        "actions": session.actions,
        "artifacts": session.artifacts,
        "expected": session.expected,
        "coverage": [
            {
                "check": label,
                "received": bool(ok),
                "state": coverage_state(session, buckets, label, ok),
            }
            for label, ok in _coverage(session, buckets)
        ],
        "cleanup": cleanup_notes(session),
        "generatorEvents": [
            {k: v for k, v in item.items() if k != "fields"} | {"fields": item["fields"]}
            for item in buckets["generator"]
        ],
        "otherEventsInWindow": [
            {k: v for k, v in item.items() if k != "fields"}
            for item in buckets["other"]
        ],
        "verificationQueries": len(buckets["verification"]),
        "queryErrors": buckets["errors"],
        "notAttempted": [
            "LightningUriEvent — emitted by Lightning Experience page views, not by the API",
            "UriEvent — emitted by Salesforce Classic page views, not by the API",
            "LogoutEvent — documented as the UI Log Out click; revoking a token does not reliably emit it",
            "LoginAsEvent — not attempted",
            "Threat Detection events (ApiAnomalyEvent, ReportAnomalyEvent, CredentialStuffingEvent, SessionHijackingEvent) — computed by Salesforce, not emitted on demand",
        ],
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, default=str)
    return payload


def _esc(value):
    return html.escape("" if value is None else str(value))


def _event_pill(event_type, summary):
    kind = "delete" if (summary or "").startswith("Delete") else ""
    if event_type == "ReportEvent":
        kind = "report"
    elif event_type == "ListViewEvent":
        kind = "list"
    css = f"pill {kind}".strip()
    return f'<span class="{css}">{_esc(event_type)}</span>'


def write_html(payload, path):
    """Write a standalone HTML report of this run."""
    events = payload.get("generatorEvents") or []
    actions = payload.get("actions") or []
    by_type = {}
    for event in events:
        by_type[event.get("type") or "Event"] = by_type.get(event.get("type") or "Event", 0) + 1
    ok_count = sum(1 for action in actions if action.get("ok"))
    failed_count = len(actions) - ok_count

    def stat(value, label):
        return f'<div class="stat"><b>{_esc(value)}</b><span>{_esc(label)}</span></div>'

    stats = [
        stat(len(events), "Events stored"),
        stat(by_type.get("ApiEvent", 0), "ApiEvent"),
        stat(by_type.get("ReportEvent", 0), "ReportEvent"),
        stat(by_type.get("ListViewEvent", 0), "ListViewEvent"),
    ]
    if actions:
        stats.append(stat(f"{ok_count}/{len(actions)}", "Actions succeeded"))
        if failed_count:
            stats.append(stat(failed_count, "Actions failed"))

    action_rows = []
    for action in actions:
        mark = "ok" if action.get("ok") else "failed"
        action_rows.append(
            "<tr>"
            f"<td class=\"time\">{_esc(action.get('at'))}</td>"
            f"<td><span class=\"pill {mark}\">{_esc(mark)}</span></td>"
            f"<td>{_esc(action.get('kind'))}</td>"
            f"<td>{_esc(action.get('detail'))}</td>"
            "</tr>"
        )
    event_rows = []
    for event in events:
        event_rows.append(
            "<tr>"
            f"<td class=\"time\">{_esc(show_time(event.get('eventDate')))}</td>"
            f"<td>{_event_pill(event.get('type'), event.get('summary'))}</td>"
            f"<td>{_esc(event.get('username'))}</td>"
            f"<td>{_esc(event.get('summary'))}</td>"
            "</tr>"
        )
    coverage_rows = []
    for row in payload.get("coverage") or []:
        coverage_rows.append(
            "<tr>"
            f"<td>{_esc(row.get('state') or ('received' if row.get('received') else 'not received'))}</td>"
            f"<td>{_esc(row.get('check'))}</td>"
            "</tr>"
        )
    error_rows = []
    for name, error in (payload.get("queryErrors") or {}).items():
        error_rows.append(f"<li><code>{_esc(name)}</code> — {_esc(error)}</li>")
    other_rows = []
    for event in payload.get("otherEventsInWindow") or []:
        other_rows.append(
            "<tr>"
            f"<td class=\"time\">{_esc(show_time(event.get('eventDate')))}</td>"
            f"<td>{_event_pill(event.get('type'), event.get('summary'))}</td>"
            f"<td>{_esc(event.get('summary'))}</td>"
            "</tr>"
        )
    not_attempted = "".join(f"<li>{_esc(item)}</li>" for item in payload.get("notAttempted") or [])
    cleanup = "".join(f"<li>{_esc(item)}</li>" for item in payload.get("cleanup") or [])

    document = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Event Monitoring run {_esc(payload.get("runId"))}</title>
  <style>
    :root {{
      --ink: #16324f; --muted: #5c738a; --line: #d7e2ec; --paper: #f4f7fa;
      --card: #ffffff; --navy: #0c3a66; --teal: #0e7c86; --amber: #8a5a12; --amber-bg: #fbf3e4;
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; background: var(--paper); color: var(--ink); font: 16px/1.5 "Segoe UI", Helvetica, Arial, sans-serif; }}
    main {{ max-width: 980px; margin: 0 auto; padding: 40px 24px 64px; }}
    h1 {{ margin: 0 0 8px; font-size: 32px; letter-spacing: -0.03em; color: var(--navy); }}
    h2 {{ margin: 36px 0 12px; font-size: 18px; color: var(--navy); }}
    header p {{ margin: 0; color: var(--muted); }}
    .meta {{ margin-top: 6px; font-size: 14px; }}
    .stats {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin: 28px 0 8px; }}
    .stat {{ background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 16px 18px; }}
    .stat b {{ display: block; font-size: 28px; letter-spacing: -0.03em; color: var(--navy); }}
    .stat span {{ color: var(--muted); font-size: 13px; }}
    table {{ width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--line); border-radius: 12px; overflow: hidden; }}
    th, td {{ text-align: left; padding: 10px 14px; vertical-align: top; border-bottom: 1px solid var(--line); }}
    th {{ font-size: 12px; letter-spacing: 0.04em; text-transform: uppercase; color: var(--muted); background: #f8fbfd; }}
    tr:last-child td {{ border-bottom: 0; }}
    tbody tr:nth-child(even) {{ background: #f8fbfd; }}
    .time {{ white-space: nowrap; font-variant-numeric: tabular-nums; }}
    .pill {{ display: inline-block; border-radius: 999px; padding: 2px 8px; font-size: 12px; font-weight: 650; background: #e7eef5; color: var(--navy); }}
    .pill.report, .pill.list {{ background: #e5f4f5; color: var(--teal); }}
    .pill.delete, .pill.failed {{ background: var(--amber-bg); color: var(--amber); }}
    .pill.ok {{ background: #e7f6ee; color: #1d6b45; }}
    .note {{ background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 16px 18px; }}
    footer {{ margin-top: 28px; color: var(--muted); font-size: 13px; }}
    @media (max-width: 720px) {{ .stats {{ grid-template-columns: 1fr 1fr; }} main {{ padding: 24px 14px 48px; }} }}
  </style>
</head>
<body>
  <main>
    <header>
      <h1>What this run stored</h1>
      <p>{_esc(payload.get("org"))} · {_esc(payload.get("username"))}</p>
      <p class="meta">Run {_esc(payload.get("runId"))} · {_esc(show_time(payload.get("windowStart")))} to {_esc(show_time(payload.get("windowEnd")))}</p>
      <p class="meta">{_esc(payload.get("instanceUrl"))}</p>
    </header>
    <section class="stats">{"".join(stats)}</section>
    <h2>What the script did</h2>
    {("<table><thead><tr><th>When</th><th></th><th>Action</th><th>Result</th></tr></thead><tbody>" + "".join(action_rows) + "</tbody></table>") if action_rows else "<p>No action log was saved for this run.</p>"}
    <h2>Events Event Monitoring stored</h2>
    {("<table><thead><tr><th>Time</th><th>Event</th><th>User</th><th>What Salesforce recorded</th></tr></thead><tbody>" + "".join(event_rows) + "</tbody></table>") if event_rows else "<p>No stored events were attributed to this run.</p>"}
    <h2>Coverage</h2>
    <table><thead><tr><th>Result</th><th>Check</th></tr></thead><tbody>{"".join(coverage_rows)}</tbody></table>
    <h2>Event objects that could not be queried</h2>
    {("<ul>" + "".join(error_rows) + "</ul>") if error_rows else "<p>Every event object the script queried was readable.</p>"}
    <h2>Not generated from the API</h2>
    <ul>{not_attempted}</ul>
    {("<h2>Other events in the same window</h2><table><thead><tr><th>Time</th><th>Event</th><th>What Salesforce recorded</th></tr></thead><tbody>" + "".join(other_rows) + "</tbody></table>") if other_rows else ""}
    {("<h2>Cleanup</h2><ul>" + cleanup + "</ul>") if cleanup else ""}
    <div class="note">Reading the event objects added {_esc(payload.get("verificationQueries"))} ApiEvent rows. Those queries name ApiEvent, ReportEvent, and the other event objects. Generator queries contain {_esc(payload.get("runId"))}.</div>
    <footer>Source: stored Event Log Objects for this run. Times are EventDate.</footer>
  </main>
</body>
</html>
"""
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(document)


def latest_path():
    return str(Path(__file__).resolve().parent / "emgen-latest.json")


def run_verify(session, since, until, rounds=3):
    buckets = None
    for round_number in range(1, rounds + 1):
        wait = 25 if round_number == 1 else 40
        session.log(f"\nWaiting {wait}s for event storage (pass {round_number}/{rounds})...")
        time.sleep(wait)
        session.log("Querying Event Log Objects...")
        buckets = collect_attributed(session, since)
        missing = [label for label, ok in _coverage(session, buckets) if not ok and session.expected.get(label) is not False]
        # Stop early once every action we successfully performed has a stored event,
        # except LoginEvent which can lag, and except the tooling negative check.
        pending = []
        for label, ok in _coverage(session, buckets):
            if ok:
                continue
            if label.startswith("Tooling"):
                continue
            if label == "LogoutEvent":
                continue
            if session.expected.get(label) is False:
                continue
            pending.append(label)
        if not pending:
            break
        session.log("Still waiting on: " + ", ".join(pending))
    return buckets


def main():
    parser = argparse.ArgumentParser(description="Generate Shield RTEM activity and list the stored events.")
    parser.add_argument("--verify-only", action="store_true", help="Re-query events for the previous run.")
    args = parser.parse_args()

    session = OrgSession()
    if args.verify_only:
        with open(latest_path(), encoding="utf-8") as handle:
            previous = json.load(handle)
        session.run_id = previous["runId"]
        session.username = previous.get("username") or ""
        session.artifacts.update(previous.get("artifacts") or {})
        session.expected.update(previous.get("expected") or {})
        session.actions = previous.get("actions") or []
        since = datetime.fromisoformat(previous["windowStart"].replace("Z", "+00:00"))
        session.connect()
        until = utc_now()
        buckets = run_verify(session, since, until, rounds=2)
    else:
        session.connect()
        since = utc_now() - timedelta(seconds=5)
        try:
            session.generate()
        finally:
            if session.artifacts.get("assignment_id") or session.artifacts.get("permission_set_id"):
                session.log("\nCleaning up permission set...")
                session._cleanup_permission_set()
        until = utc_now()
        buckets = run_verify(session, since, until, rounds=3)

    print_events("Events this generator caused", buckets["generator"])
    print_events("Other events stored in the same window", buckets["other"])
    print(f"\nVerification queries against the event objects: {len(buckets['verification'])} ApiEvent row(s).")
    if buckets["errors"]:
        print("\nEvent objects that could not be queried:")
        for name, error in buckets["errors"].items():
            print(f"  {name}: {error}")

    print("\nCoverage")
    for label, ok in _coverage(session, buckets):
        state = coverage_state(session, buckets, label, ok)
        print(f"  {state:28} {label}")

    print("\nNot generated from the API")
    print("  LightningUriEvent and UriEvent need a browser session.")
    print("  LoginEvent needs a new login. This run reused the existing CLI session.")
    print("  LogoutEvent is the UI Log Out action.")
    print("  LoginAsEvent was not attempted.")
    print("  Threat Detection events are computed by Salesforce and are not part of this run.")

    leftovers = cleanup_notes(session)
    if leftovers:
        print("\nCleanup")
        for line in leftovers:
            print(f"  {line}")

    out = latest_path()
    stamped = out.replace("emgen-latest.json", f"emgen-{session.run_id}.json")
    html_stamped = stamped.replace(".json", ".html")
    html_latest = out.replace("emgen-latest.json", "emgen-latest.html")
    payload = write_results(session, since, until, buckets, out)
    write_results(session, since, until, buckets, stamped)
    write_html(payload, html_stamped)
    write_html(payload, html_latest)
    print(f"\nWrote {stamped}")
    print(f"Wrote {html_stamped}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
