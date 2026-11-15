"""Bounded redacted error facts and declared failure categories; no diagnostic store."""
from __future__ import annotations
import re
import errno
import os
import json
import subprocess
from pydantic import ValidationError

__all__ = ["redact", "exception_facts", "recovery_facts"]

# Stages are set at the local boundary that knows whether an action was sent.
# Exception type or a remote error message alone cannot establish that fact.
_RECOVERY = {
    "configuration": (False, "administrator", "Repair service configuration before retrying the same action."),
    "connection": (True, "operator", "No request was sent; restore connectivity before retrying within the existing budget."),
    "pre_execution_rejected": (False, "caller", "Resolve the declared rejection before retrying the same action."),
    "submission_unknown": (False, "operator", "Read status and recover the exact prepared submission through execution_start; do not rename or resubmit."),
}


def recovery_facts(stage: str) -> dict:
    retryable, owner, condition = _RECOVERY[stage]
    return {"stage": stage, "retryable": retryable, "responsibility": owner,
            "recovery_condition": condition}

def redact(value: str) -> str:
    _SECRET = re.compile(rb"(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bsk-[A-Za-z0-9_-]{20,}\b|(?:api[_-]?key|password|secret)[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9_./+=-]{12,})", re.IGNORECASE)
    value = re.sub(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", "[redacted private key]", value)
    value = re.sub(r"Command ['\"].*(?:timed out|returned non-zero exit status|died with)", "Command [redacted argv] failed:", value)
    value = _SECRET.sub(b"[redacted]", value.encode("utf-8", errors="replace")).decode("utf-8")
    value = re.sub(r"(?i)\b(password|secret|token|credential|api[_-]?key|authorization)\s*[:=]\s*[^\s,;]+", r"\1=[redacted]", value)
    # Transport errors often name their private destination in plain prose,
    # outside credential or filesystem syntax. Keep the field and real cause
    # while removing its value, including quoted JSON/CLI field spellings.
    value = re.sub(r'''(?ix)(\b(?:destination|host|hostname|endpoint|remote_host|ssh_target)["']?\s*[:=]\s*)
        (?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}]+)''', r'\1[transport-target]', value)
    value = re.sub(r'''(?ix)(\b(?:destination|hostname|endpoint)\s+)
        (?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}]+)''', r'\1[transport-target]', value)
    value = re.sub(r'''(?ix)(\bhost\s+)(?:[\w.-]+@)?
        (?:[\w-]+\.)+[\w-]+(?::[0-9]+)?''', r'\1[transport-target]', value)
    value = re.sub(r'''(["'])(?:/|[A-Za-z]:\\)[^\r\n]*?\1''', '"[host-path]"', value)
    value = re.sub(r"(?<![\w])(?:/[\w.~-]+){2,}[^\s\"']*|[A-Za-z]:\\[^\s\"']+", "[host-path]", value)
    return value


def exception_facts(error: Exception, *, layer: str, action: str, safe_only: bool = False) -> dict:
    chain, seen, upstreams = [], set(), []
    pending=[(error,None,'root',None)];position=0
    while position<len(pending) and (safe_only or len(chain)<8):
        current,parent,relation,member_index=pending[position];position+=1
        expanded=id(current) in seen
        if expanded and not safe_only:continue
        seen.add(id(current))
        upstream = getattr(current, "engineering", None)
        if isinstance(upstream, dict):
            upstreams.append((len(chain),upstream))
        # Subprocess exception strings contain argv; expose the action, not argv.
        message = ((f"{errno.errorcode.get(current.errno, 'errno='+str(current.errno))}: {os.strerror(current.errno)}"
                    if type(current.errno) is int else
                    "The OS error supplies no errno; private transport text is retained in original diagnostics.")
                   if isinstance(current, OSError) else
                   f"Subprocess exceeded {current.timeout} seconds."
                   if isinstance(current, subprocess.TimeoutExpired) and (not safe_only or type(current.timeout) in (int,float)) else
                   f"Subprocess exited with code {current.returncode}."
                   if isinstance(current, subprocess.CalledProcessError) and (not safe_only or type(current.returncode) is int) else
                   f"{current.msg[:256]} at line {current.lineno}, column {current.colno}"
                   if safe_only and isinstance(current,json.JSONDecodeError) else
                   "Declared field validation failed; see the contract diagnostic locations."
                   if isinstance(current, ValidationError) else
                   "Private exception text is retained in original diagnostics; no public-safe scalar cause was supplied."
                   if safe_only else str(current))
        item = {"type": type(current).__name__, "message": redact(message)[:2048]}
        if safe_only:
            # Parent indexes this same causes list. Group positions remain
            # explicit even when two positions contain the same exception.
            item.update(parent=parent,relation=relation)
            if member_index is not None:item['member_index']=member_index
        for field in ("timeout", "returncode", "errno", "elapsed_seconds"):
            value = getattr(current, field, None)
            if isinstance(value, (int, float)):
                item[field] = value
        if not safe_only and getattr(current, "timeout_kind", None):
            item["timeout_kind"] = str(current.timeout_kind)[:80]
        index=len(chain);chain.append(item)
        if expanded:continue
        child=current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        if child is not None:
            pending.append((child,index,'cause' if current.__cause__ is not None else 'context',None))
        if safe_only:
            members=getattr(current,'exceptions',())
            if isinstance(members,(list,tuple)):
                pending.extend((child,index,'member',member_index) for member_index,child in enumerate(members)
                    if isinstance(child,BaseException))
    for owner,upstream in upstreams:
        if not isinstance(upstream.get("causes"), list):
            continue
        for cause in upstream["causes"][:8]:
            if not isinstance(cause, dict):
                continue
            item = {key: redact(str(cause.get(key, "")))[:2048] for key in ("type", "message")} if not safe_only else {
                "type":"upstream_failure","message":"Private upstream diagnostic text is retained in original diagnostics.",
                "parent":owner,"relation":"upstream"}
            for key in ("timeout", "returncode", "elapsed_seconds"):
                if isinstance(cause.get(key), (int, float)):
                    item[key] = cause[key]
            if not safe_only and cause.get("timeout_kind"):
                item["timeout_kind"] = redact(str(cause["timeout_kind"]))[:80]
            if item not in chain:
                chain.append(item)
    stage = getattr(error, "failure_stage", None)
    if stage not in _RECOVERY:
        stage = None
    return {"layer": layer, "action": action,
            **({"recovery": recovery_facts(stage)} if stage else {}),
            **({"origin_layer": redact(str(upstreams[-1][1].get("origin_layer", upstreams[-1][1].get("layer", "unknown"))))[:80]} if upstreams and not safe_only else {}),
            "causes": chain if safe_only else chain[:12],
            "category": "timeout" if any("timeout" in x or x["type"] == "TimeoutError" for x in chain) else "runtime_failure"}
