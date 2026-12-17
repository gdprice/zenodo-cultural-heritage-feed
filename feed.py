#!/usr/bin/env python3
"""Publish public Zenodo search results as Atom; no email configuration is read."""

import argparse
import copy
from datetime import datetime, timedelta, timezone
from html import unescape
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

ROOT = Path(os.environ.get("ZENODO_FEED_DATA_DIR", Path(__file__).resolve().parent))
GH = shutil.which("gh") or "gh"
NS = "http://www.w3.org/2005/Atom"
ET.register_namespace("", NS)
TITLE = "Zenodo: AI in Libraries, Archives & Museums"
AI = '("artificial intelligence" OR "generative AI" OR "responsible AI")'
LAM = '(libraries OR archives OR museums OR GLAM OR "cultural heritage")'
RULES = {
    "AI4LAM / Fantastic Futures": '(AI4LAM OR "Fantastic Futures")',
    "AI and cultural heritage": f"{AI} AND {LAM}",
    "Responsible AI policy and practice": (
        '("responsible AI" OR "AI ethics" OR "AI governance") AND '
        f'{LAM} AND (principles OR guidelines OR "best practices" OR policy)'
    ),
}


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def save(path, data):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    temp.replace(path)


def get_json(url):
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != "zenodo.org":
        raise ValueError("Unexpected Zenodo pagination URL")
    for attempt in range(4):
        try:
            request = Request(url, headers={
                "User-Agent": "ZenodoCulturalHeritageFeed/1.0 (https://github.com/gdprice)",
                "Accept": "application/json",
            })
            with urlopen(request, timeout=60) as response:
                return json.load(response)
        except (HTTPError, URLError, TimeoutError) as error:
            if isinstance(error, HTTPError) and error.code not in (403, 429, 500, 502, 503, 504):
                raise
            if attempt == 3:
                raise
            time.sleep(5 * 2 ** attempt)


def fetch(query, since):
    params = {
        "q": f"({query}) AND updated:[{since} TO *]",
        "sort": "newest",
        "size": 25,
    }
    url = "https://zenodo.org/api/records?" + urlencode(params)
    for _ in range(100):
        data = get_json(url)
        yield from data["hits"]["hits"]
        url = data.get("links", {}).get("next")
        if not url:
            return
        time.sleep(1)
    raise RuntimeError("Search exceeded 100 pages; refusing to silently truncate")


def plain(value):
    return unescape(re.sub(r"<[^>]*>", "", value or ""))


def normalize(record):
    metadata = record["metadata"]
    return {
        "id": str(record["id"]),
        "title": plain(metadata["title"]),
        "description": plain(metadata.get("description", "")),
        "authors": [creator["name"] for creator in metadata.get("creators", [])],
        "doi": record.get("doi", metadata.get("doi", "")),
        "created": record["created"],
        "updated": record.get("updated", record.get("modified", record["created"])),
        "publication_date": metadata.get("publication_date", ""),
        "rules": [],
    }


def merge(records, record, label):
    item = normalize(record)
    previous = records.get(item["id"], {})
    item["rules"] = sorted(set(previous.get("rules", [])) | {label})
    records[item["id"]] = item


def render(records, updated, feed_url=None):
    def add(parent, tag, text=None, **attrs):
        node = ET.SubElement(parent, f"{{{NS}}}{tag}", attrs)
        node.text = text
        return node

    feed = ET.Element(f"{{{NS}}}feed")
    add(feed, "id", "urn:uuid:2b85ef65-781b-4ab8-a7d1-f3893c6f62d3")
    add(feed, "title", TITLE)
    add(feed, "updated", updated)
    add(feed, "subtitle", "Three searches for AI in libraries, archives, museums, and cultural heritage.")
    add(feed, "link", href="https://zenodo.org", rel="alternate")
    if feed_url:
        add(feed, "link", href=feed_url, rel="self", type="application/atom+xml")
    author = add(feed, "author")
    add(author, "name", "Zenodo research alerts (unofficial)")
    for item in sorted(records.values(), key=lambda r: r["created"], reverse=True):
        entry = add(feed, "entry")
        add(entry, "id", "https://zenodo.org/records/" + item["id"])
        add(entry, "title", item["title"])
        add(entry, "link", href="https://zenodo.org/records/" + item["id"], rel="alternate")
        add(entry, "published", item["created"])
        add(entry, "updated", item["updated"])
        for name in item["authors"]:
            add(add(entry, "author"), "name", name)
        for label in item["rules"]:
            add(entry, "category", term=label)
        text = (
            "Authors: " + "; ".join(item["authors"])
            + "\nPublished: " + item["publication_date"]
            + "\nDOI: " + item["doi"]
            + "\nMatched: " + "; ".join(item["rules"])
            + "\n\n" + item["description"]
        )
        add(entry, "content", text, type="text")
    ET.indent(feed)
    return ET.tostring(feed, encoding="utf-8", xml_declaration=True)


def gh(*args):
    # Editing the same file is idempotent; creating a Gist is not.
    attempts = 1 if args[:2] == ("gist", "create") else 4
    for attempt in range(attempts):
        try:
            return subprocess.check_output(
                [GH, *args], text=True, timeout=120
            ).strip()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == attempts - 1:
                raise
            print(f"GitHub request failed; retry {attempt + 1}/{attempts - 1}", flush=True)
            time.sleep(5 * 2 ** attempt)


def verify_public(url, expected):
    """Require the public raw URL to contain exactly the XML we published."""
    for attempt in range(6):
        try:
            request = Request(
                url + "?verify=" + str(time.time_ns()),
                headers={"User-Agent": "ZenodoCulturalHeritageFeed/1.0"},
            )
            with urlopen(request, timeout=60) as response:
                actual = response.read()
            ET.fromstring(actual)
            if actual != expected:
                raise ValueError("Public feed has not caught up with the uploaded version")
            return
        except (HTTPError, URLError, TimeoutError, ValueError, ET.ParseError):
            if attempt == 5:
                raise
            time.sleep(5 * (attempt + 1))


def run(publish=False):
    state_path = ROOT / "state.json"
    settings_path = ROOT / "publication.json"
    output = ROOT / "feed.atom"
    old = load(state_path, {"records": {}})
    records = copy.deepcopy(old["records"])
    checked = now()
    # Recheck a week of updates; the first run includes a month of recent deposits.
    since = (
        datetime.fromisoformat(old["last_checked"].replace("Z", "+00:00")) - timedelta(days=7)
        if old.get("last_checked") else datetime.now(timezone.utc) - timedelta(days=30)
    ).date().isoformat()
    for label, query in RULES.items():
        matches = list(fetch(query, since))
        for record in matches:
            merge(records, record, label)
        print(f"{label}: {len(matches)} results", flush=True)
    records = dict(sorted(
        records.items(), key=lambda pair: pair[1]["created"], reverse=True
    )[:500])
    if not records:
        raise RuntimeError("No results; refusing to publish an empty initial feed")
    # Bump the revision once so existing subscribers receive the subtitle fix.
    changed = records != old["records"] or old.get("format_revision") != 2
    updated = checked if changed else old.get("feed_updated", checked)
    settings = load(settings_path, {})
    xml = render(records, updated, settings.get("feed_url"))
    temp = output.with_suffix(".tmp")
    temp.write_bytes(xml)
    temp.replace(output)
    if publish:
        if not settings:
            gist_url = gh(
                "gist", "create", "--public", "--desc", TITLE, str(output)
            )
            gist_id = gist_url.rstrip("/").split("/")[-1]
            details = json.loads(gh("api", f"gists/{gist_id}"))
            # Omit revision hash so the subscription always follows the latest XML.
            raw = details["files"]["feed.atom"]["raw_url"]
            parts = raw.split("/raw/")
            feed_url = parts[0] + "/raw/feed.atom"
            settings = {"gist_id": gist_id, "gist_url": gist_url, "feed_url": feed_url}
            save(settings_path, settings)
            output.write_bytes(render(records, updated, feed_url))
            changed = True
        if changed or not old.get("published"):
            gh("gist", "edit", settings["gist_id"], "--filename", "feed.atom", str(output))
        verify_public(settings["feed_url"], output.read_bytes())
        print("Feed URL: " + settings["feed_url"], flush=True)
    save(state_path, {
        "records": records,
        "last_checked": checked,
        "feed_updated": updated,
        "published": bool(publish or (not changed and old.get("published"))),
        "format_revision": 2,
    })
    save(ROOT / "status.json", {
        "last_successful_check": checked,
        "feed_content_updated": updated,
        "public_feed_verified": bool(publish),
        "entry_count": len(records),
    })
    print(f"OK: {len(records)} unique entries; changed={changed}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true", help="Create/update the public Gist")
    args = parser.parse_args()
    run(args.publish)
