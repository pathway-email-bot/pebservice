"""
Usage and retention report for the Pathway Email Bot.

Reads attempts from Firestore (read-only) and prints totals only: no names,
addresses or email text. Run it after each cohort:

    python scripts/usage_report.py                      # everything
    python scripts/usage_report.py --since 2026-09-01   # one period
    python scripts/usage_report.py > report.md

Needs credentials that can read the `pathway` database, for example
`gcloud auth application-default login`.

Region is a guess from the UTC offset the student's mail client put on the
email. It is only present on attempts graded after 2026-12-30.
"""

import argparse
import collections
import statistics
from datetime import datetime, timezone

from google.cloud import firestore

PROJECT = "pathway-email-bot-6543"
DATABASE = "pathway"


def region_of(offset_minutes):
    """Rough region for a UTC offset in minutes. A region, not a country."""
    if offset_minutes is None:
        return "unknown"
    hours = offset_minutes / 60
    if hours == 0:
        return "UTC+0 (Ghana area, or zone not set)"
    if hours == 1:
        return "UTC+1 (West/Central Africa)"
    if hours == 2:
        return "UTC+2 (Southern/Central Africa)"
    if hours == 3:
        return "UTC+3 (East Africa)"
    if -6 <= hours <= -3:
        return "UTC-3 to -6 (Latin America)"
    if hours == 8:
        return "UTC+8 (Philippines)"
    if hours <= -7:
        return "UTC-7 or west (US Pacific, or zone not set)"
    return "other"


def load_attempts(since, until, exclude):
    """Return {student: [attempt dict, ...]} sorted by start time."""
    db = firestore.Client(project=PROJECT, database=DATABASE)
    students = collections.defaultdict(list)
    for snap in db.collection_group("attempts").stream():
        student = snap.reference.parent.parent.id
        if any(word in student for word in exclude):
            continue
        data = snap.to_dict() or {}
        started = data.get("startedAt")
        if not started:
            continue
        if (since and started < since) or (until and started >= until):
            continue
        students[student].append(data)
    for attempts in students.values():
        attempts.sort(key=lambda a: a["startedAt"])
    return students


def pct(part, whole):
    return f"{round(100 * part / whole)}%" if whole else "-"


def table(headers, rows):
    print("| " + " | ".join(headers) + " |")
    print("|" + "---|" * len(headers))
    for row in rows:
        print("| " + " | ".join(str(c) for c in row) + " |")
    print()


def report(students):
    total = len(students)
    attempts = [a for group in students.values() for a in group]
    graded = [a for a in attempts if a.get("status") == "graded"]
    if not attempts:
        print("No attempts in this period.")
        return

    first = min(a["startedAt"] for a in attempts)
    last = max(a["startedAt"] for a in attempts)
    print(f"# Pathway Email Bot usage, {first:%Y-%m-%d} to {last:%Y-%m-%d}\n")
    print(f"{total} students started {len(attempts)} scenarios; "
          f"{len(graded)} were graded ({pct(len(graded), len(attempts))}).\n")

    print("## Funnel\n")
    graded_counts = [sum(1 for a in g if a.get("status") == "graded") for g in students.values()]
    table(["Students who", "Count", "Share"],
          [("started a scenario", total, "100%")] +
          [(f"got {n} or more graded", sum(1 for c in graded_counts if c >= n),
            pct(sum(1 for c in graded_counts if c >= n), total)) for n in (1, 2, 3, 5, 10)])

    print("## Coming back\n")
    days = [len({a["startedAt"].date() for a in g}) for g in students.values()]
    weeks = [len({a["startedAt"].isocalendar()[:2] for a in g}) for g in students.values()]
    spans = [(g[-1]["startedAt"] - g[0]["startedAt"]).total_seconds() / 60
             for g in students.values() if len(g) > 1]
    table(["Measure", "Value"], [
        ("Active on one day only", f"{sum(1 for d in days if d == 1)} ({pct(sum(1 for d in days if d == 1), total)})"),
        ("Active on two or more days", sum(1 for d in days if d >= 2)),
        ("Active in two or more weeks", sum(1 for w in weeks if w >= 2)),
        ("Median minutes from first to last attempt (2+ attempts)",
         round(statistics.median(spans)) if spans else "-"),
    ])

    print("## By scenario\n")
    print("\"Went on\" = after a graded attempt on this scenario, the student started anything else.\n")
    per = collections.defaultdict(lambda: {"started": 0, "graded": 0, "went_on": 0, "scores": [], "first": 0})
    for group in students.values():
        per[group[0].get("scenarioId")]["first"] += 1
        for i, a in enumerate(group):
            row = per[a.get("scenarioId")]
            row["started"] += 1
            if a.get("status") == "graded":
                row["graded"] += 1
                if a.get("maxScore"):
                    row["scores"].append(100 * a.get("score", 0) / a["maxScore"])
                if i + 1 < len(group):
                    row["went_on"] += 1
    table(["Scenario", "Started", "Graded", "Went on", "Mean score", "Was first scenario"],
          [(name, r["started"], r["graded"], pct(r["went_on"], r["graded"]),
            round(statistics.mean(r["scores"])) if r["scores"] else "-", r["first"])
           for name, r in sorted(per.items(), key=lambda kv: -kv[1]["started"])])

    print("## By first score\n")
    bands = collections.OrderedDict((b, [0, 0]) for b in ("under 70%", "70-89%", "90-99%", "100%"))
    for group in students.values():
        graded_here = [a for a in group if a.get("status") == "graded" and a.get("maxScore")]
        if not graded_here:
            continue
        score = 100 * graded_here[0].get("score", 0) / graded_here[0]["maxScore"]
        band = "under 70%" if score < 70 else "70-89%" if score < 90 else "90-99%" if score < 100 else "100%"
        bands[band][0] += 1
        bands[band][1] += len(graded_here) >= 2
    table(["First score", "Students", "Got a second email graded"],
          [(b, n, pct(again, n)) for b, (n, again) in bands.items()])

    print("## By cohort (week of first use)\n")
    cohorts = collections.defaultdict(list)
    for group in students.values():
        year, week, _ = group[0]["startedAt"].isocalendar()
        cohorts[(year, week)].append(sum(1 for a in group if a.get("status") == "graded"))
    table(["Week", "Students", "2+ graded", "3+ graded"],
          [(f"{y}-W{w:02d}", len(c), pct(sum(1 for n in c if n >= 2), len(c)),
            pct(sum(1 for n in c if n >= 3), len(c)))
           for (y, w), c in sorted(cohorts.items()) if len(c) >= 5])

    print("## By region (from email UTC offset)\n")
    regions = collections.defaultdict(list)
    for group in students.values():
        offsets = [a["utcOffsetMinutes"] for a in group if a.get("utcOffsetMinutes") is not None]
        key = region_of(collections.Counter(offsets).most_common(1)[0][0] if offsets else None)
        regions[key].append(sum(1 for a in group if a.get("status") == "graded"))
    table(["Region", "Students", "2+ graded"],
          [(name, len(c), pct(sum(1 for n in c if n >= 2), len(c)))
           for name, c in sorted(regions.items(), key=lambda kv: -len(kv[1]))])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--since", help="First day to include, YYYY-MM-DD (UTC)")
    parser.add_argument("--until", help="First day to leave out, YYYY-MM-DD (UTC)")
    parser.add_argument("--exclude", action="append", default=None,
                        help="Skip students whose address contains this text (default: 'test'). Repeatable.")
    args = parser.parse_args()

    def day(text):
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc) if text else None

    report(load_attempts(day(args.since), day(args.until), args.exclude or ["test"]))


if __name__ == "__main__":
    main()
