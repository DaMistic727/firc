#!/bin/sh
# Read-only Linux snapshot. Run once before and once after a workload.
set -eu
export LC_ALL=C

if [ "$#" -ne 2 ]; then
    echo "usage: $0 PID NEW_DIRECTORY" >&2
    exit 2
fi
pid=$1
out=$2
case "$pid" in
    ''|*[!0-9]*|0) echo "expected a positive PID" >&2; exit 2 ;;
esac
task=/proc/$pid
[ -r "$task/stat" ] || { echo "cannot read $task/stat" >&2; exit 1; }

hz=${ROUTER_USER_HZ:-}
if [ -z "$hz" ] && command -v getconf >/dev/null 2>&1; then
    hz=$(getconf CLK_TCK 2>/dev/null || :)
fi
case "$hz" in
    ''|*[!0-9]*|0) hz=unknown ;;
esac

mkdir -- "$out"
printf '%s\n' "$hz" > "$out/user_hz"
uname -a > "$out/uname"
cat /proc/cpuinfo > "$out/cpuinfo"
if [ -r /proc/sys/kernel/random/boot_id ]; then
    cat /proc/sys/kernel/random/boot_id > "$out/boot_id"
fi

cat /proc/uptime > "$out/uptime"
cat /proc/stat > "$out/stat"
if [ -r /proc/softirqs ]; then
    cat /proc/softirqs > "$out/softirqs"
fi
cat "$task/stat" > "$out/task.stat"
cat "$task/status" > "$out/task.status"
cat /proc/uptime > "$out/uptime.after"

for entry in /sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq \
             /sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor \
             /sys/class/thermal/thermal_zone*/temp; do
    if [ -r "$entry" ] && value=$(cat "$entry" 2>/dev/null); then
        printf '%s %s\n' "$entry" "$value"
    fi
done > "$out/frequency-thermal"
touch "$out/complete"
