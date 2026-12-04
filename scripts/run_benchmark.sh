#!/usr/bin/env bash
# Runs the phases of the chunk benchmark one after another (all of them by default), for a run on another machine such as EC2.
# Everything is logged to $LOG_DIR/bench.log, and CPU, memory and swap every 30 s to $LOG_DIR/vmstat.log.
# `scripts/bench_status.sh` summarizes both.
#
#   bash scripts/run_benchmark.sh                 # build read write append
#   bash scripts/run_benchmark.sh write append    # only these phases, e.g. to resume after a failure
set -uo pipefail
cd "$(dirname "$0")/.."

export PATH="$HOME/.local/bin:$PATH"  # uv, also in a non-login shell such as a detached tmux session
export BENCH_RESULTS="${BENCH_RESULTS:-docs/benchmarks/chunk_sizes_aws}"
export PYTHONUNBUFFERED=1
LOG_DIR="${LOG_DIR:-$HOME/bench-logs}"
LOG="$LOG_DIR/bench.log"
PHASES=("${@:-build}")
[ $# -eq 0 ] && PHASES=(build read write append)
mkdir -p "$LOG_DIR"

log() { echo "### $(date -u +%FT%TZ) $*" | tee -a "$LOG"; }

# the machine, for the record. The instance metadata only answers on EC2
token=$(curl -s --max-time 2 -X PUT http://169.254.169.254/latest/api/token -H "X-aws-ec2-metadata-token-ttl-seconds: 60" || true)
meta() { curl -s --max-time 2 -H "X-aws-ec2-metadata-token: $token" "http://169.254.169.254/latest/meta-data/$1" || echo "?"; }
log "start: phases ${PHASES[*]}, results in $BENCH_RESULTS"
log "machine: $(meta instance-type) in $(meta placement/availability-zone), $(nproc) vCPU, $(lscpu | sed -n 's/^Model name: *//p')"
log "memory: $(free -h | awk '/Mem:/ {print $2}') RAM, $(free -h | awk '/Swap:/ {print $2}') swap; disk: $(df -h --output=size,avail . | tail -1)"

vmstat -n -t -w 30 >> "$LOG_DIR/vmstat.log" &
VMSTAT=$!
trap 'kill $VMSTAT 2>/dev/null' EXIT

for phase in "${PHASES[@]}"; do
  log "phase $phase started"
  if uv run python -m scripts.benchmark_chunks "$phase" >> "$LOG" 2>&1; then
    log "phase $phase done"
  else
    log "phase $phase FAILED (exit $?), see the lines above. Resume with: bash scripts/run_benchmark.sh <phases left>"
    exit 1
  fi
done
log "all done"
