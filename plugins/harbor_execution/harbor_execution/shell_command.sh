#!/bin/bash
# Original-image Bash/coreutils transport. Trusted same-user process-group bound.
set -u
umask 077
command_text=$1
timeout_seconds=$2
deadline_seconds=$3
receipt=$4
call_id=$5
[[ "$call_id" =~ ^[0-9a-f]{32}$ ]] || exit 2
call_root=${receipt%.json}
mkdir -m 700 -- "$call_root" || exit 73
: > "$call_root/stdout.raw"
: > "$call_root/stderr.raw"
science_pid=
cancelled=false
cleanup=true
reason=exited
returncode=null

publish() {
    local native_rc=$returncode
    if [[ "$cleanup" != true ]]; then native_rc=null; fi
    printf '{"call_id":"%s","reason":"%s","returncode":%s,"cleanup_confirmed":%s}\n' \
        "$call_id" "$reason" "$native_rc" "$cleanup" > "$receipt.part"
    mv -f -- "$receipt.part" "$receipt"
}

cancel() {
    cancelled=true
    if [[ -n "$science_pid" ]]; then kill -TERM -- "-$science_pid" 2>/dev/null || true; fi
}
trap cancel TERM INT HUP
remaining=$((deadline_seconds - $(date +%s)))
if (( remaining <= 0 )); then
    reason=deadline
    publish
    exit 0
fi
cap_floor=${timeout_seconds%%.*}
if (( remaining < cap_floor + 1 )); then timeout_seconds=$remaining; fi

# Give the supervisor and wrapper separate offsets on one unlinked
# file. The command cannot replace the exit record with a path or FIFO.
exec 8> "$call_root/command.exit" 7< "$call_root/command.exit" || exit 2
rm -- "$call_root/command.exit" || exit 2
mkfifo -- "$call_root/stdout.pipe" "$call_root/stderr.pipe" || exit 2
drain() {
    exec 9< "$1"
    head -c 131073 <&9 > "$2"
    cat <&9 > /dev/null
}
drain "$call_root/stdout.pipe" "$call_root/stdout.raw" &
stdout_reader=$!
drain "$call_root/stderr.pipe" "$call_root/stderr.raw" &
stderr_reader=$!

# Reserve timeout's 124/137, including when Bash startup writes to stderr.
# Wait through TERM to keep the original kill-after watchdog alive.
setsid timeout --signal=TERM --kill-after=1s "${timeout_seconds}s" /bin/bash -p -c '
    trap : TERM
    /bin/bash -c "$1" 7<&- 8>&-; rc=$?
    if ((rc == 124 || rc == 137)); then
        printf "%s\n" "$rc" >&8
        exit 125
    fi
    exit "$rc"
' _ "$command_text" > "$call_root/stdout.pipe" 2> "$call_root/stderr.pipe" &
science_pid=$!
wait "$science_pid"
returncode=$?
if [[ "$cancelled" == true ]]; then
    reason=cancelled
elif (( returncode == 124 || returncode == 137 )); then
    reason=timeout
elif [[ "$returncode" == 125 ]] && IFS= read -r native_code <&7; then
    case "$native_code" in 124|137) returncode=$native_code ;; esac
fi
# Kill any surviving members of this original command's process group.
kill -TERM -- "-$science_pid" 2>/dev/null || true
sleep .2
kill -KILL -- "-$science_pid" 2>/dev/null || true
wait "$science_pid" 2>/dev/null || true
for ((attempt=0; attempt<75; attempt++)); do
    readers=false
    kill -0 "$stdout_reader" 2>/dev/null && readers=true
    kill -0 "$stderr_reader" 2>/dev/null && readers=true
    [[ "$readers" == false ]] && break
    sleep .04
done
if kill -0 -- "-$science_pid" 2>/dev/null || [[ "$readers" == true ]]; then
    cleanup=false
    reason=cleanup_unconfirmed
    kill -KILL "$stdout_reader" "$stderr_reader" 2>/dev/null || true
fi
wait "$stdout_reader" 2>/dev/null || true
wait "$stderr_reader" 2>/dev/null || true
rm -f -- "$call_root/stdout.pipe" "$call_root/stderr.pipe"
publish
[[ "$cleanup" == true ]] || exit 125
