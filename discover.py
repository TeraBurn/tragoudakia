"""
Finds songs for the ready-made collections: today's charts, playlists that other
people keep up to date, and the channels we trust for children.

Where each collection looks is in static/sources.json. Nothing here needs an
account or a key. app.py calls setup() once, then find().
"""
from __future__ import annotations

import itertools
import json
import random
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

CHART_URL = "https://rss.applemarketingtools.com/api/v2/{}/music/most-played/100/songs.json"
EXPLICIT_URL = "https://api.deezer.com/search?limit=5&q="
SONG_SECONDS = (90, 480)
PER_ARTIST = 3                # at most this many songs by the same singer each time
FRESH_DAYS = 120              # a playlist of "new songs" nobody touched for longer is out of date
KEEP_SECONDS = 3600           # how long a list we read stays good
FIND_SECONDS = 45             # stop looking after this long and show what was found

# Not one normal song: mixes, karaoke, adverts for songs...
JUNK = re.compile(r"\b(?:mega ?mix|mix|mixtape|non ?-?stop|karaoke|reaction|compilation|full album|teaser|trailer|shorts?|"
                  r"instrumental|sped up|slowed|nightcore|8d|mash-?up|medley|cover|interview|making of|behind the scenes|"
                  r"live|collection|playlist|top \d+|\d+ ?(?:hours?|hrs?|songs|ωρες|ωρα)|vs)\b|#shorts|στην υγεια|συλλογη|καραοκε|μιξ\b"
                  r"|[\u0400-\u04ff\u0600-\u06ff]{3}")   # Bulgarian or Arabic text: somebody's translation
KIDS_JUNK = re.compile(r"karaoke|καραοκε|compilation|collection|συλλογη|#shorts|trailer|teaser|unboxing|reaction|halloween|"
                       r"spooky|non ?-?stop|\bmix\b|\blive\b|minutes|hours?\b|λεπτα\b|κατασκευ|χειροτεχν|πειραμα|play.?doh|\bmedley\b|πολεμο|σεισμ|κινδυν|εκπαιδευτικο βιντεο|\+ ?more")
# Channels with many singers: their name says nothing about who sings.
LABEL = re.compile(r"label|music|radio|records|\btv|tube|entertainment|channel|greek|trap|charts?|hits|official$|\bmpp\b|"
                   r"playlist|lyrics|youtube|\bnow\b|tv\b|\d\d", re.I)
CLEAN_MARK = re.compile(r"\bclean\b", re.I)
SWEARING = re.compile(r"\bexplicit\b|\buncensored\b|\bdirty\b|f[u*]ck|bitch|\bshit|pussy|nigga|\bhoes?\b|"
                      r"μαλακ|γαμω|γαμησ|γαμιε|πουταν|μουνι|καριολ")

_base_opts = dict
_tidy = str
_latin = str
_store: dict = {}             # remembered between runs: chart song -> video, song -> has swearing?
_save = print
_cache: dict = {}
_singers: set[str] = set()    # every singer named in the lists we read
_lock = threading.Lock()


def setup(base_opts, tidy, latin, store: dict, save) -> None:
    """base_opts: yt-dlp options · tidy: cleans a video's title · latin: Greek -> Latin letters."""
    global _base_opts, _tidy, _latin, _store, _save
    _base_opts, _tidy, _latin, _store, _save = base_opts, tidy, latin, store, save


# --------------------------------------------------------------------------
# Reading the web
# --------------------------------------------------------------------------
class _Quiet:
    def debug(self, msg):
        pass
    info = warning = error = debug


def cached(key: str, make):
    with _lock:
        hit = _cache.get(key)
    if hit and time.time() - hit[0] < KEEP_SECONDS:
        return hit[1]
    value = make()
    if value:
        with _lock:
            _cache[key] = (time.time(), value)
    return value


def get_json(url: str, tries: int = 2):
    for left in range(tries - 1, -1, -1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=7) as r:
                return json.load(r)
        except (OSError, ValueError):
            if not left:
                return None


def reachable() -> bool:
    try:
        urllib.request.urlopen("https://www.youtube.com/generate_204", timeout=8).close()
        return True
    except OSError:
        return False


def flat(url: str, limit: int) -> dict:
    """A playlist, channel or search as a plain list, without opening each video."""
    import yt_dlp
    o = dict(_base_opts(), extract_flat="in_playlist", playlistend=limit, retries=2, ignoreerrors=True, logger=_Quiet())
    with yt_dlp.YoutubeDL(o) as ydl:
        return ydl.extract_info(url, download=False) or {}


def songs_of(info: dict) -> list[dict]:
    out = []
    for e in info.get("entries") or []:
        if e and e.get("title") and e.get("duration") and len(e.get("id") or "") == 11:
            out.append({"id": e["id"], "raw": e["title"], "dur": int(e["duration"]), "views": e.get("view_count") or 0,
                        "by": e.get("channel") or e.get("uploader") or ""})
    return out


def playlist(pl_id: str) -> tuple[list[dict], bool]:
    """(its songs, is it still kept up to date)."""
    def read():
        info = flat(f"https://www.youtube.com/playlist?list={pl_id}", 150)
        songs = songs_of(info)
        if not songs:
            return None
        for s in songs:
            _singers.update(singers(_tidy(s["raw"])))
        # Songs somebody paid to have added stand out: hardly anyone has heard them.
        views = sorted(s["views"] for s in songs)
        middle = views[len(views) // 2]
        if middle > 1_000_000:
            songs = [s for s in songs if s["views"] > middle * .01]
        old = time.strftime("%Y%m%d", time.localtime(time.time() - FRESH_DAYS * 86400))
        return songs, (info.get("modified_date") or "") >= old
    return cached("pl:" + pl_id, read) or ([], False)


def search_playlists(text: str) -> list[list[dict]]:
    """When our own playlists disappear: the first ones a search finds."""
    text = text.replace("{year}", time.strftime("%Y"))

    def read():
        url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(text) + "&sp=EgIQAw%3D%3D"
        ids = [e["id"] for e in flat(url, 5).get("entries") or [] if e and str(e.get("id")).startswith("PL")]
        with ThreadPoolExecutor(5) as pool:
            return [s for s, _ in pool.map(playlist, ids) if sum(ok_song(x) for x in s) >= 15][:2]
    return cached("search:" + text, read) or []


def channel(handle: str) -> list[dict]:
    return cached("ch:" + handle, lambda: songs_of(flat(f"https://www.youtube.com/@{handle}/videos", 300))) or []


def chart(country: str) -> list[dict]:
    """The 100 most played songs today. They have no video yet - see video_of()."""
    def read():
        out = []
        for r in ((get_json(CHART_URL.format(country), 3) or {}).get("feed") or {}).get("results") or []:
            out.append({"id": "am:" + str(r["id"]), "raw": f"{r['artistName']} - {r['name']}", "dur": 0, "views": 0,
                        "by": r["artistName"], "name": r["name"],
                        "hiphop": any("Hip-Hop" in g.get("name", "") for g in r.get("genres", [])),
                        # Apple itself spells it "Explict".
                        "e": str(r.get("contentAdvisoryRating", "")).lower().startswith("expl")})
        return out
    return cached("chart:" + country, read) or []


def video_of(song: dict) -> dict | None:
    """The YouTube video of a chart song."""
    known = _store.get(song["id"])
    if known:
        return dict(song, id=known[0], dur=known[1], raw=known[2])
    wanted = words(re.sub(r"[(\[].*", "", song["name"]))
    for v in songs_of(flat(f"ytsearch6:{song['raw']}", 6)):
        if not SONG_SECONDS[0] <= v["dur"] <= SONG_SECONDS[1] or JUNK.search(plain(v["raw"])):
            continue
        # At least half of the song's words must be in the video's title.
        if len(wanted & words(v["raw"])) * 2 < len(wanted):
            continue
        raw = v["raw"] if " - " in _tidy(v["raw"]) else song["raw"]
        _store[song["id"]] = [v["id"], v["dur"], raw]
        return dict(song, id=v["id"], dur=v["dur"], raw=raw)
    return None


# --------------------------------------------------------------------------
# Sorting out songs
# --------------------------------------------------------------------------
def plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text or "") if unicodedata.category(c) != "Mn").lower()


def words(text: str) -> set[str]:
    return (set(re.findall(r"[^\W_]+", plain(_latin(text or ""))))
            - {"feat", "ft", "featuring", "prod", "by", "x", "the", "official"})


def same(title: str) -> str:
    """The same text for a song, however its title is written."""
    return " ".join(sorted(words(title)))


# Words that don't tell one children's song from another (in Latin letters).
KIDS_WORDS = set("""paidiko paidika tragoudi tragoudia tragoudakia klasika neo nea gia paidia paidi ellinika ellinikoi mora me kai
    ta to ton ti tis oi o i tou sta sto stin na mou paramythi paramythia zouzounia lachana chachana superinia heykids koperti
    kids kid song songs for children nursery rhyme rhymes super simple and a an of with lyrics baby story stories fairy tale
    tales bedtime animated english cocomelon pinkfong christmas carol sing along from disney""".split())


def near(title: str, others: list[set[str]]) -> bool:
    """Is this children's song already in the list, perhaps sung by somebody else?"""
    mine = words(title) - KIDS_WORDS
    return any(len(mine & o) * 3 >= 2 * min(len(mine), len(o)) for o in others if o) if mine else False


def singers(title: str) -> list[str]:
    """'Moose, Saske - Hey (feat. Display)' -> ['moose', 'saske', 'display']"""
    left, dash, right = title.partition(" - ")
    if not dash:
        return []
    guests = re.findall(r"\b(?:feat|ft)\b\.?\s*([^)\]]+)", right, re.I)
    parts = re.split(r"\s*(?:,|&|/|\bx\b|\bfeat\b\.?|\bft\b\.?|\bkai\b|\bκαι\b)\s*", ", ".join([left, *guests]), flags=re.I)
    return [n for n in (" ".join(re.findall(r"[^\W_]+", plain(_latin(p)))) for p in parts) if n]


def ok_song(s: dict) -> bool:
    if s["id"].startswith("am:"):
        return True
    return SONG_SECONDS[0] <= s["dur"] <= SONG_SECONDS[1] and not JUNK.search(plain(s["raw"]))


def title_of(s: dict, kids: bool = False) -> str:
    """'Singer - Song', as well as we can tell. Just 'Song' when we can't (always so for children)."""
    title = re.sub(r"\s+[–—]\s+", " - ", _tidy(s["raw"])).replace("\ufe0f", "").strip()
    if kids:
        title = re.sub(r"\s*//.*$|^\[\W*new\W*\]\s*", "", title, flags=re.I) or title
        return re.sub(r"\s+-\s+(?:HeyKids|Κλασικά|Παιδικ|Ελληνικά Παιδικ|Koperti).*$", "", title)
    if " - " in title:
        return title
    parts = [p.strip() for p in re.split(r"[|｜]", s["raw"]) if p.strip()]
    if len(parts) > 2:                       # 'Singer | Song | Radio station'
        return f"{_tidy(parts[0])} - {_tidy(parts[1])}"
    quoted = re.match(r"(\S.*?)\s+[‘'\"“](.+)[’'\"”]", s["raw"])
    if quoted:                               # K-pop: 'Singer (가수) "Song" Official MV'
        return f"{re.sub(r'[(].*', '', quoted[1]).strip()} - {quoted[2]}"
    # The song alone: put the singer in front, if the channel is the singer's.
    by = re.sub(r"\s*-\s*Topic$|\s*(?:VEVO|Official)$|^Official\s+", "", s["by"], flags=re.I)
    own = by != s["by"] or re.fullmatch(r"[A-ZΑ-ΩΆ-Ώ]\w+(?: [A-ZΑ-ΩΆ-Ώ]\w+){1,2}", by) or plain(_latin(by)) in _singers
    if by and own and not LABEL.search(by) and not words(by) <= words(title):
        return f"{by} - {title}"
    return title


def swearing(title: str, raw: str) -> bool | None:
    """Does Deezer mark this song as having swearing? None = it doesn't know the song."""
    if CLEAN_MARK.search(raw):
        return False
    if SWEARING.search(plain(raw)):
        return True
    key = "e:" + same(title)
    if key in _store:
        return _store[key]
    short = re.sub(r"[(\[].*?[)\]]", " ", title)
    short = re.sub(r"\b(?:feat|ft|prod)\b.*", "", short, flags=re.I).replace(" - ", " ").strip()
    answer = None
    for q in dict.fromkeys((short, _latin(short))):
        data = get_json(EXPLICIT_URL + urllib.parse.quote(q), 1)
        if not data or "data" not in data:
            return None
        mine, marks = words(q), []
        for d in data["data"]:
            theirs = words(re.sub(r"[(\[].*", "", d.get("title") or ""))
            singer = words((d.get("artist") or {}).get("name"))
            if theirs and theirs <= mine and singer & mine:
                marks.append(d.get("explicit_content_lyrics"))
        if any(m in (1, 4) for m in marks):
            answer = True
        elif any(m in (0, 3) for m in marks):
            answer = False
        if answer is not None:
            break
    _store[key] = answer
    return answer


def mixed(lists: list[list]) -> list:
    """One from each list in turn."""
    return [x for row in itertools.zip_longest(*lists) for x in row if x is not None]


# --------------------------------------------------------------------------
# Collections
# --------------------------------------------------------------------------
def kids_pool(src: dict) -> list[dict]:
    match, skip = re.compile(src.get("match", ".")), re.compile(src.get("skip") or r"(?!)")
    low, high = src.get("seconds", (45, 420))
    everything = src.get("any", [])
    handles = src["channels"] + everything
    with ThreadPoolExecutor(5) as pool:
        found = list(pool.map(channel, handles))
    lists = []
    for handle, songs in zip(handles, found):
        good = []
        for s in songs:
            p = plain(s["raw"])
            if low <= s["dur"] <= high and not KIDS_JUNK.search(p) and not skip.search(p) and (handle in everything or match.search(p)):
                good.append(s)
        # Well-loved ones first, but not always the same.
        good.sort(key=lambda s: -s["views"] * random.uniform(.3, 1))
        lists.append(good)
    random.shuffle(lists)
    return mixed(lists)


def pool_of(pack_id: str, sources: dict, short: bool = False) -> list[dict]:
    """Everything a collection could offer, best first."""
    src = sources[pack_id]
    if "mix" in src:
        with ThreadPoolExecutor(4) as pool:
            lists = list(pool.map(lambda p: pool_of(p, sources, True), src["mix"]))
        for one, name in zip(lists, src["mix"]):
            del one[60:]                     # the top of the trends, not the end
            random.shuffle(one)
            for s in one:
                s["strict"] = bool(sources[name].get("strict"))
        random.shuffle(lists)
        return mixed(lists)
    if "channels" in src:
        return kids_pool(src)
    ids = src.get("playlists", [])[:2 if short else None]
    with ThreadPoolExecutor(6) as pool:
        charts = pool.map(chart, src.get("charts", []))
        read = list(pool.map(playlist, ids))
        lists = [*charts, *(songs for songs, _ in read)]
    # Playlists somebody made of songs without swearing.
    lists += [[dict(s, e=False) for s in playlist(p)[0]] for p in src.get("clean", [])]
    usable = sum(ok_song(s) for one in lists for s in one)
    stale = src.get("fresh") and not any(fresh for _, fresh in read)
    if src.get("search") and (usable < 40 or stale):
        lists += search_playlists(src["search"])
    lists = [[dict(s) for s in one] for one in lists]
    songs = mixed(lists)
    if src.get("fresh"):             # the biggest hits are at the top of each list
        return [dict(s, fresh=True) for s in songs]
    random.shuffle(songs)
    return songs


def find(pack_id: str, sources: dict, *, count: int, clean: bool, have: set[str], shown: list[str]) -> list[dict]:
    """New songs for a collection: none already downloaded (have: video ids) or on screen (shown: titles)."""
    src = sources[pack_id]
    kids = "channels" in src
    strict = bool(src.get("strict"))
    rough = set(sources.get("_rough", []))
    if clean and pack_id.endswith("_el"):
        # Rappers whose songs in today's chart have swearing.
        for s in chart("gr"):
            if s["e"] and s["hiphop"]:
                rough.update(singers(s["raw"])[:1])
    seen, ids = {same(t) for t in shown}, set(have)
    by_artist: dict[str, int] = {}
    known = [words(t) - KIDS_WORDS for t in shown]

    def artist_of(title: str) -> str:
        return "" if kids else (singers(title) or [""])[0]

    def full(artist: str) -> bool:
        return bool(artist) and by_artist.get(artist, 0) >= PER_ARTIST

    def named(s: dict) -> str:
        return title_of(s, kids)

    def check(s: dict) -> dict | None:
        """Runs for several songs at once."""
        if s["id"].startswith("am:"):
            s = video_of(s)
            if not s:
                return None
        title, explicit = named(s), bool(s.get("e"))
        if s.get("fresh") and " - " not in title:  # not a song, most likely
            return None
        if clean and "e" not in s:           # songs from the chart know already
            mark = swearing(title, s["raw"])
            if mark is None and (strict or s.get("strict")):
                return None
            explicit = bool(mark) or (any(a in rough for a in singers(title)) and not CLEAN_MARK.search(s["raw"]))
        if clean and explicit:
            return None
        return {"id": s["id"], "title": title, "dur": s["dur"], "e": explicit}

    out: list[dict] = []
    waiting = (s for s in pool_of(pack_id, sources) if kids or ok_song(s))
    deadline = time.time() + FIND_SECONDS
    with ThreadPoolExecutor(8) as pool:
        while len(out) < count and time.time() < deadline:
            batch = []
            for s in waiting:
                title = named(s)
                if kids and near(title, known):
                    continue
                if s["id"] in ids or same(title) in seen or full(artist_of(title)) or (clean and s.get("e")):
                    continue
                batch.append(s)
                if len(batch) >= max(8, count - len(out)):
                    break
            if not batch:
                break
            for s in pool.map(check, batch):
                if not s or len(out) >= count:
                    continue
                key, artist = same(s["title"]), artist_of(s["title"])
                if not key or s["id"] in ids or key in seen or full(artist) or (kids and near(s["title"], known)):
                    continue
                known.append(words(s["title"]) - KIDS_WORDS)
                ids.add(s["id"])
                seen.add(key)
                by_artist[artist] = by_artist.get(artist, 0) + 1
                out.append(s)
    _save()
    return out
