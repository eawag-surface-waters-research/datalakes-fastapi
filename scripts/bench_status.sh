#!/usr/bin/env bash
# Summarizes a run of `scripts/run_benchmark.sh`: phases, latest output, memory, swap, CPU steal and disk.
#   ssh datalakes-bench bash datalakes-fastapi/scripts/bench_status.sh
LOG_DIR="${LOG_DIR:-$HOME/bench-logs}"
cd "$(dirname "$0")/.."

echo "== phases"
grep '^###' "$LOG_DIR/bench.log" 2>/dev/null || echo "no run started yet"
echo
echo "== latest output"
grep -v '^###' "$LOG_DIR/bench.log" 2>/dev/null | tail -n "${1:-8}"
echo
echo "== running: $(pgrep -f 'scripts.benchmark_chunks' >/dev/null && echo yes || echo no), up $(uptime -p | sed 's/^up //'), load $(cut -d' ' -f1-3 /proc/loadavg)"
free -h | sed -n '1,3p'
echo
echo "== vmstat (30 s samples; si/so > 0: swapping, st > 0: CPU taken away, e.g. by throttling)"
grep -m1 ' si ' "$LOG_DIR/vmstat.log" 2>/dev/null
grep '^ *[0-9]' "$LOG_DIR/vmstat.log" 2>/dev/null | tail -n 3
# the first sample after a header averages since boot, so it's skipped
awk '$1 !~ /^[0-9]+$/ {first = 1; next} first {first = 0; next} {n++} ($7 + $8) > 0 {s++} END {printf "samples with swapping: %d of %d\n", s, n}' \
  "$LOG_DIR/vmstat.log" 2>/dev/null
echo
echo "== out-of-memory kills: $(sudo -n dmesg 2>/dev/null | grep -ci 'out of memory')"
df -h --output=size,used,avail . | sed 's/^/   /'
