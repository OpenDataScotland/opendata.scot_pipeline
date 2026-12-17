#!/usr/bin/env python3
"""
Records how long each pipeline run takes and draws a chart of it for the README.

  record    Looks up one run's timings through the GitHub API, adds or updates its
            row in the history CSV, then redraws the chart. Used by the workflow at
            the end of each run, so the job itself is still in progress.

  backfill  Records every completed run of the pipeline workflow that the API still
            holds, then redraws the chart. Run this locally to rebuild the history:
            GITHUB_TOKEN=$(gh auth token) python3 .github/scripts/runtime_history.py backfill

  chart     Redraws the chart from the history CSV without calling the API.

Committing the history every week also counts as repository activity, which stops
GitHub disabling the scheduled workflow after 60 days.

Uses only the standard library so it runs on the runner without installing anything.
"""

import argparse
import csv
import json
import os
import statistics
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_REPO = "OpenDataScotland/opendata.scot_pipeline"
WORKFLOW_FILE = "pipeline.yml"
JOB_NAME = "Pull_datasets"
PIPELINE_STEP = "Build and run docker container"

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HISTORY = ROOT / "stats" / "runtime_history.csv"
DEFAULT_CHART = ROOT / "stats" / "pipeline_runtime.svg"
FIELDS = ["run_id", "started_at", "event", "conclusion", "pipeline_seconds", "job_seconds"]


# region GitHub API
def api_get(path):
    request = urllib.request.Request(
        f"https://api.github.com{path}",
        headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
    )
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def seconds_between(start, end):
    if start is None or end is None:
        return None
    return max(0, round((end - start).total_seconds()))


def run_row(repo, run_id, event, conclusion, now=None):
    """Builds a history row from the run's job and step timings"""
    jobs = api_get(f"/repos/{repo}/actions/runs/{run_id}/jobs")["jobs"]
    job = next((j for j in jobs if j["name"] == JOB_NAME), jobs[0] if jobs else None)
    if job is None or not job.get("started_at"):
        return None

    started = parse_time(job["started_at"])
    # While the job is still running there's no completed_at, so measure up to now
    finished = parse_time(job.get("completed_at")) or now
    step = next((s for s in job.get("steps", []) if s["name"] == PIPELINE_STEP), None)
    pipeline_seconds = seconds_between(parse_time(step["started_at"]), parse_time(step["completed_at"])) if step else None

    return {
        "run_id": str(run_id),
        "started_at": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "event": event,
        "conclusion": conclusion or job.get("conclusion") or "unknown",
        "pipeline_seconds": "" if pipeline_seconds is None else str(pipeline_seconds),
        "job_seconds": "" if finished is None else str(seconds_between(started, finished)),
    }


def completed_runs(repo):
    page = 1
    while True:
        data = api_get(f"/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs?status=completed&per_page=100&page={page}")
        yield from data["workflow_runs"]
        if page * 100 >= data["total_count"] or not data["workflow_runs"]:
            return
        page += 1


# endregion


# region History file
def load_history(path):
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return {row["run_id"]: row for row in csv.DictReader(f)}
    except FileNotFoundError:
        return {}


def save_history(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(sorted(rows.values(), key=lambda r: (r["started_at"], int(r["run_id"]))))


# endregion


# region Chart
WIDTH, HEIGHT = 800, 340
LEFT, RIGHT, TOP, BOTTOM = 56, 20, 56, 44
# Mid-tone colours that read on both GitHub's light and dark themes
TEXT = "#8b949e"
GRID = "#8b949e"
LINE = "#2f81f7"
FAILED = "#e5534b"


def nice_step(max_value, target_ticks=5):
    for step in (1, 2, 5, 10, 15, 20, 30, 60, 120):
        if max_value / step <= target_ticks:
            return step
    return 240


def format_minutes(seconds):
    minutes = round(seconds / 60)
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def escape(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def month_starts(start, end):
    year, month = start.year, start.month
    while True:
        month += 1
        if month > 12:
            year, month = year + 1, 1
        tick = datetime(year, month, 1, tzinfo=timezone.utc)
        if tick > end:
            return
        yield tick


def render_chart(rows):
    points = []
    for r in rows.values():
        # Whole-job time rather than the docker step, as older runs named their steps differently
        if r["job_seconds"]:
            points.append((parse_time(r["started_at"]), int(r["job_seconds"]), r["conclusion"] == "success", r))
    points.sort(key=lambda p: p[0])

    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" width="{WIDTH}" height="{HEIGHT}" '
        f'font-family="-apple-system, BlinkMacSystemFont, Segoe UI, Helvetica, Arial, sans-serif" font-size="12" '
        f'role="img" aria-labelledby="title desc">',
        "<title id=\"title\">Pipeline runtime per run</title>",
    ]

    if not points:
        svg += [
            '<desc id="desc">No runs recorded yet.</desc>',
            f'<text x="{WIDTH / 2}" y="{HEIGHT / 2}" text-anchor="middle" fill="{TEXT}">No runs recorded yet</text>',
            "</svg>",
        ]
        return "\n".join(svg) + "\n"

    successes = [p for p in points if p[2]]
    latest = points[-1]
    recent = [p[1] for p in successes[-10:]]
    median = statistics.median(recent) if recent else None

    first, last = points[0][0], points[-1][0]
    span = max((last - first).total_seconds(), 1)
    max_minutes = max(p[1] for p in points) / 60
    step = nice_step(max_minutes)
    y_max = step * (int(max_minutes // step) + 1)

    plot_w, plot_h = WIDTH - LEFT - RIGHT, HEIGHT - TOP - BOTTOM

    def x(when):
        return LEFT + ((when - first).total_seconds() / span) * plot_w if len(points) > 1 else LEFT + plot_w / 2

    def y(seconds):
        return TOP + plot_h - (seconds / 60 / y_max) * plot_h

    caption = f"Latest run: {format_minutes(latest[1])} on {latest[0]:%-d %b %Y}"
    if median is not None:
        caption += f" · Median of last {len(recent)} successful runs: {format_minutes(median)}"
    svg.append(f'<desc id="desc">{escape(caption)}. {len(points)} runs from {first:%-d %b %Y} to {last:%-d %b %Y}.</desc>')

    # Heading and caption
    svg.append(f'<text x="{LEFT}" y="22" font-size="15" font-weight="600" fill="{TEXT}">Pipeline runtime (minutes)</text>')
    svg.append(f'<text x="{LEFT}" y="40" fill="{TEXT}">{escape(caption)}</text>')

    # Legend
    legend_x = WIDTH - RIGHT - 150
    svg.append(f'<circle cx="{legend_x}" cy="18" r="4" fill="{LINE}"/>')
    svg.append(f'<text x="{legend_x + 9}" y="22" fill="{TEXT}">Succeeded</text>')
    svg.append(cross(legend_x + 80, 18, FAILED))
    svg.append(f'<text x="{legend_x + 89}" y="22" fill="{TEXT}">Failed</text>')

    # Horizontal gridlines and y labels
    for value in range(0, y_max + 1, step):
        gy = y(value * 60)
        svg.append(f'<line x1="{LEFT}" y1="{gy:.1f}" x2="{WIDTH - RIGHT}" y2="{gy:.1f}" stroke="{GRID}" stroke-opacity="0.25"/>')
        svg.append(f'<text x="{LEFT - 8}" y="{gy + 4:.1f}" text-anchor="end" fill="{TEXT}">{value}</text>')

    # Month labels along the x axis, thinned so they don't collide
    ticks = list(month_starts(first, last))
    every = max(1, -(-len(ticks) // 12))
    for tick in ticks[::every]:
        tx = x(tick)
        svg.append(f'<line x1="{tx:.1f}" y1="{TOP + plot_h}" x2="{tx:.1f}" y2="{TOP + plot_h + 5}" stroke="{GRID}"/>')
        label = f"{tick:%b %Y}" if tick.month == 1 or tick == ticks[0] else f"{tick:%b}"
        svg.append(f'<text x="{tx:.1f}" y="{TOP + plot_h + 20}" text-anchor="middle" fill="{TEXT}">{label}</text>')
    svg.append(f'<line x1="{LEFT}" y1="{TOP + plot_h}" x2="{WIDTH - RIGHT}" y2="{TOP + plot_h}" stroke="{GRID}" stroke-opacity="0.6"/>')

    # Successful runs as a line with points, failed runs as crosses
    if len(successes) > 1:
        path = " ".join(f"{x(p[0]):.1f},{y(p[1]):.1f}" for p in successes)
        svg.append(f'<polyline points="{path}" fill="none" stroke="{LINE}" stroke-width="2" stroke-linejoin="round"/>')
    for when, seconds, ok, row in points:
        tooltip = f"<title>{when:%-d %b %Y}: {format_minutes(seconds)} ({escape(row['conclusion'])}, {escape(row['event'])})</title>"
        if ok:
            svg.append(f'<circle cx="{x(when):.1f}" cy="{y(seconds):.1f}" r="3.5" fill="{LINE}">{tooltip}</circle>')
        else:
            svg.append(f"<g>{tooltip}{cross(x(when), y(seconds), FAILED)}</g>")

    svg.append("</svg>")
    return "\n".join(svg) + "\n"


def cross(cx, cy, colour, size=4):
    return (
        f'<path d="M{cx - size:.1f},{cy - size:.1f} L{cx + size:.1f},{cy + size:.1f} '
        f'M{cx - size:.1f},{cy + size:.1f} L{cx + size:.1f},{cy - size:.1f}" stroke="{colour}" stroke-width="2"/>'
    )


def write_chart(rows, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_chart(rows), encoding="utf-8")


# endregion


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--history", type=Path, default=DEFAULT_HISTORY, help="History CSV")
    parser.add_argument("--chart", type=Path, default=DEFAULT_CHART, help="Chart SVG to write")
    sub = parser.add_subparsers(dest="mode", required=True)

    record = sub.add_parser("record")
    record.add_argument("--repo", default=DEFAULT_REPO)
    record.add_argument("--run-id", required=True)
    record.add_argument("--event", required=True)
    record.add_argument("--conclusion", required=True, help="The job status, as the run hasn't finished yet")

    backfill = sub.add_parser("backfill")
    backfill.add_argument("--repo", default=DEFAULT_REPO)

    sub.add_parser("chart")

    args = parser.parse_args()
    rows = load_history(args.history)

    if args.mode == "record":
        try:
            row = run_row(args.repo, args.run_id, args.event, args.conclusion, now=datetime.now(timezone.utc))
        except Exception as e:  # Never fail the pipeline over its own stats
            print(f"::warning title=Could not record runtime::{e}")
            row = None
        if row:
            rows[row["run_id"]] = row
            print(f"Recorded run {row['run_id']}: pipeline {row['pipeline_seconds']}s, job {row['job_seconds']}s")
    elif args.mode == "backfill":
        for run in completed_runs(args.repo):
            if str(run["id"]) in rows:
                continue
            row = run_row(args.repo, run["id"], run["event"], run["conclusion"])
            if row:
                rows[row["run_id"]] = row
                print(f"{row['started_at']} {row['conclusion']:<10} pipeline {row['pipeline_seconds'] or '-'}s")

    save_history(args.history, rows)
    write_chart(rows, args.chart)


if __name__ == "__main__":
    sys.exit(main())
