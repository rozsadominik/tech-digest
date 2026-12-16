#!/usr/bin/env python3
"""Free daily tech news digest: RSS + Hacker News, dedup, rank, short descriptions, deliver.
No paid APIs, no LLM. Requires: pip install feedparser
"""
import html
import json
import os
import re
import smtplib
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from difflib import SequenceMatcher
from email.mime.text import MIMEText
from html.parser import HTMLParser
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import feedparser

# ---- Sources (feeds change over time; broken ones are skipped and logged) ----
FEEDS = {
    "Ars Technica": "https://feeds.arstechnica.com/arstechnica/index",
    "The Verge": "https://www.theverge.com/rss/index.xml",
    "TechCrunch": "https://techcrunch.com/feed/",
    "The Register": "https://www.theregister.com/headlines.atom",
    "InfoQ": "https://feed.infoq.com/",
    "GitHub Blog": "https://github.blog/feed/",
    "Lobsters": "https://lobste.rs/rss",
    "Dev.to": "https://dev.to/feed",
    "BleepingComputer": "https://www.bleepingcomputer.com/feed/",
    "The Hacker News (security)": "https://feeds.feedburner.com/TheHackersNews",
    "Heise (DE)": "https://www.heise.de/rss/heise-atom.xml",
    "ITmedia (JP)": "https://rss.itmedia.co.jp/rss/2.0/itmedia_all.xml",
}

# Words that boost a story's score. Edit to match your interests.
KEYWORDS = [
    "ai", "llm", "rust", "python", "javascript", "typescript", "linux",
    "open source", "security", "vulnerability", "breach", "cloud", "kubernetes",
    "database", "release", "launch", "api", "chip", "gpu", "outage",
]

HOURS_BACK = 30          # how far back to look
TOP_N = 25               # stories in the digest
HN_MAX = 10              # max stories that come only from Hacker News (keeps RSS sources visible)
SIMILARITY = 0.6         # title similarity to count as the same story
HN_TOP = 60              # how many HN front-page stories to check
DESC_LEN = 220           # max characters of description


def fetch_json(url):
    req = Request(url, headers={"User-Agent": "tech-digest/1.0"})
    with urlopen(req, timeout=15) as r:
        return json.load(r)


def norm(title):
    return re.sub(r"[^a-z0-9 ]+", "", title.lower()).strip()


def clean(text, limit=DESC_LEN):
    """Strip HTML, collapse whitespace, cut to a sensible length."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"The post .* appeared first on .*$", "", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text


def usable(desc, title):
    """A description is useful if it's long enough and not just the title again."""
    return len(desc) >= 40 and SequenceMatcher(None, norm(desc), norm(title)).ratio() < 0.8


class MetaParser(HTMLParser):
    """Finds a page's og:description / meta description."""

    def __init__(self):
        super().__init__()
        self.og = None
        self.desc = None

    def handle_starttag(self, tag, attrs):
        if tag != "meta":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        key = (a.get("property") or a.get("name") or "").lower()
        if key == "og:description" and not self.og:
            self.og = a.get("content")
        elif key == "description" and not self.desc:
            self.desc = a.get("content")


def fetch_desc(url):
    try:
        req = Request(url, headers={"User-Agent": "Mozilla/5.0 (tech-digest/1.0)"})
        with urlopen(req, timeout=8) as r:
            if "html" not in r.headers.get("Content-Type", ""):
                return ""
            charset = r.headers.get_content_charset() or "utf-8"
            raw = r.read(200_000).decode(charset, errors="ignore")
        p = MetaParser()
        p.feed(raw)
        return clean(p.og or p.desc)
    except Exception:
        return ""


def collect():
    cutoff = time.time() - HOURS_BACK * 3600
    items = []

    for name, url in FEEDS.items():
        try:
            feed = feedparser.parse(url, agent="tech-digest/1.0")
            if feed.bozo and not feed.entries:
                raise RuntimeError("feed unreadable")
            for e in feed.entries:
                ts = e.get("published_parsed") or e.get("updated_parsed")
                if ts and time.mktime(ts) < cutoff:
                    continue
                title = (e.get("title") or "").strip()
                link = e.get("link")
                if title and link:
                    desc = clean(e.get("summary") or e.get("description") or "")
                    items.append({"title": title, "link": link, "desc": desc,
                                  "sources": {name}, "hn": 0})
        except Exception as ex:
            print(f"[warn] {name}: {ex}")

    try:
        ids = fetch_json("https://hacker-news.firebaseio.com/v0/topstories.json")
        for i in ids[:HN_TOP]:
            s = fetch_json(f"https://hacker-news.firebaseio.com/v0/item/{i}.json")
            if s and s.get("title") and s.get("time", 0) >= cutoff:
                link = s.get("url") or f"https://news.ycombinator.com/item?id={i}"
                items.append({"title": s["title"], "link": link,
                              "desc": clean(s.get("text") or ""),  # Ask HN posts have text
                              "sources": {"Hacker News"}, "hn": s.get("score", 0)})
    except Exception as ex:
        print(f"[warn] Hacker News: {ex}")

    return items


def cluster(items):
    """Merge items whose titles or links match into one story."""
    stories = []
    for it in items:
        n = norm(it["title"])
        for s in stories:
            if s["link"] == it["link"] or SequenceMatcher(None, s["_n"], n).ratio() >= SIMILARITY:
                s["sources"] |= it["sources"]
                s["hn"] = max(s["hn"], it["hn"])
                if not usable(s["desc"], s["title"]) and usable(it["desc"], it["title"]):
                    s["desc"] = it["desc"]
                break
        else:
            it["_n"] = n
            stories.append(it)
    return stories


def score(s):
    text = " " + norm(s["title"]) + " "
    kw = sum(1 for k in KEYWORDS if f" {k} " in text)
    return s["hn"] / 20 + 2 * (len(s["sources"]) - 1) + 1.5 * kw


def select(stories):
    """Top stories, with a cap on Hacker News-only ones so RSS sources show up too."""
    ranked = sorted(stories, key=score, reverse=True)
    hn_only = [s for s in ranked if s["sources"] == {"Hacker News"}]
    others = [s for s in ranked if s["sources"] != {"Hacker News"}]
    top = hn_only[:HN_MAX] + others[:TOP_N - HN_MAX]
    if len(top) < TOP_N:
        top += hn_only[HN_MAX:HN_MAX + TOP_N - len(top)]
    return sorted(top, key=score, reverse=True)[:TOP_N]


def enrich(top):
    """Fetch page descriptions (in parallel) for stories that don't have one yet."""
    need = [s for s in top if not usable(s["desc"], s["title"])]
    with ThreadPoolExecutor(8) as ex:
        for s, d in zip(need, ex.map(lambda s: fetch_desc(s["link"]), need)):
            s["desc"] = d


def build(top):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    blocks = [f"Tech digest {today}"]
    for i, s in enumerate(top, 1):
        src = ", ".join(sorted(s["sources"]))
        lines = [f"{i}. {s['title']}"]
        if usable(s["desc"], s["title"]):
            lines.append(f"   {s['desc']}")
        lines += [f"   {s['link']}", f"   [{src}]"]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def chunks(text, size=4000):
    """Split text at blank lines into pieces under Telegram's message limit."""
    out, cur = [], ""
    for block in text.split("\n\n"):
        if cur and len(cur) + len(block) + 2 > size:
            out.append(cur)
            cur = block
        else:
            cur = f"{cur}\n\n{block}" if cur else block
    if cur:
        out.append(cur)
    return out


def send_telegram(text):
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return
    for part in chunks(text):
        data = urlencode({"chat_id": chat, "text": part,
                          "disable_web_page_preview": "true"}).encode()
        urlopen(Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data), timeout=15)


def send_email(text):
    user, pw, to = os.getenv("SMTP_USER"), os.getenv("SMTP_PASS"), os.getenv("MAIL_TO")
    if not (user and pw and to):
        return
    msg = MIMEText(text, "plain", "utf-8")
    msg["Subject"] = text.splitlines()[0]
    msg["From"], msg["To"] = user, to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as srv:  # use a Gmail app password
        srv.login(user, pw)
        srv.send_message(msg)


if __name__ == "__main__":
    top = select(cluster(collect()))
    enrich(top)
    digest = build(top)
    print(digest)
    with open("digest.txt", "w", encoding="utf-8") as f:
        f.write(digest)
    for sender in (send_telegram, send_email):
        try:
            sender(digest)
        except Exception as ex:
            print(f"[warn] {sender.__name__}: {ex}")
