# Runbook: the chunk benchmark on AWS

How to run [the chunk benchmark](chunk_sizes.md) on the kind of machine the app will run on: an EC2 **t3.medium** (2 vCPU, 4 GiB memory) with a **500 GiB EBS volume**. It takes about an hour of hands-on work and 2–4 hours of waiting. It costs about $1–2. That is a rough estimate; check the prices for your region.

The steps run in two places:
- **local:** a terminal in WSL, in the repository (`~/git/datalakes-fastapi`, branch `icechunk-benchmark`). Claude Code runs here as well. When the SSH setup in step 3 is done, Claude can check on the benchmark itself.
- **EC2:** a shell on the instance, opened with `ssh datalakes-bench`.

## 1. Create an SSH key (local)

The key logs you in to the instance. Without a passphrase, Claude can use it too.

```sh
ssh-keygen -t ed25519 -f ~/.ssh/datalakes-bench -N "" -C datalakes-bench
cat ~/.ssh/datalakes-bench.pub    # copy this line for the next step
```

## 2. Launch the instance (AWS console)

1. Sign in at <https://console.aws.amazon.com>. In the top right, pick the **region** the app will run in. Every following step happens in that region.
2. Open **EC2** (search bar at the top). In the left menu: **Network & Security → Key Pairs → Actions → Import key pair**. Name: `datalakes-bench`. Paste the line from step 1 and click **Import key pair**.
3. In the left menu: **Instances → Launch instances**, then fill in:

   | Field | Value |
   |---|---|
   | Name | `datalakes-bench` |
   | Application and OS Images | **Ubuntu Server 24.04 LTS**, 64-bit (x86) |
   | Instance type | **t3.medium** |
   | Key pair | `datalakes-bench` |
   | Network settings | **Create security group**, tick **Allow SSH traffic from → My IP**. Leave HTTP and HTTPS unticked |
   | Configure storage | **500 GiB**, type **gp3** (see the note below) |
   | Advanced details → Credit specification | **Unlimited** (see the note below) |

4. Click **Launch instance**, then **View all instances**. Wait until **Instance state** is *Running* and **Status check** shows *2/2 checks passed* (about 2 minutes).
5. Click the instance and copy its **Public IPv4 address**.

**Volume type:** gp3 has the same speed at every size (3,000 IOPS, 125 MB/s). The older gp2 gets faster with size: 1,500 IOPS at 500 GiB. Pick the type the app will use. If that's not decided, use gp3, which is the current default.

**CPU credits:** t3 instances run at full speed only while they have CPU credits. A t3.medium earns enough for 20% of each vCPU. In *Standard* mode, the CPU is slowed down to that level once the credits are used up, which would happen during the benchmark and distort its results. *Unlimited* keeps full speed and bills the extra, at most about $0.10 per hour here. The `st` column of the status output (step 7) shows whether the CPU was slowed down anyway.

## 3. Set up SSH (local)

Add this to `~/.ssh/config`, with the address from step 2:

```
Host datalakes-bench
  HostName <public IPv4 address>
  User ubuntu
  IdentityFile ~/.ssh/datalakes-bench
  StrictHostKeyChecking accept-new
  ServerAliveInterval 60
```

Test it with `ssh datalakes-bench`. It should log you in without asking anything. The address changes when the instance is stopped and started; then update `HostName`.

## 4. Prepare the instance (EC2)

```sh
# uv installs Python 3.14 and the dependencies in step 5
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.local/bin/env

# 4 GiB of swap as a safety net: the `write` phase holds dataset 667 in memory (3.1 GB at peak) and the instance has 4 GiB
sudo fallocate -l 4G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
free -h    # Swap: 4.0Gi
```

## 5. Copy the code and the data (local)

The benchmark needs only the code and the Icechunk repositories of datasets 448, 459, 667 and 886, about 515 MB. It needs no database and no `.env`, so `.env` is left out of the copy.

```sh
cd ~/git/datalakes-fastapi
rsync -az --info=progress2 --exclude .git --exclude .venv --exclude filesystem --exclude '.env*' \
  --exclude __pycache__ --exclude '.*_cache' ./ datalakes-bench:datalakes-fastapi/
rsync -az --info=progress2 --mkpath filesystem/icechunk/{448,459,667,886} datalakes-bench:datalakes-fastapi/filesystem/icechunk/
```

Then install the dependencies and run a 1-minute test on the instance (EC2):

```sh
cd ~/datalakes-fastapi
uv sync --frozen --no-dev
BENCH_RESULTS=/tmp/smoke uv run python -m scripts.benchmark_chunks build --datasets 886 --configs C
```

It should end with `886 C: build 0.5s, 15.0 MiB, 73 chunk files` (the time varies).

## 6. Start the benchmark (EC2)

```sh
cd ~/datalakes-fastapi
tmux new -d -s bench 'bash scripts/run_benchmark.sh'
```

[`scripts/run_benchmark.sh`](../../scripts/run_benchmark.sh) runs the phases `build`, `read`, `write` and `append` one after another.
- **Results:** they go to `docs/benchmarks/chunk_sizes_aws/` on the instance.
- **Logs:** they go to `~/bench-logs/`. `bench.log` holds the benchmark's output; `vmstat.log` records CPU, memory and swap every 30 seconds.
- **tmux:** it keeps the run going when you log out or your connection drops. `tmux attach -t bench` shows it live; **Ctrl-b**, then **d**, leaves it running.

On this laptop the phases took 7, 35, 15 and 25 minutes. Expect 2–3 times as long on the t3.medium.

## 7. Watch the progress (local)

```sh
ssh datalakes-bench bash datalakes-fastapi/scripts/bench_status.sh
```

[`scripts/bench_status.sh`](../../scripts/bench_status.sh) shows:
- the phases with their start and end times, and the latest output;
- memory and the latest vmstat samples. If `si`/`so` (swapping) or `st` (CPU slowed down) are above 0 for long, the timings of that period are distorted;
- out-of-memory kills and free disk space.

Claude can run the same command. Ask it to "watch the AWS benchmark" and it checks in at intervals.

**If a phase fails,** the log ends in `phase … FAILED`. Fix the cause, then run the remaining phases: `tmux new -d -s bench 'bash scripts/run_benchmark.sh write append'`. The results of finished phases are kept.

## 8. Fetch the results (local)

When the status shows `all done`:

```sh
cd ~/git/datalakes-fastapi
rsync -az datalakes-bench:datalakes-fastapi/docs/benchmarks/chunk_sizes_aws/ docs/benchmarks/chunk_sizes_aws/
rsync -az datalakes-bench:bench-logs/ docs/benchmarks/chunk_sizes_aws/logs/
BENCH_RESULTS=docs/benchmarks/chunk_sizes_aws uv run --with matplotlib python -m scripts.plot_chunk_benchmark
```

The plots land next to the CSVs, in the same form as in the [local report](chunk_sizes.md).

## 9. Delete everything (AWS console)

A stopped instance still pays for its 500 GiB volume (about $40 per month), so terminate it:

1. **EC2 → Instances**: select `datalakes-bench` → **Instance state → Terminate (delete) instance**.
2. **EC2 → Elastic Block Store → Volumes**: check that no 500 GiB volume is left. The volume is deleted with the instance unless *Delete on termination* was switched off.
3. Optionally, delete the security group (**Network & Security → Security Groups**, named `launch-wizard-…`) and the key pair. Both are free.
4. Locally, remove the `datalakes-bench` entry from `~/.ssh/config` and delete `~/.ssh/datalakes-bench*`.

## Troubleshooting

| Problem | Cause and fix |
|---|---|
| `ssh: connect … Connection timed out` | Your IP address changed (new network or VPN). **EC2 → Security Groups →** the group → **Edit inbound rules** → Source **My IP** → Save. Or the instance was stopped; start it and update `HostName` |
| `Permission denied (publickey)` | Wrong user or key: it must be `ubuntu` with `~/.ssh/datalakes-bench` |
| `uv: command not found` | `source ~/.local/bin/env`, or log in again |
| Phase failed with `Killed`, `out-of-memory kills` > 0 | Out of memory. Check that swap is on (`free -h`), then resume the phase |
| The status shows high `st` | The CPU was slowed down: the instance is probably in *Standard* mode. **Actions → Instance settings → Change credit specification → Unlimited**, then rerun the affected phases |
