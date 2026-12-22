"""
媒体评分聚合

把 TMDB、豆瓣评分与 OMDb（IMDb、烂番茄、Metacritic）评分整理成统一列表，
供媒体详情页展示；OMDb 需要配置 app.omdb_api_key，未配置时只返回 TMDB/豆瓣评分。
"""
from cachebox import TTLCache

import log
from app.utils.http_utils import RequestUtils
from config import Config

# OMDb 查询缓存：详情页首次加载和异步补全各请求一次，避免重复访问
_omdb_cache = TTLCache(maxsize=256, global_ttl=6 * 3600)

_OMDB_SOURCES = (
    ("Internet Movie Database", "imdb", "IMDb"),
    ("Rotten Tomatoes", "rt", "烂番茄"),
    ("Metacritic", "metacritic", "Metacritic"),
)


def _fmt_score(value):
    """
    格式化十分制评分，无有效评分时返回空字符串
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number <= 0:
        return ""
    return f"{number:.1f}"


def _parse_omdb_value(source, value):
    """
    解析 OMDb 返回的评分值
    """
    value = str(value or "").strip()
    if not value or value.upper() == "N/A":
        return ""
    if source == "imdb":
        return value.split("/")[0].strip()
    if source in ("rt", "metacritic"):
        if "%" in value:
            return value
        number = value.split("/")[0].strip()
        return f"{number}%" if number else ""
    return value


def _query_omdb(imdb_id=None, title=None, year=None):
    """
    查询 OMDb 数据（带内存缓存）
    """
    app_conf = Config().get_config("app") or {}
    api_key = str(app_conf.get("omdb_api_key") or "").strip()
    if not api_key:
        return None

    if imdb_id:
        cache_key = f"i:{imdb_id}"
        params = {"i": str(imdb_id)}
    elif title:
        cache_key = f"t:{title}|{year or ''}"
        params = {"t": str(title)}
        if year:
            params["y"] = str(year)
    else:
        return None

    cached = _omdb_cache.get(cache_key)
    if cached is not None:
        return cached or None

    params["apikey"] = api_key
    proxies = None
    if app_conf.get("tmdb_use_proxy", False):
        proxy_conf = Config().get_proxies() or {}
        proxies = {key: value for key, value in proxy_conf.items() if value} or None

    res = None
    try:
        res = RequestUtils(proxies=proxies, timeout=10).get_json("https://www.omdbapi.com/", params=params)
    except Exception as err:
        log.error(f"【Rating】查询OMDb评分失败：{err!s}")

    if not isinstance(res, dict) or str(res.get("Response", "")).lower() != "true":
        if isinstance(res, dict) and res.get("Error"):
            log.warn(f"【Rating】OMDb 未返回评分：{res.get('Error')}")
        _omdb_cache[cache_key] = {}
        return None

    _omdb_cache[cache_key] = res
    return res


def _omdb_url(source, imdb_id):
    if source == "imdb" and imdb_id and str(imdb_id).startswith("tt"):
        return f"https://www.imdb.com/title/{imdb_id}/"
    return ""


def build_ratings(tmdb_vote=None,
                  douban_vote=None,
                  imdb_id=None,
                  title=None,
                  year=None,
                  tmdb_url="",
                  douban_id="",
                  include_omdb=True):
    """
    组装多来源评分列表
    :return: [{source, name, score, url}]
    """
    ratings = []

    tmdb_score = _fmt_score(tmdb_vote)
    if tmdb_score:
        ratings.append({
            "source": "tmdb",
            "name": "TMDB",
            "score": tmdb_score,
            "url": tmdb_url or ""
        })

    omdb_data = _query_omdb(imdb_id=imdb_id, title=title, year=year) if include_omdb else None
    if omdb_data:
        omdb_imdb_id = imdb_id or omdb_data.get("imdbID")
        seen = set()
        for item in omdb_data.get("Ratings") or []:
            source_name = str(item.get("Source") or "")
            for omdb_name, source, label in _OMDB_SOURCES:
                if source_name != omdb_name or source in seen:
                    continue
                score = _parse_omdb_value(source, item.get("Value"))
                if score:
                    ratings.append({
                        "source": source,
                        "name": label,
                        "score": score,
                        "url": _omdb_url(source, omdb_imdb_id)
                    })
                    seen.add(source)
                break
        if "imdb" not in seen:
            score = _parse_omdb_value("imdb", omdb_data.get("imdbRating"))
            if score:
                ratings.append({
                    "source": "imdb",
                    "name": "IMDb",
                    "score": score,
                    "url": _omdb_url("imdb", omdb_imdb_id)
                })
        if "metacritic" not in seen:
            score = _parse_omdb_value("metacritic", omdb_data.get("Metascore"))
            if score:
                ratings.append({
                    "source": "metacritic",
                    "name": "Metacritic",
                    "score": score,
                    "url": ""
                })

    douban_score = _fmt_score(douban_vote)
    if douban_score:
        db_id = str(douban_id or "").split(",")[0]
        ratings.append({
            "source": "douban",
            "name": "豆瓣",
            "score": douban_score,
            "url": f"https://movie.douban.com/subject/{db_id}/" if db_id else ""
        })

    return ratings


def get_media_ratings(media_info):
    """
    从 MetaInfo 获取多来源评分列表
    """
    if not media_info:
        return []

    tmdb_info = getattr(media_info, "tmdb_info", None) or {}
    imdb_id = getattr(media_info, "imdb_id", "")
    if not imdb_id and hasattr(tmdb_info, "get"):
        imdb_id = tmdb_info.get("imdb_id") or ""

    douban_id = str(getattr(media_info, "douban_id", "") or "").split(",")[0]
    year = getattr(media_info, "year", "") or ""
    title = getattr(media_info, "original_title", "") or getattr(media_info, "title", "") or ""
    try:
        tmdb_url = media_info.get_detail_url() or ""
    except Exception:
        tmdb_url = ""

    return build_ratings(
        tmdb_vote=getattr(media_info, "vote_average", 0),
        douban_vote=getattr(media_info, "douban_vote", 0),
        imdb_id=imdb_id,
        title=title,
        year=year,
        tmdb_url=tmdb_url,
        douban_id=douban_id
    )
