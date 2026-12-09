#!/usr/bin/env python3
"""Prepare flavor-specific CBT YAMLs and SeaStore device list.

Env:
  WORKSPACE   Jenkins workspace
  OSD_FLAVOR  classic | crimson
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import yaml

CRIMSON_SMP = 4
# Total Seastar heap per OSD stays 8 GiB; do not scale it with the reactor
# count. At --crimson-smp 4 that is ~2 GiB per reactor.
CRIMSON_OSD_MEMORY_GIB = 8
# seastore_cachepin_size_pershard caps cached extent bytes per reactor and is
# allocated from that same heap. The default is 2 GiB, so at smp 4 the default
# pin (4 * 2 GiB) is the entire OSD heap and a warm cache can OOM the OSD.
# Upstream single-shard run-cbt.sh is --memory 4G with the default 2 GiB pin
# (half the heap). Match that ratio: 1 GiB pinned per reactor.
CRIMSON_CACHEPIN_PER_SHARD_GIB = 1
CRIMSON_POOL_SIZE = 3
# radosbench client processes. Bumped to 4 to match --crimson-smp 4 (keeping
# concurrent_ops: 16 per the upstream YAML).
CRIMSON_CONCURRENT_PROCS = 4
# Measurement window for the write test. 3s (upstream) and even 30s are too
# short to produce stable SeaStore write numbers; use 2 minutes.
CRIMSON_MIN_WRITE_TIME = 120


def cbt_revision(cbt_dir: Path) -> str:
    """Return a stable fingerprint of the checked-out CBT tree."""
    if (cbt_dir / ".git").exists():
        try:
            return subprocess.check_output(
                ["git", "-C", str(cbt_dir), "rev-parse", "HEAD"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        except (subprocess.CalledProcessError, FileNotFoundError):
            pass
    h = hashlib.sha256()
    for rel in (
        "compare.py",
        "common.py",
        "benchmarkfactory.py",
        "benchmark/benchmark.py",
        "benchmark/radosbench.py",
    ):
        p = cbt_dir / rel
        if p.is_file():
            h.update(rel.encode())
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def compute_config_hash(
    yaml_files: list[Path],
    wrapper_text: str,
    cbt_dir: Path,
) -> str:
    """Return an 8-hex-char SHA-256 digest of workload YAMLs, wrapper, and CBT.

    Keying ``store_tag`` on this digest invalidates cached ``cbt-results``
    baselines whenever generated workload YAMLs, ``run-cbt`` wrapper flags,
    SeaStore device backend/sizes, or the ``cbt`` checkout change — avoiding
    ``id-<sha1>`` mismatches without manual ``store_tag`` version suffixes.
    """
    h = hashlib.sha256()
    for yf in sorted(yaml_files, key=lambda p: p.name):
        h.update(f"yaml:{yf.name}\n".encode())
        h.update(yf.read_bytes())
        h.update(b"\0")
    h.update(b"wrapper:\n")
    h.update(wrapper_text.encode())
    h.update(b"\0cbt:\n")
    h.update(cbt_revision(cbt_dir).encode())
    return h.hexdigest()[:8]


def inject_acceptable(doc: dict, acceptable: dict) -> None:
    for task in doc.get("tasks") or []:
        if not isinstance(task, dict) or "cbt" not in task:
            continue
        bench = task["cbt"].setdefault("benchmarks", {}).setdefault("radosbench", {})
        bench["acceptable"] = dict(acceptable)
        return
    raise SystemExit("no cbt/radosbench task found in workload YAML")


def use_top_monitoring(doc: dict) -> str | None:
    """Replace the cbt monitoring profiles with ``top``.

    cbt always adds a ``collectl`` monitor, which is not packaged for EL10;
    with no monitor producing output, cbt's idle-monitoring sync fails on an
    empty directory. The classic YAML sets no profiles (collectl only). The
    crimson YAMLs use cbt's ``perf`` profile with a ``{pid}`` placeholder,
    which cbt main (since 2026-10) rejects (per-PID monitoring is the
    ``osd_perf`` profile). ``top`` only needs procps. The job never used the
    perf data (cpu_cycles_per_op is not compared), so this loses nothing.
    """
    for task in doc.get("tasks") or []:
        if not isinstance(task, dict) or "cbt" not in task:
            continue
        before = sorted(task["cbt"].get("monitoring_profiles") or {})
        task["cbt"]["monitoring_profiles"] = {"top": {}}
        return f"monitoring_profiles={'+'.join(before) or 'none'}->top"
    return None


def warmup_read_prefill(doc: dict) -> str | None:
    """Warm the system with writes before a read measurement.

    radosbench has no dedicated warm-up phase: a read test does one short
    prefill write pass (default prefill_time: 3) then measures. Cold caches and
    a tiny working set add variance and can leave the read phase without output.
    Short-term stand-in for a real warm-up (per perf maintainer): lengthen the
    single prefill to at least the measured read window. Durable fix belongs in
    CBT (a native warm-up/2nd-prefill) or the checked-in Ceph CBT YAML.
    """
    for task in doc.get("tasks") or []:
        if not isinstance(task, dict) or "cbt" not in task:
            continue
        bench = task["cbt"].setdefault("benchmarks", {}).setdefault("radosbench", {})
        is_read = (
            bench.get("read_only")
            or "readmode" in bench
            or "prefill_time" in bench
            or "prefill_objects" in bench
        )
        if not is_read:
            return None  # write-only test: no read prefill to warm
        read_time = bench.get("read_time") or bench.get("time") or 30
        current = bench.get("prefill_time") or 0
        warmup = max(current, read_time, 30)
        bench["prefill_time"] = warmup
        return f"read_warmup_prefill_time={current}->{warmup}"
    return None


def warmup_write_prefill(doc: dict) -> str | None:
    """Warm the system with writes before a write measurement.

    radosbench has no dedicated warm-up phase, so a write test measures from a
    cold cluster (cold caches/allocator, unallocated store) which adds variance.
    Per perf maintainer, add a prefill write pass (>= the measured write window,
    min 30s) before the measurement. radosbench runs prefill -> write for a
    write_only test so 'write/' runs on a warmed cluster; note that CBT's
    Benchmark.evaluate() still evaluates 'prefill/' alongside 'write/' until CBT
    gains an option to skip prefill evaluation. Durable fix belongs in CBT / the
    Ceph CBT YAML.
    """
    for task in doc.get("tasks") or []:
        if not isinstance(task, dict) or "cbt" not in task:
            continue
        bench = task["cbt"].setdefault("benchmarks", {}).setdefault("radosbench", {})
        write_time = bench.get("write_time") or bench.get("time") or 30
        current = bench.get("prefill_time") or 0
        warmup = max(current, write_time, 30)
        bench["prefill_time"] = warmup
        return f"write_warmup_prefill_time={current}->{warmup}"
    raise SystemExit("no cbt/radosbench task found in workload YAML")


def pin_pool_replication(doc: dict, size: int) -> str:
    """Make integer replication explicit in CBT pool_profiles.

    Upstream crimson CBT YAMLs set ``replication: 'replicated'``. With ``OSD=3``,
    ``vstart.sh`` already defaults ``osd_pool_default_size`` to 3 (``min_size``
    2), while CBT's ``Ceph.mkpool`` only runs ``osd pool set <pool> size <N>``
    and ``min_size <N-1>`` when ``str(replication).isdigit()`` is true. Setting
    integer ``size`` makes 3x replication explicit in ``cbt_config.yaml`` rather
    than relying on ``vstart.sh`` defaults.
    """
    for task in doc.get("tasks") or []:
        if not isinstance(task, dict) or "cbt" not in task:
            continue
        profiles = (
            (task["cbt"].get("cluster") or {}).get("pool_profiles")
        ) or {}
        changes: list[str] = []
        for prof_name, prof in profiles.items():
            if not isinstance(prof, dict):
                continue
            prev = prof.get("replication")
            if prev == "erasure" or "erasure_profile" in prof:
                continue
            prof["replication"] = size
            changes.append(f"{prof_name}:{prev}->{size}")
        if not changes:
            raise SystemExit("no replicated pool_profile found in workload YAML")
        return f"pool_replication={','.join(changes)}"
    raise SystemExit("no cbt task found in workload YAML")


def ensure_min_write_time(doc: dict, min_seconds: int) -> str | None:
    """Ensure write-only CBT workloads measure for at least ``min_seconds``.

    Upstream ``src/test/crimson/cbt/radosbench_4K_write.yaml`` sets
    ``write_time: 3``, which is too short and noisy for PR regression gating.
    """
    for task in doc.get("tasks") or []:
        if not isinstance(task, dict) or "cbt" not in task:
            continue
        bench = task["cbt"].setdefault("benchmarks", {}).setdefault("radosbench", {})
        if not bench.get("write_only"):
            return None
        key = "write_time" if "write_time" in bench else "time"
        current = int(bench.get(key, 300))
        target = max(current, min_seconds)
        bench[key] = target
        return f"{key}={current}->{target}"
    raise SystemExit("no cbt/radosbench task found in workload YAML")


def set_concurrent_procs(doc: dict, procs: int) -> str:
    """Set radosbench ``concurrent_procs`` (CI uses 4 to match --crimson-smp 4).

    ``concurrent_ops`` is left at the upstream value (16).
    """
    for task in doc.get("tasks") or []:
        if not isinstance(task, dict) or "cbt" not in task:
            continue
        bench = task["cbt"].setdefault("benchmarks", {}).setdefault("radosbench", {})
        prev = bench.get("concurrent_procs")
        bench["concurrent_procs"] = procs
        return f"concurrent_procs={prev}->{procs}"
    raise SystemExit("no cbt/radosbench task found in workload YAML")


def device_has_mount(dev_path: str) -> bool:
    try:
        out = subprocess.check_output(
            ["lsblk", "-n", "-o", "MOUNTPOINT", dev_path],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return True  # fail closed
    return any(line.strip() for line in out.splitlines())


def main() -> int:
    ws = Path(os.environ["WORKSPACE"])
    flavor = os.environ["OSD_FLAVOR"]
    out = ws / "perf-workloads"
    out.mkdir(parents=True, exist_ok=True)
    main_src = ws / "ceph-main"
    # Gate on IOPS only: at a fixed concurrent_ops, average
    # latency == concurrent_ops / IOPS and bandwidth == IOPS * op_size, so
    # bandwidth and latency_avg carry the same signal as IOPS and must not be
    # counted as independent failures. We keep them (and iops_stddev) in the
    # report for trend visibility via an always-accept rule, so only iops_avg
    # can fail. (Gating on *tail* latency would require a new cbt metric; cbt is
    # intentionally left unmodified -- avg latency is redundant with IOPS, so it
    # is not a useful substitute to gate on.)
    # 10% near-tolerance to reduce single-shot false positives vs upstream 5%.
    # Do NOT inject cpu_cycles_per_op: classic/perf-basic uses collectl (not perf),
    # and on performance nodes perf_event_paranoid>=1 leaves that metric as None.
    # CBT compare.py then crashes with TypeError: float(None) while evaluating
    # acceptable rules (see ceph-perf-classic #8710 / ceph#68408).
    always_accept = "(or (greater) (or (less) (near 0.0)))"  # greater|less|equal => always true
    acceptable = {
        "iops_avg": "(or (greater) (near 0.10))",
        "bandwidth": always_accept,
        "latency_avg": always_accept,
        "iops_stddev": always_accept,
    }
    meta: list[str] = []
    devs_file = ws / "seastore-devs.txt"

    if flavor == "classic":
        src = main_src / "qa/suites/perf-basic/workloads/radosbench_4K_write.yaml"
        doc = yaml.safe_load(src.read_text())
        inject_acceptable(doc, acceptable)
        # perf-basic has no prefill; add a warm-up write pass before measuring.
        meta.append(f"radosbench_4K_write.yaml_{warmup_write_prefill(doc)}")
        note = use_top_monitoring(doc)
        if note:
            meta.append(f"radosbench_4K_write.yaml_{note}")
        write_out = out / "radosbench_4K_write.yaml"
        write_out.write_text(yaml.safe_dump(doc, sort_keys=False))
        written_yamls = [write_out]
        wrapper_for_hash = (main_src / "src/script/run-cbt.sh").read_text()
        meta.append(f"write_yaml_source={src}")
        meta.append("workloads=write")
        store_prefix = "classic"
        devs_file.write_text("")
    else:
        written_yamls = []
        for name in ("radosbench_4K_read.yaml", "radosbench_4K_write.yaml"):
            src = main_src / "src/test/crimson/cbt" / name
            doc = yaml.safe_load(src.read_text())
            inject_acceptable(doc, acceptable)
            meta.append(f"{name}_{set_concurrent_procs(doc, CRIMSON_CONCURRENT_PROCS)}")
            meta.append(f"{name}_{pin_pool_replication(doc, CRIMSON_POOL_SIZE)}")
            note = warmup_read_prefill(doc)
            if note:
                meta.append(f"{name}_{note}")
            note = ensure_min_write_time(doc, CRIMSON_MIN_WRITE_TIME)
            if note:
                meta.append(f"{name}_{note}")
                meta.append(f"{name}_{warmup_write_prefill(doc)}")
            note = use_top_monitoring(doc)
            if note:
                meta.append(f"{name}_{note}")
            yaml_out = out / name
            yaml_out.write_text(yaml.safe_dump(doc, sort_keys=False))
            written_yamls.append(yaml_out)
            meta.append(f"{name}_source={src}")
        meta.append("workloads=read,write")
        meta.append(f"crimson_smp={CRIMSON_SMP}")
        meta.append(f"crimson_osd_memory_gib={CRIMSON_OSD_MEMORY_GIB}")
        meta.append(
            f"crimson_cachepin_per_shard_gib={CRIMSON_CACHEPIN_PER_SHARD_GIB}"
        )
        meta.append(f"crimson_concurrent_procs={CRIMSON_CONCURRENT_PROCS}")
        meta.append(f"crimson_pool_size={CRIMSON_POOL_SIZE}")
        # Crimson always uses SeaStore (never CyanStore) with multi-shard
        # reactors. Prefer 3 spare NVMes; otherwise create sparse images
        # attached via losetup (vstart requires writable *block* devices —
        # plain .img files are rejected, see ceph-perf-crimson #41: "All
        # --seastore-devs must refer to writable block devices").
        store_prefix = "seastore"
        nvmes: list[tuple[int, str]] = []
        for line in os.popen(
            "lsblk -dn -b -o NAME,TYPE,SIZE,MOUNTPOINT"
        ).read().splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            name, typ, size = parts[0], parts[1], parts[2]
            mnt = parts[3] if len(parts) > 3 else ""
            if typ != "disk" or not name.startswith("nvme") or mnt not in ("", "-"):
                continue
            path = f"/dev/{name}"
            if device_has_mount(path):
                meta.append(f"skip_mounted={path}")
                continue
            try:
                nvmes.append((int(size), path))
            except ValueError:
                continue
        nvmes.sort(key=lambda t: (-t[0], t[1]))
        if len(nvmes) >= 3:
            chosen = [path for _, path in nvmes[:3]]
            sizes_csv = ",".join(str(sz) for sz, _ in nvmes[:3])
            seastore_dev_sig = f"nvme:{sizes_csv}"
            meta.append("seastore_backend=nvme")
            meta.append(f"seastore_sizes_bytes={sizes_csv}")
        else:
            img_dir = ws / "seastore-imgs"
            img_dir.mkdir(parents=True, exist_ok=True)
            # ~32GiB per reactor shard: BlockSegmentManager::make_superblock
            # divides the device evenly across seastar::this_smp_shard_count().
            sparse_bytes = 34359738368 * CRIMSON_SMP
            seastore_dev_sig = f"loop:{sparse_bytes}"
            chosen = []
            for i in range(3):
                img = img_dir / f"osd-{i}.img"
                with open(img, "wb") as fh:
                    fh.truncate(sparse_bytes)
                try:
                    loop = subprocess.check_output(
                        ["sudo", "losetup", "--show", "-f", str(img)],
                        text=True,
                    ).strip()
                except (subprocess.CalledProcessError, FileNotFoundError) as exc:
                    raise SystemExit(
                        f"losetup failed for {img} (SeaStore needs block devices): {exc}"
                    ) from exc
                if not loop.startswith("/dev/loop"):
                    raise SystemExit(f"unexpected losetup output for {img}: {loop!r}")
                chosen.append(loop)
                meta.append(f"seastore_loop={loop}:{img}")
            meta.append("seastore_backend=loop")
            meta.append(f"seastore_sparse_bytes={sparse_bytes}")
            meta.append(
                f"seastore_note=only {len(nvmes)} unmounted NVMe(s); "
                "using losetup-backed sparse images"
            )
        # vstart checks `[ -b ] && [ -w ]` without sudo.
        import stat as stat_mod

        for path in chosen:
            subprocess.run(["sudo", "chmod", "a+rw", path], check=False)
            try:
                mode = os.stat(path).st_mode
            except OSError as exc:
                raise SystemExit(f"SeaStore path missing after setup: {path}: {exc}") from exc
            if not stat_mod.S_ISBLK(mode):
                raise SystemExit(f"SeaStore path is not a block device: {path}")
            if not os.access(path, os.W_OK):
                raise SystemExit(
                    f"SeaStore path is not writable by this user (vstart requires "
                    f"-w): {path}"
                )
        devs = ",".join(chosen)
        src_sh = (main_src / "src/script/run-cbt.sh").read_text()
        old = (
            "MDS=0 MGR=1 OSD=3 MON=1 $source_dir/src/vstart.sh -n -X \\\n"
            "           --without-dashboard --cyanstore \\\n"
            '           -o "memstore_device_bytes=34359738368" \\\n'
            "           --crimson --nodaemon --redirect-output \\\n"
            '           --osd-args "--memory 4G"'
        )

        def vstart_block(seastore_devs: str) -> str:
            return (
                "MDS=0 MGR=1 OSD=3 MON=1 $source_dir/src/vstart.sh -n -X \\\n"
                f"           --without-dashboard --seastore --seastore-devs {seastore_devs} \\\n"
                f'           -o "seastore_cachepin_size_pershard={CRIMSON_CACHEPIN_PER_SHARD_GIB}G" \\\n'
                f"           --crimson --crimson-smp {CRIMSON_SMP} --nodaemon --redirect-output \\\n"
                f'           --osd-args "--memory {CRIMSON_OSD_MEMORY_GIB}G"'
            )

        if old not in src_sh:
            raise SystemExit(
                "run-cbt.sh cyanstore vstart block not found; cannot enable SeaStore"
            )
        wrap = ws / "run-cbt-seastore.sh"
        wrap.write_text(src_sh.replace(old, vstart_block(devs), 1))
        wrap.chmod(0o755)
        # Normalize device node names (e.g. /dev/nvme0n1 vs /dev/nvme1n1 across
        # reboots, or /dev/loop0 vs /dev/loop3) to backend + device sizes so
        # transient kernel numbering does not bust the baseline cache.
        wrapper_for_hash = src_sh.replace(old, vstart_block(seastore_dev_sig), 1)
        devs_file.write_text("\n".join(chosen) + "\n")
        meta.append(f"seastore_devs={devs}")

    config_hash = compute_config_hash(written_yamls, wrapper_for_hash, ws / "cbt")
    store_tag = f"{store_prefix}-{config_hash}"
    (ws / "perf-store-tag").write_text(store_tag + "\n")
    meta_path = ws / "perf-meta.txt"
    meta_path.write_text(
        "\n".join(
            [
                f"flavor={flavor}",
                f"node={os.uname().nodename}",
                f"store={store_tag}",
                f"config_hash={config_hash}",
                *meta,
                "acceptable_near=0.10",
            ]
        )
        + "\n"
    )
    print(meta_path.read_text())
    return 0


if __name__ == "__main__":
    sys.exit(main())
