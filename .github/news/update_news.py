#!/usr/bin/env python3
"""Keep the launcher's news.json current: the newest uploads on the reBalance
of Souls YouTube channel, and the newest patch notes on eclipseworks.org.

Made to run in the website repo (reBalance-Of-Souls/reBalanceOfSouls.github.io,
whose news.json every launcher reads at each start, and whose index.html IS
eclipseworks.org) from the workflow beside this file, update-news.yml; and by
hand:

    python3 update_news.py news.json --site-file index.html
    python3 update_news.py news.json --out new.json        a dry run

Standard library only, so the workflow installs nothing. The owner asked for
it on 15 December ("Can we make the news panel auto update for Youtube uploads
on the Rebalance of Souls channel as well as changelog updates from
eclipseworks.com?"; eclipseworks.com is a parked domain, the site is .org).

What it does to news.json (schema 1, src/launcher/news.h):
  - It manages only its own items, the ones with "source" ("youtube:<id>",
    "eclipseworks:<version>"; launchers ignore keys they do not know). It never
    removes or rewrites a hand-written item, and it adds no item for a video
    a hand-written item already links to.
  - One exception, taken once: the hand-written patch notes item (kind
    "changelog", linking to the site's front page) becomes the job's, title and
    picture kept, and is replaced only when a NEWER "Patch V..." heading
    appears. A lower or missing one changes nothing.
  - Order: "pinned": true items, then the patch notes, then the newest uploads
    (8 by default, newest first; long-form only, no Shorts or lives), then the
    other hand-written items. The job never adds past 16 items with the
    hand-written ones, all a launcher shows.
  - A job item's title or picture edited by hand is kept. A job video whose
    title is set to "" is hidden by launchers and left so by the job.
  - A source that cannot be read leaves its items as they are, except that
    the job's videos give way to the owner's items; when nothing can be read,
    nothing is written. The file is written only when something changed.

YouTube, the first that answers, all three the channel's long-form uploads:
  1. the YouTube Data API, only when YOUTUBE_API_KEY is set (a repository
     secret the owner adds). The key is never printed.
  2. the uploads feed (RSS).
  3. the channel's Videos page, checked to be this channel's.
"""

import argparse
import html
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

CHANNEL_ID = "UCziMd-ZdBmHjYiqf7hrE83g"          # youtube.com/@reBalanceofSouls
SITE = "https://eclipseworks.org/"
SITE_HOSTS = ("eclipseworks.org", "www.eclipseworks.org")
YT_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
            "youtu.be", "www.youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com")
VIDEOS = 8
MAX_ITEMS = 16         # news.h NEWS_MAX_ITEMS: a launcher shows no more
TITLE_UNITS = 200      # UTF-16 units; a launcher holds 255 and skips a longer title
URL_MAX = 500          # bytes; a launcher holds 511
TIMEOUT = 25
API = "https://www.googleapis.com/youtube/v3/playlistItems"

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

VID = re.compile(r"[0-9A-Za-z_-]{11}\Z")


class SourceError(Exception):
    """A source answered with nothing usable. Its text never holds a URL."""


# ---- fetching -----------------------------------------------------------

def http_get(url, headers=None, timeout=TIMEOUT):
    """(status, body). Anything else raises SourceError naming only the kind
    of failure: an API URL carries the key."""
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        except Exception:
            return e.code, b""
    except Exception as e:                    # URLError, timeouts, http.client's
        raise SourceError(type(e).__name__) from None


# ---- YouTube --------------------------------------------------------------

def utf16_units(s):
    return len(s.encode("utf-16-le")) // 2


def clean_title(t):
    """Whitespace folded and the length cut to what a launcher holds. Titles
    arrive as plain text (JSON, or XML already decoded): nothing unescaped."""
    t = re.sub(r"\s+", " ", t if isinstance(t, str) else "").strip()
    if utf16_units(t) > TITLE_UNITS:
        out, n = [], 0
        for ch in t:
            n += 2 if ord(ch) > 0xFFFF else 1
            if n > TITLE_UNITS - 1:
                break
            out.append(ch)
        t = "".join(out).rstrip() + "…"
    return t


def videos_from_api(get, channel_id, n, key):
    """The long-form uploads playlist, UULF + the channel id's tail."""
    q = urllib.parse.urlencode({
        "part": "snippet,status", "maxResults": min(50, max(10, n * 2)),
        "playlistId": "UULF" + channel_id[2:], "key": key})
    status, body = get(API + "?" + q, {"User-Agent": BROWSER_UA})
    if status != 200:
        raise SourceError("HTTP %d" % status)
    data = json.loads(body.decode("utf-8"))
    out = []
    for it in data.get("items") or []:
        if not isinstance(it, dict):
            continue
        sn = it.get("snippet") if isinstance(it.get("snippet"), dict) else {}
        st = it.get("status") if isinstance(it.get("status"), dict) else {}
        if st.get("privacyStatus", "public") != "public":
            continue
        if sn.get("channelId", channel_id) != channel_id:
            continue
        rid = sn.get("resourceId") if isinstance(sn.get("resourceId"), dict) else {}
        vid = rid.get("videoId")
        title = clean_title(sn.get("title"))
        if isinstance(vid, str) and VID.match(vid) and title and \
                title not in ("Private video", "Deleted video"):
            out.append((vid, title))
    return out


ATOM = {"a": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015"}


def videos_from_feed(get, channel_id):
    """The long-form uploads playlist's feed (the channel's own feed also
    carries Shorts and lives, which the other two routes do not list)."""
    status, body = get("https://www.youtube.com/feeds/videos.xml?playlist_id=UULF" +
                       channel_id[2:], {"User-Agent": BROWSER_UA})
    if status != 200:
        raise SourceError("HTTP %d" % status)
    root = ET.fromstring(body)
    if root.findtext("yt:channelId", "", ATOM) != channel_id:
        raise SourceError("not this channel's feed")
    out = []
    for e in root.findall("a:entry", ATOM):
        vid = e.findtext("yt:videoId", "", ATOM)
        link = e.find("a:link", ATOM)
        href = link.get("href", "") if link is not None else ""
        title = clean_title(e.findtext("a:title", "", ATOM))
        if e.findtext("yt:channelId", channel_id, ATOM) != channel_id or "/shorts/" in href:
            continue
        if VID.match(vid) and title:
            out.append((vid, title))
    return out


def _text(t):
    if not isinstance(t, dict):
        return ""
    for k in ("content", "simpleText"):
        if isinstance(t.get(k), str):
            return t[k]
    runs = t.get("runs")
    return "".join(r.get("text", "") for r in runs if isinstance(r, dict)) \
        if isinstance(runs, list) else ""


def videos_from_page(get, channel_id):
    """The Videos tab of the channel, by its id (a handle can change hands),
    checked to be that channel's; only the tab's own grid is read."""
    status, body = get("https://www.youtube.com/channel/%s/videos" % channel_id, {
        "User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9",
        "Cookie": "SOCS=CAI; CONSENT=YES+1"})
    if status != 200:
        raise SourceError("HTTP %d" % status)
    text = body.decode("utf-8", "replace")
    m = re.search(r"var ytInitialData\s*=\s*(\{.*?\});\s*</script>", text, re.S)
    if not m:
        raise SourceError("no video list in the page")
    data = json.loads(m.group(1))
    meta = (data.get("metadata") or {}).get("channelMetadataRenderer") or {}
    if meta.get("externalId") != channel_id:
        raise SourceError("not this channel's page")
    grid = None
    for tab in ((data.get("contents") or {}).get("twoColumnBrowseResultsRenderer") or {}).get("tabs") or []:
        tr = tab.get("tabRenderer") if isinstance(tab, dict) else None
        if isinstance(tr, dict) and tr.get("selected") is True:
            grid = ((tr.get("content") or {}).get("richGridRenderer") or {}).get("contents")
            break
    if not isinstance(grid, list):
        raise SourceError("no uploads grid in the page")
    out, seen = [], set()
    for cell in grid:
        c = ((cell or {}).get("richItemRenderer") or {}).get("content") if isinstance(cell, dict) else None
        if not isinstance(c, dict):
            continue
        if isinstance(c.get("lockupViewModel"), dict):
            lv = c["lockupViewModel"]
            if lv.get("contentType") != "LOCKUP_CONTENT_TYPE_VIDEO":
                continue
            md = (lv.get("metadata") or {}).get("lockupMetadataViewModel") or {}
            vid, title = lv.get("contentId"), _text(md.get("title"))
        elif isinstance(c.get("videoRenderer"), dict):
            vr = c["videoRenderer"]
            vid, title = vr.get("videoId"), _text(vr.get("title"))
        else:
            continue                          # Shorts, playlists, the "more" cell
        title = clean_title(title)
        if isinstance(vid, str) and VID.match(vid) and title and vid not in seen:
            seen.add(vid)
            out.append((vid, title))
    return out


def newest_videos(get, channel_id, n, key, log):
    """[(id, title)] newest first, or None when no source answered."""
    ways = []
    if key:
        ways.append(("the YouTube API", lambda: videos_from_api(get, channel_id, n, key)))
    ways.append(("the uploads feed", lambda: videos_from_feed(get, channel_id)))
    ways.append(("the channel's Videos page", lambda: videos_from_page(get, channel_id)))
    for name, fn in ways:
        try:
            v = fn()
        except SourceError as e:
            log.warn("YouTube: %s did not answer (%s)" % (name, e))
            continue
        except Exception as e:                # an answer of an unexpected shape
            log.warn("YouTube: %s did not answer (%s)" % (name, type(e).__name__))
            continue
        if not v:
            log.warn("YouTube: %s listed no videos" % name)
            continue
        log.info("YouTube: %d upload(s) from %s" % (len(v), name))
        return v[:n]
    return None


# ---- the patch notes ------------------------------------------------------

# A version is read only where it is marked as one, "V2.1" or "Version 2.1": a
# bare number ("Patch 16.12", "Changelog 16.12.2026") may be a date, and versions
# only go up, so a date taken for one would stick. A trailing full stop is the
# sentence's.
_V = r"(\d+(?:\.\d+){0,3})(?!\w|\.\d)"
# In a heading: "Patch V2.1", "Patch Version 2.1", "Patch Notes V2.1",
# "V2.1 Patch Notes", "Version 2.1 Patch Notes".
HEADING_VERSION = re.compile(
    r"\bPatch(?:\s+Notes)?\s+(?:V\s?|Version\s+)" + _V +
    r"|(?<![\w.])(?:V\s?|Version\s+)" + _V + r"\s+Patch\b", re.I)
# A heading that says anywhere in it that the patch is not out yet is not
# read at all: "Patch V3.0 (Coming Soon!)", "Patch V3.0 Open Beta", "Preview of
# Patch V3.0". Versions only go up, so a teaser read as a release would stick;
# a release skipped for a word like these ("Patch V2.1 - Beta characters now
# playable") is the safer mistake, and the push run says so (--page-before).
_SEP = r"[\s\-\u2010-\u2015]"            # a space, a hyphen or a dash between the words
NOT_OUT = re.compile(r"\b(?:coming" + _SEP + r"+soon|soon|upcoming|previews?|betas?|planned|drafts?|wips?|tbas?|"
                     r"early" + _SEP + r"+access|pre" + _SEP + r"?releases?|roadmaps?|teasers?|"
                     r"sneak" + _SEP + r"+peeks?)\b", re.I)
# In a hand-written title: the version it names, "V2.0" / "Version 2.0" ...
TITLE_VERSION = re.compile(r"(?<![\w.])(?:v\s?|version\s+)" + _V, re.I)
# ... and any bare dotted number in it, which is never taken for one.
BARE_NUMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d+){1,3})(?!\w|\.\d)")


def vkey(v):
    """2 == 2.0 == 2.00 < 2.1 < 10.0."""
    parts = [int(x) for x in v.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def patch_versions(text):
    found = []
    for m in re.finditer(r"<h([1-4])\b[^>]*>(.*?)</h\1\s*>", text, re.S | re.I):
        heading = html.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))
        if NOT_OUT.search(heading):
            continue
        found.extend(v.group(1) or v.group(2) for v in HEADING_VERSION.finditer(heading))
    return found


def newest_patch(get, site, site_file, log):
    """The highest "Patch V..." heading of the patch-notes page, as written
    there ("2.0"); read from site_file (the website repo's index.html, which
    is the site) when given and readable, else fetched."""
    text = None
    if site_file:
        try:
            with open(site_file, "rb") as f:
                text = f.read().decode("utf-8", "replace")
        except OSError as e:
            log.warn("cannot read %s (%s): fetching the site" % (site_file, type(e).__name__))
    if text is None:
        status, body = get(site, {"User-Agent": BROWSER_UA})
        if status != 200:
            raise SourceError("HTTP %d" % status)
        text = body.decode("utf-8", "replace")
    found = patch_versions(text)
    if not found:
        raise SourceError("no \"Patch V...\" heading")
    return max(found, key=vkey)


# ---- news.json ------------------------------------------------------------

YT_MARKS = ("youtu.be/", "/watch?v=", "&v=", "/embed/", "/shorts/", "/live/")


def _split(link):
    if not isinstance(link, str) or not re.match(r"https?://", link, re.I):
        return None
    try:
        return urllib.parse.urlsplit(link)
    except ValueError:
        return None


def youtube_id(link):
    """The video a link opens, read as the launcher reads it (news.c
    youtube_id), on YouTube's own hosts only."""
    u = _split(link)
    if u is None or (u.hostname or "") not in YT_HOSTS:
        return ""
    for mark in YT_MARKS:
        i = link.find(mark)
        if i >= 0:
            m = re.match(r"[A-Za-z0-9_-]*", link[i + len(mark):])
            return m.group(0) if len(m.group(0)) >= 8 else ""
    return ""


def is_notes_link(link):
    """The patch-notes page itself: the site's front page, nothing more."""
    u = _split(link)
    return (u is not None and (u.hostname or "") in SITE_HOSTS and
            u.path in ("", "/", "/index.html") and not u.query and not u.fragment)


def is_notes_item(it):
    return isinstance(it, dict) and str(it.get("kind", "")).lower() == "changelog" \
        and is_notes_link(it.get("link"))


def shows_notes(it, version):
    """A hand-written patch-notes item (kind "changelog", the front page)
    already showing the newest notes: it names that version or a later one,
    or no dotted number at all ("Latest Changelog")."""
    if not is_notes_item(it):
        return False
    tv = title_version(it.get("title"))
    if tv:
        return vkey(tv) >= vkey(version)
    return names_only(it.get("title"), version)


def title_version(title):
    m = TITLE_VERSION.search(title if isinstance(title, str) else "")
    return m.group(1) if m else ""


def names_only(title, version):
    """The title names this version, or no number at all: the version it
    names is this one, or (naming none) every bare dotted number in it is."""
    t = title if isinstance(title, str) else ""
    tv = title_version(t)
    if tv:
        return vkey(tv) == vkey(version)
    return all(vkey(b) == vkey(version) for b in BARE_NUMBER.findall(t))


def notes_image(item, site_root, version):
    """news/changelog-v<version>.png, else news/changelog.png, when the website
    repo has it. Only a picture the job chose is replaced: a hand-picked one
    stays."""
    cands = ["news/changelog-v%s.png" % version, "news/changelog.png"]
    cur = item.get("image", "")
    if cur not in ("", None) and cur not in cands:
        return
    for rel in cands:
        if site_root and os.path.isfile(os.path.join(site_root, *rel.split("/"))):
            if cur != rel:
                item["image"] = rel
            return


def _src(it):
    s = it.get("source") if isinstance(it, dict) else None
    return s if isinstance(s, str) else ""


def merge(doc, videos, version, site, site_root, n_videos, log):
    """The new document. `videos` None / `version` None: that source was not
    read, and its items stay exactly as they are."""
    items = doc.get("items")
    if not isinstance(items, list):
        raise ValueError("news.json has no items array")
    if videos is None and version is None:
        return doc

    pinned, hand, notes, vids = [], [], [], []
    for it in items:
        if isinstance(it, dict) and it.get("pinned") is True:
            pinned.append(it)
        elif _src(it).startswith("youtube:"):
            vids.append(it)
        elif _src(it).startswith("eclipseworks:"):
            notes.append(it)
        else:
            hand.append(it)

    if version is not None:
        if not notes and len(pinned) + len(hand) <= MAX_ITEMS:
            # The hand-written patch notes, taken once: the first whose title
            # names exactly the newest version or no number at all, so taking
            # it never replaces it and no date is read as a version; and only
            # while moving it up hides none of the owner's items.
            for k, it in enumerate(hand):
                if is_notes_item(it):
                    if names_only(it.get("title"), version):
                        taken = dict(it)
                        taken["source"] = "eclipseworks:" + version
                        del hand[k]
                        notes = [taken]
                        log.info("patch notes: %r is the job's from now on" % it.get("title"))
                        break
        cur = notes[0] if notes else None
        cur_v = _src(cur)[len("eclipseworks:"):] if cur else ""
        try:
            newer = cur is None or vkey(version) > vkey(cur_v)
        except ValueError:
            newer = True                      # its own item with an unreadable version
        if newer and any(shows_notes(x, version) for x in pinned + hand):
            notes = []                        # a hand-written item shows these notes already
        elif newer:
            made = {"title": "V%s Patch Notes" % version, "link": site,
                    "kind": "changelog", "source": "eclipseworks:" + version}
            if MAX_ITEMS - len(pinned) - len(hand) > 0 and made_ok(made, log):
                notes = [made]
                log.info("patch notes: V%s is new" % version)
            else:
                notes = []                    # no room beside the hand-written items
        else:
            if vkey(version) < vkey(cur_v):
                log.warn("the patch notes' newest heading is V%s, below V%s: kept" % (version, cur_v))
            notes = [dict(cur)]
            version = cur_v
        if notes:
            notes_image(notes[0], site_root, version)

    if videos is not None:
        own = {}
        for it in vids:
            own.setdefault(_src(it)[len("youtube:"):], it)
        by_hand = {youtube_id(x.get("link")) for x in pinned + hand if isinstance(x, dict)} - {""}
        window = [(v, t) for v, t in videos[:n_videos]]
        vids = []
        for vid, title in window:
            if vid in by_hand:
                continue
            if vid in own:
                vids.append(own[vid])
                continue
            made = {"title": title,
                    "image": "https://img.youtube.com/vi/%s/maxresdefault.jpg" % vid,
                    "link": "https://www.youtube.com/watch?v=" + vid,
                    "kind": "news", "source": "youtube:" + vid}
            if made_ok(made, log):
                vids.append(made)
                log.info("video added: %s" % title)
        listed = {v for v, _ in window}
        for vid, it in own.items():
            if vid not in listed:
                log.info("video dropped (no longer among the newest %d): %s"
                         % (n_videos, it.get("title")))
    # The job's own videos give way, oldest first, when the owner's items need
    # the room -- whether or not YouTube answered this time.
    vids = vids[:max(0, MAX_ITEMS - len(pinned) - len(hand) - len(notes))]

    out = dict(doc)
    out["items"] = pinned + notes + vids + hand
    return out


def unloadable(doc):
    """Why launchers would refuse the file (news.c news_parse), or ""."""
    if not isinstance(doc, dict):
        return "the top level is not an object"
    s = doc.get("schema")
    if isinstance(s, int) and not isinstance(s, bool) and s > 1:
        return "schema %d: launchers read version 1" % s
    if not isinstance(doc.get("items"), list):
        return "no items array"
    return ""


def made_ok(it, log):
    """An item the job makes, checked before it goes in; one that would not
    load is left out (cannot happen by construction), never the whole run."""
    bad = item_problems(it)
    if bad:
        log.warn("left out an item that would not load (%s): %r" % (", ".join(bad), it.get("title")))
    return not bad


def item_problems(it):
    """What a launcher would refuse or cut in an item the job makes."""
    p = []
    t = it.get("title")
    if not isinstance(t, str) or not t.strip() or utf16_units(t) > TITLE_UNITS:
        p.append("title")
    for k in ("link", "image"):
        v = it.get(k)
        if v is not None and (not isinstance(v, str) or len(v.encode("utf-8")) > URL_MAX):
            p.append(k)
    if not (isinstance(it.get("link"), str) and re.match(r"https://", it["link"])):
        p.append("link")
    return p


class Log:
    def __init__(self, stream=None):
        self.stream = stream or sys.stdout
        self.gha = os.environ.get("GITHUB_ACTIONS") == "true"

    def info(self, msg):
        print(msg, file=self.stream)

    def warn(self, msg):
        print(("::warning::" if self.gha else "warning: ") + msg, file=self.stream)


def dump(doc):
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def write_atomic(target, text):
    d = os.path.dirname(os.path.abspath(target))
    fd, tmp = tempfile.mkstemp(prefix=".news-", suffix=".json", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if os.name == "posix" and os.path.exists(target):
            shutil.copymode(target, tmp)      # on Windows it would copy read-only only
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run(argv, get=http_get, env=None, log=None):
    env = os.environ if env is None else env
    log = log or Log()
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("news", help="news.json to update")
    ap.add_argument("--out", help="write the result here (a dry run) instead")
    ap.add_argument("--videos", type=int, default=VIDEOS,
                    help="how many of the newest uploads (default %(default)s)")
    ap.add_argument("--channel-id", default=CHANNEL_ID)
    ap.add_argument("--site", default=SITE, help="the patch-notes page")
    ap.add_argument("--site-file", help="that page as a file (the website repo's "
                    "index.html); fetched from --site when absent or unreadable")
    ap.add_argument("--site-root", help="where news.json's relative picture paths "
                    "are found (default: news.json's folder)")
    ap.add_argument("--page-before", help="the patch-notes page as it was before "
                    "this change (the workflow's push run): warn when its newest patch is the same")
    a = ap.parse_args(argv)
    if not 1 <= a.videos <= MAX_ITEMS:
        log.warn("--videos must be 1 to %d" % MAX_ITEMS)
        return 2

    try:
        with open(a.news, "rb") as f:
            doc = json.loads(f.read().decode("utf-8-sig"))
    except (OSError, ValueError) as e:
        log.warn("cannot read %s (%s): nothing written" % (a.news, type(e).__name__))
        return 1
    why = unloadable(doc)
    if why:
        log.warn("%s: %s; nothing written" % (a.news, why))
        return 1

    videos = newest_videos(get, a.channel_id, a.videos,
                           env.get("YOUTUBE_API_KEY", "").strip(), log)
    try:
        version = newest_patch(get, a.site, a.site_file, log)
        log.info("patch notes: the newest heading is V%s" % version)
    except SourceError as e:
        log.warn("the patch notes did not answer (%s)" % e)
        version = None
    except Exception as e:
        log.warn("the patch notes did not answer (%s)" % type(e).__name__)
        version = None

    site_root = a.site_root or os.path.dirname(os.path.abspath(a.news))
    new = merge(doc, videos, version, a.site, site_root, a.videos, log)
    if a.page_before and version is not None:
        try:
            with open(a.page_before, "rb") as f:
                was = max(patch_versions(f.read().decode("utf-8", "replace")) or ["0"], key=vkey)
        except OSError:
            was = None
        if was is not None and vkey(was) == vkey(version):
            log.warn("the patch-notes page changed, but its newest patch heading is still V%s. If a new "
                     "patch is out, write its heading as \"Patch V2.1\" or \"V2.1 Patch Notes\", without words "
                     "such as beta, preview, upcoming or coming soon, which mark a patch not out yet." % version)

    target = a.out or a.news
    if new == doc and not a.out:
        log.info("news.json unchanged")
        return 0
    write_atomic(target, dump(new))
    log.info(("unchanged; written to %s" if new == doc else "written: %s") % target)
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
