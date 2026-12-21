#!/usr/bin/env python3
"""Humanize a cbt/compare.py markdown report in place.

cbt/compare.py emits a GitHub-flavored-markdown table with columns
``run | metric | baseline | result | accepted`` and raw values (IOPS in ops/s,
latency in seconds, one row per radosbench client process indexed ``/0``,
``/1`` ...). Reviewers asked (Matan Breizman) for:

  * IOPS shown in thousands (``K``) and latency in milliseconds (``ms``);
  * a ``diff`` column (``+7%`` / ``-2%``) to spot trends at a glance;
  * the opaque ``/0`` client-process index written as ``client_1``.

This is display-only post-processing of the already-generated report: we do NOT
touch cbt. Pass/fail headings (``### N out of M failed`` / ``### all N tests
passed``) and any non-table lines are preserved verbatim, so the caller's
zero-test guard keeps working. On any parsing error the file is left untouched.
"""
from __future__ import annotations

import re
import sys

# cbt alias -> (human label, value formatter). Must cover every metric cbt may
# emit so rows are never dropped; unknown metrics fall through untouched.
_METRICS = {
    "iops_avg": ("iops (K)", lambda v: f"{v / 1000:.2f}"),
    "iops_stddev": ("iops_stddev (K)", lambda v: f"{v / 1000:.2f}"),
    "latency_avg": ("latency (ms)", lambda v: f"{v * 1000:.3f}"),
    "bandwidth": ("bw (MB/s)", lambda v: f"{v:.2f}"),
    "cpu_cycles_per_op": ("cpu_cycles_per_op", lambda v: f"{v:.4g}"),
}

_HEADER = ("run", "metric", "baseline", "result", "accepted")
_NEW_HEADER = ("run", "metric", "baseline", "result", "diff", "accepted")


def _fmt_diff(baseline: float, result: float) -> str:
    if baseline == 0:
        return "n/a"
    return f"{(result - baseline) / baseline * 100:+.1f}%"


def _rename_client(run: str) -> str:
    # radosbench client-process index: prefill/o02.maas/0 -> prefill/o02.maas/client_1
    return re.sub(r"/(\d+)$", lambda m: f"/client_{int(m.group(1)) + 1}", run)


def _is_separator(line: str) -> bool:
    s = line.strip()
    return bool(s) and set(s) <= set("-| :")


def transform(text: str) -> str:
    out: list[str] = []
    skip_separator = False
    for line in text.splitlines():
        if skip_separator and _is_separator(line):
            skip_separator = False
            continue
        skip_separator = False

        fields = [f.strip() for f in line.split("|")]

        if tuple(fields) == _HEADER:
            out.append(" | ".join(_NEW_HEADER))
            out.append(" | ".join("-" * len(h) for h in _NEW_HEADER))
            skip_separator = True  # drop cbt's original 5-column separator
            continue

        if len(fields) == 5 and fields[1] in _METRICS:
            run, metric, baseline_s, result_s, accepted = fields
            try:
                baseline = float(baseline_s)
                result = float(result_s)
            except ValueError:
                out.append(line)
                continue
            label, conv = _METRICS[metric]
            diff = _fmt_diff(baseline, result)
            acc = ":x:" if ":x:" in accepted else ""
            out.append(
                " | ".join(
                    (_rename_client(run), label, conv(baseline), conv(result), diff, acc)
                )
            )
            continue

        out.append(line)

    trailing_nl = "\n" if text.endswith("\n") else ""
    return "\n".join(out) + trailing_nl


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write("usage: format-report.py <report.md>\n")
        return 2
    path = argv[1]
    try:
        with open(path, encoding="utf-8") as fh:
            original = fh.read()
        formatted = transform(original)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(formatted)
    except Exception as exc:  # never fail the build over cosmetics
        sys.stderr.write(f"format-report.py: leaving {path} unchanged ({exc})\n")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
