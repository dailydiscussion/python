from contextlib import asynccontextmanager
import asyncio
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("cinegravity-api")

SEVEN_MOVIES_BASE = "https://7movies.ws"
TMDB_IMG = "https://image.tmdb.org/t/p"
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/html, */*",
    "Referer": "https://7movies.ws/",
}

CATALOG_TTL = 1800  # 30 minutes
DETAIL_TTL = 1800
ANIME_TTL = 3600

_catalog_cache: Dict[str, Any] = {"ts": 0.0, "data": None}
_catalog_lock = asyncio.Lock()

_detail_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_anime_cache: Dict[str, Any] = {"ts": 0.0, "items": []}
_anime_lock = asyncio.Lock()

_http_client: Optional[httpx.AsyncClient] = None


def get_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0),
            follow_redirects=True,
            headers=DEFAULT_HEADERS,
        )
    return _http_client


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    global _http_client
    if _http_client and not _http_client.is_closed:
        await _http_client.aclose()


app = FastAPI(title="CineGravity Standalone API (7movies + TMDB + Embed)", lifespan=lifespan)

_allowed_origins = [
    origin.strip()
    for raw in (os.getenv("CORS_ORIGINS", ""), os.getenv("FRONTEND_URL", ""))
    for origin in raw.split(",")
    if origin.strip()
]
_allowed_origins += [
    "http://localhost:3000",
    "http://localhost:3001",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3001",
    "https://moviebox-stream.web.app",
    "https://moviebox-stream.firebaseapp.com",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(set(_allowed_origins)),
    allow_origin_regex=r"^https://moviebox-stream\.(web\.app|firebaseapp\.com)$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def make_subject_id(tmdb_id: Any, media_type: str) -> str:
    prefix = "t" if str(media_type).lower() == "tv" else "m"
    return f"{prefix}-{tmdb_id}"


def parse_subject_id(raw_id: str) -> Tuple[Optional[str], str]:
    s = str(raw_id or "").strip()
    if s.startswith("t-"):
        return "tv", s[2:]
    if s.startswith("m-"):
        return "movie", s[2:]
    if s.startswith("tmdb-"):
        return None, s[5:]
    return None, s


def img_url(path_or_url: Optional[str], size: str = "w780") -> str:
    if not path_or_url:
        return ""
    s = str(path_or_url).strip()
    if s.startswith("http://") or s.startswith("https://"):
        if size == "w1280" and "/t/p/w780/" in s:
            return s.replace("/t/p/w780/", "/t/p/w1280/")
        return s
    if s.startswith("/"):
        return f"{TMDB_IMG}/{size}{s}"
    return s


def normalize_catalog_item(obj: Dict[str, Any], force_type: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not isinstance(obj, dict):
        return None
    tid = obj.get("id") or obj.get("tmdbId")
    title = obj.get("title") or obj.get("name")
    if not tid or not title:
        return None

    mtype = force_type or obj.get("mediaType") or ("tv" if obj.get("first_air_date") else "movie")
    mtype = "tv" if str(mtype).lower() == "tv" else "movie"
    sid = make_subject_id(tid, mtype)

    backdrop = img_url(obj.get("backdrop") or obj.get("backdrop_path"), "w1280")
    poster = img_url(obj.get("poster") or obj.get("poster_path"), "w500") or backdrop
    cover = backdrop or poster
    logo = obj.get("logo") or (img_url(obj.get("logo_path"), "w500") if obj.get("logo_path") else None)
    if logo == "$undefined":
        logo = None

    rating = obj.get("rating") or obj.get("vote_average")
    score = str(round(float(rating), 1)) if rating else None
    rel = obj.get("releaseDate") or obj.get("year") or obj.get("release_date") or obj.get("first_air_date") or ""

    return {
        "subjectId": sid,
        "id": sid,
        "tmdbId": str(tid),
        "title": str(title),
        "name": str(title),
        "cover": cover,
        "poster": poster,
        "logo": logo,
        "description": obj.get("description") or obj.get("overview") or "",
        "score": score,
        "releaseTime": str(rel),
        "subjectType": 2 if mtype == "tv" else 1,
    }


async def fetch_7movies_catalog(force: bool = False) -> Dict[str, Any]:
    now = time.time()
    if not force and _catalog_cache["data"] and now - _catalog_cache["ts"] < CATALOG_TTL:
        return _catalog_cache["data"]

    async with _catalog_lock:
        now = time.time()
        if not force and _catalog_cache["data"] and now - _catalog_cache["ts"] < CATALOG_TTL:
            return _catalog_cache["data"]

        client = get_client()
        try:
            resp = await client.get(f"{SEVEN_MOVIES_BASE}/")
            resp.raise_for_status()
            html = resp.text

            chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', html)
            decoded_chunks = []
            for c in chunks:
                try:
                    decoded_chunks.append(json.loads(f'"{c}"'))
                except Exception:
                    continue
            joined = "".join(decoded_chunks)
            match = re.search(r'"catalog":\s*\{', joined)
            if not match:
                raise RuntimeError("Could not locate catalog payload in 7movies.ws")

            decoder = json.JSONDecoder()
            raw_catalog, _ = decoder.raw_decode(joined, match.end() - 1)
        except Exception as e:
            if _catalog_cache["data"]:
                logger.warning(f"7movies catalog refresh failed, serving stale cache: {e}")
                return _catalog_cache["data"]
            raise

        def clean_list(items: Any) -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            seen = set()
            if not isinstance(items, list):
                return out
            for it in items:
                norm = normalize_catalog_item(it)
                if norm and norm["subjectId"] not in seen:
                    seen.add(norm["subjectId"])
                    out.append(norm)
            return out

        genre_rails: List[Dict[str, Any]] = []
        for rail in raw_catalog.get("genreRails") or []:
            if not isinstance(rail, dict):
                continue
            r_title = rail.get("title") or rail.get("name") or "Featured"
            r_items = clean_list(rail.get("items"))
            if r_items:
                genre_rails.append({"title": r_title, "items": r_items})

        parsed = {
            "heroMovies": clean_list(raw_catalog.get("heroMovies")),
            "heroTv": clean_list(raw_catalog.get("heroTv")),
            "popular": clean_list(raw_catalog.get("popular")),
            "popularTv": clean_list(raw_catalog.get("popularTv")),
            "topRated": clean_list(raw_catalog.get("topRated")),
            "featuredMovies": clean_list(raw_catalog.get("featuredMovies")),
            "featuredTv": clean_list(raw_catalog.get("featuredTv")),
            "mostWatched": clean_list(raw_catalog.get("mostWatched")),
            "genreRails": genre_rails,
        }
        _catalog_cache["data"] = parsed
        _catalog_cache["ts"] = time.time()
        return parsed


async def search_7movies(query: str) -> List[Dict[str, Any]]:
    client = get_client()
    resp = await client.get(f"{SEVEN_MOVIES_BASE}/api/search", params={"q": query})
    resp.raise_for_status()
    data = resp.json()
    items = []
    seen = set()
    for raw in data.get("results") or []:
        norm = normalize_catalog_item(raw)
        if norm and norm["subjectId"] not in seen:
            seen.add(norm["subjectId"])
            items.append(norm)
    return items


async def fetch_anime_pool() -> List[Dict[str, Any]]:
    now = time.time()
    if _anime_cache["items"] and now - _anime_cache["ts"] < ANIME_TTL:
        return _anime_cache["items"]

    async with _anime_lock:
        now = time.time()
        if _anime_cache["items"] and now - _anime_cache["ts"] < ANIME_TTL:
            return _anime_cache["items"]

        queries = [
            "Attack on Titan",
            "Demon Slayer",
            "Jujutsu Kaisen",
            "Solo Leveling",
            "One Piece",
            "Naruto",
            "Dragon Ball",
            "Death Note",
        ]
        results = await asyncio.gather(*(search_7movies(q) for q in queries), return_exceptions=True)
        pool: List[Dict[str, Any]] = []
        seen = set()
        for res in results:
            if isinstance(res, list):
                for item in res[:4]:
                    if item["subjectId"] not in seen:
                        seen.add(item["subjectId"])
                        pool.append(item)

        _anime_cache["items"] = pool
        _anime_cache["ts"] = time.time()
        return pool


async def fetch_7movies_detail(tmdb_id: str, media_type: Optional[str]) -> Dict[str, Any]:
    cache_key = f"{media_type or 'auto'}:{tmdb_id}"
    now = time.time()
    cached = _detail_cache.get(cache_key)
    if cached and now - cached[0] < DETAIL_TTL:
        return cached[1]

    client = get_client()
    types_to_try = [media_type] if media_type in ("movie", "tv") else ["movie", "tv"]

    last_err: Optional[Exception] = None
    for mtype in types_to_try:
        try:
            resp = await client.get(
                f"{SEVEN_MOVIES_BASE}/api/detail",
                params={"id": tmdb_id, "type": mtype},
            )
            if resp.status_code == 200:
                payload = resp.json()
                if payload and isinstance(payload.get("detail"), dict) and payload["detail"].get("id"):
                    result = {"media_type": mtype, "payload": payload}
                    _detail_cache[cache_key] = (now, result)
                    return result
        except Exception as e:
            last_err = e

    raise HTTPException(status_code=404, detail=f"Title {tmdb_id} not found ({last_err or 'not found'})")


# --- Health ---
@app.get("/")
def root_health():
    return {"status": "ok", "service": "cinegravity-standalone-api"}


@app.get("/health")
def health_check():
    return {"status": "ok"}


async def build_personalized_recs(seeds: Optional[str], limit_seeds: int = 2) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Fetch TMDB/7movies recommendations for recently watched/saved seed IDs."""
    if not seeds:
        return [], []

    raw_seeds = [s.strip() for s in seeds.split(",") if s.strip()]
    seen_seed_tids = set()
    parsed_seeds: List[Tuple[Optional[str], str, str]] = []
    for s in raw_seeds:
        mtype, tid = parse_subject_id(s)
        if tid and tid.isdigit() and tid not in seen_seed_tids:
            seen_seed_tids.add(tid)
            parsed_seeds.append((mtype, tid, s))
        if len(parsed_seeds) >= limit_seeds:
            break

    if not parsed_seeds:
        return [], []

    tasks = [fetch_7movies_detail(tid, mtype) for mtype, tid, _ in parsed_seeds]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    sections: List[Dict[str, Any]] = []
    blended: List[Dict[str, Any]] = []
    seen_blended = set()

    for res in results:
        if isinstance(res, Exception) or not isinstance(res, dict):
            continue
        mtype = res["media_type"]
        d = res["payload"]["detail"]
        seed_title = d.get("title") or d.get("name") or "this title"
        rec_items: List[Dict[str, Any]] = []
        for rec in ((d.get("recommendations") or {}).get("results") or [])[:16]:
            rec_type = rec.get("media_type") or mtype
            norm = normalize_catalog_item(rec, force_type=rec_type)
            if not norm or norm["tmdbId"] in seen_seed_tids:
                continue
            rec_items.append(norm)
            if norm["subjectId"] not in seen_blended and norm.get("cover"):
                seen_blended.add(norm["subjectId"])
                blended.append(norm)
        if rec_items:
            sections.append({
                "title": f"Because you watched {seed_title}",
                "type": "SUBJECTS",
                "items": rec_items,
            })

    return sections, blended


def _rotate_list(items: List[Dict[str, Any]], step: int) -> List[Dict[str, Any]]:
    if len(items) <= 1:
        return items
    offset = step % len(items)
    return items[offset:] + items[:offset]


# --- Banners (Google TV-style mixed & personalized spotlight) ---
@app.get("/merged-banner")
async def get_merged_banner(seeds: Optional[str] = None, tab: str = "home"):
    try:
        cat = await fetch_7movies_catalog()
        slot = int(time.time() // 1800)  # rotates spotlight mix every 30 min

        tab_norm = (tab or "home").strip().lower()
        if tab_norm == "movies":
            pool_a = _rotate_list(cat.get("heroMovies") or [], slot)
            pool_b = _rotate_list([x for x in (cat.get("popular") or []) if x.get("subjectType") == 1], slot)
            sources = [pool_a, pool_b]
        elif tab_norm == "anime":
            anime_pool = await fetch_anime_pool()
            anim_rail = []
            for r in cat.get("genreRails") or []:
                if "anim" in r["title"].lower():
                    anim_rail = r["items"]
                    break
            sources = [_rotate_list(anime_pool, slot), _rotate_list(anim_rail, slot)]
        else:
            hero_movies = _rotate_list(cat.get("heroMovies") or [], slot)
            hero_tv = _rotate_list(cat.get("heroTv") or [], slot)
            most_watched = _rotate_list(cat.get("mostWatched") or [], slot)
            sources = [hero_movies, hero_tv, most_watched]

        _, personal_recs = await build_personalized_recs(seeds, limit_seeds=2)
        if personal_recs:
            sources.insert(0, personal_recs)

        slides: List[Dict[str, Any]] = []
        seen = set()
        max_len = max((len(s) for s in sources), default=0)
        for i in range(max_len):
            for src in sources:
                if i < len(src):
                    item = src[i]
                    if item["subjectId"] not in seen and item.get("cover"):
                        seen.add(item["subjectId"])
                        slides.append(item)
                        if len(slides) >= 6:
                            return {"slides": slides}
        return {"slides": slides}
    except Exception as e:
        logger.warning(f"/merged-banner failed: {e}")
        return {"slides": []}


@app.get("/recommendations")
async def get_recommendations(seeds: Optional[str] = None):
    try:
        sections, blended = await build_personalized_recs(seeds, limit_seeds=2)
        if not sections:
            cat = await fetch_7movies_catalog()
            picks = (cat.get("heroTv") or [])[:6] + (cat.get("heroMovies") or [])[:6]
            if picks:
                sections = [{"title": "Top Picks for You", "type": "SUBJECTS", "items": picks}]
        elif blended:
            sections.insert(0, {"title": "Top Picks for You", "type": "SUBJECTS", "items": blended[:16]})
        return {"code": 0, "data": {"sections": sections}}
    except Exception as e:
        logger.warning(f"/recommendations failed: {e}")
        return {"code": 0, "data": {"sections": []}}


# --- Catalog Tabs & Feeds ---
def _build_home_sections(cat: Dict[str, Any]) -> List[Dict[str, Any]]:
    sections: List[Dict[str, Any]] = []
    candidates = [
        ("Most Watched", cat.get("mostWatched")),
        ("Trending Movies", cat.get("popular")),
        ("Popular TV Shows", cat.get("popularTv")),
        ("Top Rated", cat.get("topRated")),
        ("Featured Movies", cat.get("featuredMovies")),
        ("Featured TV Series", cat.get("featuredTv")),
    ]
    for title, items in candidates:
        if items:
            sections.append({"title": title, "type": "SUBJECTS", "items": items})
    for rail in cat.get("genreRails") or []:
        sections.append({"title": rail["title"], "type": "SUBJECTS", "items": rail["items"]})
    return sections


def _build_movies_sections(cat: Dict[str, Any]) -> List[Dict[str, Any]]:
    sections: List[Dict[str, Any]] = []
    for title, key in [
        ("Trending Movies", "heroMovies"),
        ("Popular Movies", "popular"),
        ("Top Rated Movies", "topRated"),
        ("Featured Movies", "featuredMovies"),
    ]:
        items = [it for it in (cat.get(key) or []) if it.get("subjectType") == 1]
        if items:
            sections.append({"title": title, "type": "SUBJECTS", "items": items})

    for rail in cat.get("genreRails") or []:
        m_items = [it for it in rail["items"] if it.get("subjectType") == 1]
        if m_items:
            sections.append({"title": rail["title"], "type": "SUBJECTS", "items": m_items})
    return sections


async def _build_anime_sections(cat: Dict[str, Any]) -> List[Dict[str, Any]]:
    sections: List[Dict[str, Any]] = []
    for rail in cat.get("genreRails") or []:
        if "anim" in rail["title"].lower():
            sections.append({"title": rail["title"], "type": "SUBJECTS", "items": rail["items"]})
    pool = await fetch_anime_pool()
    if pool:
        sections.append({"title": "Popular Anime", "type": "SUBJECTS", "items": pool})
    return sections


@app.get("/home")
@app.get("/discovery")
@app.get("/trending")
async def get_home(page: int = 1):
    cat = await fetch_7movies_catalog()
    return {"code": 0, "data": {"list": _build_home_sections(cat)}}


@app.get("/movies")
async def get_movies(page: int = 1):
    cat = await fetch_7movies_catalog()
    return {"code": 0, "data": {"list": _build_movies_sections(cat)}}


@app.get("/anime")
async def get_anime(page: int = 1):
    cat = await fetch_7movies_catalog()
    return {"code": 0, "data": {"list": await _build_anime_sections(cat)}}


@app.get("/tab/{tab_id}")
async def get_tab(tab_id: int, page: int = 1):
    cat = await fetch_7movies_catalog()
    if tab_id == 2:
        sections = _build_movies_sections(cat)
    elif tab_id == 8:
        sections = await _build_anime_sections(cat)
    else:
        sections = _build_home_sections(cat)
    return {"code": 0, "data": {"list": sections}}


@app.get("/short-tv")
@app.get("/kids")
@app.get("/education")
@app.get("/music")
@app.get("/asian")
@app.get("/western")
@app.get("/nollywood")
@app.get("/game")
async def get_extra_tabs(page: int = 1):
    cat = await fetch_7movies_catalog()
    return {"code": 0, "data": {"list": _build_home_sections(cat)}}


@app.get("/rankings")
async def get_rankings(tabId: int = 1):
    cat = await fetch_7movies_catalog()
    if tabId == 2:
        items = (cat.get("heroMovies") or cat.get("popular") or [])[:10]
    elif tabId == 8:
        items = (await fetch_anime_pool())[:10]
        if not items:
            items = (cat.get("popularTv") or [])[:10]
    else:
        items = (cat.get("mostWatched") or cat.get("heroMovies") or [])[:10]
    return {"code": 0, "data": [{"title": "Top Rankings", "items": items}]}


# --- Search ---
@app.get("/search")
async def search(q: str = Query(..., min_length=1), page: int = 1):
    items = await search_7movies(q)
    return {"code": 0, "data": {"items": items}}


@app.get("/search-suggestions")
async def search_suggestions(q: Optional[str] = None):
    if q and q.strip():
        try:
            items = await search_7movies(q.strip())
            return {"code": 0, "data": [it["title"] for it in items[:8]]}
        except Exception:
            return {"code": 0, "data": []}
    cat = await fetch_7movies_catalog()
    titles = [it["title"] for it in (cat.get("mostWatched") or cat.get("popular") or [])[:10]]
    return {"code": 0, "data": titles}


# --- Detail, Episodes, Stream & TMDB Resolve ---
@app.get("/detail/{subject_id}")
async def get_detail(subject_id: str):
    media_type, tmdb_id = parse_subject_id(subject_id)
    res = await fetch_7movies_detail(tmdb_id, media_type)
    mtype = res["media_type"]
    payload = res["payload"]
    d = payload["detail"]

    title = d.get("title") or d.get("name") or "Untitled"
    release_date = d.get("release_date") or d.get("first_air_date") or ""
    runtime_min = d.get("runtime")
    if not runtime_min and isinstance(d.get("episode_run_time"), list) and d["episode_run_time"]:
        runtime_min = d["episode_run_time"][0]
    duration_label = f"{runtime_min} min" if runtime_min else "N/A"

    cast = []
    for actor in (d.get("credits") or {}).get("cast") or []:
        if not isinstance(actor, dict):
            continue
        cast.append({
            "name": actor.get("name") or "",
            "role": actor.get("character") or "",
            "avatar": img_url(actor.get("profile_path"), "w185"),
        })
        if len(cast) >= 16:
            break

    recs = []
    for rec in ((d.get("recommendations") or {}).get("results") or [])[:14]:
        rec_type = rec.get("media_type") or mtype
        norm_rec = normalize_catalog_item(rec, force_type=rec_type)
        if norm_rec:
            recs.append(norm_rec)

    genres = ", ".join(g.get("name", "") for g in (d.get("genres") or []) if g.get("name"))
    spoken = [sl.get("english_name") or sl.get("name") for sl in (d.get("spoken_languages") or []) if sl.get("name")]

    return {
        "code": 0,
        "data": {
            "subjectId": make_subject_id(d["id"], mtype),
            "id": make_subject_id(d["id"], mtype),
            "tmdbId": str(d["id"]),
            "title": title,
            "name": title,
            "cover": img_url(d.get("backdrop_path"), "w1280") or img_url(d.get("poster_path"), "w780"),
            "poster": img_url(d.get("poster_path"), "w500"),
            "logo": img_url(d.get("logo_path"), "w500") if d.get("logo_path") else None,
            "description": d.get("overview") or "",
            "score": str(round(float(d["vote_average"]), 1)) if d.get("vote_average") else "N/A",
            "releaseTime": release_date,
            "duration": duration_label,
            "runtime": runtime_min or 0,
            "quality": "HD",
            "language": spoken[0] if spoken else (d.get("original_language") or "").upper(),
            "genre": genres,
            "subjectType": 2 if mtype == "tv" else 1,
            "cast": cast,
            "recommendations": recs,
        },
    }


@app.get("/episodes/{series_id}")
async def get_episodes(series_id: str, page: int = 1):
    media_type, tmdb_id = parse_subject_id(series_id)
    res = await fetch_7movies_detail(tmdb_id, media_type or "tv")
    payload = res["payload"]
    d = payload["detail"]
    s1_eps = payload.get("episodes") or []

    s1_formatted = [
        {
            "episodeNumber": ep.get("episode_number") or (idx + 1),
            "title": ep.get("name") or f"Episode {idx + 1}",
            "description": ep.get("overview") or "",
            "cover": img_url(ep.get("still_path"), "w500"),
            "runtime": ep.get("runtime") or 0,
        }
        for idx, ep in enumerate(s1_eps)
    ]

    seasons_out: List[Dict[str, Any]] = []
    for s in d.get("seasons") or []:
        s_num = s.get("season_number")
        if s_num is None or s_num <= 0:
            continue
        ep_count = int(s.get("episode_count") or 0)
        if s_num == 1 and s1_formatted:
            ep_list = s1_formatted
        else:
            ep_list = [
                {
                    "episodeNumber": n,
                    "title": f"Episode {n}",
                    "description": "",
                    "cover": img_url(s.get("poster_path"), "w500") or img_url(d.get("backdrop_path"), "w780"),
                    "runtime": 0,
                }
                for n in range(1, max(ep_count, 1) + 1)
            ]
        seasons_out.append({
            "seasonNumber": s_num,
            "title": s.get("name") or f"Season {s_num}",
            "episodes": ep_list,
        })

    if not seasons_out and s1_formatted:
        seasons_out.append({"seasonNumber": 1, "title": "Season 1", "episodes": s1_formatted})

    return {"code": 0, "data": {"seasons": seasons_out}}


@app.get("/stream/{subject_id}")
async def get_stream(subject_id: str, season: int = 1, episode: int = 1):
    # Direct MovieBox streams disabled; WatchClient automatically routes to Embed servers (Vidrift/Vidbolt/Cinezo/Atlantic/Vidqueen)
    raise HTTPException(status_code=404, detail="Direct stream disabled; using embed servers")


@app.get("/tmdb-resolve")
async def tmdb_resolve(title: str, media_type: str = "movie", year: Optional[str] = None):
    clean = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", title).strip()
    if not clean:
        return {"tmdb_id": None}
    try:
        items = await search_7movies(clean)
        target_type = 2 if media_type == "tv" else 1
        for it in items:
            if it.get("subjectType") == target_type:
                return {"tmdb_id": it["tmdbId"]}
        if items:
            return {"tmdb_id": items[0]["tmdbId"]}
    except Exception as e:
        logger.warning(f"tmdb_resolve failed for {clean}: {e}")
    return {"tmdb_id": None}


# --- Lightweight Compatibility Endpoints for Frontend ---
@app.get("/user-info")
def user_info():
    return {"logged_in": False, "mode": "Standalone", "user": None}


@app.post("/logout")
def logout():
    return {"status": "success"}


@app.get("/history")
@app.get("/watchlist")
@app.get("/subtitles/{subject_id}")
def empty_list(subject_id: Optional[str] = None):
    return {"code": 0, "data": {"list": []}}


@app.get("/history/position")
def history_position():
    return {"code": 0, "data": {}}


@app.post("/history/position")
@app.post("/history/seen")
@app.post("/history/progress")
@app.post("/history/delete/{subject_id}")
@app.post("/watchlist/toggle")
def ack_ok(subject_id: Optional[str] = None):
    return {"code": 0, "status": "ok"}


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)
