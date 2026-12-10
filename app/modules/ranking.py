from typing import ClassVar

from app.media import Bangumi, DouBan, MediaService, NetflixTudum


class Ranking:
    """
    榜单页（static/pages/ranking.html）的数据源

    只负责榜单页会用到的类型与子类型；返回 None 表示不是榜单页的请求，
    由调用方继续处理其他类型。
    """

    _douBan = DouBan()

    _tmdb_rankings: ClassVar[dict] = {
        "hm": "get_tmdb_hot_movies",
        "ht": "get_tmdb_hot_tvs",
        "nm": "get_tmdb_new_movies",
        "nt": "get_tmdb_new_tvs",
    }

    _douban_rankings: ClassVar[dict] = {
        "dbom": "get_douban_online_movie",
        "dbnm": "get_douban_new_movie",
        "dbhm": "get_douban_hot_movie",
        "dbht": "get_douban_hot_tv",
        "dbdh": "get_douban_hot_anime",
        "dbzy": "get_douban_hot_show",
        "dbct": "get_douban_chinese_weekly_tv",
        "dbgt": "get_douban_weekly_tv_global",
        "dbtop": "get_douban_top250_movie",
    }

    @classmethod
    def get_ranking_list(cls, data):
        """
        获取榜单数据
        :param data: {type, subtype, page, week}
        :return: 媒体列表；不是榜单页请求时返回 None
        """
        ranking_type = data.get("type")
        subtype = data.get("subtype")
        page = data.get("page") or 1
        try:
            page = int(page)
        except (TypeError, ValueError):
            page = 1

        if ranking_type == "TRENDING":
            # TMDB流行趋势
            if subtype == "trendingmv":
                return MediaService().get_tmdb_trending_movie_week(page=page)
            if subtype == "trendingtv":
                return MediaService().get_tmdb_trending_tv_week(page=page)
            return MediaService().get_tmdb_trending_all_week(page=page)

        if ranking_type == "NETFLIX":
            # Netflix Tudum 中国香港周榜
            return NetflixTudum.get_ranking(subtype)

        if ranking_type not in ("MOV", "TV", "ANI", "ALL"):
            return None

        if subtype == "bangumi":
            # Bangumi每日放送
            return Bangumi().get_bangumi_calendar(page=page, week=data.get("week"))

        method = cls._tmdb_rankings.get(subtype)
        if method:
            return getattr(MediaService(), method)(page)

        method = cls._douban_rankings.get(subtype)
        if method:
            return getattr(cls._douBan, method)(page)
        return None
