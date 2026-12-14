"""ads-pilot: real Google Ads write actions, a generic mutate, and repaired reads.

Upstream mcp-ads registers ~220 `gads_*` write tools whose bodies were
generated from one placeholder: they ignore their parameters, run an unrelated
SELECT and report success. Upstream hides and refuses them. This module
re-registers the useful ones under the same names with real implementations,
all built on one mutate path (GoogleAdsService.Mutate).

Safety model
------------
* ``gads_mutate`` (arbitrary operations) and every REMOVE of a campaign, ad
  group or ad use propose-and-confirm: the first call validates the request
  with Google (``validate_only``), changes nothing and returns a ``checksum``;
  only a second call with the same parameters, ``validate_only=False`` and that
  checksum executes. The checksum binds customer id + operations, so a changed
  parameter cannot ride on an earlier approval.
* Every other write executes directly (like the rest of this server's tools)
  but accepts ``validate_only=True`` for a free dry run.

The propose-and-confirm design is adapted from googleads/google-ads-mcp
(Copyright 2026 Google LLC, Apache License 2.0); see NOTICE.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import ipaddress
import os
import socket
import time
import hmac
import json
import re
import urllib.parse
import urllib.request
from datetime import date, timedelta
from typing import Any, Iterable, Optional

from google.ads.googleads.errors import GoogleAdsException
from google.protobuf import json_format

from mcp_instance import mcp
from permissions import require_editor
from pilot_registry import PILOT_ACTIONS
from tools.google_ads_gads import _get_client, _search

__all__ = ["REGISTERED"]

# Names this module actually registered; tests compare it with PILOT_ACTIONS.
REGISTERED: set[str] = set()


def _pilot_tool(fn):
    """Register fn as an MCP tool, replacing any upstream stub of the same name."""
    name = fn.__name__
    if name not in PILOT_ACTIONS:
        raise RuntimeError(f"{name} is not listed in pilot_registry.PILOT_ACTIONS")
    mcp._tool_manager._tools.pop(name, None)  # upstream stub, if any
    REGISTERED.add(name)

    sig = inspect.signature(fn, eval_str=True)
    params = []
    for p in sig.parameters.values():
        ann = p.annotation
        if ann is str and (p.name.endswith("_id") or p.name == "customer_id"):
            ann = str | int  # models often send ids as numbers
        elif p.name in _FREE_TEXT_LISTS and ann in (list, Optional[list]):
            # a plain string must reach _list() intact ('a|b' or JSON), not be comma-split
            ann = list | str if ann is list else Optional[list | str]
        params.append(p.replace(annotation=ann))

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        for key, value in list(kwargs.items()):
            if (key.endswith("_id") or key == "customer_id") and isinstance(value, int) and not isinstance(value, bool):
                kwargs[key] = str(value)
        try:
            return fn(*args, **kwargs)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            return {"error": f"Invalid input: {exc}"}
        except Exception as exc:  # never surface a raw traceback to the client
            return _format_exception(exc)

    wrapper.__signature__ = sig.replace(parameters=params)
    return mcp.tool()(wrapper)


# Text lists whose items may contain commas: the dispatcher must not split them.
_FREE_TEXT_LISTS = {"headlines", "descriptions", "values"}


# ---------------------------------------------------------------------------
# Small input helpers
# ---------------------------------------------------------------------------

def _ids(value: Any) -> list[str]:
    """Accept a list, a JSON list string or a comma separated string of ids."""
    if value is None:
        return []
    if isinstance(value, (int, float)):
        return [str(int(value))]
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError:
                value = text.strip("[]").split(",")
        else:
            value = text.split(",")
    out: list[str] = []
    for item in value:
        s = str(item).strip().strip('"').strip("'")
        if s:
            out.append(s)
    return out


def _list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            return list(json.loads(text))
        return [v.strip() for v in text.split("|") if v.strip()] if "|" in text else [text]
    return list(value)


def _micros(amount: Any) -> int:
    """Currency units (e.g. 10.5) -> micros (10500000)."""
    return int(round(float(amount) * 1_000_000))


def _pair(value: str, sep: str = "~") -> tuple[str, str]:
    """'123~456' -> ('123', '456'); also accepts the full resource name."""
    tail = str(value).strip().split("/")[-1]
    if sep not in tail:
        raise ValueError(f"Expected 'parent_id{sep}child_id', got {value!r}")
    a, b = tail.split(sep, 1)
    return a, b


def _rn(cid: str, collection: str, *parts: str) -> str:
    return f"customers/{cid}/{collection}/" + "~".join(str(p) for p in parts)


def _iso_date(value: str) -> str:
    """Validate 'YYYY-MM-DD' (also stops GAQL injection through date params)."""
    return date.fromisoformat(str(value).strip()[:10]).isoformat()


def _status(value: str) -> str:
    s = str(value).strip().upper()
    if s not in ("ENABLED", "PAUSED"):
        raise ValueError(f"status must be ENABLED or PAUSED, got {value!r}")
    return s


# ---------------------------------------------------------------------------
# Mutate core
# ---------------------------------------------------------------------------

_OP_ACTIONS = ("create", "update", "remove")


def _substitute(obj: Any, cid: str) -> Any:
    if isinstance(obj, str):
        return obj.replace("{customer_id}", cid)
    if isinstance(obj, list):
        return [_substitute(v, cid) for v in obj]
    if isinstance(obj, dict):
        return {k: _substitute(v, cid) for k, v in obj.items()}
    return obj


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", str(name)).lower()


def _mask_paths(update: dict, prefix: str = "") -> list[str]:
    """Field-mask paths for every field set in an update body.

    Nested messages contribute their leaf paths; an empty dict (e.g. switching
    a campaign to ``maximize_conversions: {}``) contributes itself; lists are
    replaced wholesale, so they stop at the list.
    """
    paths: list[str] = []
    for key, value in update.items():
        key = _snake(key)  # ParseDict accepts camelCase; masks must be snake_case
        if not prefix and key == "resource_name":
            continue
        path = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            paths.extend(_mask_paths(value, path + "."))
        else:
            paths.append(path)
    return paths


def _split_op(op: dict) -> tuple[str, str, dict, list[str] | None]:
    if not isinstance(op, dict) or len(op) != 1:
        raise ValueError(
            "Each operation must be an object with exactly one key such as "
            "'campaign_operation', e.g. {\"campaign_operation\": {\"update\": {...}}}"
        )
    (op_field, body), = op.items()
    if not op_field.endswith("_operation") or not isinstance(body, dict):
        raise ValueError(f"Unknown operation key {op_field!r}; it must end in '_operation'.")
    actions = [a for a in _OP_ACTIONS if a in body]
    if len(actions) != 1:
        raise ValueError(f"{op_field} must contain exactly one of create / update / remove.")
    action = actions[0]
    mask = body.get("update_mask")
    if isinstance(mask, str):
        mask = [p.strip() for p in mask.split(",") if p.strip()]
    return op_field, action, body[action], mask


def _canonical(cid: str, ops: list[dict], partial_failure: bool) -> bytes:
    return json.dumps(
        {"customer_id": cid, "operations": ops, "partial_failure": bool(partial_failure)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


# Proposal checksums are HMACs under a server-side secret and expire, so a
# client cannot compute one itself and skip the proposal step. The secret is
# per process unless PILOT_CONFIRM_SECRET is set; a restart only means
# re-proposing.
_CONFIRM_SECRET = os.environ.get("PILOT_CONFIRM_SECRET", "").encode() or os.urandom(32)
CONFIRM_TTL_S = 15 * 60


def _checksum(cid: str, ops: list[dict], partial_failure: bool, issued: int | None = None) -> str:
    issued = int(time.time()) if issued is None else int(issued)
    mac = hmac.new(_CONFIRM_SECRET, f"{issued}|".encode() + _canonical(cid, ops, partial_failure),
                   hashlib.sha256).hexdigest()
    return f"{issued}.{mac}"


def _verify_checksum(checksum: str, cid: str, ops: list[dict], partial_failure: bool) -> str | None:
    """None when valid, otherwise the reason."""
    issued_s, _, _ = str(checksum).strip().lower().partition(".")
    if not issued_s.isdigit():
        return "Checksum is malformed."
    age = time.time() - int(issued_s)
    if age < -60 or age > CONFIRM_TTL_S:
        return "Checksum has expired (proposals are valid for 15 minutes)."
    expected = _checksum(cid, ops, partial_failure, int(issued_s))
    if not hmac.compare_digest(str(checksum).strip().lower().encode(), expected.encode()):
        return "Checksum does not match these parameters."
    return None


def _build_operations(client, ops: list[dict]):
    built = []
    summary = []
    for index, op in enumerate(ops):
        op_field, action, payload, mask = _split_op(op)
        mo = client.get_type("MutateOperation")
        pb = type(mo).pb(mo)
        body: dict[str, Any] = {action: payload}
        json_format.ParseDict({op_field: body}, pb)
        resource = ""
        paths: list[str] = []
        if action == "update":
            paths = mask or _mask_paths(payload)
            if not paths:
                raise ValueError(f"operation {index}: update sets no fields.")
            getattr(pb, op_field).update_mask.paths.extend(paths)
            resource = payload.get("resource_name", "")
        elif action == "remove":
            resource = payload if isinstance(payload, str) else ""
        else:
            resource = payload.get("resource_name", "") if isinstance(payload, dict) else ""
        built.append(mo)
        item = {
            "index": index,
            "operation": f"{op_field.removesuffix('_operation')}.{action}",
            "resource": resource or "(new)",
        }
        if action == "update":
            item["fields"] = paths
        elif action == "create" and isinstance(payload, dict):
            item["fields"] = sorted(k for k in payload if k != "resource_name")
        summary.append(item)
    return built, summary


def _error_code(error) -> str:
    try:
        code_pb = type(error.error_code).pb(error.error_code)
        field = code_pb.WhichOneof("error_code")
        if field:
            enum_value = getattr(error.error_code, field)
            return f"{field}.{getattr(enum_value, 'name', enum_value)}"
    except Exception:  # pragma: no cover - defensive formatting only
        pass
    return "UNKNOWN"


def _location(error) -> str:
    try:
        parts = []
        for el in error.location.field_path_elements:
            parts.append(f"{el.field_name}[{el.index}]" if "index" in el else el.field_name)
        return ".".join(parts)
    except Exception:  # pragma: no cover
        return ""


def _format_failure(failure) -> list[dict]:
    out = []
    for error in failure.errors:
        entry = {"code": _error_code(error), "message": error.message}
        where = _location(error)
        if where:
            entry["location"] = where
        out.append(entry)
    return out


def _format_exception(exc: Exception) -> dict:
    if isinstance(exc, GoogleAdsException):
        return {
            "error": "Google Ads API rejected the request.",
            "request_id": exc.request_id,
            "errors": _format_failure(exc.failure),
        }
    return {"error": f"{type(exc).__name__}: {exc}"}


def _result_resource_names(response) -> list[str]:
    names = []
    for item in response.mutate_operation_responses:
        pb = type(item).pb(item)
        field = pb.WhichOneof("response")
        if not field:
            names.append("")
            continue
        names.append(getattr(getattr(pb, field), "resource_name", ""))
    return names


def _partial_errors(client, response) -> list[dict]:
    status = response.partial_failure_error
    if not status or not status.code:
        return []
    failure_type = type(client.get_type("GoogleAdsFailure"))
    errors: list[dict] = []
    for detail in status.details:
        failure = failure_type.deserialize(detail.value)
        errors.extend(_format_failure(failure))
    return errors or [{"message": status.message}]


def _send(customer_id: str, ops: list[dict], *, validate_only: bool, partial_failure: bool):
    client, cid = _get_client(customer_id)
    ops = _substitute(ops, cid)
    built, summary = _build_operations(client, ops)
    service = client.get_service("GoogleAdsService")
    request = client.get_type("MutateGoogleAdsRequest")
    request.customer_id = cid
    request.mutate_operations.extend(built)
    request.validate_only = bool(validate_only)
    request.partial_failure = bool(partial_failure)
    response = service.mutate(request=request)
    return client, cid, ops, summary, response


# ---------------------------------------------------------------------------
# Audit log of real (non-validate) changes
# ---------------------------------------------------------------------------
# One JSON line per executed mutate: when, which tool, which account, what was
# sent and how it ended. Dry runs and proposals are not logged -- nothing
# changed. The idea follows googleads/google-ads-mcp's tool-call auditability
# (Copyright 2026 Google LLC, Apache License 2.0); see NOTICE.
#
# ADS_PILOT_AUDIT_LOG overrides the path; "off" disables it. The default is
# $MCP_ADS_HOME (the service's state dir) or the home directory. Writing the
# log must never fail the change itself, so every error here is swallowed.

def _audit_path() -> str | None:
    configured = os.environ.get("ADS_PILOT_AUDIT_LOG", "").strip()
    if configured.lower() in {"off", "0", "false", "none"}:
        return None
    if configured:
        return configured
    base = os.environ.get("MCP_ADS_HOME", "").strip() or os.path.expanduser("~")
    return os.path.join(base, "ads-pilot-audit.jsonl")


def _audit(tool_name: str, customer_id: str, operations: list, status: str, *,
           summary: list | None = None, errors: Any = None) -> None:
    path = _audit_path()
    if not path:
        return
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tool": tool_name,
        "customer_id": str(customer_id or ""),
        "status": status,
        "operations": operations,
    }
    if summary:
        entry["summary"] = summary
    if errors:
        entry["errors"] = errors
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


def run_mutate(
    customer_id: str,
    operations: list[dict],
    *,
    validate_only: bool = False,
    checksum: str = "",
    require_confirmation: bool = False,
    partial_failure: bool = False,
    tool_name: str = "gads_mutate",
) -> dict:
    """Validate or execute operations; enforce propose-and-confirm when asked."""
    denied = require_editor(tool_name)
    if denied:
        return json.loads(denied)
    if not operations:
        return {"error": "No operations to send."}
    try:
        if validate_only or (require_confirmation and not checksum):
            client, cid, ops, summary, resp = _send(
                customer_id, operations, validate_only=True, partial_failure=partial_failure
            )
            errors = _partial_errors(client, resp) if partial_failure else []
            if errors:
                return {
                    "status": "INVALID",
                    "error": "Google rejected part of the request in validation. Nothing has been changed.",
                    "customer_id": cid,
                    "operations": summary,
                    "errors": errors,
                }
            proposal = {
                "status": "PROPOSED",
                "validate_only": True,
                "customer_id": cid,
                "operations": summary,
                "message": "Google validated the request. Nothing has been changed.",
            }
            if require_confirmation:
                proposal["checksum"] = _checksum(cid, ops, partial_failure)
                proposal["message"] += (
                    " Show these operations to the user and wait for explicit "
                    "confirmation, then call again with the exact same parameters, "
                    "validate_only=false and this checksum."
                )
            return proposal

        if require_confirmation:
            client, cid = _get_client(customer_id)
            problem = _verify_checksum(checksum, cid, _substitute(operations, cid), partial_failure)
            if problem:
                return {
                    "error": f"{problem} Call again with validate_only=true to get a fresh "
                    "proposal and checksum."
                }

        try:
            client, cid, ops, summary, response = _send(
                customer_id, operations, validate_only=False, partial_failure=partial_failure
            )
        except Exception as exc:
            failure = _format_exception(exc)
            _audit(tool_name, customer_id, operations, "FAILED", errors=failure)
            raise
        names = _result_resource_names(response)
        for item, name in zip(summary, names):
            if name:
                item["result"] = name
        result = {"status": "DONE", "success": True, "customer_id": cid, "operations": summary}
        errors = _partial_errors(client, response) if partial_failure else []
        if errors:
            result["success"] = False
            result["status"] = "PARTIAL"
            result["errors"] = errors
        _audit(tool_name, cid, ops, result["status"], summary=summary, errors=errors or None)
        return result
    except (ValueError, json_format.ParseError) as exc:
        return {"error": f"Invalid operations: {exc}"}
    except Exception as exc:  # GoogleAdsException and transport errors
        return _format_exception(exc)


# ---------------------------------------------------------------------------
# Generic mutate
# ---------------------------------------------------------------------------

@_pilot_tool
def gads_mutate(
    operations: list,
    validate_only: bool = True,
    checksum: str = "",
    partial_failure: bool = False,
    customer_id: str = "",
) -> dict:
    """[WRITE] Run any Google Ads API change (GoogleAdsService.Mutate) — the escape hatch for anything the named actions do not cover.

    Two steps, always:
      1. Call with validate_only=true (default). Google validates; nothing changes.
         You get the operations back plus a checksum. Show them to the user.
      2. After the user explicitly confirms, call again with the SAME operations,
         validate_only=false and the checksum.

    operations: list of MutateOperation objects in Google Ads API JSON (snake_case
    field names, enum names as strings, money in micros). One key per item:
      {"campaign_operation": {"update": {"resource_name": "customers/{customer_id}/campaigns/123",
                                          "geo_target_type_setting": {"positive_geo_target_type": "PRESENCE"}}}}
      {"ad_group_criterion_operation": {"remove": "customers/{customer_id}/adGroupCriteria/111~222"}}
      {"campaign_asset_operation": {"create": {"campaign": "customers/{customer_id}/campaigns/1",
                                              "asset": "customers/{customer_id}/assets/2", "field_type": "SITELINK"}}}
    "{customer_id}" inside any string is replaced with the account id. For update,
    update_mask is computed from the fields you set unless you pass one. Creates can
    reference each other with negative temporary ids (customers/{customer_id}/campaignBudgets/-1).
    partial_failure=true lets valid operations succeed when others fail.
    """
    ops = _list(operations)
    return run_mutate(
        customer_id,
        ops,
        validate_only=validate_only,
        checksum=checksum,
        require_confirmation=True,
        partial_failure=partial_failure,
        tool_name="gads_mutate",
    )


# ---------------------------------------------------------------------------
# Campaigns
# ---------------------------------------------------------------------------

def _campaign_status_ops(campaign_ids: Iterable[str], status: str) -> list[dict]:
    return [
        {"campaign_operation": {"update": {
            "resource_name": "customers/{customer_id}/campaigns/" + cid_, "status": status}}}
        for cid_ in campaign_ids
    ]


@_pilot_tool
def gads_pause_campaign(campaign_id: str, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Pause one campaign."""
    return run_mutate(customer_id, _campaign_status_ops(_ids(campaign_id), "PAUSED"),
                      validate_only=validate_only, tool_name="gads_pause_campaign")


@_pilot_tool
def gads_bulk_pause_campaigns(campaign_ids: list, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Pause several campaigns in one request. campaign_ids: list of ids."""
    return run_mutate(customer_id, _campaign_status_ops(_ids(campaign_ids), "PAUSED"),
                      validate_only=validate_only, tool_name="gads_bulk_pause_campaigns")


@_pilot_tool
def gads_bulk_enable_campaigns(campaign_ids: list, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Enable (unpause) several campaigns in one request."""
    return run_mutate(customer_id, _campaign_status_ops(_ids(campaign_ids), "ENABLED"),
                      validate_only=validate_only, tool_name="gads_bulk_enable_campaigns")


def _remove_ops(op_field: str, collection: str, keys: Iterable[str]) -> list[dict]:
    return [{op_field: {"remove": f"customers/{{customer_id}}/{collection}/{key}"}} for key in keys]


@_pilot_tool
def gads_remove_campaign(campaign_id: str, validate_only: bool = True, checksum: str = "",
                         customer_id: str = "") -> dict:
    """[WRITE, PERMANENT] Remove a campaign. Propose-and-confirm: first call returns a checksum; repeat with validate_only=false and the checksum after the user confirms."""
    return run_mutate(customer_id, _remove_ops("campaign_operation", "campaigns", _ids(campaign_id)),
                      validate_only=validate_only, checksum=checksum, require_confirmation=True,
                      tool_name="gads_remove_campaign")


@_pilot_tool
def gads_bulk_remove_campaigns(campaign_ids: list, validate_only: bool = True, checksum: str = "",
                               customer_id: str = "") -> dict:
    """[WRITE, PERMANENT] Remove several campaigns. Propose-and-confirm (see gads_remove_campaign)."""
    return run_mutate(customer_id, _remove_ops("campaign_operation", "campaigns", _ids(campaign_ids)),
                      validate_only=validate_only, checksum=checksum, require_confirmation=True,
                      tool_name="gads_bulk_remove_campaigns")


@_pilot_tool
def gads_update_campaign(
    campaign_id: str,
    name: Optional[str] = None,
    status: Optional[str] = None,
    end_date: Optional[str] = None,
    customer_id: str = "",
    validate_only: bool = False,
) -> dict:
    """[WRITE] Rename a campaign, change its status (ENABLED/PAUSED) or set its end date (YYYY-MM-DD)."""
    update: dict[str, Any] = {"resource_name": "customers/{customer_id}/campaigns/" + str(campaign_id)}
    if name:
        update["name"] = name
    if status:
        update["status"] = _status(status)
    if end_date:
        # v26 Campaign has end_date_time ('YYYY-MM-DD HH:MM:SS'), not end_date.
        update["end_date_time"] = f"{_iso_date(end_date)} 23:59:59"
    if len(update) == 1:
        return {"error": "Nothing to update: pass name, status or end_date."}
    return run_mutate(customer_id, [{"campaign_operation": {"update": update}}],
                      validate_only=validate_only, tool_name="gads_update_campaign")


@_pilot_tool
def gads_set_campaign_geo_target_type(
    campaign_id: str,
    positive_geo_target_type: str = "",
    negative_geo_target_type: str = "",
    customer_id: str = "",
    validate_only: bool = False,
) -> dict:
    """[WRITE] Location options. positive_geo_target_type: PRESENCE (people in the targeted area) or PRESENCE_OR_INTEREST (also people interested in it). negative_geo_target_type: PRESENCE or PRESENCE_OR_INTEREST."""
    setting: dict[str, str] = {}
    allowed = {"PRESENCE", "PRESENCE_OR_INTEREST"}
    for key, value in (("positive_geo_target_type", positive_geo_target_type),
                       ("negative_geo_target_type", negative_geo_target_type)):
        if value:
            value = value.strip().upper()
            if value not in allowed:
                return {"error": f"{key} must be PRESENCE or PRESENCE_OR_INTEREST, got {value!r}."}
            setting[key] = value
    if not setting:
        return {"error": "Pass positive_geo_target_type and/or negative_geo_target_type."}
    op = {"campaign_operation": {"update": {
        "resource_name": "customers/{customer_id}/campaigns/" + str(campaign_id),
        "geo_target_type_setting": setting,
    }}}
    return run_mutate(customer_id, [op], validate_only=validate_only,
                      tool_name="gads_set_campaign_geo_target_type")


@_pilot_tool
def gads_update_budget(
    daily_amount: float,
    campaign_id: str = "",
    budget_id: str = "",
    customer_id: str = "",
    validate_only: bool = False,
) -> dict:
    """[WRITE] Set a campaign's daily budget in account currency (e.g. 15 = €15/day). Pass campaign_id (its budget is looked up) or budget_id. A shared budget changes for every campaign that uses it."""
    if not budget_id:
        if not campaign_id:
            return {"error": "Pass campaign_id or budget_id."}
        try:
            rows = _search(
                f"SELECT campaign.campaign_budget, campaign_budget.explicitly_shared "
                f"FROM campaign WHERE campaign.id = {int(campaign_id)}",
                customer_id,
            )
        except Exception as exc:
            return _format_exception(exc)
        if not rows:
            return {"error": f"Campaign {campaign_id} not found."}
        budget_rn = rows[0].campaign.campaign_budget
    else:
        budget_rn = "customers/{customer_id}/campaignBudgets/" + str(budget_id)
    op = {"campaign_budget_operation": {"update": {
        "resource_name": budget_rn, "amount_micros": _micros(daily_amount)}}}
    return run_mutate(customer_id, [op], validate_only=validate_only, tool_name="gads_update_budget")


def _bidding_op(campaign_id: str, scheme: dict) -> list[dict]:
    update = {"resource_name": "customers/{customer_id}/campaigns/" + str(campaign_id)}
    update.update(scheme)
    return [{"campaign_operation": {"update": update}}]


@_pilot_tool
def gads_set_maximize_conversions(campaign_id: str, target_cpa: Optional[float] = None,
                                  customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Switch a campaign to Maximise conversions, optionally with a target CPA in account currency."""
    scheme = {"target_cpa_micros": _micros(target_cpa)} if target_cpa else {}
    return run_mutate(customer_id, _bidding_op(campaign_id, {"maximize_conversions": scheme}),
                      validate_only=validate_only, tool_name="gads_set_maximize_conversions")


@_pilot_tool
def gads_set_target_cpa(campaign_id: str, target_cpa: float, customer_id: str = "",
                        validate_only: bool = False) -> dict:
    """[WRITE] Maximise conversions with a target cost per conversion (account currency)."""
    return run_mutate(customer_id,
                      _bidding_op(campaign_id, {"maximize_conversions": {"target_cpa_micros": _micros(target_cpa)}}),
                      validate_only=validate_only, tool_name="gads_set_target_cpa")


@_pilot_tool
def gads_set_maximize_conversion_value(campaign_id: str, target_roas: Optional[float] = None,
                                       customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Switch to Maximise conversion value, optionally with target ROAS (e.g. 4.0 = 400%)."""
    scheme = {"target_roas": float(target_roas)} if target_roas else {}
    return run_mutate(customer_id, _bidding_op(campaign_id, {"maximize_conversion_value": scheme}),
                      validate_only=validate_only, tool_name="gads_set_maximize_conversion_value")


@_pilot_tool
def gads_set_target_roas(campaign_id: str, target_roas: float, customer_id: str = "",
                         validate_only: bool = False) -> dict:
    """[WRITE] Maximise conversion value with a target ROAS (e.g. 4.0 = 400%)."""
    return run_mutate(customer_id,
                      _bidding_op(campaign_id, {"maximize_conversion_value": {"target_roas": float(target_roas)}}),
                      validate_only=validate_only, tool_name="gads_set_target_roas")


@_pilot_tool
def gads_set_maximize_clicks(campaign_id: str, max_cpc: Optional[float] = None,
                             customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Switch to Maximise clicks, optionally with a maximum CPC bid limit (account currency)."""
    scheme = {"cpc_bid_ceiling_micros": _micros(max_cpc)} if max_cpc else {}
    return run_mutate(customer_id, _bidding_op(campaign_id, {"target_spend": scheme}),
                      validate_only=validate_only, tool_name="gads_set_maximize_clicks")


# ---------------------------------------------------------------------------
# Ad groups
# ---------------------------------------------------------------------------

def _ad_group_status_ops(ids: Iterable[str], status: str) -> list[dict]:
    return [{"ad_group_operation": {"update": {
        "resource_name": "customers/{customer_id}/adGroups/" + i, "status": status}}} for i in ids]


@_pilot_tool
def gads_pause_ad_group(ad_group_id: str, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Pause one ad group."""
    return run_mutate(customer_id, _ad_group_status_ops(_ids(ad_group_id), "PAUSED"),
                      validate_only=validate_only, tool_name="gads_pause_ad_group")


@_pilot_tool
def gads_enable_ad_group(ad_group_id: str, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Enable one ad group."""
    return run_mutate(customer_id, _ad_group_status_ops(_ids(ad_group_id), "ENABLED"),
                      validate_only=validate_only, tool_name="gads_enable_ad_group")


@_pilot_tool
def gads_bulk_pause_ad_groups(ad_group_ids: list, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Pause several ad groups."""
    return run_mutate(customer_id, _ad_group_status_ops(_ids(ad_group_ids), "PAUSED"),
                      validate_only=validate_only, tool_name="gads_bulk_pause_ad_groups")


@_pilot_tool
def gads_bulk_enable_ad_groups(ad_group_ids: list, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Enable several ad groups."""
    return run_mutate(customer_id, _ad_group_status_ops(_ids(ad_group_ids), "ENABLED"),
                      validate_only=validate_only, tool_name="gads_bulk_enable_ad_groups")


@_pilot_tool
def gads_remove_ad_group(ad_group_id: str, validate_only: bool = True, checksum: str = "",
                         customer_id: str = "") -> dict:
    """[WRITE, PERMANENT] Remove an ad group. Propose-and-confirm (first call returns a checksum)."""
    return run_mutate(customer_id, _remove_ops("ad_group_operation", "adGroups", _ids(ad_group_id)),
                      validate_only=validate_only, checksum=checksum, require_confirmation=True,
                      tool_name="gads_remove_ad_group")


@_pilot_tool
def gads_bulk_remove_ad_groups(ad_group_ids: list, validate_only: bool = True, checksum: str = "",
                               customer_id: str = "") -> dict:
    """[WRITE, PERMANENT] Remove several ad groups. Propose-and-confirm."""
    return run_mutate(customer_id, _remove_ops("ad_group_operation", "adGroups", _ids(ad_group_ids)),
                      validate_only=validate_only, checksum=checksum, require_confirmation=True,
                      tool_name="gads_bulk_remove_ad_groups")


@_pilot_tool
def gads_update_ad_group(
    ad_group_id: str,
    name: Optional[str] = None,
    status: Optional[str] = None,
    cpc_bid: Optional[float] = None,
    customer_id: str = "",
    validate_only: bool = False,
) -> dict:
    """[WRITE] Rename an ad group, change status (ENABLED/PAUSED) or default max CPC (account currency)."""
    update: dict[str, Any] = {"resource_name": "customers/{customer_id}/adGroups/" + str(ad_group_id)}
    if name:
        update["name"] = name
    if status:
        update["status"] = _status(status)
    if cpc_bid is not None:
        update["cpc_bid_micros"] = _micros(cpc_bid)
    if len(update) == 1:
        return {"error": "Nothing to update: pass name, status or cpc_bid."}
    return run_mutate(customer_id, [{"ad_group_operation": {"update": update}}],
                      validate_only=validate_only, tool_name="gads_update_ad_group")


# ---------------------------------------------------------------------------
# Ads
# ---------------------------------------------------------------------------

def _ad_keys(ads: Any, ad_group_id: str = "") -> list[str]:
    """Normalise ads to 'adGroupId~adId'. Accepts 'ag~ad', resource names, or ad ids with ad_group_id."""
    keys = []
    for item in _ids(ads):
        if "~" in item:
            a, b = _pair(item)
            keys.append(f"{a}~{b}")
        elif ad_group_id:
            keys.append(f"{ad_group_id}~{item}")
        else:
            raise ValueError(f"Ad {item!r}: pass 'adGroupId~adId' or also give ad_group_id.")
    return keys


def _ad_status_ops(keys: Iterable[str], status: str) -> list[dict]:
    return [{"ad_group_ad_operation": {"update": {
        "resource_name": "customers/{customer_id}/adGroupAds/" + k, "status": status}}} for k in keys]


def _ad_status(ads, ad_group_id, status, customer_id, validate_only, tool):
    try:
        keys = _ad_keys(ads, ad_group_id)
    except ValueError as exc:
        return {"error": str(exc)}
    return run_mutate(customer_id, _ad_status_ops(keys, status), validate_only=validate_only, tool_name=tool)


@_pilot_tool
def gads_pause_ad(ad_id: str, ad_group_id: str = "", customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Pause one ad. ad_id: 'adGroupId~adId', or the ad id plus ad_group_id."""
    return _ad_status(ad_id, ad_group_id, "PAUSED", customer_id, validate_only, "gads_pause_ad")


@_pilot_tool
def gads_enable_ad(ad_id: str, ad_group_id: str = "", customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Enable one ad. ad_id: 'adGroupId~adId', or the ad id plus ad_group_id."""
    return _ad_status(ad_id, ad_group_id, "ENABLED", customer_id, validate_only, "gads_enable_ad")


@_pilot_tool
def gads_bulk_pause_ads(ads: list, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Pause several ads. ads: list of 'adGroupId~adId'."""
    return _ad_status(ads, "", "PAUSED", customer_id, validate_only, "gads_bulk_pause_ads")


@_pilot_tool
def gads_bulk_enable_ads(ads: list, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Enable several ads. ads: list of 'adGroupId~adId'."""
    return _ad_status(ads, "", "ENABLED", customer_id, validate_only, "gads_bulk_enable_ads")


@_pilot_tool
def gads_bulk_update_ad_status(ads: list, status: str, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Set ENABLED or PAUSED on several ads. ads: list of 'adGroupId~adId'."""
    try:
        status = _status(status)
    except ValueError as exc:
        return {"error": str(exc)}
    return _ad_status(ads, "", status, customer_id, validate_only, "gads_bulk_update_ad_status")


@_pilot_tool
def gads_remove_ad(ad_id: str, ad_group_id: str = "", validate_only: bool = True, checksum: str = "",
                   customer_id: str = "") -> dict:
    """[WRITE, PERMANENT] Remove an ad. Propose-and-confirm (first call returns a checksum)."""
    try:
        keys = _ad_keys(ad_id, ad_group_id)
    except ValueError as exc:
        return {"error": str(exc)}
    return run_mutate(customer_id, _remove_ops("ad_group_ad_operation", "adGroupAds", keys),
                      validate_only=validate_only, checksum=checksum, require_confirmation=True,
                      tool_name="gads_remove_ad")


@_pilot_tool
def gads_bulk_remove_ads(ads: list, validate_only: bool = True, checksum: str = "", customer_id: str = "") -> dict:
    """[WRITE, PERMANENT] Remove several ads ('adGroupId~adId'). Propose-and-confirm."""
    try:
        keys = _ad_keys(ads)
    except ValueError as exc:
        return {"error": str(exc)}
    return run_mutate(customer_id, _remove_ops("ad_group_ad_operation", "adGroupAds", keys),
                      validate_only=validate_only, checksum=checksum, require_confirmation=True,
                      tool_name="gads_bulk_remove_ads")


def _text_assets(items: Any, kind: str) -> list[dict]:
    out = []
    for item in _list(items):
        if isinstance(item, dict):
            entry = {"text": str(item["text"])}
            pin = item.get("pinned_field") or item.get("pin")
            if pin:
                pin = str(pin).upper()
                if pin.isdigit():
                    pin = f"{kind}_{pin}"
                entry["pinned_field"] = pin
            out.append(entry)
        else:
            out.append({"text": str(item)})
    return out


@_pilot_tool
def gads_update_ad(
    ad_id: str,
    headlines: Optional[list] = None,
    descriptions: Optional[list] = None,
    final_urls: Optional[list] = None,
    path1: Optional[str] = None,
    path2: Optional[str] = None,
    customer_id: str = "",
    validate_only: bool = False,
) -> dict:
    """[WRITE] Edit a responsive search ad in place (keeps its history). headlines (3-15, ≤30 chars) / descriptions (2-4, ≤90 chars): lists of strings or {"text", "pin": 1|2|3}; each list REPLACES the current one. Also final_urls, path1, path2 (≤15 chars). The edited ad goes back to policy review."""
    ad_key = str(ad_id).split("~")[-1].split("/")[-1]
    update: dict[str, Any] = {"resource_name": "customers/{customer_id}/ads/" + ad_key}
    rsa: dict[str, Any] = {}
    if headlines is not None:
        rsa["headlines"] = _text_assets(headlines, "HEADLINE")
    if descriptions is not None:
        rsa["descriptions"] = _text_assets(descriptions, "DESCRIPTION")
    if path1 is not None:
        rsa["path1"] = path1
    if path2 is not None:
        rsa["path2"] = path2
    if rsa:
        update["responsive_search_ad"] = rsa
    if final_urls is not None:
        update["final_urls"] = [str(u) for u in _list(final_urls)]
    if len(update) == 1:
        return {"error": "Nothing to update."}
    return run_mutate(customer_id, [{"ad_operation": {"update": update}}],
                      validate_only=validate_only, tool_name="gads_update_ad")


@_pilot_tool
def gads_set_ad_final_urls(ad_id: str, final_urls: list, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Replace an ad's final URLs (landing page)."""
    ad_key = str(ad_id).split("~")[-1].split("/")[-1]
    op = {"ad_operation": {"update": {
        "resource_name": "customers/{customer_id}/ads/" + ad_key,
        "final_urls": [str(u) for u in _list(final_urls)]}}}
    return run_mutate(customer_id, [op], validate_only=validate_only, tool_name="gads_set_ad_final_urls")


@_pilot_tool
def gads_update_rsa_paths(ad_id: str, path1: Optional[str] = None, path2: Optional[str] = None,
                          customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Set the display URL paths of a responsive search ad (≤15 chars each). Only the paths you pass change; pass "" to clear one."""
    ad_key = str(ad_id).split("~")[-1].split("/")[-1]
    paths = {k: v for k, v in (("path1", path1), ("path2", path2)) if v is not None}
    if not paths:
        return {"error": "Pass path1 and/or path2."}
    op = {"ad_operation": {"update": {
        "resource_name": "customers/{customer_id}/ads/" + ad_key,
        "responsive_search_ad": paths}}}
    return run_mutate(customer_id, [op], validate_only=validate_only, tool_name="gads_update_rsa_paths")


@_pilot_tool
def gads_bulk_set_ad_final_urls(updates: list, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Replace final URLs on several ads. updates: [{"ad_id": "123", "final_urls": ["https://..."]}]."""
    ops = []
    for item in _list(updates):
        ad_key = str(item["ad_id"]).split("~")[-1].split("/")[-1]
        ops.append({"ad_operation": {"update": {
            "resource_name": "customers/{customer_id}/ads/" + ad_key,
            "final_urls": [str(u) for u in _list(item["final_urls"])]}}})
    return run_mutate(customer_id, ops, validate_only=validate_only, tool_name="gads_bulk_set_ad_final_urls")


# ---------------------------------------------------------------------------
# Keywords
# ---------------------------------------------------------------------------

def _keyword_keys(keywords: Any, ad_group_id: str = "") -> list[str]:
    keys = []
    for item in _ids(keywords):
        if "~" in item:
            a, b = _pair(item)
            keys.append(f"{a}~{b}")
        elif ad_group_id:
            keys.append(f"{ad_group_id}~{item}")
        else:
            raise ValueError(f"Keyword {item!r}: pass 'adGroupId~criterionId' or also give ad_group_id.")
    return keys


def _keyword_status(keywords, ad_group_id, status, customer_id, validate_only, tool):
    try:
        keys = _keyword_keys(keywords, ad_group_id)
    except ValueError as exc:
        return {"error": str(exc)}
    ops = [{"ad_group_criterion_operation": {"update": {
        "resource_name": "customers/{customer_id}/adGroupCriteria/" + k, "status": status}}} for k in keys]
    return run_mutate(customer_id, ops, validate_only=validate_only, tool_name=tool)


@_pilot_tool
def gads_bulk_pause_keywords(keywords: list, ad_group_id: str = "", customer_id: str = "",
                             validate_only: bool = False) -> dict:
    """[WRITE] Pause keywords. keywords: list of 'adGroupId~criterionId' (or criterion ids plus ad_group_id)."""
    return _keyword_status(keywords, ad_group_id, "PAUSED", customer_id, validate_only, "gads_bulk_pause_keywords")


@_pilot_tool
def gads_bulk_enable_keywords(keywords: list, ad_group_id: str = "", customer_id: str = "",
                              validate_only: bool = False) -> dict:
    """[WRITE] Enable keywords. keywords: list of 'adGroupId~criterionId' (or criterion ids plus ad_group_id)."""
    return _keyword_status(keywords, ad_group_id, "ENABLED", customer_id, validate_only, "gads_bulk_enable_keywords")


@_pilot_tool
def gads_bulk_remove_keywords(keywords: list, ad_group_id: str = "", customer_id: str = "",
                              validate_only: bool = False) -> dict:
    """[WRITE] Remove keywords in one request (pausing is the reversible option). keywords: list of 'adGroupId~criterionId' (or criterion ids plus ad_group_id)."""
    try:
        keys = _keyword_keys(keywords, ad_group_id)
    except ValueError as exc:
        return {"error": str(exc)}
    return run_mutate(customer_id, _remove_ops("ad_group_criterion_operation", "adGroupCriteria", keys),
                      validate_only=validate_only, tool_name="gads_bulk_remove_keywords")


@_pilot_tool
def gads_remove_keyword(ad_group_id: str, criterion_id: str, customer_id: str = "",
                        validate_only: bool = False) -> dict:
    """[WRITE] Remove one keyword (pausing is the reversible option)."""
    return gads_bulk_remove_keywords(f"{ad_group_id}~{criterion_id}", "", customer_id, validate_only)


@_pilot_tool
def gads_update_keyword(
    ad_group_id: str,
    criterion_id: str,
    status: Optional[str] = None,
    cpc_bid: Optional[float] = None,
    final_url: Optional[str] = None,
    customer_id: str = "",
    validate_only: bool = False,
) -> dict:
    """[WRITE] Change a keyword's status (ENABLED/PAUSED), max CPC (account currency) or final URL."""
    update: dict[str, Any] = {
        "resource_name": f"customers/{{customer_id}}/adGroupCriteria/{ad_group_id}~{criterion_id}"}
    if status:
        update["status"] = _status(status)
    if cpc_bid is not None:
        update["cpc_bid_micros"] = _micros(cpc_bid)
    if final_url:
        update["final_urls"] = [final_url]
    if len(update) == 1:
        return {"error": "Nothing to update: pass status, cpc_bid or final_url."}
    return run_mutate(customer_id, [{"ad_group_criterion_operation": {"update": update}}],
                      validate_only=validate_only, tool_name="gads_update_keyword")


@_pilot_tool
def gads_bulk_update_keyword_bids(updates: list, customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Set max CPC on several keywords. updates: [{"keyword": "adGroupId~criterionId", "cpc_bid": 1.2}]."""
    ops = []
    for item in _list(updates):
        a, b = _pair(item.get("keyword") or item.get("criterion_resource_name"))
        ops.append({"ad_group_criterion_operation": {"update": {
            "resource_name": f"customers/{{customer_id}}/adGroupCriteria/{a}~{b}",
            "cpc_bid_micros": _micros(item["cpc_bid"]) if "cpc_bid" in item else int(item["cpc_bid_micros"]),
        }}})
    return run_mutate(customer_id, ops, validate_only=validate_only, tool_name="gads_bulk_update_keyword_bids")


# ---------------------------------------------------------------------------
# Negative keywords and shared lists
# ---------------------------------------------------------------------------

_MATCH_TYPES = {"BROAD", "PHRASE", "EXACT"}


def _keyword_infos(keywords: Any, default_match: str = "PHRASE") -> list[dict]:
    out = []
    for item in _list(keywords):
        if isinstance(item, dict):
            text, match = item["text"], item.get("match_type", default_match)
        else:
            text, match = str(item), default_match
        match = str(match).upper()
        if match not in _MATCH_TYPES:
            raise ValueError(f"match_type must be BROAD, PHRASE or EXACT, got {match!r}")
        out.append({"text": str(text).strip(), "match_type": match})
    if not out:
        raise ValueError("No keywords given.")
    return out


# ---------------------------------------------------------------------------
# Conflict check: negatives that would block the account's own keywords
# ---------------------------------------------------------------------------
# Before negative keywords are added (to a campaign, an ad group or a shared
# list that campaigns use) the account's active keywords in the affected scope
# are read and matched against them. A real change that would block any of
# them is refused unless allow_conflicts=true; a dry run reports the conflicts.
# The matching rules and the check itself follow googleads/google-ads-mcp
# (Copyright 2026 Google LLC, Apache License 2.0); see NOTICE.

_CONFLICT_ROW_LIMIT = 10000
_CONFLICTS_SHOWN = 20


def _negative_blocks(neg_text: str, neg_match: str, pos_text: str) -> bool:
    """Google's negative matching on words: EXACT = same words in order,
    PHRASE = the words appear together in order, BROAD = all words appear."""
    neg = str(neg_text).lower().split()
    pos = str(pos_text).lower().split()
    if not neg or not pos:
        return False
    match = str(neg_match).upper()
    if match == "EXACT":
        return neg == pos
    if match == "PHRASE":
        n = len(neg)
        return any(pos[i:i + n] == neg for i in range(len(pos) - n + 1))
    if match == "BROAD":
        return set(neg) <= set(pos)
    return False


def _numeric(value: Any, field: str) -> str:
    text = str(value).strip()
    if not text.isdigit():
        raise ValueError(f"{field} must be a numeric id, got {value!r}")
    return text


def _enum(value: Any) -> str:
    return getattr(value, "name", str(value or ""))


def _active_keywords(customer_id: str, *, campaign_ids: Iterable[str] = (), ad_group_id: str = "",
                     all_campaigns: bool = False) -> list[dict]:
    """Enabled positive keywords in enabled ad groups of the given scope."""
    if ad_group_id:
        scope = f"ad_group.id = {_numeric(ad_group_id, 'ad_group_id')}"
    elif all_campaigns:
        scope = "campaign.status = 'ENABLED'"
    else:
        ids = sorted({_numeric(c, "campaign_id") for c in campaign_ids})
        if not ids:
            return []
        scope = f"campaign.id IN ({', '.join(ids)})"
    rows = _search(
        f"""SELECT campaign.id, campaign.name, ad_group.id, ad_group.name,
                   ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type
            FROM ad_group_criterion
            WHERE {scope}
              AND ad_group_criterion.type = 'KEYWORD'
              AND ad_group_criterion.negative = FALSE
              AND ad_group_criterion.status = 'ENABLED'
              AND ad_group.status = 'ENABLED'
              AND campaign.status != 'REMOVED'
            LIMIT {_CONFLICT_ROW_LIMIT}""",
        customer_id,
    )
    out = []
    for r in rows:
        kw = r.ad_group_criterion.keyword
        text = str(kw.text or "").strip()
        if text:
            out.append({"keyword": text, "match_type": _enum(kw.match_type),
                        "campaign": f"{r.campaign.name} ({r.campaign.id})",
                        "ad_group": f"{r.ad_group.name} ({r.ad_group.id})"})
    return out


def _find_conflicts(infos: list[dict], positives: list[dict]) -> list[dict]:
    out = []
    for info in infos:
        blocked = [p for p in positives if _negative_blocks(info["text"], info["match_type"], p["keyword"])]
        if blocked:
            out.append({"negative": info["text"], "match_type": info["match_type"],
                        "blocks_count": len(blocked), "blocks": blocked[:_CONFLICTS_SHOWN]})
    return out


def _shared_list_campaigns(customer_id: str, shared_set_id: str) -> dict:
    """Where a shared negative list applies: campaigns it is attached to, and
    whether it is attached to the whole account."""
    sid = _numeric(shared_set_id, "shared_set_id")
    rows = _search(
        f"""SELECT campaign.id, campaign.name, campaign.status
            FROM campaign_shared_set
            WHERE shared_set.id = {sid}
              AND campaign_shared_set.status = 'ENABLED'
              AND campaign.status != 'REMOVED'""",
        customer_id,
    )
    campaigns = [{"campaign_id": str(r.campaign.id), "name": r.campaign.name,
                  "status": _enum(r.campaign.status)} for r in rows]
    account = _search(
        """SELECT customer_negative_criterion.negative_keyword_list.shared_set
           FROM customer_negative_criterion
           WHERE customer_negative_criterion.type = 'NEGATIVE_KEYWORD_LIST'""",
        customer_id,
    )
    account_wide = any(
        str(r.customer_negative_criterion.negative_keyword_list.shared_set).endswith(f"/sharedSets/{sid}")
        for r in account
    )
    return {"campaigns": campaigns, "account_wide": account_wide}


def _shared_list_keywords(customer_id: str, shared_set_id: str) -> list[dict]:
    sid = _numeric(shared_set_id, "shared_set_id")
    rows = _search(
        f"""SELECT shared_criterion.keyword.text, shared_criterion.keyword.match_type
            FROM shared_criterion
            WHERE shared_set.id = {sid}
              AND shared_set.type = 'NEGATIVE_KEYWORDS'
              AND shared_criterion.type = 'KEYWORD'
            LIMIT {_CONFLICT_ROW_LIMIT}""",
        customer_id,
    )
    return [{"text": str(r.shared_criterion.keyword.text), "match_type": _enum(r.shared_criterion.keyword.match_type)}
            for r in rows if str(r.shared_criterion.keyword.text or "").strip()]


def _guarded_mutate(customer_id: str, ops: list[dict], *, check, validate_only: bool,
                    allow_conflicts: bool, tool_name: str, extra: dict | None = None) -> dict:
    """Run the conflict check, then the mutate. check() returns the conflicts
    and may fill `extra` (e.g. which campaigns a shared list affects)."""
    extra = extra if extra is not None else {}
    conflicts: list[dict] = []
    check_error: Any = None
    try:
        conflicts = check()
    except Exception as exc:  # the check itself could not be run
        check_error = _format_exception(exc)

    if (conflicts or check_error) and not allow_conflicts and not validate_only:
        refusal: dict = {"status": "BLOCKED_BY_CONFLICTS", **extra}
        if conflicts:
            refusal["error"] = ("Nothing changed: these negative keywords would stop your own active "
                                "keywords from showing. Drop them, use a narrower match type, or call "
                                "again with allow_conflicts=true if that is intended.")
            refusal["conflicts"] = conflicts
        else:
            refusal["error"] = ("Nothing changed: could not check whether these negatives block your own "
                                "keywords. Retry, or call again with allow_conflicts=true to skip the check.")
            refusal["conflict_check_error"] = check_error
        return refusal

    result = run_mutate(customer_id, ops, validate_only=validate_only, tool_name=tool_name)
    if isinstance(result, dict):
        result.update(extra)
        if conflicts:
            result["conflicts"] = conflicts
            result["conflicts_note"] = (
                "These negatives block your own active keywords; allowed with allow_conflicts=true."
                if allow_conflicts and not validate_only else
                "These negatives block your own active keywords; the real call will be refused "
                "unless allow_conflicts=true.")
        if check_error:
            result["conflict_check_error"] = check_error
    return result


@_pilot_tool
def gads_add_campaign_negative_keyword(campaign_id: str, keywords: list, match_type: str = "PHRASE",
                                       customer_id: str = "", validate_only: bool = False,
                                       allow_conflicts: bool = False) -> dict:
    """[WRITE] Add negative keywords to a campaign. keywords: strings (use match_type) or {"text", "match_type"}.

    First checks the campaign's active keywords: if a negative would block any of them, nothing is
    changed and the conflicts are listed (a dry run with validate_only=true only reports them).
    Pass allow_conflicts=true only after the user agreed to block those keywords."""
    try:
        infos = _keyword_infos(keywords, match_type)
        camp = _numeric(campaign_id, "campaign_id")
    except ValueError as exc:
        return {"error": str(exc)}
    ops = [{"campaign_criterion_operation": {"create": {
        "campaign": "customers/{customer_id}/campaigns/" + camp,
        "negative": True, "keyword": info}}} for info in infos]
    return _guarded_mutate(
        customer_id, ops, validate_only=validate_only, allow_conflicts=allow_conflicts,
        tool_name="gads_add_campaign_negative_keyword",
        check=lambda: _find_conflicts(infos, _active_keywords(customer_id, campaign_ids=[camp])))


@_pilot_tool
def gads_remove_campaign_negative_keyword(campaign_id: str, criterion_ids: list, customer_id: str = "",
                                          validate_only: bool = False) -> dict:
    """[WRITE] Remove negative keywords from a campaign by criterion id. Refuses anything that is not a negative keyword (location, language and other targeting stay untouched)."""
    cid_num = int(str(campaign_id).strip())
    wanted = [int(c) for c in _ids(criterion_ids)]
    if not wanted:
        return {"error": "No criterion ids given."}
    rows = _search(
        f"""SELECT campaign_criterion.criterion_id, campaign_criterion.type, campaign_criterion.negative
            FROM campaign_criterion
            WHERE campaign.id = {cid_num}
              AND campaign_criterion.criterion_id IN ({", ".join(str(c) for c in wanted)})""",
        customer_id,
    )
    found = {}
    for r in rows:
        cc = r.campaign_criterion
        found[int(cc.criterion_id)] = (getattr(cc.type_, "name", str(cc.type_)), bool(cc.negative))
    bad = {c: found.get(c) for c in wanted if found.get(c) != ("KEYWORD", True)}
    if bad:
        return {"error": "Refused: these ids are not negative keywords of this campaign "
                         "(missing, or a targeting criterion such as a location).",
                "criteria": {str(k): (f"{v[0]}{' negative' if v[1] else ''}" if v else "not found")
                             for k, v in bad.items()}}
    keys = [f"{cid_num}~{c}" for c in wanted]
    return run_mutate(customer_id, _remove_ops("campaign_criterion_operation", "campaignCriteria", keys),
                      validate_only=validate_only, tool_name="gads_remove_campaign_negative_keyword")


@_pilot_tool
def gads_add_ad_group_negative_keyword(ad_group_id: str, keywords: list, match_type: str = "PHRASE",
                                       customer_id: str = "", validate_only: bool = False,
                                       allow_conflicts: bool = False) -> dict:
    """[WRITE] Add negative keywords to one ad group only.

    Refuses (nothing changed) when a negative would block the ad group's own active keywords;
    pass allow_conflicts=true only after the user agreed."""
    try:
        infos = _keyword_infos(keywords, match_type)
        group = _numeric(ad_group_id, "ad_group_id")
    except ValueError as exc:
        return {"error": str(exc)}
    ops = [{"ad_group_criterion_operation": {"create": {
        "ad_group": "customers/{customer_id}/adGroups/" + group,
        "negative": True, "keyword": info}}} for info in infos]
    return _guarded_mutate(
        customer_id, ops, validate_only=validate_only, allow_conflicts=allow_conflicts,
        tool_name="gads_add_ad_group_negative_keyword",
        check=lambda: _find_conflicts(infos, _active_keywords(customer_id, ad_group_id=group)))


@_pilot_tool
def gads_create_shared_negative_list(name: str, keywords: Optional[list] = None, match_type: str = "PHRASE",
                                     customer_id: str = "", validate_only: bool = False) -> dict:
    """[WRITE] Create a shared negative keyword list (optionally filled with keywords). Attach it with gads_attach_shared_list_to_campaign."""
    ops: list[dict] = [{"shared_set_operation": {"create": {
        "resource_name": "customers/{customer_id}/sharedSets/-1",
        "name": name, "type": "NEGATIVE_KEYWORDS"}}}]
    if keywords:
        try:
            infos = _keyword_infos(keywords, match_type)
        except ValueError as exc:
            return {"error": str(exc)}
        ops += [{"shared_criterion_operation": {"create": {
            "shared_set": "customers/{customer_id}/sharedSets/-1", "keyword": info}}} for info in infos]
    return run_mutate(customer_id, ops, validate_only=validate_only, tool_name="gads_create_shared_negative_list")


@_pilot_tool
def gads_add_keywords_to_shared_list(shared_set_id: str, keywords: list, match_type: str = "PHRASE",
                                     customer_id: str = "", validate_only: bool = False,
                                     allow_conflicts: bool = False) -> dict:
    """[WRITE] Add keywords to an existing shared negative keyword list.

    The result lists every campaign the list applies to (affects_campaigns). Refuses (nothing
    changed) when a new negative would block active keywords in those campaigns; pass
    allow_conflicts=true only after the user agreed."""
    try:
        infos = _keyword_infos(keywords, match_type)
        sid = _numeric(shared_set_id, "shared_set_id")
    except ValueError as exc:
        return {"error": str(exc)}
    ops = [{"shared_criterion_operation": {"create": {
        "shared_set": "customers/{customer_id}/sharedSets/" + sid, "keyword": info}}}
        for info in infos]
    extra: dict = {}

    def check():
        where = _shared_list_campaigns(customer_id, sid)
        extra["affects_campaigns"] = where["campaigns"]
        if where["account_wide"]:
            extra["affects_whole_account"] = True
            positives = _active_keywords(customer_id, all_campaigns=True)
        else:
            positives = _active_keywords(customer_id, campaign_ids=[c["campaign_id"] for c in where["campaigns"]])
        return _find_conflicts(infos, positives)

    return _guarded_mutate(customer_id, ops, validate_only=validate_only, allow_conflicts=allow_conflicts,
                           tool_name="gads_add_keywords_to_shared_list", check=check, extra=extra)


@_pilot_tool
def gads_attach_shared_list_to_campaign(campaign_id: str, shared_set_id: str, customer_id: str = "",
                                        validate_only: bool = False, allow_conflicts: bool = False) -> dict:
    """[WRITE] Apply a shared negative keyword list to a campaign.

    Refuses (nothing changed) when keywords in the list would block the campaign's own active
    keywords; pass allow_conflicts=true only after the user agreed."""
    try:
        camp = _numeric(campaign_id, "campaign_id")
        sid = _numeric(shared_set_id, "shared_set_id")
    except ValueError as exc:
        return {"error": str(exc)}
    op = {"campaign_shared_set_operation": {"create": {
        "campaign": "customers/{customer_id}/campaigns/" + camp,
        "shared_set": "customers/{customer_id}/sharedSets/" + sid}}}
    return _guarded_mutate(
        customer_id, [op], validate_only=validate_only, allow_conflicts=allow_conflicts,
        tool_name="gads_attach_shared_list_to_campaign",
        check=lambda: _find_conflicts(_shared_list_keywords(customer_id, sid),
                                      _active_keywords(customer_id, campaign_ids=[camp])))


# ---------------------------------------------------------------------------
# Assets
# ---------------------------------------------------------------------------

_MAX_IMAGE_BYTES = 5 * 1024 * 1024


def _check_public_url(url: str) -> None:
    """Refuse URLs that resolve to private, loopback, link-local or reserved addresses."""
    parsed = urllib.parse.urlsplit(str(url))
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("image_url must be an http(s) URL.")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(parsed.hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError(f"Cannot resolve {parsed.hostname}: {exc}") from None
    for info in infos:
        addr = ipaddress.ip_address(info[4][0].split("%")[0])
        if not addr.is_global:
            raise ValueError(f"Refused: {parsed.hostname} resolves to a non-public address ({addr}).")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_image(url: str) -> bytes:
    _check_public_url(url)
    opener = urllib.request.build_opener(_CheckedRedirects)
    req = urllib.request.Request(url, headers={"User-Agent": "ads-pilot-mcp/1.0"})
    with opener.open(req, timeout=30) as resp:  # noqa: S310 - scheme and address checked above
        data = resp.read(_MAX_IMAGE_BYTES + 1)
    if len(data) > _MAX_IMAGE_BYTES:
        raise ValueError("Image is larger than Google's 5 MB limit.")
    if not (data.startswith(b"\x89PNG") or data.startswith(b"\xff\xd8") or data[:6] in (b"GIF87a", b"GIF89a")):
        raise ValueError("URL did not return a PNG, JPEG or GIF image.")
    return data


@_pilot_tool
def gads_create_image_asset(image_url: str, name: str = "", customer_id: str = "",
                            validate_only: bool = False) -> dict:
    """[WRITE] Download an image (PNG/JPEG/GIF, ≤5 MB) from a public URL and create an image asset. Returns the asset resource name; attach it with gads_attach_asset_to_campaign (field_type AD_IMAGE)."""
    import base64

    try:
        data = _fetch_image(image_url)
    except Exception as exc:
        return {"error": f"Could not fetch the image: {exc}"}
    op = {"asset_operation": {"create": {
        "name": name or image_url.rsplit("/", 1)[-1][:120],
        "type": "IMAGE",
        "image_asset": {"data": base64.b64encode(data).decode("ascii")},
    }}}
    return run_mutate(customer_id, [op], validate_only=validate_only, tool_name="gads_create_image_asset")


@_pilot_tool
def gads_create_call_asset(phone_number: str, country_code: str = "IE",
                           call_conversion_action_id: str = "", customer_id: str = "",
                           validate_only: bool = False) -> dict:
    """[WRITE] Create a call asset (phone number shown with ads). Attach with field_type CALL."""
    call: dict[str, Any] = {"country_code": country_code.upper(), "phone_number": phone_number}
    if call_conversion_action_id:
        call["call_conversion_reporting_state"] = "USE_RESOURCE_LEVEL_CALL_CONVERSION_ACTION"
        call["call_conversion_action"] = (
            "customers/{customer_id}/conversionActions/" + str(call_conversion_action_id))
    op = {"asset_operation": {"create": {"call_asset": call}}}
    return run_mutate(customer_id, [op], validate_only=validate_only, tool_name="gads_create_call_asset")


@_pilot_tool
def gads_create_structured_snippet_asset(header: str, values: list, customer_id: str = "",
                                         validate_only: bool = False) -> dict:
    """[WRITE] Create a structured snippet asset. header: one of Google's fixed headers (e.g. "Services", "Types", "Courses", "Neighborhoods"); values: 3-10 strings ≤25 chars. Attach with field_type STRUCTURED_SNIPPET."""
    op = {"asset_operation": {"create": {"structured_snippet_asset": {
        "header": header, "values": [str(v) for v in _list(values)]}}}}
    return run_mutate(customer_id, [op], validate_only=validate_only,
                      tool_name="gads_create_structured_snippet_asset")


def _asset_rn(asset_id: str) -> str:
    return "customers/{customer_id}/assets/" + str(asset_id).split("/")[-1]


def _field_type(value: str) -> str:
    return str(value).strip().upper()


@_pilot_tool
def gads_attach_asset_to_campaign(campaign_id: str, asset_id: str, field_type: str, customer_id: str = "",
                                  validate_only: bool = False) -> dict:
    """[WRITE] Link an existing asset to a campaign. field_type: SITELINK, CALLOUT, CALL, STRUCTURED_SNIPPET, AD_IMAGE, BUSINESS_LOGO, BUSINESS_NAME, PRICE, PROMOTION, LEAD_FORM, ..."""
    op = {"campaign_asset_operation": {"create": {
        "campaign": "customers/{customer_id}/campaigns/" + str(campaign_id),
        "asset": _asset_rn(asset_id), "field_type": _field_type(field_type)}}}
    return run_mutate(customer_id, [op], validate_only=validate_only, tool_name="gads_attach_asset_to_campaign")


@_pilot_tool
def gads_detach_asset_from_campaign(campaign_id: str, asset_id: str, field_type: str, customer_id: str = "",
                                    validate_only: bool = False) -> dict:
    """[WRITE] Unlink an asset from a campaign (the asset itself is kept)."""
    key = f"{campaign_id}~{str(asset_id).split('/')[-1]}~{_field_type(field_type)}"
    return run_mutate(customer_id, _remove_ops("campaign_asset_operation", "campaignAssets", [key]),
                      validate_only=validate_only, tool_name="gads_detach_asset_from_campaign")


@_pilot_tool
def gads_attach_asset_to_ad_group(ad_group_id: str, asset_id: str, field_type: str, customer_id: str = "",
                                  validate_only: bool = False) -> dict:
    """[WRITE] Link an existing asset to an ad group (see gads_attach_asset_to_campaign for field types)."""
    op = {"ad_group_asset_operation": {"create": {
        "ad_group": "customers/{customer_id}/adGroups/" + str(ad_group_id),
        "asset": _asset_rn(asset_id), "field_type": _field_type(field_type)}}}
    return run_mutate(customer_id, [op], validate_only=validate_only, tool_name="gads_attach_asset_to_ad_group")


@_pilot_tool
def gads_detach_asset_from_ad_group(ad_group_id: str, asset_id: str, field_type: str, customer_id: str = "",
                                    validate_only: bool = False) -> dict:
    """[WRITE] Unlink an asset from an ad group (the asset itself is kept)."""
    key = f"{ad_group_id}~{str(asset_id).split('/')[-1]}~{_field_type(field_type)}"
    return run_mutate(customer_id, _remove_ops("ad_group_asset_operation", "adGroupAssets", [key]),
                      validate_only=validate_only, tool_name="gads_detach_asset_from_ad_group")


@_pilot_tool
def gads_attach_asset_to_customer(asset_id: str, field_type: str, customer_id: str = "",
                                  validate_only: bool = False) -> dict:
    """[WRITE] Link an asset at account level (shown for all eligible campaigns)."""
    op = {"customer_asset_operation": {"create": {
        "asset": _asset_rn(asset_id), "field_type": _field_type(field_type)}}}
    return run_mutate(customer_id, [op], validate_only=validate_only, tool_name="gads_attach_asset_to_customer")


@_pilot_tool
def gads_detach_asset_from_customer(asset_id: str, field_type: str, customer_id: str = "",
                                    validate_only: bool = False) -> dict:
    """[WRITE] Unlink an account-level asset (the asset itself is kept)."""
    key = f"{str(asset_id).split('/')[-1]}~{_field_type(field_type)}"
    return run_mutate(customer_id, _remove_ops("customer_asset_operation", "customerAssets", [key]),
                      validate_only=validate_only, tool_name="gads_detach_asset_from_customer")


# ---------------------------------------------------------------------------
# Conversion goals
# ---------------------------------------------------------------------------

def _goal_pairs_for_actions(action_ids: list[str], customer_id: str) -> set[tuple[str, str]]:
    ids = ",".join(str(int(a)) for a in action_ids)
    rows = _search(
        f"SELECT conversion_action.id, conversion_action.category, conversion_action.origin "
        f"FROM conversion_action WHERE conversion_action.id IN ({ids})",
        customer_id,
    )
    return {(r.conversion_action.category.name, r.conversion_action.origin.name) for r in rows}


@_pilot_tool
def gads_set_campaign_conversion_goals(campaign_id: str, conversion_action_ids: list, customer_id: str = "",
                                       validate_only: bool = False) -> dict:
    """[WRITE] Make a campaign optimise only for the goals (category + source) of the given conversion actions: those goals become biddable, every other goal on the campaign stops being biddable. Google bids on goals, not single actions, so other actions in the same category+source count too."""
    try:
        wanted = _goal_pairs_for_actions(_ids(conversion_action_ids), customer_id)
        if not wanted:
            return {"error": "None of those conversion actions exist."}
        rows = _search(
            f"SELECT campaign_conversion_goal.resource_name, campaign_conversion_goal.category, "
            f"campaign_conversion_goal.origin, campaign_conversion_goal.biddable "
            f"FROM campaign_conversion_goal WHERE campaign.id = {int(campaign_id)}",
            customer_id,
        )
    except Exception as exc:
        return _format_exception(exc)
    rows = list(rows)
    present = {(r.campaign_conversion_goal.category.name, r.campaign_conversion_goal.origin.name) for r in rows}
    missing = sorted(f"{c}/{o}" for c, o in wanted - present)
    if missing:
        # Applying the rest could leave the campaign with no biddable goal at all.
        return {"error": "Refused: these goals are not available on the campaign, so nothing was changed.",
                "missing_goals": missing}
    ops = []
    for r in rows:
        g = r.campaign_conversion_goal
        should = (g.category.name, g.origin.name) in wanted
        if bool(g.biddable) != should:
            ops.append({"campaign_conversion_goal_operation": {"update": {
                "resource_name": g.resource_name, "biddable": should}}})
    if not ops:
        return {"status": "UNCHANGED", "message": "The campaign already bids on exactly these goals.",
                "goals": sorted(f"{c}/{o}" for c, o in wanted)}
    result = run_mutate(customer_id, ops, validate_only=validate_only,
                        tool_name="gads_set_campaign_conversion_goals")
    result["goals"] = sorted(f"{c}/{o}" for c, o in wanted)
    return result


@_pilot_tool
def gads_set_customer_conversion_goals(conversion_action_ids: list, customer_id: str = "",
                                       validate_only: bool = False) -> dict:
    """[WRITE] Account-default goals: goals (category + source) of the given actions become biddable, all others not. Affects every campaign that uses account-default goals."""
    try:
        wanted = _goal_pairs_for_actions(_ids(conversion_action_ids), customer_id)
        if not wanted:
            return {"error": "None of those conversion actions exist."}
        rows = _search(
            "SELECT customer_conversion_goal.resource_name, customer_conversion_goal.category, "
            "customer_conversion_goal.origin, customer_conversion_goal.biddable FROM customer_conversion_goal",
            customer_id,
        )
    except Exception as exc:
        return _format_exception(exc)
    rows = list(rows)
    present = {(r.customer_conversion_goal.category.name, r.customer_conversion_goal.origin.name) for r in rows}
    missing = sorted(f"{c}/{o}" for c, o in wanted - present)
    if missing:
        # Applying the rest could leave the customer with no biddable goal at all.
        return {"error": "Refused: these goals are not available on the customer, so nothing was changed.",
                "missing_goals": missing}
    ops = []
    for r in rows:
        g = r.customer_conversion_goal
        should = (g.category.name, g.origin.name) in wanted
        if bool(g.biddable) != should:
            ops.append({"customer_conversion_goal_operation": {"update": {
                "resource_name": g.resource_name, "biddable": should}}})
    if not ops:
        return {"status": "UNCHANGED", "goals": sorted(f"{c}/{o}" for c, o in wanted)}
    result = run_mutate(customer_id, ops, validate_only=validate_only,
                        tool_name="gads_set_customer_conversion_goals")
    result["goals"] = sorted(f"{c}/{o}" for c, o in wanted)
    return result


# ---------------------------------------------------------------------------
# Reads that upstream gets wrong
# ---------------------------------------------------------------------------

def _change_history(start_date: str, end_date: str, customer_id: str, limit: int) -> dict:
    today = date.today()
    ed = date.fromisoformat(_iso_date(end_date)) if end_date else today
    sd = date.fromisoformat(_iso_date(start_date)) if start_date else today - timedelta(days=6)
    # change_event only covers the last 30 days and needs a LIMIT <= 10000.
    sd = max(sd, today - timedelta(days=29))
    limit = max(1, min(int(limit or 100), 10000))
    try:
        rows = _search(
            f"""SELECT change_event.change_date_time, change_event.change_resource_type,
                       change_event.resource_change_operation, change_event.changed_fields,
                       change_event.user_email, change_event.client_type,
                       change_event.change_resource_name, campaign.name, ad_group.name
                FROM change_event
                WHERE change_event.change_date_time >= '{sd} 00:00:00'
                  AND change_event.change_date_time <= '{ed} 23:59:59'
                ORDER BY change_event.change_date_time DESC
                LIMIT {limit}""",
            customer_id,
        )
    except Exception as exc:
        return _format_exception(exc)
    events = []
    for r in rows:
        e = r.change_event
        events.append({
            "time": e.change_date_time,
            "resource_type": e.change_resource_type.name,
            "operation": e.resource_change_operation.name,
            "fields": list(e.changed_fields.paths),
            "user": e.user_email,
            "client": e.client_type.name,
            "resource": e.change_resource_name,
            "campaign": r.campaign.name,
            "ad_group": r.ad_group.name,
        })
    return {"date_range": f"{sd} to {ed}", "events": events, "count": len(events)}


@_pilot_tool
def gads_change_history(start_date: str = "", end_date: str = "", customer_id: str = "", limit: int = 100) -> dict:
    """Who changed what in the account (change_event). Defaults to the last 7 days INCLUDING today; Google keeps 30 days."""
    return _change_history(start_date, end_date, customer_id, limit)


@_pilot_tool
def google_ads_change_history(start_date: str = "", end_date: str = "", customer_id: str = "",
                              row_limit: int = 100) -> dict:
    """Account change history (who changed what, when). Defaults to the last 7 days including today; Google keeps 30 days."""
    return _change_history(start_date, end_date, customer_id, row_limit)


@_pilot_tool
def google_ads_conversion_performance_by_action(start_date: str = "", end_date: str = "",
                                                campaign_id: str = "", customer_id: str = "") -> dict:
    """Conversions split by conversion action (form, call, WhatsApp, ...) per campaign and ad group. Dates default to the last 28 days."""
    ed = _iso_date(end_date) if end_date else str(date.today())
    sd = _iso_date(start_date) if start_date else str(date.today() - timedelta(days=28))
    where = f"segments.date BETWEEN '{sd}' AND '{ed}' AND metrics.all_conversions > 0"
    if campaign_id:
        where += f" AND campaign.id = {int(campaign_id)}"
    try:
        rows = _search(
            f"""SELECT campaign.id, campaign.name, ad_group.name,
                       segments.conversion_action_name, segments.conversion_action_category,
                       metrics.conversions, metrics.all_conversions, metrics.conversions_value
                FROM ad_group WHERE {where}""",
            customer_id,
        )
    except Exception as exc:
        return _format_exception(exc)
    data = [{
        "campaign_id": str(r.campaign.id),
        "campaign": r.campaign.name,
        "ad_group": r.ad_group.name,
        "conversion_action": r.segments.conversion_action_name,
        "category": r.segments.conversion_action_category.name,
        "conversions": round(r.metrics.conversions, 2),
        "all_conversions": round(r.metrics.all_conversions, 2),
        "value": round(r.metrics.conversions_value, 2),
    } for r in rows]
    return {"date_range": f"{sd} to {ed}", "rows": data, "count": len(data)}


@_pilot_tool
def gads_gaql_fields(resource: str, search: str = "", customer_id: str = "") -> dict:
    """List the fields you can SELECT/filter for a GAQL resource (e.g. 'campaign', 'search_term_view', 'change_event'), from Google's field metadata. search narrows by substring.

    Hint for queries with metrics over a past date range: do not add a status filter
    such as campaign.status = 'ENABLED' -- items paused or removed since then still
    spent in that period and the filter drops them, so totals come out too low.
    Filter on status only for "what is running now" questions.
    """
    resource = re.sub(r"[^a-z_]", "", str(resource).lower())
    if not resource:
        return {"error": "Pass a resource name such as 'campaign'."}
    try:
        client, _ = _get_client(customer_id)
        service = client.get_service("GoogleAdsFieldService")
        query = (
            "SELECT name, category, data_type, selectable, filterable, sortable, is_repeated "
            f"WHERE name LIKE '{resource}.%'"
        )
        rows = service.search_google_ads_fields(query=query)
        fields = []
        for f in rows:
            if search and search.lower() not in f.name.lower():
                continue
            fields.append({
                "name": f.name, "data_type": f.data_type.name, "selectable": f.selectable,
                "filterable": f.filterable, "repeated": f.is_repeated,
            })
    except Exception as exc:
        return _format_exception(exc)
    return {"resource": resource, "fields": fields, "count": len(fields)}
