#!/usr/bin/env python3
"""Plot metrics of an aggregated .csv as grouped line charts.

The .csv written by logs/aggregate_results.py opens with the divisor its counts
were scaled by, then holds one block per metric, separated by blank lines:

    scale,<divisor>

    disk_reads,<workload>,<workload>,...
    <POLICY>,<value>,<value>,...

One chart is drawn per metric: disk_reads and the miss counts straight from
their blocks (miss_count, filter_miss_count, index_miss_count, data_miss_count),
plus the matching miss rates -- miss_rate from its block, and filter_miss_rate /
index_miss_rate / data_miss_rate as the ratios <x>_miss_count/<x>_count (the
shared count scale cancels in the ratio).  In every chart the workloads run
along the x axis and each policy is one line across them.  Policies are split
into a base and a variant prefix (FILEINFO_RATIO_MODULAR_LRU -> LRU, FILEINFO_RATIO_MODULAR_):
the base picks the color and marker, and the drawn variants get line styles in
the order they are named, most distinct first.  With no policy names on the
command line every policy in the file is drawn, in file order; naming policies
(or prefixes such as VANILLA_MODULAR_) restricts the charts to those; "normal"
names the unprefixed policies (LRU, LFU, LFUABS, OPTIMAL).
Workloads are grouped by trace name, the word before the first
underscore once the runner's mode prefix is dropped (filter_data_uniform_ep0 ->
uniform), and each group is written to plots/<csv stem>/<trace name>/<metric>.pdf;
a metric whose columns are blank (e.g. the filter/index/data metrics for a mode-0 set)
is skipped.

--count (the default) draws the charts above; --bytes draws their byte
counterparts instead (disk_read_bytes, miss_bytes, miss_byte_rate and the
<x>_miss_bytes / <x>_miss_byte_rate pairs), in MiB with no scaling factor.
"""

import argparse
import csv
import math
import re
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D

# (name, source) per chart.  A "block" source is read straight from the .csv; a
# "ratio" source divides the first block by the second, cell by cell.
COUNT_METRICS = [
    ("disk_reads", ("block", "disk_reads")),
    ("miss_count", ("block", "miss_count")),
    ("miss_rate", ("block", "miss_rate")),
    ("filter_miss_count", ("block", "filter_miss_count")),
    ("filter_miss_rate", ("ratio", "filter_miss_count", "filter_count")),
    ("index_miss_count", ("block", "index_miss_count")),
    ("index_miss_rate", ("ratio", "index_miss_count", "index_count")),
    ("data_miss_count", ("block", "data_miss_count")),
    ("data_miss_rate", ("ratio", "data_miss_count", "data_count")),
]

# Byte blocks are already in MiB in the .csv.
BYTE_METRICS = [
    ("disk_read_bytes", ("block", "disk_read_bytes")),
    ("miss_bytes", ("block", "miss_bytes")),
    ("miss_byte_rate", ("block", "miss_byte_rate")),
    ("filter_miss_bytes", ("block", "filter_miss_bytes")),
    ("filter_miss_byte_rate", ("ratio", "filter_miss_bytes", "filter_bytes")),
    ("index_miss_bytes", ("block", "index_miss_bytes")),
    ("index_miss_byte_rate", ("ratio", "index_miss_bytes", "index_bytes")),
    ("data_miss_bytes", ("block", "data_miss_bytes")),
    ("data_miss_byte_rate", ("ratio", "data_miss_bytes", "data_bytes")),
]

OUTPUT_DIR = Path(__file__).resolve().parent / "plots"

# <trace>_ep<N> -> N, the workload's empty query percentage.
EMPTY_PERCENT_RE = re.compile(r"_ep(\d+)$")

# Mode prefixes run_all_traces.sh puts before each trace name, longest first.
MODE_PREFIXES = ("filter_data_", "filter_")

# One hue per base policy, in order; the first four are the set whose shades
# stay furthest apart across families.  Families past these get generated hues.
FAMILY_COLORS = ["#2a78d6", "#eda100", "#e87ba4", "#008300",
                 "#eb6834", "#4a3aa7", "#1baf7a", "#e34948"]
FAMILY_MARKERS = ["o", "s", "^", "D", "v", "P", "X", "h"]
# Line styles handed to the drawn variants in order, most mutually distinct
# first; they repeat past the end.
DASHES = ["solid", (0, (5, 2)), (0, (1, 1.5)), (0, (4, 1.5, 1, 1.5)),
          (0, (10, 3)), (0, (3, 1, 1, 1, 1, 1)), (0, (1, 3.5)),
          (0, (10, 2, 3, 2))]

SURFACE = "#fcfcfb"
INK_PRIMARY = "#0b0b0b"
INK_MUTED = "#898781"
GRIDLINE = "#e1e0d9"
BASELINE = "#c3c2b7"


def read_blocks(path):
    """({metric: (workloads, {policy: [values]})}, scale) for the .csv; scale is
    None when the .csv does not record one."""
    blocks, header, scale = {}, None, None
    with path.open(newline="") as file:
        for row in csv.reader(file):
            if not row or not row[0]:
                header = None          # blank line ends the current block
                continue
            if header is None and row[0] == "scale":
                scale = float(row[1])
                continue
            if header is None:
                header, series = row[0], {}
                blocks[header] = (row[1:], series)
                continue
            series[row[0]] = [float(cell) if cell else None for cell in row[1:]]
    return blocks, scale


def metric_series(blocks, source):
    """(workloads, {policy: [values]}) for one metric source, ratios computed."""
    if source[0] == "block":
        return blocks[source[1]]
    (workloads, num), (_, den) = blocks[source[1]], blocks[source[2]]
    series = {}
    for policy, nums in num.items():
        dens = den.get(policy, [])
        series[policy] = [n / d if n is not None and d else None
                          for n, d in zip(nums, dens)]
    return workloads, series


def strip_mode_prefix(workload):
    """The workload's trace name, without the runner's mode prefix."""
    for prefix in MODE_PREFIXES:
        if workload.startswith(prefix):
            return workload[len(prefix):]
    return workload


def group_by_trace(workloads, series):
    """{trace name: (unprefixed workloads, {policy: [values]})}, in workload order.

    The trace name is the word before the first underscore of each workload."""
    labels = [strip_mode_prefix(workload) for workload in workloads]
    groups = {}
    for index, label in enumerate(labels):
        groups.setdefault(label.split("_", 1)[0], []).append(index)
    return {name: ([labels[i] for i in indices],
                   {policy: [values[i] for i in indices]
                    for policy, values in series.items()})
            for name, indices in groups.items()}


def empty_percent(workload):
    """The workload's empty query percentage as a tick label (normal_ep20 -> 20%)."""
    match = EMPTY_PERCENT_RE.search(workload)
    return f"{match.group(1)}%" if match else workload


def y_label(metric, scale, unit):
    """The metric name, with the scaling factor for counts or MiB for bytes
    (rates are unscaled)."""
    if metric.endswith("_rate"):
        return metric
    if unit == "bytes":
        return f"{metric} (MiB)"
    if scale is None or scale == 1:
        return metric
    exponent = math.log10(scale)
    factor = (rf"10^{{{int(exponent)}}}" if exponent.is_integer() else f"{scale:g}")
    return rf"{metric} ($\times {factor}$)"


def has_data(series, policies):
    """True when at least one drawn policy has at least one value."""
    return any(value is not None
               for policy in policies for value in series[policy])


def _to_srgb(c):
    return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def oklch_to_hex(lightness, chroma, hue):
    """sRGB hex of an OKLCH color, chroma reduced until it fits the gamut."""
    while True:
        a, b = chroma * math.cos(hue), chroma * math.sin(hue)
        l = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
        m = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
        s = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
        rgb = (4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
               -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
               -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s)
        if all(-1e-4 <= c <= 1 + 1e-4 for c in rgb) or chroma < 1e-3:
            break
        chroma *= 0.97
    return "#" + "".join(f"{round(min(max(_to_srgb(c), 0), 1) * 255):02x}" for c in rgb)


def split_policy(policy, names):
    """(base, variant prefix); the prefix runs through the last "MODULAR_",
    otherwise the base is the shortest name the policy ends with."""
    head, sep, base = policy.rpartition("MODULAR_")
    if sep and base:
        return base, head + sep
    base = min((name for name in names
                if policy == name or policy.endswith("_" + name)), key=len)
    return base, policy[:len(policy) - len(base)]


def style_map(blocks, drawn):
    """{policy: (family, variant, color, marker, dash)} for the drawn policies.

    Families are indexed over every policy in the file, so color and marker never
    depend on which others are drawn; dashes go to the drawn variants in order."""
    policies = []
    for _workloads, series in blocks.values():
        for policy in series:
            if policy not in policies:
                policies.append(policy)

    splits = {policy: split_policy(policy, policies) for policy in policies}
    families = list(dict.fromkeys(base for base, _ in splits.values()))
    variants = list(dict.fromkeys(splits[policy][1] for policy in drawn))

    styles = {}
    for policy in drawn:
        base, variant = splits[policy]
        f, v = families.index(base), variants.index(variant)
        color = (FAMILY_COLORS[f] if f < len(FAMILY_COLORS)   # else golden-angle hues
                 else oklch_to_hex(0.63, 0.14, math.radians(20 + 137.5 * f)))
        styles[policy] = (f, v, color, FAMILY_MARKERS[f % len(FAMILY_MARKERS)],
                          DASHES[v % len(DASHES)])
    return styles


def select(series, names):
    """The requested policies in the order named, matched case-insensitively.

    A name matching no policy exactly selects every policy it prefixes; "normal"
    selects every policy without a MODULAR_ prefix (LRU, LFU, ...)."""
    if not names:
        return list(series)
    lookup = {policy.lower(): policy for policy in series}
    chosen, unknown = {}, []
    for name in names:
        key = name.lower()
        if key in lookup:
            matches = [lookup[key]]
        elif key == "normal":
            matches = [policy for policy in series if "MODULAR_" not in policy]
        else:
            matches = [policy for low, policy in lookup.items() if low.startswith(key)]
        if not matches:
            unknown.append(name)
        chosen.update(dict.fromkeys(matches))
    if unknown:
        raise LookupError(", ".join(unknown))
    return list(chosen)


def legend_grid(policies, styles):
    """(handles, labels, columns): a family-per-row, variant-per-column grid
    padded with blanks, or a plain 4-column list when that would not fit."""
    handles = {policy: Line2D([], [], color=styles[policy][2], marker=styles[policy][3],
                              linestyle=styles[policy][4], linewidth=2.0, markersize=6.5,
                              markeredgecolor=SURFACE, markeredgewidth=1.0)
               for policy in policies}
    families = sorted({styles[p][0] for p in policies})
    variants = sorted({styles[p][1] for p in policies})
    if len(variants) == 1 or len(variants) > 4:
        return ([handles[p] for p in policies], list(policies), min(len(policies), 4))

    # Matplotlib fills legends column by column, so emit variant-major order.
    cell = {(styles[p][0], styles[p][1]): p for p in policies}
    blank = Line2D([], [], alpha=0)
    ordered = [cell.get((f, v)) for v in variants for f in families]
    return ([handles[p] if p else blank for p in ordered],
            [p or "" for p in ordered], len(variants))


def plot(workloads, series, policies, styles, ylabel, title, ymax=None):
    """One line per policy across the workloads, marked at every workload; ymax,
    in the axis's own (already scaled) units, caps the y axis."""
    positions = range(len(workloads))

    figure, axes = plt.subplots(figsize=(max(8.0, 1.7 * len(workloads)), 6.0))
    figure.patch.set_facecolor(SURFACE)
    axes.set_facecolor(SURFACE)

    for policy in policies:
        _f, _v, color, marker, dash = styles[policy]
        values = [float("nan") if value is None else value for value in series[policy]]
        axes.plot(list(positions), values, color=color, linestyle=dash,
                  linewidth=2.0, marker=marker, markersize=6.5,
                  markeredgecolor=SURFACE, markeredgewidth=1.0)

    axes.set_xticks(list(positions))
    axes.set_xticklabels([empty_percent(workload) for workload in workloads])
    axes.set_ylabel(ylabel)
    axes.set_xlabel("empty query percentage")
    axes.margins(x=0.04)
    axes.set_ylim(bottom=0, top=ymax)

    axes.set_axisbelow(True)
    axes.grid(axis="y", color=GRIDLINE, linewidth=0.8)
    axes.grid(axis="x", visible=False)
    for side in ("top", "right"):
        axes.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        axes.spines[side].set_color(BASELINE)
    axes.tick_params(colors=INK_MUTED, length=0)
    axes.xaxis.label.set_color(INK_MUTED)
    axes.yaxis.label.set_color(INK_MUTED)

    # Legend above the axes, outside the plotting area, with the title above it.
    handles, labels, columns = legend_grid(policies, styles)
    legend = axes.legend(handles, labels, loc="lower center",
                         bbox_to_anchor=(0.5, 1.02), ncol=columns, frameon=False,
                         handlelength=3.2, columnspacing=1.6)
    for text in legend.get_texts():
        text.set_color(INK_PRIMARY)
    axes.set_title(title, color=INK_PRIMARY, fontsize=12, pad=26 + 18 *
                   ((len(labels) + columns - 1) // columns))
    figure.tight_layout()
    return figure


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv", type=Path, help="aggregated .csv to plot")
    parser.add_argument("policies", nargs="*",
                        help="policies or policy-name prefixes to draw "
                             "(default: every policy in the file)")
    parser.add_argument("-o", "--output", type=Path,
                        help="output directory, one subdirectory per trace name "
                             "(default: plots/<csv stem>/)")
    parser.add_argument("-y", "--ylim", type=float, metavar="Y",
                        help="upper y-axis limit for every chart, without the scaling "
                             "factor (0.3 on a x10^8 axis caps it at 0.3 x 10^8; "
                             "MiB with --bytes; default: fit the data)")
    unit = parser.add_mutually_exclusive_group()
    unit.add_argument("--count", dest="unit", action="store_const", const="count",
                      help="plot block counts (default)")
    unit.add_argument("--bytes", dest="unit", action="store_const", const="bytes",
                      help="plot bytes, in MiB")
    parser.set_defaults(unit="count")
    args = parser.parse_args()
    if args.ylim is not None and args.ylim <= 0:
        parser.error("--ylim must be positive")

    try:
        blocks, scale = read_blocks(args.csv)
    except OSError as error:
        print(error, file=sys.stderr)
        return 1
    if scale is None and args.unit == "count":
        print(f"{args.csv}: no scale row, count axes drawn without a factor", file=sys.stderr)

    output_dir = args.output or OUTPUT_DIR / args.csv.stem
    output_dir.mkdir(parents=True, exist_ok=True)

    written = 0
    for metric, source in (BYTE_METRICS if args.unit == "bytes" else COUNT_METRICS):
        try:
            workloads, series = metric_series(blocks, source)
        except KeyError:
            print(f"{args.csv}: no {metric} data", file=sys.stderr)
            continue

        try:
            policies = select(series, args.policies)
        except LookupError as error:
            print(f"{args.csv}: unknown policies: {error}", file=sys.stderr)
            print(f"available: {', '.join(series)}", file=sys.stderr)
            return 1
        styles = style_map(blocks, policies)

        for name, (trace_workloads, trace_series) in group_by_trace(workloads,
                                                                    series).items():
            if not has_data(trace_series, policies):
                print(f"{args.csv}: {name} {metric} is empty, skipped", file=sys.stderr)
                continue

            figure = plot(trace_workloads, trace_series, policies, styles,
                          y_label(metric, scale, args.unit), f"{metric} - {name} - {args.csv.stem}",
                          args.ylim)
            trace_dir = output_dir / name
            trace_dir.mkdir(exist_ok=True)
            output = trace_dir / f"{metric}.pdf"
            figure.savefig(output, facecolor=SURFACE, bbox_inches="tight")
            plt.close(figure)
            print(f"{output}: {len(policies)} policies, {len(trace_workloads)} workloads")
            written += 1

    if not written:
        print(f"{args.csv}: nothing to plot", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
