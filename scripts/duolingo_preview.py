"""Read-only rehearsal of Duolingo daily XP and Notion access."""
import logging
import math
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
USER_ORIGIN = "https://www.duolingo.com"
XP_ORIGIN = "https://android-api.duolingo.com"
SCHEMA = {"标题": "title", "日期": "date", "经验": "number", "学习时长": "number", "单元": "number"}
TIMEOUT = (8, 20)


class PreviewError(Exception):
    """Only raise with a constant, nonsensitive diagnostic."""


def page_id(value):
    match = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{32}", value)
    if not match:
        raise PreviewError("Invalid Notion page configuration.")
    return str(UUID(match.group()))


def daily_database(client, root):
    stack, seen, matches = [root], set(), set()
    while stack:
        block = stack.pop()
        if block in seen:
            continue
        seen.add(block)
        if len(seen) > 100:
            raise PreviewError("Notion page exploration exceeded the preview limit.")
        cursor, cursors = None, set()
        while True:
            kwargs = {"block_id": block, "page_size": 100}
            if cursor:
                kwargs["start_cursor"] = cursor
            batch = client.blocks.children.list(**kwargs)
            for child in batch["results"]:
                kind = child["type"]
                if kind == "child_database" and child["child_database"]["title"] == "日":
                    matches.add(child["id"])
                elif kind in {"column_list", "column", "toggle", "synced_block"} and child.get("has_children"):
                    stack.append(child["id"])
            if not batch.get("has_more"):
                break
            cursor = batch.get("next_cursor")
            if not cursor or cursor in cursors or len(cursors) >= 100:
                raise PreviewError("Unexpected Notion pagination; stopped.")
            cursors.add(cursor)
    if len(matches) != 1:
        raise PreviewError("The configured Notion page does not contain exactly one daily database.")
    database = matches.pop()
    meta = client.databases.retrieve(database_id=database)
    if meta.get("id") != database or any(meta["properties"].get(k, {}).get("type") != t for k, t in SCHEMA.items()):
        raise PreviewError("The configured Notion daily database schema did not match.")
    return database


def preview_window(client, database, today):
    rows = client.databases.query(
        database_id=database, page_size=1,
        filter={"property": "日期", "date": {"is_not_empty": True}},
        sorts=[{"property": "日期", "direction": "descending"}],
    )["results"]
    if not rows:
        return today - timedelta(days=7), today
    value = rows[0]["properties"]["日期"]["date"]["start"]
    latest = date.fromisoformat(value[:10])
    if latest > today or latest < today - timedelta(days=180):
        raise PreviewError("Notion dates fall outside the bounded preview window.")
    return latest, today


def safe_get(session, origin, path, params=None):
    # Redirects are never followed, so the saved bearer credential stays on its intended hosts.
    response = session.get(origin + path, params=params, timeout=TIMEOUT, allow_redirects=False)
    if response.status_code in (401, 403):
        raise PreviewError("Duolingo refused access (HTTP 401/403); stopped without retry.")
    if response.status_code == 429:
        raise PreviewError("Duolingo rate-limited the preview (HTTP 429); stopped without retry.")
    if not 200 <= response.status_code < 300:
        raise PreviewError("Duolingo returned an unsuccessful response; stopped.")
    try:
        obj = response.json()
    except ValueError:
        raise PreviewError("Duolingo returned unexpected non-JSON content; stopped.") from None
    if not isinstance(obj, dict):
        raise PreviewError("Duolingo returned an unexpected payload; stopped.")
    return obj


def validate_summaries(obj, start, end):
    summaries = obj.get("summaries")
    if not isinstance(summaries, list):
        raise PreviewError("Duolingo returned an unexpected daily summary schema.")
    dates = set()
    for summary in summaries:
        if not isinstance(summary, dict):
            raise PreviewError("Duolingo returned an invalid daily summary.")
        timestamp = summary.get("date")
        if type(timestamp) is not int or timestamp < 0:
            raise PreviewError("Duolingo returned an invalid summary date.")
        day = datetime.fromtimestamp(timestamp, timezone.utc).astimezone(TZ).date()
        if day < start or day > end or day in dates:
            raise PreviewError("Duolingo returned duplicate or out-of-window dates.")
        dates.add(day)
        for field in ("gainedXp", "totalSessionTime", "numSessions"):
            item = summary.get(field)
            if type(item) not in (int, float) or not math.isfinite(item) or item < 0:
                raise PreviewError("Duolingo returned an invalid daily metric.")


def check(notion, session, root_page, username, today):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", username) or username in {".", ".."}:
        raise PreviewError("Invalid Duolingo username configuration.")
    database = daily_database(notion, page_id(root_page))
    since, until = preview_window(notion, database, today)
    user = safe_get(session, USER_ORIGIN, "/users/" + username)
    duo_id = user.get("id")
    if type(duo_id) is not int or duo_id <= 0:
        raise PreviewError("Duolingo did not return a valid profile.")
    while since <= until:
        end = min(since + timedelta(days=29), until)
        obj = safe_get(session, XP_ORIGIN, f"/2017-06-30/users/{duo_id}/xp_summaries", {
            "startDate": since.isoformat(), "endDate": end.isoformat(), "timezone": "Asia/Shanghai",
        })
        validate_summaries(obj, since, end)
        since = end + timedelta(days=1)


def main():
    # The GitHub runner injects the existing secrets; never read or emit secret values elsewhere.
    if not all(os.environ.get(k, "").strip() for k in ("NOTION_TOKEN", "NOTION_PAGE", "JWT", "USER_NAME")):
        print("Missing Duolingo or Notion workflow configuration.", file=sys.stderr)
        return 1
    try:
        import requests
        from notion_client import Client
        from notion_client.errors import APIResponseError
        try:
            with Client(auth=os.environ["NOTION_TOKEN"], log_level=logging.CRITICAL, timeout_ms=20000) as notion:
                with requests.Session() as session:
                    session.headers.update({"Authorization": "Bearer " + os.environ["JWT"].strip()})
                    check(notion, session, os.environ["NOTION_PAGE"], os.environ["USER_NAME"].strip(),
                          datetime.now(TZ).date())
        except APIResponseError as exc:
            status = getattr(exc, "status", None)
            if status in (401, 403, 404, 429):
                raise PreviewError(f"Notion rejected read access (HTTP {status}); stopped without retry.") from None
            raise PreviewError("Notion returned an unsuccessful response; stopped.") from None
        except requests.RequestException:
            raise PreviewError("Duolingo network request failed; stopped without retry.") from None
    except PreviewError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        # No exceptions/URLs, response bodies, dates, values, or record counts in public logs.
        print("Daily stats preview could not complete; no writes were attempted.", file=sys.stderr)
        return 1
    print("Daily stats preview passed. No Notion writes, heatmaps or publications.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
