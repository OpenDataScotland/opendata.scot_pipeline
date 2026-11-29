#!/usr/bin/env python3
"""
Summarises a pipeline run for the GitHub job summary and Slack.

Reads the per-source report the_od_bods writes to data/run_report.json, plus the
changes made to jkan/_datasets, and either:

  summary  Writes a Markdown summary to $GITHUB_STEP_SUMMARY, adds a warning
           annotation per failed source, and saves the combined stats to a file
           for the slack step. Run this before committing, so the jkan changes
           are still visible in the working tree.

  slack    Builds a Slack Block Kit message from the saved stats and the final job
           status, and posts it to $SLACK_WEBHOOK.

Uses only the standard library so it runs on the runner without installing anything.
"""

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

# A source whose resource count falls by at least this fraction is flagged
DROP_THRESHOLD = 0.25
MAX_LISTED = 10


def load_report(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except ValueError as e:
        print(f"::warning title=Run report unreadable::{path}: {e}")
        return None


def jkan_changes(jkan_dir):
    """Counts added, removed and updated dataset files in the jkan working tree"""
    datasets_dir = Path(jkan_dir) / "_datasets"
    changes = {"added": 0, "removed": 0, "updated": 0}
    try:
        output = subprocess.run(
            ["git", "-C", str(jkan_dir), "status", "--porcelain", "--untracked-files=all", "--", "_datasets"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print(f"::warning title=Could not read jkan changes::{e}")
        return None, None

    for line in output.splitlines():
        code = line[:2]
        if code == "??" or "A" in code:
            changes["added"] += 1
        elif "D" in code:
            changes["removed"] += 1
        elif "M" in code or "R" in code:
            changes["updated"] += 1

    total = len(list(datasets_dir.glob("*.md"))) if datasets_dir.is_dir() else None
    return changes, total


def change_text(source):
    previous = source.get("previous_records")
    if previous is None:
        return "new"
    delta = source["records"] - previous
    if delta == 0:
        return "no change"
    if previous == 0:
        return f"+{delta:,}"
    return f"{delta:+,} ({delta / previous:+.0%})"


def needs_attention(source):
    """Returns a reason if a source that didn't fail still looks wrong, otherwise None"""
    if source["status"] == "empty":
        return "returned no records"
    previous = source.get("previous_records")
    if previous and source["status"] == "ok":
        drop = (previous - source["records"]) / previous
        if drop >= DROP_THRESHOLD:
            return f"{previous:,} → {source['records']:,} resources ({-drop:.0%})"
    return None


def build_stats(report, jkan_dir, pipeline_outcome):
    changes, site_total = jkan_changes(jkan_dir)
    stats = {
        "pipeline_outcome": pipeline_outcome,
        "has_report": report is not None,
        "site_datasets": site_total,
        "site_changes": changes,
    }
    if report:
        sources = report["sources"]
        previous_total = sum(s["previous_records"] for s in sources if s.get("previous_records") is not None)
        has_previous = any(s.get("previous_records") is not None for s in sources)
        stats.update(
            {
                "summary": report["summary"],
                "records_change": report["summary"]["records"] - previous_total if has_previous else None,
                "failed": [s for s in sources if s["status"] == "failed"],
                "attention": [dict(s, reason=needs_attention(s)) for s in sources if needs_attention(s)],
                "sources": sources,
                "http_errors": report.get("http_errors", []),
            }
        )
    return stats


def headline(stats, job_status="success"):
    """Returns (emoji, text) describing the overall outcome"""
    if not stats["has_report"]:
        return ":x:", "Dataset sync failed before any sources were harvested"
    if stats["pipeline_outcome"] != "success":
        return ":x:", "Dataset sync failed after harvesting (merge or export step)"
    if job_status != "success":
        return ":x:", "Dataset sync harvested data but a later step failed"
    failed = len(stats["failed"])
    if failed:
        return ":warning:", f"Dataset sync completed with {failed} failed source{'s' if failed != 1 else ''}"
    if stats["attention"]:
        return ":large_yellow_circle:", "Dataset sync completed, with sources to check"
    return ":white_check_mark:", "Dataset sync completed successfully"


def truncate(text, length=180):
    text = " ".join(str(text or "").split())
    return text if len(text) <= length else text[: length - 1] + "…"


def changes_text(changes):
    if changes is None:
        return "unknown"
    return f"+{changes['added']:,} added, −{changes['removed']:,} removed, {changes['updated']:,} updated"


# region Markdown summary
def write_summary(stats, path):
    emoji_map = {":x:": "❌", ":warning:": "⚠️", ":large_yellow_circle:": "🟡", ":white_check_mark:": "✅"}
    emoji, text = headline(stats)
    lines = [f"# {emoji_map[emoji]} {text}", ""]

    if stats["has_report"]:
        summary = stats["summary"]
        records_change = stats["records_change"]
        lines += [
            "| | |",
            "| --- | --- |",
            f"| Sources succeeded | {summary['succeeded']} of {summary['sources']} |",
            f"| Sources empty | {summary['empty']} |",
            f"| Sources failed | {summary['failed']} |",
            f"| Resources harvested | {summary['records']:,}"
            + (f" ({records_change:+,} vs last run)" if records_change is not None else "")
            + " |",
            f"| Unreachable URLs | {summary['http_errors']:,} |",
        ]
    if stats["site_datasets"] is not None:
        lines.append(f"| Datasets on site | {stats['site_datasets']:,} |")
    lines.append(f"| Site changes | {changes_text(stats['site_changes'])} |")
    lines.append("")

    if stats["has_report"]:
        if stats["failed"]:
            lines += ["## Failed sources", "", "| Source | Type | Error |", "| --- | --- | --- |"]
            for s in stats["failed"]:
                lines.append(f"| {s['name']} | {s['processor']} | {truncate(s['error'], 300)} |")
            lines.append("")

        if stats["attention"]:
            lines += ["## Sources to check", ""]
            lines += [f"- **{s['name']}** ({s['processor']}): {s['reason']}" for s in stats["attention"]]
            lines.append("")

        order = {"failed": 0, "empty": 1, "ok": 2}
        icons = {"failed": "❌", "empty": "🟡", "ok": "✅"}
        lines += [
            "## All sources",
            "",
            "| | Source | Type | Resources | Datasets | Change vs last run | Time |",
            "| --- | --- | --- | ---: | ---: | --- | ---: |",
        ]
        for s in sorted(stats["sources"], key=lambda s: (order.get(s["status"], 3), s["name"].lower())):
            lines.append(
                f"| {icons.get(s['status'], '')} | {s['name']} | {s['processor']} | {s['records']:,} | "
                f"{s['datasets']:,} | {change_text(s)} | {s['duration_seconds']:.0f}s |"
            )
        lines.append("")

        if stats["http_errors"]:
            lines += [
                f"<details><summary>Unreachable URLs ({len(stats['http_errors'])})</summary>",
                "",
                "| URL | Code | Reason |",
                "| --- | --- | --- |",
            ]
            for e in stats["http_errors"][:100]:
                lines.append(f"| {e['url']} | {e['error_code']} | {truncate(e['error_reason'], 120)} |")
            lines += ["", "</details>", ""]

    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def annotate(stats):
    if not stats["has_report"]:
        print("::error title=Pipeline failed::No run report was produced. Check the 'Build and run docker container' step.")
        return
    for s in stats["failed"]:
        print(f"::warning title=Source failed: {s['name']}::{truncate(s['error'], 300)}")
    for s in stats["attention"]:
        print(f"::notice title=Check source: {s['name']}::{s['reason']}")


# endregion


# region Slack
def bullet_list(items, empty_text=None):
    if not items:
        return empty_text
    shown = items[:MAX_LISTED]
    text = "\n".join(shown)
    if len(items) > MAX_LISTED:
        text += f"\n…and {len(items) - MAX_LISTED} more"
    return text


def build_slack_payload(stats, job_status, run_url, commit_url):
    emoji, text = headline(stats, job_status)
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": f"{emoji} {text}", "emoji": True}}]

    fields = []
    if stats["has_report"]:
        summary = stats["summary"]
        records_change = stats["records_change"]
        fields += [
            f"*Sources*\n{summary['succeeded']} of {summary['sources']} succeeded"
            + (f", {summary['failed']} failed" if summary["failed"] else "")
            + (f", {summary['empty']} empty" if summary["empty"] else ""),
            f"*Resources harvested*\n{summary['records']:,}"
            + (f" ({records_change:+,} vs last run)" if records_change is not None else ""),
        ]
    if stats["site_datasets"] is not None:
        fields.append(f"*Datasets on site*\n{stats['site_datasets']:,}")
    fields.append(f"*Site changes*\n{changes_text(stats['site_changes'])}")
    blocks.append({"type": "section", "fields": [{"type": "mrkdwn", "text": f} for f in fields]})

    if stats["has_report"]:
        failed = bullet_list(
            [f"• *{s['name']}* ({s['processor']}): {truncate(s['error'])}" for s in stats["failed"]]
        )
        if failed:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*Failed sources*\n{failed}"}})

        attention = bullet_list([f"• *{s['name']}* ({s['processor']}): {s['reason']}" for s in stats["attention"]])
        if attention:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*Sources to check*\n{attention}"}})

        http_errors = stats["summary"]["http_errors"]
        if http_errors:
            blocks.append(
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "mrkdwn",
                            "text": f"{http_errors:,} URL{'s' if http_errors != 1 else ''} could not be reached. "
                            "See the run summary for details.",
                        }
                    ],
                }
            )

    links = [f"<{run_url}|View run summary>"]
    links.append(f"<{commit_url}|View jkan commit>" if commit_url else "Not committed to jkan")
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": " · ".join(links)}]})

    return {
        "text": text,  # Fallback for notifications
        "username": "ODS bot",
        "icon_url": "https://opendata.scot/img/ods_logo.png",
        "blocks": blocks,
    }


def post_to_slack(payload, webhook):
    request = urllib.request.Request(
        webhook,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        print(f"Slack responded {response.status}")


# endregion


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)

    summary = sub.add_parser("summary")
    summary.add_argument("--report", required=True, help="Path to run_report.json")
    summary.add_argument("--jkan", required=True, help="Path to the jkan checkout")
    summary.add_argument("--pipeline-outcome", default="success", help="Outcome of the docker run step")
    summary.add_argument("--stats-out", required=True, help="Where to save stats for the slack step")

    slack = sub.add_parser("slack")
    slack.add_argument("--stats", required=True)
    slack.add_argument("--job-status", default="success")
    slack.add_argument("--run-url", required=True)
    slack.add_argument("--commit-url", default="")
    slack.add_argument("--dry-run", action="store_true", help="Print the payload instead of posting it")

    args = parser.parse_args()

    if args.mode == "summary":
        stats = build_stats(load_report(args.report), args.jkan, args.pipeline_outcome)
        with open(args.stats_out, "w", encoding="utf-8") as f:
            json.dump(stats, f)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            write_summary(stats, summary_path)
        annotate(stats)
        return

    try:
        with open(args.stats, "r", encoding="utf-8") as f:
            stats = json.load(f)
    except FileNotFoundError:
        # The summary step never ran, so all we know is the job status
        stats = {"has_report": False, "pipeline_outcome": "failure", "site_datasets": None, "site_changes": None}

    payload = build_slack_payload(stats, args.job_status, args.run_url, args.commit_url)
    if args.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    webhook = os.environ.get("SLACK_WEBHOOK")
    if not webhook:
        sys.exit("SLACK_WEBHOOK is not set")
    post_to_slack(payload, webhook)


if __name__ == "__main__":
    main()
