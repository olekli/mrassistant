"""Import standalone iCloud VEVENTs through the existing read-only CalDAV commands."""

import datetime as dt
import json
import re
import subprocess
from zoneinfo import ZoneInfo

from mailbox_source import line


def text(value):
    return line(
        re.sub(r"\\([nN,;\\])", lambda m: " " if m[1] in "nN" else m[1], value), 480
    )


def local(value, args, zone):
    single_day = args.get("VALUE") == "DATE" or len(value) == 8
    if single_day:
        return dt.datetime.strptime(value, "%Y%m%d"), True
    name = args.get("TZID", zone.key).strip('"')
    offset = re.fullmatch(r"(?:GMT|UTC)([+-])(\d{1,2})(?::?([0-5]\d))?", name)
    if value.endswith("Z"):
        origin = dt.timezone.utc
    elif offset:
        delta = dt.timedelta(hours=int(offset[2]), minutes=int(offset[3] or 0))
        origin = dt.timezone(delta if offset[1] == "+" else -delta)
    else:
        origin = ZoneInfo(name)
    wall = value.rstrip("Z")
    fmt = "%Y%m%dT%H%M" if len(wall) == 13 else "%Y%m%dT%H%M%S"
    start = dt.datetime.strptime(wall, fmt).replace(tzinfo=origin)
    return start.astimezone(zone).replace(tzinfo=None), False


def duration(raw):
    match = re.fullmatch(
        r"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", raw
    )
    if not match:
        raise ValueError("Invalid calendar duration")
    weeks, days, hours, minutes, seconds = map(int, match.groups("0"))
    return dt.timedelta(
        weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds
    )


def appointment(fields, resource, zone):
    if any(k in fields for k in ("RRULE", "RDATE", "EXDATE", "RECURRENCE-ID")):
        return None

    def get(key, default=""):
        return fields.get(key, (default, {}))[0]

    if get("STATUS") == "CANCELLED":
        return None
    start, all_day = local(*fields["DTSTART"], zone)
    if "DTEND" in fields:
        end = local(*fields["DTEND"], zone)[0]
    elif "DURATION" in fields:
        end = start + duration(get("DURATION"))
    else:
        end = start + (dt.timedelta(days=1) if all_day else dt.timedelta(minutes=1))
    if end <= start:
        end = start + dt.timedelta(minutes=1)
    if end.second:
        end += dt.timedelta(minutes=1)
    return {
        "id": resource,
        "title": text(get("SUMMARY")) or "(Untitled appointment)",
        "start": start.isoformat(timespec="minutes"),
        "end": end.isoformat(timespec="minutes"),
        "location": text(get("LOCATION")),
        "all_day": all_day,
        "free": get("TRANSP") == "TRANSPARENT",
    }


def events(resources, zone, today):
    first, last = today - dt.timedelta(days=90), today + dt.timedelta(days=366)
    for resource in resources:
        fields = None
        nested = 0
        index = 0
        for row in re.sub(r"\r?\n[ \t]", "", resource["ical"]).splitlines():
            if row == "BEGIN:VEVENT":
                nested = 0
                fields = {}
                continue
            if fields is None:
                continue
            if row == "END:VEVENT":
                value = appointment(fields, f"{resource['id']}/{index}", zone)
                if (
                    value
                    and first.isoformat() <= value["end"][:10]
                    and value["start"][:10] <= last.isoformat()
                ):
                    yield value
                index += 1
                fields = None
                continue
            if row.startswith("BEGIN:"):
                nested += 1
            if row.startswith("END:"):
                nested -= 1
            if not nested and ":" in row:
                # A quoted TZID may itself contain a colon.
                marker = re.match(r'((?:[^":]|"[^"]*")*):(.*)', row)
                if marker is None:
                    continue
                label, data = marker.groups()
                name, *params = label.split(";")
                fields[name.upper()] = (
                    data,
                    {
                        p.partition("=")[0].upper(): p.partition("=")[2]
                        for p in params
                        if "=" in p
                    },
                )


def snapshot(root, binary, policies, call, timezone="Europe/Berlin"):
    zone = ZoneInfo(timezone)
    count = failures = 0
    for policy in policies:
        context = policy["name"]
        if policy.get("calendar_source"):
            continue
        cwd = root / "contexts" / context
        if not (cwd / "icloud.json").is_file():
            continue

        def calendar(*args, cwd=cwd):
            return json.loads(
                subprocess.check_output(
                    [binary, "--data-dir", root, "calendar", *args],
                    cwd=cwd,
                    timeout=100,
                    stderr=subprocess.DEVNULL,
                )
            )

        try:
            names = calendar("names")
        except (ValueError, OSError, subprocess.SubprocessError):
            failures += 1
            continue
        for name in names:
            try:
                resources = calendar("--calendar", name, "list")
                rows = list(events(resources, zone, dt.datetime.now(zone).date()))
                count += call("calendar", context=context, name=name, events=rows)
            except (
                ValueError,
                OSError,
                KeyError,
                TypeError,
                OverflowError,
                subprocess.SubprocessError,
            ):
                failures += 1
                call("calendar", context=context, name=name, events=None)
    if failures:
        raise ValueError("One or more calendars were unavailable")
    return count
