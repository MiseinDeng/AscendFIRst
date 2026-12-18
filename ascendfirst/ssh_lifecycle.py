"""Bound an SSH payload's own process group without a Python runtime."""

import re
import shlex


# The timer stays in the group, which reserves the leader's PID even if the
# leader dies. Only that leader gets the timeout notification. The final kill
# always targets the entire group.
_GROUP = r"""
state=$1
duration=$2
payload=$3
set -- $(ps -o pgid=,sid= -p "$$")
[ "$#" -eq 2 ] && [ "$1" = "$$" ] && [ "$2" = "$$" ] || exit 125
: > "$state/started" || exit 125
exec 2>&3 3>&-
finish() {
    trap '' USR1
    printf '%s %s %s\n' "$$" "$1" "$2" > "$state/result"
    # dash needs the option terminator before a negative process-group ID.
    kill -s KILL -- "-$$"
}
trap 'finish timed_out 124' USR1
(
    trap '' USR1
    sleep "$duration" || exit 125
    kill -s USR1 "$$" 2>/dev/null
    sleep 0.5
    kill -s KILL -- "-$$"
) </dev/null &
sh -c "$payload" </dev/null &
wait "$!"
finish exited "$?"
"""

_SUPERVISOR = r"""
group_script=$1
workspace=$2
duration=$3
token=$4
lock=$5
payload=$6
not_started() {
    printf '%s\n\n%s not_started 125\n' "$1" "$token" >&2
    exit 125
}
for tool in flock setsid ps awk sleep; do
    command -v "$tool" >/dev/null || not_started "Missing SSH process management program: $tool."
done
ps -o pgid=,sid= -p "$$" >/dev/null 2>&1 && ps -eo pgid=,stat= >/dev/null 2>&1 ||
    not_started 'The SSH target does not support process-group inspection with ps.'
sleep 0.001 2>/dev/null || not_started 'The SSH target does not support fractional sleep.'
( : >> "$lock" ) || not_started 'Could not open the SSH resource lock.'
exec 9>>"$lock"
flock -n 9 || not_started 'Could not acquire the SSH resource lock.'
state=$(mktemp -d "$workspace/.ssh-run.XXXXXXXX") || not_started 'Could not create SSH process state.'
trap '' HUP
setsid --wait sh -c "$group_script" sh "$state" "$duration" "$payload" 3>&2 2>"$state/start-error" &
wait "$!" 2>/dev/null
if [ ! -f "$state/started" ]; then
    cat "$state/start-error" >&2
    rm -r -- "$state" || exit 254
    not_started 'Could not start a dedicated SSH process group with setsid --wait.'
fi
# No PID is signalled from here. The supervisor verifies even after a group
# leader has exited. A missing receipt or an active member keeps the marker.
[ -f "$state/result" ] || exit 254
read -r group outcome code < "$state/result" || exit 254
case "$group" in ''|*[!0-9]*) exit 254 ;; esac
case "$code" in ''|*[!0-9]*) exit 254 ;; esac
case "$outcome" in exited|timed_out) ;; *) exit 254 ;; esac
for check in 1 2 3 4 5 6 7 8 9 10; do
    members=$(ps -eo pgid=,stat=) || exit 254
    live=$(printf '%s\n' "$members" | awk -v group="$group" '$1 == group && $2 !~ /^Z/ {print $1; exit}') || exit 254
    [ -z "$live" ] && break
    sleep 0.1
done
[ -z "$live" ] || exit 254
rm -r -- "$state" || exit 254
code=$((code % 256))
printf '\n%s %s %s\n' "$token" "$outcome" "$code" >&2
# Keep transport/control exit codes distinct from a payload's own exit status.
case "$code" in 254|255) exit 1 ;; *) exit "$code" ;; esac
"""


def supervised_command(lock, workspace, payload, duration, token):
    # Leave some of the client's budget to return the completion receipt.
    remote_duration = max(0.001, duration - min(2, duration / 2))
    argv = ["sh", "-c", _SUPERVISOR, "sh", _GROUP, workspace, f"{remote_duration:.3f}", token]
    return f"{shlex.join(argv)} {lock} {shlex.quote(payload)}"


def observe_group(result, token):
    """Remove the supervisor receipt from stderr and recover the payload status."""
    receipt = re.search(rf"(?:^|\r?\n){re.escape(token)} (exited|timed_out|not_started) (\d{{1,3}})\r?\n\Z",
                        result["stderr"])
    if receipt is None:
        result["cleanup_error"] = "The remote process group could not be verified as stopped."
        return
    outcome, raw_code = receipt.groups()
    code = int(raw_code)
    if result["exit_code"] != (1 if code in (254, 255) else code):
        result["cleanup_error"] = "The remote process group returned an inconsistent completion receipt."
        return
    result.update(stderr=result["stderr"][:receipt.start()], exit_code=code, timed_out=outcome == "timed_out",
                  cleanup_mode="ssh_not_started" if outcome == "not_started" else "ssh_process_group")
