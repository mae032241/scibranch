"""Finite Linux, standard-library-only execution receipt writer.

This file is copied into the original task container.  It imports no framework
code and has no listener, callback, package installation, or task-container
ownership.  Status reads never acquire the launch lock or signal a process.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid


RECORD_BYTES = 128 * 1024
MAX_PROCESSES = 32768
POLL_SECONDS = .04
CLEANUP_SECONDS = 3.0
CALL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")

# The R-only original image needs no Python bootstrap. This small native Bash
# transport owns the original timeout process group, not arbitrary detached
# same-user processes. The task container remains a trusted soft boundary.
SHELL_RUNNER = r'''#!/bin/bash
set -u
operation=$1
root=$2
control=$root/control
[[ -f "$control/request.sh" ]] || exit 3
extract_probe=false
scoped_selection=false
review_probe_candidate_size=""
review_probe_candidate_sha256=""
workspace_projection_source=""
source "$control/request.sh"
log_truncated=false
log_errors=""

validate_probe_request() {
  if [[ ${extract_probe-false} == true && ( -n ${review_probe_candidate_sha256-} || -n ${review_probe_candidate_size-} ) ]]; then
    return 5
  fi
  if [[ -n ${review_probe_candidate_size-} || -n ${review_probe_candidate_sha256-} ]]; then
    [[ -n ${review_probe_candidate_size-} && -n ${review_probe_candidate_sha256-} && ${scoped_selection-false} == true ]] || return 5
  fi
}
verify_review_candidate() {
  local verifier verifier_code until remaining_seconds
  refresh_remaining
  if [[ -f "$control/cancel" ]]; then reason=cancelled; return 1; fi
  if ((remaining <= 0)); then reason=timeout; code=124; return 1; fi
  printf -v remaining_seconds '%d.%02d' "$((remaining / 100))" "$((remaining % 100))"
  # Every verification step shares one finite group without the slot descriptor.
  setsid timeout --signal=TERM --kill-after=1s "${remaining_seconds}s" /bin/bash -p -c '
    if [[ ! -f "$1" || -L "$1" ]]; then
      printf "%s\n" "Review probe candidate must be a regular file, not a symlink." >&2
      exit 1
    fi
    if ! candidate_size=$(stat -c %s "$1") || [[ "$candidate_size" != "$2" ]]; then
      printf "%s\n" "Review probe candidate size verification failed." >&2
      exit 1
    fi
    # Hash stdin so scratch-path newlines/backslashes cannot escape the digest.
    if ! candidate_digest=$(sha256sum < "$1"); then
      printf "%s\n" "Review probe candidate SHA-256 verification unavailable or failed." >&2
      exit 1
    fi
    candidate_digest=${candidate_digest%%[[:space:]]*}
    if [[ "$candidate_digest" != "$3" ]]; then
      printf "%s\n" "Review probe candidate SHA-256 mismatch." >&2
      exit 1
    fi
    if ! chmod 0444 "$1"; then
      printf "%s\n" "Review probe candidate read-only mode could not be set." >&2
      exit 1
    fi
  ' _ "$root/candidate" "$review_probe_candidate_size" "$review_probe_candidate_sha256" \
    9>&- > /dev/null & verifier=$!
  while kill -0 "$verifier" 2>/dev/null; do
    if [[ -f "$control/cancel" ]]; then reason=cancelled; break; fi
    if (( $(execution_centiseconds) >= clock_deadline )); then reason=timeout; break; fi
    sleep .05
  done
  if kill -0 "$verifier" 2>/dev/null || kill -0 -- "-$verifier" 2>/dev/null; then
    kill -TERM -- "-$verifier" 2>/dev/null || true
    sleep .2
    if kill -0 "$verifier" 2>/dev/null || kill -0 -- "-$verifier" 2>/dev/null; then
      kill -KILL -- "-$verifier" 2>/dev/null || true
    fi
    until=$(( $(elapsed_now) + 3 ))
    while kill -0 "$verifier" 2>/dev/null || kill -0 -- "-$verifier" 2>/dev/null; do
      if (( $(elapsed_now) >= until )); then clean=false; return 1; fi
      sleep .05
    done
  fi
  wait "$verifier"; verifier_code=$?
  [[ "$reason" != cancelled ]] || return 1
  if [[ "$reason" == timeout || "$verifier_code" == 124 || "$verifier_code" == 137 ]]; then
    reason=timeout; code=124; return 1
  fi
  ((verifier_code == 0))
}
project_workspace() {
  local path=/ part relative source target kind rest mode
  # Inspect only the named components, never enumerate the source tree.
  rest=${workspace_projection_source#/}
  while [[ -n "$rest" ]]; do
    part=${rest%%/*}
    path=${path%/}/$part
    [[ -d "$path" && ! -L "$path" ]] || return 1
    [[ "$rest" == */* ]] || break
    rest=${rest#*/}
  done
  mkdir -- "$root/work/project" || return 1
  for kind in copy share; do
    local -n selected=workspace_projection_$kind
    for relative in ${selected[@]+"${selected[@]}"}; do
      source=${workspace_projection_source%/}
      rest=$relative
      while true; do
        part=${rest%%/*}
        source=$source/$part
        [[ ! -L "$source" ]] || return 1
        [[ "$rest" == */* ]] || break
        rest=${rest#*/}
      done
      target=$root/work/project/$relative
      if [[ "$relative" == */* ]]; then mkdir -p -- "${target%/*}" || return 1; fi
      if [[ "$kind" == copy ]]; then
        [[ -f "$source" ]] || return 1
        # A byte copy is independent of the original inode and package links.
        (set -o noclobber; cat -- "$source" > "$target") || return 1
        mode=600
        [[ ! -x "$source" ]] || mode=700
        chmod "$mode" -- "$target" || return 1
      else
        [[ -f "$source" || -d "$source" ]] || return 1
        ln -s -- "$source" "$target" || return 1
      fi
    done
  done
}
elapsed_now() {
  local uptime ignored; read -r uptime ignored < /proc/uptime
  printf '%s\n' "${uptime%%.*}"
}
elapsed_centiseconds() {
  local uptime ignored whole fraction; read -r uptime ignored < /proc/uptime
  whole=${uptime%%.*}; fraction=${uptime#*.}00; fraction=${fraction:0:2}
  printf '%s\n' "$((10#$whole * 100 + 10#$fraction))"
}
execution_now() {
  if [[ -n ${execution_boot_id-} ]]; then
    elapsed_now
  else date +%s; fi
}
execution_centiseconds() {
  if [[ -n ${execution_boot_id-} ]]; then elapsed_centiseconds
  elif [[ -n ${deadline_centiseconds-} ]]; then
    local epoch=${EPOCHREALTIME-} whole fraction
    [[ "$epoch" =~ ^[0-9]+\.[0-9]+$ ]] || epoch=$(date +%s.%N)
    whole=${epoch%%.*}; fraction=${epoch#*.}00; fraction=${fraction:0:2}
    printf '%s\n' "$((10#$whole * 100 + 10#$fraction))"
  else printf '%s\n' "$(( $(execution_now) * 100 ))"; fi
}
refresh_remaining() {
  remaining=$((clock_deadline - $(execution_centiseconds)))
  # Native clock observations round down to centiseconds. Stop at most one
  # tick early when the original request supplies a precise cutoff.
  [[ -n ${execution_boot_id-} || -n ${deadline_centiseconds-} ]] && remaining=$((remaining - 1))
}
acquire_execution_slot() {
  # Old shell images keep their existing dependency set. A probe or scoped call must
  # fail closed when the native advisory-lock command is unavailable.
  if ! command -v flock >/dev/null 2>&1; then
    [[ ${scoped_selection-false} != true && ${extract_probe-false} != true ]] && return 0
    return 3
  fi
  local lock=${root%/*}/.execution.lock mode=-s result
  [[ ${scoped_selection-false} == true ]] && mode=-x
  [[ ! -L "$lock" ]] || return 3
  [[ ! -e "$lock" || -f "$lock" ]] || return 3
  exec 9>>"$lock" || return 3
  [[ -f "$lock" && ! -L "$lock" ]] || return 3
  while true; do
    [[ -f "$control/cancel" ]] && return 1
    (( $(execution_centiseconds) >= clock_deadline )) && return 2
    flock -n "$mode" 9; result=$?
    ((result == 0)) && return 0
    ((result == 1)) || return 3
    sleep .04
  done
}
if [[ -n ${execution_boot_id-} ]]; then
  clock_deadline=$((${execution_deadline_seconds:-$deadline_seconds} * 100))
  clock_deadline=${execution_deadline_centiseconds:-$clock_deadline}
  if [[ ( "$operation" == supervise || "$operation" == execute ) && -n ${3-} ]]; then
    [[ "$3" =~ ^[0-9]+$ ]] || exit 5
    if (( $3 < clock_deadline )); then clock_deadline=$3; fi
  fi
else
  clock_deadline=${deadline_centiseconds:-$((deadline_seconds * 100))}
fi

emit() {
  local state=$1 reason=$2 code=$3 cleaned=$4 started=${5:-null} finished=${6:-null}
  local elapsed=null
  if [[ -n ${started_elapsed-} ]]; then
    local delta=$(( $(elapsed_centiseconds) - started_elapsed ))
    printf -v elapsed '%d.%02d' "$((delta / 100))" "$((delta % 100))"
  fi
  local setup=""
  if [[ ${7-} == setup_failed ]]; then setup=',"science_started":false'; fi
  if [[ -n "$log_errors" ]]; then setup+=',"log_errors":{'"$log_errors"'}'; fi
  printf '{"call_id":"%s","state":"%s","reason":"%s","returncode":%s,"cleanup_confirmed":%s,"started_at":%s,"finished_at":%s,"elapsed_seconds":%s,"deadline_epoch":%s,"native_identity":{"container_id":"%s"},"log_truncated":%s%s}\n' \
    "$call_id" "$state" "$reason" "$code" "$cleaned" "$started" "$finished" "$elapsed" "$deadline_epoch" "$container_id" "$log_truncated" "$setup"
}
original_boot() {
  [[ -n ${execution_boot_id-} ]] || return 0
  local native_boot
  read -r native_boot < /proc/sys/kernel/random/boot_id && [[ "$native_boot" == "$execution_boot_id" ]]
}
supervisor_identity() {
  local pid=$1 line boot fields
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
  read -r line < "/proc/$pid/stat" || return 1
  read -ra fields <<< "${line##*) }"
  [[ ${fields[0]-} != Z && ${fields[19]-} =~ ^[0-9]+$ ]] || return 1
  read -r boot < /proc/sys/kernel/random/boot_id || return 1
  printf '%s %s %s\n' "$pid" "${fields[19]}" "$boot"
}
publish() {
  # mkdir supplies exclusive creation on old images without mktemp.
  local target=$control/$1 stage=$control/.receipt.$$.$RANDOM.$RANDOM
  shift
  mkdir -m 700 -- "$stage" || return 1
  "$@" > "$stage/value" && [[ ! -d "$target" ]] && mv -f -- "$stage/value" "$target" || return 1
  rm -d -- "$stage" || true
}
setup_error() {
  publish terminal.json emit failed runner_error null true "$started" "$(date +%s)" setup_failed || exit 2
  exit 0
}
is_control_record() {
  [[ ! -L "$control/$1" && -f "$control/$1" ]]
}
report_call() {
  if is_control_record terminal.json; then cat "$control/terminal.json"; return; fi
  if is_control_record unresolved.json; then cat "$control/unresolved.json"; return; fi
  # Launch already checked the boot before its claim. A later query or cancel
  # may see a restored scratch directory and a reused PID on a different boot.
  if [[ "$operation" != launch ]] && ! original_boot; then
    emit unknown original_research_clock_unavailable null false; return
  fi
  if [[ "$operation" == cancel ]]; then publish cancel true || return 2; fi
  if is_control_record supervisor.pid; then
    local identity current
    if read -r identity < "$control/supervisor.pid" &&
       current=$(supervisor_identity "${identity%% *}" 2>/dev/null) && [[ "$current" == "$identity" ]]; then
      if [[ -f "$control/cancel" ]]; then emit cancelling cancelled null false
      else emit running running null false; fi
      return
    fi
  fi
  emit unknown original_supervisor_missing null false
}
case "$operation" in
  execute)
    # This operation runs inside the original finite science process group,
    # after the execution slot is acquired, with its deadline and cancellation.
    if [[ -n ${workspace_projection_source-} ]]; then
      project_workspace || { printf '%s\n' 'Workspace projection failed.' >&2; exit 1; }
    fi
    if [[ "$extract_probe" == true || -n "$review_probe_candidate_sha256" ]]; then
      probe_tmp=$root/work/.probe-tmp
      mkdir -m 700 -- "$probe_tmp" || exit 1
      export TMPDIR="$probe_tmp" TMP="$probe_tmp" TEMP="$probe_tmp"
    fi
    refresh_remaining
    if [[ -f "$control/cancel" ]]; then printf 'cancelled\n' >&8; exit 125; fi
    if (( remaining <= 0 )); then printf 'timeout\n' >&8; exit 125; fi
    exec "${science_argv[@]}" 8>&- ;;
  status|cancel) report_call ;;
  launch)
    validate_probe_request || exit 5
    if ! original_boot; then
      emit unknown original_research_clock_unavailable null false; exit 0
    fi
    # A durable one-time claim survives any uncertain Docker reply. Neither
    # status nor an existing claim can start another scientific process.
    if mkdir "$control/launched" 2>/dev/null; then
      setsid /bin/bash -p "$0" supervise "$root" "${3-}" </dev/null >/dev/null 2>&1 &
    fi
    for ((i=0; i<40; i++)); do
      if is_control_record supervisor.pid || is_control_record terminal.json || is_control_record unresolved.json; then
        break
      fi
      sleep .05
    done
    report_call ;;
  supervise)
    validate_probe_request || exit 5
    if ! original_boot; then
      publish unresolved.json emit unknown original_research_clock_unavailable null false || exit 2
      exit 0
    fi
    started=$(date +%s)
    started_elapsed=$(elapsed_centiseconds)
    publish supervisor.pid supervisor_identity "$$" || setup_error
    reason=exited
    code=null
    clean=true
    acquire_execution_slot; slot_result=$?
    refresh_remaining
    for path in "$control/stdout.raw" "$control/stderr.raw"; do
      [[ ! -e "$path" && ! -L "$path" ]] && : > "$path" || setup_error
    done
    if ((slot_result == 3)); then
      reason=serialization_unavailable
    elif ((slot_result == 1)) || { ((slot_result == 0)) && [[ -f "$control/cancel" ]]; }; then
      reason=cancelled
    elif ((slot_result == 2 || remaining <= 0)); then
      reason=timeout
      code=124
    elif [[ -n ${review_probe_candidate_sha256-} ]] && ! verify_review_candidate 2> "$control/stderr.raw"; then
      if [[ "$reason" == exited ]]; then reason=candidate_verification_failed; code=1; fi
    fi
    if [[ "$reason" == exited && "$clean" == true ]]; then
      # Verification consumes the original budget and may race cancellation.
      refresh_remaining
      if [[ -f "$control/cancel" ]]; then reason=cancelled
      elif ((remaining <= 0)); then reason=timeout; code=124; fi
    fi
    if [[ "$reason" == exited && "$clean" == true ]]; then
      cd "$root/work" || setup_error
      # Give the supervisor and wrapper separate offsets on one unlinked
      # file. The command cannot replace the exit record with a path or FIFO.
      [[ ! -e "$control/command.exit" && ! -L "$control/command.exit" ]] || setup_error
      exec 8> "$control/command.exit" 7< "$control/command.exit" || setup_error
      rm -- "$control/command.exit" || setup_error
      mkfifo "$control/stdout.pipe" "$control/stderr.pipe" || setup_error
      # Close the slot before opening a FIFO, which can block before cat execs.
      # Only the finite scientific group may retain it after supervisor loss.
      cat 9>&- < "$control/stdout.pipe" > "$control/stdout.raw" & out_reader=$!
      cat 9>&- < "$control/stderr.pipe" > "$control/stderr.raw" & err_reader=$!
      # GNU timeout retains the finite deadline even if this supervisor dies.
      # setsid gives this original command its own process group.
      refresh_remaining
      if [[ -f "$control/cancel" ]] || (( remaining <= 0 )); then
        kill -KILL "$out_reader" "$err_reader" 2>/dev/null || true
        wait "$out_reader" "$err_reader" 2>/dev/null || true
        rm -f "$control/stdout.pipe" "$control/stderr.pipe"
        if [[ -f "$control/cancel" ]]; then reason=cancelled
        else reason=timeout; code=124; fi
      fi
    fi
    if [[ "$reason" == exited && "$clean" == true ]]; then
      printf -v remaining_seconds '%d.%02d' "$((remaining / 100))" "$((remaining % 100))"
      # Reserve 124/137 for GNU timeout. The waiting shell stays in the
      # group through TERM so --kill-after still covers a stubborn command.
      setsid timeout --signal=TERM --kill-after=1s "${remaining_seconds}s" /bin/bash -p -c '
        trap : TERM
        "$@" 7<&-; rc=$?
        if ((rc == 124 || rc == 137)); then
          printf "%s\n" "$rc" >&8
          exit 125
        fi
        exit "$rc"
      ' _ /bin/bash -p "$control/runner.sh" execute "$root" "$clock_deadline" \
        > "$control/stdout.pipe" 2> "$control/stderr.pipe" & science=$!
      while kill -0 "$science" 2>/dev/null; do
        if [[ -f "$control/cancel" ]]; then
          reason=cancelled
          kill -TERM -- "-$science" 2>/dev/null || true
          break
        fi
        if (( $(execution_centiseconds) >= clock_deadline )); then reason=timeout; break; fi
        sleep .05
      done
      # Finish/stop only the original timeout group. No container inventory or
      # task filesystem discovery is performed.
      kill -TERM -- "-$science" 2>/dev/null || true
      sleep .2
      kill -KILL -- "-$science" 2>/dev/null || true
      until=$(( $(elapsed_now) + 3 ))
      while kill -0 "$science" 2>/dev/null; do
        if (( $(elapsed_now) >= until )); then clean=false; break; fi
        sleep .05
      done
      if [[ "$clean" == true ]]; then wait "$science"; code=$?; fi
      if [[ "$reason" == exited ]]; then
        if [[ "$code" == 124 || "$code" == 137 ]]; then reason=timeout
        elif [[ "$code" == 125 ]] && IFS= read -r native_code <&7; then
          case "$native_code" in
            124|137) code=$native_code ;;
            timeout) reason=timeout; code=124 ;;
            cancelled) reason=cancelled; code=null ;;
          esac
        fi
      fi
      until=$(( $(elapsed_now) + 3 ))
      while kill -0 "$out_reader" 2>/dev/null || kill -0 "$err_reader" 2>/dev/null; do
        if (( $(elapsed_now) >= until )); then clean=false; break; fi
        sleep .05
      done
      if kill -0 -- "-$science" 2>/dev/null; then clean=false; fi
      if [[ "$clean" == true ]]; then
        # Both writers must finish successfully before the command can count
        # as a success. Keep their statuses separate from the command's code.
        wait "$out_reader"; out_status=$?
        wait "$err_reader"; err_status=$?
        if (( out_status != 0 )); then log_errors='"stdout":'"$out_status"; fi
        if (( err_status != 0 )); then log_errors+=${log_errors:+,}'"stderr":'"$err_status"; fi
        if [[ -n "$log_errors" ]]; then
          log_truncated=true
          if [[ "$reason" == exited ]]; then reason=runner_error; fi
        fi
      else
        kill -KILL "$out_reader" "$err_reader" 2>/dev/null || true
      fi
      rm -f "$control/stdout.pipe" "$control/stderr.pipe"
    fi
    state=failed
    [[ "$reason" == exited && "$code" == 0 ]] && state=succeeded
    [[ "$reason" == cancelled ]] && state=cancelled
    record=terminal.json
    if [[ "$clean" != true ]]; then
      state=unknown; reason=cleanup_unconfirmed; code=null; record=unresolved.json
    fi
    publish "$record" emit "$state" "$reason" "$code" "$clean" "$started" "$(date +%s)" || exit 2
    # The managed command also inherits this descriptor, retaining the lock
    # if its supervisor disappears before the command has exited.
    exec 9>&-
    ;;
  read-file)
    relative=$3
    [[ "$relative" != /* && "$relative" != *\\* && "$relative" != *[[:cntrl:]]* ]] || exit 5
    IFS=/ read -ra parts <<< "$relative"
    path=$root
    for part in "${parts[@]}"; do
      [[ -n "$part" && "$part" != . && "$part" != .. ]] || exit 5
      path=$path/$part
      [[ ! -L "$path" ]] || exit 5
    done
    [[ -e "$path" ]] || exit 3
    [[ -f "$path" ]] || exit 5
    before=$(stat -c '%d:%i:%s:%y:%z' "$path") || exit 2
    size=$(stat -c %s "$path") || exit 2
    printf '%s\n' "$size"
    cat "$path" || exit 2
    after=$(stat -c '%d:%i:%s:%y:%z' "$path") || exit 2
    [[ "$before" == "$after" ]] || exit 4
    ;;
  *) exit 2 ;;
esac
'''


def atomic_json(path, value):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, allow_nan=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("record is not a regular file")
        raw = stream.read(RECORD_BYTES + 1)
    if len(raw) > RECORD_BYTES:
        raise ValueError("record exceeds its byte bound")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("record must be an object")
    return value


def relative_path(value):
    path = PurePosixPath(value)
    if not isinstance(value, str) or not value or "\x00" in value or path.is_absolute() or any(
        part in ("", ".", "..") for part in value.split("/")
    ):
        raise ValueError("path must be an explicit relative file")
    return path


def open_regular(root, relative):
    """Open one named file, refusing symlinks in every relative component."""
    parts = relative_path(relative).parts
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            next_directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = next_directory
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ValueError("requested output is not a regular file")
        return fd
    finally:
        os.close(directory)


def validate_workspace_projection(value):
    """Validate the explicit declaration only; no native filesystem reads."""
    if not isinstance(value, dict) or set(value) != {"source", "copy", "share"}:
        raise ValueError("workspace_projection requires source, copy and share")
    source = value["source"]
    if (not isinstance(source, str) or not source.startswith("/") or "\0" in source
            or "\\" in source or (source != "/" and any(part in ("", ".", "..")
                for part in source[1:].split("/")))):
        raise ValueError("workspace_projection source must be a canonical absolute directory")
    selected = []
    for name in ("copy", "share"):
        if not isinstance(value[name], list):
            raise ValueError("workspace_projection copy and share must be explicit lists")
        for relative in value[name]:
            if (not isinstance(relative, str) or not relative or "\0" in relative
                    or "\\" in relative or relative.startswith("/")
                    or any(part in ("", ".", "..") for part in relative.split("/"))):
                raise ValueError("workspace_projection entries must be canonical relative paths")
            if any(relative == other or relative.startswith(other + "/")
                    or other.startswith(relative + "/") for other in selected):
                raise ValueError("workspace_projection entries overlap")
            selected.append(relative)
    return dict(source=source, copy=list(value["copy"]), share=list(value["share"]))


def project_workspace(work, projection):
    """Project named originals without listing or recursively copying a tree."""
    source = projection["source"]
    source_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in PurePosixPath(source).parts[1:]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source_fd)
            os.close(source_fd)
            source_fd = next_fd
        target_root = Path(work) / "project"
        target_root.mkdir()
        for kind in ("copy", "share"):
            for relative in projection[kind]:
                parts = PurePosixPath(relative).parts
                directory = os.dup(source_fd)
                try:
                    for part in parts[:-1]:
                        next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                        os.close(directory)
                        directory = next_fd
                    target = target_root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if kind == "share":
                        mode = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False).st_mode
                        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                            raise ValueError("workspace projection share requires a regular file or directory")
                        target.symlink_to(str(PurePosixPath(source) / relative))
                        continue
                    fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    with os.fdopen(fd, "rb") as original:
                        mode = os.fstat(original.fileno()).st_mode
                        if not stat.S_ISREG(mode):
                            raise ValueError("workspace projection copy requires a regular file")
                        with target.open("xb") as destination:
                            # The original supervisor bounds this whole process,
                            # including a slow or changing native source.
                            shutil.copyfileobj(original, destination)
                            os.fchmod(destination.fileno(), 0o700 if mode & 0o111 else 0o600)
                finally:
                    os.close(directory)
    finally:
        os.close(source_fd)


def validate_request(request):
    if not CALL_ID.fullmatch(str(request.get("call_id", ""))):
        raise ValueError("invalid original call identity")
    relative_path(request.get("entry", ""))
    if "workspace_projection" in request:
        validate_workspace_projection(request["workspace_projection"])
    if not isinstance(request.get("arguments"), list) or not all(
        isinstance(value, str) and "\x00" not in value for value in request["arguments"]
    ):
        raise ValueError("invalid scientific arguments")
    python = request.get("python_argv")
    if not isinstance(python, list) or not python or not all(
        isinstance(value, str) and value and "\x00" not in value for value in python
    ) or not os.path.isabs(python[0]):
        raise ValueError("explicit original interpreter is required")
    deadline = request.get("deadline_epoch")
    if type(deadline) not in (float, int) or not math.isfinite(deadline):
        raise ValueError("finite original deadline is required")
    if "scoped_selection" in request and type(request["scoped_selection"]) is not bool:
        raise ValueError("invalid scoped selection")
    if "extract_probe" in request and type(request["extract_probe"]) is not bool:
        raise ValueError("invalid extraction probe")
    if "review_probe_candidate" in request:
        if request.get("extract_probe") is True:
            raise ValueError("extraction and review probes are mutually exclusive")
        validate_review_probe_candidate(request["review_probe_candidate"])
        if request.get("scoped_selection") is not True:
            raise ValueError("review probe requires its exclusive execution slot")
    bound = request.get("execution_deadline")
    if bound is not None and (not isinstance(bound, dict) or set(bound) != {"boot_id", "at_boottime"}
            or not isinstance(bound["boot_id"], str) or not bound["boot_id"]
            or type(bound["at_boottime"]) not in (float, int) or not math.isfinite(bound["at_boottime"])
            or bound["at_boottime"] <= 0):
        raise ValueError("invalid original boot-bound execution deadline")


def validate_review_probe_candidate(value, *, host=False):
    """Validate retained binding fields without observing the filesystem."""
    keys = {"reference", "size_bytes", "sha256"} | ({"path"} if host else set())
    if (not isinstance(value, dict) or set(value) != keys
            or not isinstance(value["reference"], str) or not value["reference"]
            or "\0" in value["reference"]
            or type(value["size_bytes"]) is not int or value["size_bytes"] < 0
            or not isinstance(value["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", value["sha256"]) is None):
        raise ValueError("invalid original review probe candidate binding")
    if host:
        path = value["path"]
        if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
                or path == "/" or "\0" in path
                or str(PurePosixPath(path)) != path or ".." in PurePosixPath(path).parts):
            raise ValueError("review probe candidate must be an absolute exact source")


def verify_review_probe_candidate(root, relative, binding, *, destination=None, deadline_monotonic=None):
    """Read one ordinary exact file, with no symlink traversal or tree scan."""
    fd = open_regular(root, relative)
    digest, size = hashlib.sha256(), 0
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if before.st_size != binding["size_bytes"]:
            raise ValueError("original review probe candidate bytes changed")
        while True:
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                raise TimeoutError("original review probe candidate transfer deadline reached")
            # At most one extra byte is observed. A growing original cannot
            # turn this exact selected transfer into an unbounded stream.
            block = stream.read(min(65536, binding["size_bytes"] - size + 1))
            if not block:
                break
            digest.update(block)
            size += len(block)
            if size > binding["size_bytes"]:
                raise ValueError("original review probe candidate bytes changed")
            if destination is not None:
                destination.write(block)
        after = os.fstat(stream.fileno())
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    if (any(getattr(before, field) != getattr(after, field) for field in fields)
            or size != binding["size_bytes"] or digest.hexdigest() != binding["sha256"]):
        raise ValueError("original review probe candidate bytes changed")


def _restrict_review_probe_writes(work):
    """Limit writes to this original work directory and the null device.

    This is a write restriction in the trusted same-user task context, not a
    read isolation boundary. ABI 3 is mandatory for TRUNCATE protection.
    https://docs.kernel.org/userspace-api/landlock.html
    """
    if (sys.platform != "linux" or os.uname().machine not in {"x86_64", "aarch64", "riscv64"}
            or ctypes.sizeof(ctypes.c_void_p) != 8 or sys.byteorder != "little"):
        raise RuntimeError("review probe write protection unavailable on this platform")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    def syscall(number, *arguments):
        result = libc.syscall(ctypes.c_long(number), *arguments)
        if result < 0:
            raise OSError(ctypes.get_errno(), "review probe write protection unavailable")
        return result
    # Linux native syscall numbers on the explicitly supported 64-bit ABIs.
    abi = syscall(444, ctypes.c_void_p(), ctypes.c_size_t(0), ctypes.c_uint(1))
    if abi < 3:
        raise RuntimeError("review probe write protection requires Landlock ABI 3")
    # WRITE_FILE; REMOVE_DIR/FILE; MAKE_*; REFER; TRUNCATE. Reads and execution
    # retain their declared native permissions. Device ioctls are denied when
    # the native ABI can mediate them.
    write_file = 1 << 1
    writes = write_file | sum(1 << bit for bit in range(4, 15))
    handled = writes | ((1 << 15) if abi >= 5 else 0)
    ruleset_attr = ctypes.c_uint64(handled)
    class PathBeneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]
    ruleset = syscall(444, ctypes.byref(ruleset_attr), ctypes.c_size_t(8), ctypes.c_uint(0))
    try:
        for path, flags, access in ((work, os.O_DIRECTORY, writes), (os.devnull, 0, write_file)):
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | flags)
            try:
                if path == os.devnull:
                    device = os.fstat(fd)
                    if not stat.S_ISCHR(device.st_mode) or device.st_rdev != os.makedev(1, 3):
                        raise RuntimeError("review probe requires the Linux null device")
                rule = PathBeneath(access, fd)
                syscall(445, ctypes.c_int(ruleset), ctypes.c_int(1), ctypes.byref(rule), ctypes.c_uint(0))
            finally:
                os.close(fd)
        if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS.
            raise OSError(ctypes.get_errno(), "review probe no_new_privs unavailable")
        syscall(446, ctypes.c_int(ruleset), ctypes.c_uint(0))
    finally:
        os.close(ruleset)
    _restrict_review_probe_metadata()


def _restrict_review_probe_metadata():
    """Deny explicit metadata mutation inherited by A code and its children.

    Landlock does not mediate chmod/chown/timestamps/xattrs. This small native
    seccomp filter denies those calls globally, including scratch metadata
    changes. Protected-mode A supports ordinary CPU diagnostics, native reads,
    scratch data writes and children; only benign fd/terminal-query ioctls are
    allowed, and metadata updates remain unavailable. There is no
    alternate-ABI or unconfined fallback.
    """
    machine = os.uname().machine
    audit_arch = {"x86_64": 0xc000003e, "aarch64": 0xc00000b7,
                  "riscv64": 0xc00000f3}[machine]
    # Linux UAPI native syscall tables: x86 syscall_64.tbl and asm-generic
    # unistd.h. Generic AArch64/RISC-V have only the modern *at/fd forms.
    if machine == "x86_64":
        denied = {90, 91, 268,             # chmod, fchmod, fchmodat
                  92, 93, 94, 260,         # chown, fchown, lchown, fchownat
                  132, 235, 261, 280,      # utime, utimes, futimesat, utimensat
                  188, 189, 190, 197, 198, 199}  # set/removexattr forms
        ioctl_number = 16
    else:
        denied = {52, 53, 54, 55, 88,      # fchmod[at], fchown[at], utimensat
                  5, 6, 7, 14, 15, 16}   # set/removexattr forms
        ioctl_number = 29
    denied |= {452, 463, 466, 469,         # fchmodat2, set/removexattrat, file_setattr
               425, 426, 427}             # io_uring cannot bypass syscall mediation
    class Filter(ctypes.Structure):
        _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte),
                    ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint32)]
    class Program(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(Filter))]
    refuse = 0x00050000 | errno.EPERM  # SECCOMP_RET_ERRNO.
    # seccomp_data.arch is at offset 4; nr at 0. Reject other syscall ABIs
    # before interpreting nr, including compat children. x32 shares the x86
    # audit architecture but adds __X32_SYSCALL_BIT to its syscall numbers.
    instructions = [(0x20, 0, 0, 4), (0x15, 1, 0, audit_arch),
                    (0x06, 0, 0, 0x80000000), (0x20, 0, 0, 0)]
    if machine == "x86_64":
        instructions += [(0x35, 0, 1, 0x40000000), (0x06, 0, 0, refuse)]
    for number in sorted(denied):
        instructions += [(0x15, 0, 1, number), (0x06, 0, 0, refuse)]
    # Interpreter startup uses benign fd ioctls such as FIOCLEX. Blanket EPERM
    # can make libc fopen fail before authored code is entered. Allow only fd
    # flags and terminal/readability queries; filesystem mutation requests
    # (including FS_IOC_SETFLAGS/FSSETXATTR) and device control stay denied.
    fd_ioctls = (0x5401, 0x5405, 0x5413, 0x541b, 0x5421, 0x5450, 0x5451, 0x5452)
    ioctl_body = [(0x20, 0, 0, 24)]  # Low word of seccomp_data.args[1].
    for request in fd_ioctls:
        ioctl_body += [(0x15, 0, 1, request), (0x06, 0, 0, 0x7fff0000)]
    ioctl_body.append((0x06, 0, 0, refuse))
    instructions += [(0x15, 0, len(ioctl_body), ioctl_number)] + ioctl_body
    instructions.append((0x06, 0, 0, 0x7fff0000))  # SECCOMP_RET_ALLOW.
    filters = (Filter * len(instructions))(*(Filter(*item) for item in instructions))
    program = Program(len(instructions), filters)
    libc = ctypes.CDLL(None, use_errno=True)
    # PR_SET_SECCOMP / SECCOMP_MODE_FILTER, after mandatory no_new_privs.
    if libc.prctl(22, 2, ctypes.byref(program), 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "review probe metadata protection unavailable")


def _execution_clock(request, vm_cutoff=None):
    """Bind the native clock once; an unmatched host boot grants no execution."""
    bound = request.get("execution_deadline")
    if bound is None:
        return time.time, request["deadline_epoch"]
    if Path("/proc/sys/kernel/random/boot_id").read_text().strip() != bound["boot_id"]:
        raise ValueError("Original research cutoff belongs to another native boot; no execution was started")
    deadline = bound["at_boottime"]
    if vm_cutoff is not None:
        if not math.isfinite(vm_cutoff) or vm_cutoff <= 0:
            raise ValueError("invalid VM launch cutoff")
        deadline = min(deadline, vm_cutoff)
    return lambda: time.clock_gettime(time.CLOCK_BOOTTIME), deadline


def prepare(call_root, request):
    """Claim transfer once. An incomplete existing claim is never restarted."""
    validate_request(request)
    _execution_clock(request)  # Fail before claiming a mismatched native boot.
    call_root = Path(call_root)
    try:
        call_root.mkdir(mode=0o700)
    except FileExistsError:
        return False
    for name in ("code", "work", "control"):
        (call_root / name).mkdir(mode=0o700)
    atomic_json(call_root / "control/request.json", request)
    for directory in (call_root, call_root.parent):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return True


def process_identity(pid):
    fields = Path("/proc/%s/stat" % pid).read_text().rsplit(")", 1)[1].split()
    return dict(pid=int(pid), start_ticks=int(fields[19]), pgid=int(fields[2]),
                ppid=int(fields[1]), state=fields[0],
                boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip())


def process_matches(expected):
    try:
        current = process_identity(expected["pid"])
        return all(current[key] == expected[key] for key in ("start_ticks", "boot_id")) and current["state"] != "Z"
    except (OSError, ValueError, KeyError, IndexError):
        return False


def status(call_root):
    """Only the original records and recorded supervisor PID are observed."""
    control = Path(call_root) / "control"
    request = read_json(control / "request.json")
    base = dict(call_id=request["call_id"], state="unknown", reason="native_identity_missing",
                returncode=None, started_at=None, finished_at=None,
                deadline_epoch=request["deadline_epoch"], cleanup_confirmed=False,
                native_identity={"container_id": request.get("container_id")})
    try:
        terminal = read_json(control / "terminal.json")
    except FileNotFoundError:
        terminal = None
    if terminal is not None:
        if terminal.get("call_id") != request["call_id"]:
            raise ValueError("terminal original identity differs")
        return terminal
    try:
        unresolved = read_json(control / "unresolved.json")
    except FileNotFoundError:
        unresolved = None
    if unresolved is not None:
        if unresolved.get("call_id") != request["call_id"]:
            raise ValueError("unresolved original identity differs")
        return unresolved
    try:
        identity = read_json(control / "identity.json")
    except FileNotFoundError:
        return base
    if identity.get("call_id") != request["call_id"]:
        raise ValueError("native original identity differs")
    base.update(native_identity=identity, started_at=identity.get("started_at"))
    if process_matches(identity.get("supervisor", {})):
        base.update(state="cancelling" if (control / "cancel.json").exists() else "running", reason=None)
    else:
        base["reason"] = "original_supervisor_missing"
    return base


def launch(call_root, vm_cutoff=None):
    control = Path(call_root) / "control"
    request = read_json(control / "request.json")
    validate_request(request)
    _, deadline = _execution_clock(request, vm_cutoff)  # No claim on a different boot.
    fd = os.open(control / "launch.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        # A query never takes this lock. Only exact-call launchers serialize.
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not (control / "launch.json").exists():
            claim = dict(call_id=request["call_id"], claimed_at=time.time())
            arguments = []
            if vm_cutoff is not None:
                claim["vm_cutoff"] = deadline
                arguments = ["--vm-cutoff", str(deadline)]
            atomic_json(control / "launch.json", claim)
            subprocess.Popen([sys.executable, "-B", str(Path(__file__).absolute()),
                              "_supervise", "--call-root", str(call_root), *arguments],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
        # Native startup is bounded and does not hold a host Docker client open
        # for the scientific lifetime. An uncertain claim is never recreated.
        until = time.monotonic() + 2.0
        while time.monotonic() < until:
            state = status(call_root)
            if state["state"] != "unknown":
                return state
            time.sleep(.02)
        return status(call_root)
    finally:
        os.close(fd)


def cancel(call_root):
    control = Path(call_root) / "control"
    state = status(call_root)
    if state["state"] in ("succeeded", "failed", "cancelled", "unknown"):
        return state
    # Request cancellation of the same finite supervisor. No stale PID or
    # numeric group is signalled by a query/client process.
    if not (control / "cancel.json").exists():
        atomic_json(control / "cancel.json", dict(call_id=state["call_id"], requested_at=time.time()))
    return status(call_root)


class _SubreaperUnavailable(OSError):
    pass


def _subreaper():
    libc = ctypes.CDLL(None, use_errno=True)
    ctypes.set_errno(0)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # Linux PR_SET_CHILD_SUBREAPER.
        error = ctypes.get_errno()
        if error <= 0:
            raise RuntimeError("prctl failed without a Linux errno")
        raise _SubreaperUnavailable(error, "native descendant ownership unavailable")


def _owned_descendants():
    # Only finite supervisor native-process metadata is enumerated, never the
    # task filesystem. Status does not perform this snapshot.
    snapshot = {}
    with os.scandir("/proc") as entries:
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            if len(snapshot) >= MAX_PROCESSES:
                raise RuntimeError("native process snapshot exceeds its count bound")
            try:
                item = process_identity(int(entry.name))
                snapshot[item["pid"]] = item
            except (OSError, ValueError, IndexError):
                continue
    owned = {os.getpid()}
    while True:
        children = {pid for pid, item in snapshot.items() if item["ppid"] in owned}
        expanded = owned | children
        if expanded == owned:
            break
        owned = expanded
    return [snapshot[pid] for pid in owned if pid != os.getpid() and snapshot[pid]["state"] != "Z"]


def _signal_owned(items, sig):
    for item in items:
        if process_matches(item):
            try:
                os.kill(item["pid"], sig)
            except ProcessLookupError:
                pass


def _reap_adopted():
    """Only ECHILD proves there is no live orphan between /proc snapshots."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if not pid:
            return False


def _execute(call_root, timeout_fd, vm_cutoff=None):
    # Only the bootstrap can report a missed gate. Authored code can also
    # exit 124 but never inherits this descriptor across exec.
    os.set_inheritable(timeout_fd, False)
    control = Path(call_root) / "control"
    request = read_json(control / "request.json")
    clock, deadline = _execution_clock(request, vm_cutoff)
    deadline_monotonic = time.monotonic() + max(0., deadline - clock())
    # No authored instruction executes before its exact PID/start identity is
    # durable and the supervisor releases this bounded gate.
    while not (control / "execute.json").exists():
        if (control / "cancel.json").exists():
            os.write(timeout_fd, b"C")
            return 125
        if clock() >= deadline or time.monotonic() >= deadline_monotonic:
            os.write(timeout_fd, b"T")
            return 124
        time.sleep(.01)
    gate = read_json(control / "execute.json")
    if gate.get("call_id") != request["call_id"]:
        raise ValueError("execution gate original identity differs")
    entry = str(Path(call_root) / "code" / relative_path(request["entry"]))
    fd = open_regular(Path(call_root) / "code", request["entry"])
    os.close(fd)
    work = Path(call_root) / "work"
    os.chdir(work)
    if "review_probe_candidate" in request:
        try:
            verify_review_probe_candidate(call_root, "candidate", request["review_probe_candidate"],
                deadline_monotonic=deadline_monotonic)
        except TimeoutError:
            if time.monotonic() < deadline_monotonic:
                raise
            os.write(timeout_fd, b"T")
            return 124
    if "workspace_projection" in request:
        project_workspace(work, request["workspace_projection"])
    if "review_probe_candidate" in request or request.get("extract_probe") is True:
        # Each call owns fresh work. Keep child runtimes off shared /tmp
        # even when a task image already supplies temporary paths.
        temporary = work / ".probe-tmp"
        temporary.mkdir(mode=0o700)
        os.environ.update(TMPDIR=str(temporary), TMP=str(temporary), TEMP=str(temporary))
        _restrict_review_probe_writes(work)
    if (control / "cancel.json").exists():
        os.write(timeout_fd, b"C")
        return 125
    if clock() >= deadline or time.monotonic() >= deadline_monotonic:
        os.write(timeout_fd, b"T")
        return 124
    argv = request["python_argv"] + [entry] + request["arguments"]
    os.execv(argv[0], argv)


def _acquire_execution_slot(call_root, request, clock, deadline, deadline_monotonic):
    """Wait inside the original supervisor; queries never touch this lock."""
    fd = os.open(Path(call_root).parent / ".execution.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if "review_probe_candidate" in request or request.get("extract_probe") is True:
        # Authored code inherits this original slot, but must not inherit a
        # writable descriptor for a file outside its work directory.
        os.close(fd)
        fd = os.open(Path(call_root).parent / ".execution.lock",
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("execution lock must be a regular file")
        mode = fcntl.LOCK_EX if request.get("scoped_selection") else fcntl.LOCK_SH
        while True:
            if (Path(call_root) / "control/cancel.json").exists():
                os.close(fd)
                return None, "cancelled"
            if clock() >= deadline or time.monotonic() >= deadline_monotonic:
                os.close(fd)
                return None, "timeout"
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                return fd, None
            except BlockingIOError:
                time.sleep(POLL_SECONDS)
    except BaseException:
        os.close(fd)
        raise


def supervise(call_root, vm_cutoff=None):
    control = Path(call_root) / "control"
    request = read_json(control / "request.json")
    validate_request(request)
    started = time.time()
    started_monotonic = time.monotonic()
    clock, deadline = _execution_clock(request, vm_cutoff)
    deadline_monotonic = time.monotonic() + max(0., deadline - clock())
    identity = dict(call_id=request["call_id"], container_id=request.get("container_id"),
                    started_at=started, supervisor=process_identity(os.getpid()))
    child = None
    selector = selectors.DefaultSelector()
    logs = {}
    sizes = {"stdout": 0, "stderr": 0}
    truncated = {"stdout": False, "stderr": False}
    reason, cleanup_confirmed, returncode = "runner_error", False, None
    log_errors = {}
    subreaper_errno = None
    cleanup_started = None
    execution_lock = None
    timeout_reader = timeout_writer = None
    try:
        # Even a refused subreaper request needs both streams for collection.
        for name in sizes:
            fd = os.open(control / (name + ".raw"), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            logs[name] = os.fdopen(fd, "wb")
        _subreaper()
        atomic_json(control / "identity.json", identity)
        execution_lock, waiting_reason = _acquire_execution_slot(
            call_root, request, clock, deadline, deadline_monotonic)
        if waiting_reason is None:
            timeout_reader, timeout_writer = os.pipe()
        if waiting_reason is not None:
            reason, cleanup_confirmed = waiting_reason, True
        elif (control / "cancel.json").exists():
            reason, cleanup_confirmed = "cancelled", True
        elif clock() >= deadline or time.monotonic() >= deadline_monotonic:
            reason, cleanup_confirmed = "timeout", True
        else:
            arguments = [] if vm_cutoff is None else ["--vm-cutoff", str(deadline)]
            try:
                child = subprocess.Popen([sys.executable, "-B", str(Path(__file__).absolute()),
                                          "_execute", "--call-root", str(call_root),
                                          "--timeout-fd", str(timeout_writer), *arguments],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         cwd=Path(call_root) / "work", start_new_session=True, close_fds=True,
                                         pass_fds=(execution_lock, timeout_writer))
            finally:
                os.close(timeout_writer)
                timeout_writer = None
            identity["science"] = process_identity(child.pid)
            atomic_json(control / "identity.json", identity)
            if (control / "cancel.json").exists():
                reason = "cancelled"
            elif clock() >= deadline or time.monotonic() >= deadline_monotonic:
                reason = "timeout"
            else:
                atomic_json(control / "execute.json", dict(call_id=request["call_id"]))
                reason = "exited"
            for name in sizes:
                stream = getattr(child, name)
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
            while True:
                returncode = child.poll()
                if returncode is None and (control / "cancel.json").exists() and reason == "exited":
                    reason = "cancelled"
                if returncode is None and (clock() >= deadline or time.monotonic() >= deadline_monotonic) and reason == "exited":
                    reason = "timeout"
                stopping = reason != "exited" or returncode is not None
                if stopping:
                    if cleanup_started is None:
                        cleanup_started = time.monotonic()
                    members = _owned_descendants()
                    _signal_owned(members, signal.SIGTERM if time.monotonic() - cleanup_started < .3 else signal.SIGKILL)
                    cleanup_confirmed = returncode is not None and _reap_adopted() and not members
                    if time.monotonic() - cleanup_started >= CLEANUP_SECONDS:
                        # An unexplained live pipe is not stopping evidence,
                        # even when a process snapshot has become empty.
                        if selector.get_map():
                            cleanup_confirmed = False
                        break
                for key, _ in selector.select(POLL_SECONDS):
                    raw = os.read(key.fileobj.fileno(), 65536)
                    if not raw:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    name = key.data
                    logs[name].write(raw)
                    sizes[name] += len(raw)
                if cleanup_confirmed and not selector.get_map():
                    break
            if reason == "exited" and returncode in (124, 125):
                marker = os.read(timeout_reader, 1)
                if marker == b"T":
                    reason = "timeout"
                elif marker == b"C":
                    reason = "cancelled"
    except _SubreaperUnavailable as error:
        # No scientific child has been spawned.
        subreaper_errno = error.errno
        reason, cleanup_confirmed = "subreaper_unavailable", True
    except BaseException:
        # Retain unknown cleanup on an internal failure. The exact Harbor
        # owner can quarantine/stop the original container; never fake exit 0.
        cleanup_confirmed = child is None
        if child is not None:
            try:
                until = time.monotonic() + CLEANUP_SECONDS
                while time.monotonic() < until:
                    members = _owned_descendants()
                    _signal_owned(members, signal.SIGKILL)
                    returncode = child.poll()
                    if returncode is not None and _reap_adopted() and not members:
                        cleanup_confirmed = True
                        break
                    time.sleep(POLL_SECONDS)
            except (OSError, RuntimeError):
                pass
        reason = "runner_error"
    finally:
        selector.close()
        if timeout_reader is not None:
            os.close(timeout_reader)
        if timeout_writer is not None:
            os.close(timeout_writer)
        for name in ("stdout", "stderr"):
            stream = getattr(child, name, None)
            if stream is not None:
                stream.close()
        for name, stream in logs.items():
            try:
                stream.flush()
                os.fsync(stream.fileno())
            except OSError as error:
                log_errors[name] = error.errno
            try:
                stream.close()
            except OSError as error:
                log_errors.setdefault(name, error.errno)
    if log_errors:
        reason = "runner_error"
    if (reason == "exited" and returncode == -signal.SIGSYS
            and ("review_probe_candidate" in request or request.get("extract_probe") is True)):
        reason = "probe_sigsys"
    state = "unknown" if not cleanup_confirmed else "cancelled" if reason == "cancelled" else (
        "succeeded" if reason == "exited" and returncode == 0 else "failed")
    terminal = dict(call_id=request["call_id"], state=state,
                    reason=reason if cleanup_confirmed else "cleanup_unconfirmed",
                    returncode=returncode if cleanup_confirmed else None,
                    started_at=started, finished_at=time.time() if cleanup_confirmed else None,
                    elapsed_seconds=time.monotonic() - started_monotonic,
                    deadline_epoch=request["deadline_epoch"], cleanup_confirmed=cleanup_confirmed,
                    native_identity=identity, log_bytes=sizes, log_truncated=truncated)
    if subreaper_errno is not None:
        terminal["subreaper_errno"] = subreaper_errno
    if log_errors:
        terminal["log_errors"] = log_errors
    if reason == "runner_error" and child is None:
        terminal["science_started"] = False
    try:
        atomic_json(control / ("terminal.json" if cleanup_confirmed else "unresolved.json"), terminal)
    finally:
        if execution_lock is not None:
            os.close(execution_lock)
    return 0


def stream_file(call_root, relative, max_bytes=None):
    """Stream the exact opened original; legacy max_bytes is not a quota."""
    fd = open_regular(call_root, relative)
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(source.fileno())
        sys.stdout.buffer.write(str(before.st_size).encode("ascii") + b"\n")
        remaining = before.st_size
        while remaining:
            block = source.read(min(65536, remaining))
            if not block:
                return 4
            sys.stdout.buffer.write(block)
            remaining -= len(block)
        if source.read(1):
            return 4
        after = os.fstat(source.fileno())
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if any(getattr(before, field) != getattr(after, field) for field in fields):
            return 4
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("launch", "status", "cancel", "read-file", "_supervise", "_execute"))
    parser.add_argument("--call-root", required=True)
    parser.add_argument("--vm-cutoff", type=float)
    parser.add_argument("--timeout-fd", type=int)
    parser.add_argument("--relative")
    parser.add_argument("--max-bytes", type=int)
    args = parser.parse_args(argv)
    try:
        if args.operation == "_supervise":
            return supervise(args.call_root, args.vm_cutoff)
        if args.operation == "_execute":
            return _execute(args.call_root, args.timeout_fd, args.vm_cutoff)
        if args.operation == "read-file":
            try:
                return stream_file(args.call_root, args.relative, args.max_bytes)
            except ValueError:
                return 5
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    return 5
                raise
        if args.operation == "launch":
            value = launch(args.call_root, args.vm_cutoff)
        else:
            value = {"status": status, "cancel": cancel}[args.operation](args.call_root)
        print(json.dumps(value, allow_nan=False, sort_keys=True))
        return 0
    except FileNotFoundError:
        return 3
    except Exception as error:
        # Private transport diagnostics only; public adapter redacts them.
        print("native runner rejected operation: %s" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
