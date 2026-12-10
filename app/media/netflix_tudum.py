import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from typing import ClassVar

from cachebox import TTLCache

import log
from app.media.tmdbv3api import Search
from app.utils import JsonUtils, RequestUtils
from app.utils.types import MediaType
from config import Config

# TMDB 匹配共用的线程池，避免每次请求重复创建
TMDB_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="netflix-tmdb")


def _normalize_title(title):
    """
    统一标题格式：忽略大小写、空白与常见标点，用于比较
    """
    if not title:
        return ""
    return re.sub(r"[\s\-_:'\",.!?()\[\]{}&/\\|+@#$%^*~`·・]+", "", str(title)).lower()


def _clean_title(title):
    """
    去掉 Netflix 榜单标题中的年份等后缀，得到适合 TMDB 搜索的名称
    """
    if not title:
        return ""
    return re.sub(r"\s*\(\d{4}\)\s*$", "", str(title).strip())


def _to_int(value):
    """
    把页面数据中的数字字段转为 int，非法值返回 0
    """
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _search_tmdb(query, mtype, language=None):
    """
    按标题查询 TMDB
    :param language: 指定返回语言，默认使用系统配置
    """
    search_api = Search()
    if language:
        search_api._language = language
    try:
        if mtype == MediaType.MOVIE:
            return search_api.movies({"query": query}) or []
        return search_api.tv_shows({"query": query}) or []
    except Exception as err:
        log.error(f"【Netflix】查询TMDB[{query}]失败：{err!s}")
        return None


def _pick_match(results, title, mtype):
    """
    从 TMDB 搜索结果中按标题挑选最匹配的一条
    """
    if not results:
        return None

    fields = ("original_title", "title") if mtype == MediaType.MOVIE else ("original_name", "name")
    needle = _normalize_title(title)

    def __score(item):
        names = [name for name in (_normalize_title(item.get(field)) for field in fields) if name]
        if needle in names:
            return 0, 0
        # 标题过短时不做包含匹配，避免 "V"、"Up" 之类误命中大量无关结果
        if len(needle) < 3:
            return None
        subs = [name for name in names if needle in name or name in needle]
        if subs:
            return 1, min(abs(len(name) - len(needle)) for name in subs)
        return None

    candidates = [(__score(item), item) for item in results]
    candidates = [(score, item) for score, item in candidates if score is not None]
    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


# 只缓存成功匹配结果，避免网络异常或未配置 key 时把失败结果缓存一天
_tmdb_match_cache = TTLCache(maxsize=512, global_ttl=24 * 3600)


def _match_tmdb(title, mtype):
    """
    按标题在 TMDB 中查找最匹配的条目
    :param title: Netflix 榜单标题
    :param mtype: MediaType.MOVIE / MediaType.TV
    :return: TMDB 搜索结果，未匹配到时返回 None
    """
    query = _clean_title(title)
    if not query:
        return None

    cache_key = (_normalize_title(query), mtype)
    cached_info = _tmdb_match_cache.get(cache_key)
    if cached_info is not None:
        return cached_info

    # 先用系统语言搜索，命中时可直接使用本地化的名称与简介
    results = _search_tmdb(query, mtype)
    if results is None:
        return None
    matched = _pick_match(results, query, mtype)

    # Netflix 榜单标题是英文，非英语作品在本地化结果里可能只有译名，
    # 此时再用英文重新搜索匹配，并尽量复用第一次结果中的同一条目
    if not matched:
        en_results = _search_tmdb(query, mtype, language="en-US")
        if not en_results:
            return None
        matched = _pick_match(en_results, query, mtype)
        if not matched:
            return None
        for item in results:
            if item.get("id") == matched.get("id"):
                matched = item
                break

    if matched:
        _tmdb_match_cache[cache_key] = matched
    return matched


class NetflixTudum:
    """
    Netflix 官方 Tudum Top 10 周榜（中国香港）
    https://www.netflix.com/tudum/top10/hong-kong

    movie 为默认页面，show 对应页面上的 tv 分类路径；榜单数据直接
    取页面内嵌的 React 状态，不再下载完整的历史榜单文件。
    """

    _urls: ClassVar[dict] = {
        "movie": "https://www.netflix.com/tudum/top10/hong-kong",
        "show": "https://www.netflix.com/tudum/top10/hong-kong/tv",
    }
    _categories: ClassVar[dict] = {
        "movie": "MOVIES",
        "show": "SERIES",
    }
    _ranking_cache = TTLCache(maxsize=4, global_ttl=6 * 3600)
    # 两个分类一次加载，避免并发请求重复抓取
    _load_lock = Lock()

    @staticmethod
    def __season_label(title):
        """
        从剧集条目的完整标题（如 "From: Season 2"）中取出季信息
        """
        matched = re.search(r"Season\s*(\d+)", str(title or ""), re.IGNORECASE)
        if matched:
            return f"第{int(matched.group(1))}季"
        if re.search(r"Limited\s+Series", str(title or ""), re.IGNORECASE):
            return "限定剧"
        return ""

    @staticmethod
    def __artwork_url(artwork):
        """
        从 Netflix 图片结构中取第一个可用地址
        """
        for value in (artwork or {}).values():
            if isinstance(value, list) and value and isinstance(value[0], dict):
                url = value[0].get("url")
                if url:
                    return url
        return ""

    @staticmethod
    def __parse_page_state(page):
        """
        从页面脚本中取出 Netflix React 应用的 GraphQL 状态
        """
        matched = re.search(r"netflix\.reactContext\.models\.graphql\s*=\s*JSON\.parse\('(.*?)'\);</script>",
                            page, re.DOTALL)
        if not matched:
            return {}
        raw = matched.group(1).replace("\\'", "'").replace("\\\\", "\\")
        state = JsonUtils.loads(raw, default={})
        return state.get("data") or {}

    @classmethod
    def __fetch_ranking(cls, subtype):
        """
        抓取并解析对应分类的页面，返回最新一周的榜单条目
        """
        category = cls._categories[subtype]
        resp = RequestUtils(proxies=Config().get_proxies(), timeout=60).get_res(url=cls._urls[subtype])
        if not resp or resp.status_code != 200:
            log.warn(f"【Netflix】获取 Tudum 榜单失败：{subtype}")
            return []

        rows = {}
        for key, entity in cls.__parse_page_state(resp.text).items():
            if not key.startswith("PulseTop10ItemEntity:"):
                continue
            top10 = entity.get("top10") or {}
            if top10.get("category") != category:
                continue
            rank = _to_int(top10.get("weeklyRank"))
            if not rank or rank in rows:
                continue
            video = entity.get("top10Video") or {}
            # 剧集榜单按季上榜，取父剧集名称用于匹配，季信息单独保留
            parent_show = video.get("parentShow") or {}
            title = parent_show.get("title") or video.get("title")
            if not title:
                continue
            artwork = entity.get("artwork") or {}
            is_movie = subtype == "movie"
            video_id = _to_int(top10.get("videoId"))
            rows[rank] = {
                "id": f"NF:{video_id or rank}",
                "rank": rank,
                "title": title,
                "season": cls.__season_label(video.get("title")) if parent_show.get("title") else "",
                "type": "MOV" if is_movie else "TV",
                "media_type": MediaType.MOVIE.value if is_movie else MediaType.TV.value,
                "year": str(video.get("releaseYear") or ""),
                "image": cls.__artwork_url(artwork.get("storyArt")) or cls.__artwork_url(artwork.get("sdpArt")),
                "overview": video.get("shortSynopsis") or "",
                "week": top10.get("weekEndDate") or "",
            }
        return [rows[rank] for rank in sorted(rows)]

    @classmethod
    def __load_rankings(cls):
        """
        并行抓取 movie / show 两个分类页面并写入缓存
        """
        results = {}
        with ThreadPoolExecutor(max_workers=len(cls._urls), thread_name_prefix="netflix-page") as executor:
            futures = {executor.submit(cls.__fetch_ranking, subtype): subtype for subtype in cls._urls}
            for future in as_completed(futures):
                subtype = futures[future]
                try:
                    results[subtype] = future.result()
                except Exception as err:
                    log.error(f"【Netflix】抓取 Tudum 榜单失败：{subtype}，{err!s}")
        for subtype, rows in results.items():
            if rows:
                cls._ranking_cache[subtype] = rows

    @classmethod
    def __latest_rows(cls, subtype):
        cached_rows = cls._ranking_cache.get(subtype)
        if cached_rows is not None:
            return cached_rows
        with cls._load_lock:
            # 等待锁期间可能已被其他线程抓取完成
            cached_rows = cls._ranking_cache.get(subtype)
            if cached_rows is not None:
                return cached_rows
            cls.__load_rankings()
        return cls._ranking_cache.get(subtype) or []

    @classmethod
    def get_ranking(cls, subtype):
        """
        获取中国香港 Netflix 最新一周榜单（原始数据，不做 TMDB 匹配）
        :param subtype: movie / show
        :return: 可直接渲染的媒体信息列表
        """
        subtype = "movie" if str(subtype or "").lower() in ("movie", "movies", "film", "films") else "show"
        return [{
            "id": row["id"],
            "title": row["title"],
            "type": row["type"],
            "media_type": row["media_type"],
            "year": row["year"],
            "vote": 0,
            "image": row["image"],
            "overview": row["overview"],
            "rank": row["rank"],
            "season": row["season"],
        } for row in cls.__latest_rows(subtype)]

    @classmethod
    def iter_tmdb_infos(cls, media_list):
        """
        逐个匹配 TMDB，供前端 SSE 更新卡片
        :param media_list: [{id, title, type, year, season}]
        """
        media_list = media_list or []
        if not media_list:
            return

        title_counts = {}
        for item in media_list:
            name_key = _normalize_title(item.get("title"))
            title_counts[name_key] = title_counts.get(name_key, 0) + 1

        def __match(item):
            mtype = MediaType.MOVIE if item.get("type") in ("MOV", MediaType.MOVIE.value) else MediaType.TV
            title = item.get("title")
            tmdb_info = _match_tmdb(title, mtype)
            if not tmdb_info:
                return {"id": item.get("id"), "tmdbid": None, "type": item.get("type")}
            is_movie = mtype == MediaType.MOVIE
            name = tmdb_info.get("title") if is_movie else tmdb_info.get("name")
            original_title = tmdb_info.get("original_title") if is_movie else tmdb_info.get("original_name")
            release_date = tmdb_info.get("release_date") if is_movie else tmdb_info.get("first_air_date")
            # 同一部剧多季同时上榜时，标题补上季信息，避免出现两张完全相同的卡片
            if title_counts.get(_normalize_title(title), 0) > 1 and item.get("season"):
                name = f"{name or original_title} · {item['season']}"
            return {
                "id": item.get("id"),
                "tmdbid": tmdb_info.get("id"),
                "title": name or original_title,
                "type": "MOV" if is_movie else "TV",
                "media_type": MediaType.MOVIE.value if is_movie else MediaType.TV.value,
                "year": (release_date or "")[0:4],
                "vote": round(float(tmdb_info.get("vote_average") or 0), 1),
                "image": Config().get_tmdbimage_url(tmdb_info.get("poster_path")),
                "overview": tmdb_info.get("overview") or "",
            }

        futures = {TMDB_EXECUTOR.submit(__match, item): item for item in media_list}
        try:
            for future in as_completed(futures):
                item = futures[future]
                try:
                    yield future.result()
                except Exception as err:
                    log.error(f"【Netflix】匹配[{item.get('title')}]TMDB信息失败：{err!s}")
                    yield {"id": item.get("id"), "tmdbid": None, "type": item.get("type")}
        finally:
            for future in futures:
                future.cancel()
