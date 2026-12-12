import json
from threading import RLock

import log
from app.conf import SystemConfig
from app.downloader import Downloader
from app.helper import DbHelper, MetaHelper
from app.indexer import Indexer
from app.media import MediaService
from app.media.meta import MetaInfo
from app.message import MessageService
from app.modules.filter import Filter
from app.modules.search import SearchProxy
from app.plugins import EventManager
from app.sites import SitesManager
from app.utils import JsonUtils, TorrentUtils
from app.utils.commons import singleton
from app.utils.types import EventType, MediaType, RssType, SearchType, SystemConfigKey

lock = RLock()


def normalize_sites(sites):
    """
    规整站点列表：支持逗号分隔字符串并去除空项
    """
    if not sites:
        return []
    if isinstance(sites, str):
        sites = sites.split(",")
    return [str(site).strip() for site in sites if str(site).strip()]


@singleton
class Subscribe:
    dbhelper = None
    metahelper = None
    searcher = None
    message = None
    media = None
    downloader = None
    sites = None
    filter = None
    eventmanager = None
    indexer = None

    def __init__(self):
        self.init_config()

    def init_config(self):
        self.dbhelper = DbHelper()
        self.metahelper = MetaHelper()
        self.searcher = SearchProxy()
        self.message = MessageService()
        self.media = MediaService()
        self.downloader = Downloader()
        self.sites = SitesManager()
        self.indexer = Indexer()
        self.filter = Filter()
        self.eventmanager = EventManager()

    @property
    def default_rss_setting_tv(self):
        return SystemConfig().get(SystemConfigKey.DefaultRssSettingTV) or {}

    @property
    def default_rss_setting_mov(self):
        return SystemConfig().get(SystemConfigKey.DefaultRssSettingMOV) or {}

    def add_rss_subscribe(self, mtype, name, year,
                          channel=None,
                          keyword=None,
                          season=None,
                          mediaid=None,
                          media_info=None,
                          rss_sites=None,
                          search_sites=None,
                          over_edition=False,
                          tc_cam=False,
                          filter_restype=None,
                          filter_pix=None,
                          filter_team=None,
                          filter_rule=None,
                          filter_include=None,
                          filter_exclude=None,
                          save_path=None,
                          download_setting=None,
                          total_ep=None,
                          current_ep=None,
                          state="D",
                          rssid=None,
                          in_from=None,
                          user_name=None):
        """
        添加电影、电视剧订阅
        :param mtype: 类型，电影、电视剧、动漫
        :param name: 标题
        :param year: 年份，如要是剧集需要是首播年份
        :param channel: 自动或手动
        :param keyword: 自定义搜索词
        :param season: 第几季，数字
        :param mediaid: 媒体ID，DB:/BG:/TMDBID
        :param rss_sites: 订阅站点列表，为空表示不监控RSS（订阅站点、搜索站点不能同时为空）
        :param search_sites: 搜索站点列表，为空表示不搜索站点（订阅站点、搜索站点不能同时为空）
        :param over_edition: 是否选版
        :param tc_cam: 是否枪版尝鲜（允许 TC/CAM 等摄录版本，与洗版互斥）
        :param filter_restype: 质量过滤
        :param filter_pix: 分辨率过滤
        :param filter_team: 制作组/字幕组过滤
        :param filter_rule: 关键字过滤
        :param filter_include: 包含关键字
        :param filter_exclude: 排除关键字
        :param save_path: 保存路径
        :param download_setting: 下载设置
        :param state: 添加订阅时的状态
        :param rssid: 修改订阅时传入
        :param total_ep: 总集数
        :param current_ep: 开始订阅集数
        :param in_from: 来源
        :param user_name: 用户名
        :return: 错误码：0 代表成功，错误信息
        """
        if not name:
            return -1, "标题或类型有误", None
        year = int(year) if str(year).isdigit() else ""
        rss_sites = normalize_sites(rss_sites)
        search_sites = normalize_sites(search_sites)
        over_edition = 1 if over_edition else 0
        # 枪版尝鲜与洗版互斥，洗版优先
        tc_cam = 1 if str(tc_cam).lower() in ("1", "true") and not over_edition else 0
        filter_rule = int(filter_rule) if str(filter_rule).isdigit() else None
        total_ep = int(total_ep) if str(total_ep).isdigit() else None
        current_ep = int(current_ep) if str(current_ep).isdigit() else None
        download_setting = int(download_setting) if str(download_setting).replace("-", "").isdigit() else ""
        default_rss_setting = {}
        if channel == RssType.Auto:
            default_rss_setting = self.default_rss_setting_tv if mtype == MediaType.TV else self.default_rss_setting_mov
            if default_rss_setting:
                default_restype = default_rss_setting.get('restype')
                default_pix = default_rss_setting.get('pix')
                default_team = default_rss_setting.get('team')
                default_rule = default_rss_setting.get('rule')
                default_include = default_rss_setting.get('include')
                default_exclude = default_rss_setting.get('exclude')
                default_download_setting = default_rss_setting.get('download_setting')
                default_over_edition = default_rss_setting.get('over_edition')
                default_rss_sites = default_rss_setting.get('rss_sites')
                default_search_sites = default_rss_setting.get('search_sites')
                if not filter_restype and default_restype:
                    filter_restype = default_restype
                if not filter_pix and default_pix:
                    filter_pix = default_pix
                if not filter_team and default_team:
                    filter_team = default_team
                if not filter_rule and default_rule:
                    filter_rule = int(default_rule) if str(default_rule).isdigit() else None
                if not filter_include and default_include:
                    filter_include = default_include
                if not filter_exclude and default_exclude:
                    filter_exclude = default_exclude
                if not over_edition and default_over_edition:
                    over_edition = 1 if default_over_edition == "1" else 0
                if not download_setting and default_download_setting:
                    download_setting = int(default_download_setting) \
                        if str(default_download_setting).replace("-", "").isdigit() else ""
                if not rss_sites and default_rss_sites:
                    rss_sites = default_rss_sites
                if not search_sites and default_search_sites:
                    search_sites = default_search_sites
        # 默认设置中的站点可能为旧版本的逗号分隔字符串，统一规整
        rss_sites = normalize_sites(rss_sites)
        search_sites = normalize_sites(search_sites)
        # 应用默认设置后再次保证枪版尝鲜与洗版互斥
        if over_edition:
            tc_cam = 0
        # 自动订阅（插件、消息、同步等）未指定站点时按全部站点处理
        if channel == RssType.Auto and not rss_sites and not search_sites:
            rss_sites = self.sites.get_site_names(rss=True)
            search_sites = self.indexer.get_user_indexer_names()
            log.info("【Subscribe】自动订阅未配置站点，使用全部站点（RSS %s 个，搜索 %s 个）",
                     len(rss_sites), len(search_sites))
        # 订阅站点和搜索站点允许任意一个为空，但不能同时为空，否则订阅没有任何来源
        if not rss_sites and not search_sites:
            return -1, "订阅站点和搜索站点不能同时为空，请至少选择一项", None
        # 季号统一为数字，0 表示特别篇，空值表示未指定
        if season is not None:
            season_str = str(season).strip().upper().replace("S", "")
            season = int(season_str) if season_str.isdigit() else None
        # 搜索媒体信息
        if not media_info or hasattr(media_info, 'tmdb_info') == False or not media_info.tmdb_info:
            # 根据TMDBID查询，从推荐加订阅的情况
            if mediaid:
                # 根据ID查询
                media_info = MediaService().get_mediainfo_from_id(mediaid=mediaid, mtype=mtype)
                if not media_info:
                    return 1, "无法TMDB查询到媒体信息", None
                if season is None:
                    season = media_info.begin_season
            else:
                # 根据名称和年份查询
                if season is not None:
                    title = "%s %s 第%s季".strip() % (name, year, season)
                else:
                    title = "%s %s".strip() % (name, year)
                media_info = self.media.get_media_info(title=title,
                                                    mtype=mtype,
                                                    strict=bool(year),
                                                    cache=False)
        # 检查TMDB信息
        if not media_info or not media_info.tmdb_info:
            return 1, "无法TMDB查询到媒体信息", None
        # 添加订阅
        if media_info.type != MediaType.MOVIE:
            # 电视剧
            # 豆瓣来的电视剧且没有季数时，设为第一季
            if season is None and str(mediaid).startswith("DB:"):
                season = 1
            if season is not None:
                total_episode = self.media.get_tmdb_season_episodes_num(tv_info=media_info.tmdb_info,
                                                                        season=int(season))
            else:
                # 查询季及集信息
                total_seasoninfo = self.media.get_tmdb_tv_seasons(tv_info=media_info.tmdb_info)
                if not total_seasoninfo:
                    return 2, "获取剧集信息失败", media_info
                # 按季号降序排序
                total_seasoninfo = sorted(total_seasoninfo,
                                          key=lambda x: x.get("season_number"),
                                          reverse=True)
                # 取最新季
                season = total_seasoninfo[0].get("season_number")
                total_episode = total_seasoninfo[0].get("episode_count")
            if not total_episode:
                return 3, f"第{season}季获取剧集数失败，请确认该季是否存在", media_info
            media_info.begin_season = int(season)
            media_info.total_episodes = total_episode
            if total_ep:
                total = total_ep
            else:
                total = media_info.total_episodes
            if current_ep:
                # 缺失集为 [current_ep, total]，共 total - current_ep + 1 集
                lack = total - current_ep + 1
            else:
                lack = total
            if rssid:
                # 编辑订阅：原地更新，保留订阅ID、状态与洗版进度
                old_rss = self.dbhelper.get_rss_tvs(rssid=rssid)
                if not old_rss:
                    return 1, "订阅不存在", media_info
                rss_season_str = media_info.get_season_string()
                if self.dbhelper.is_exists_rss_tv(media_info.tmdb_id,
                                                  rss_season_str,
                                                  exclude_rid=rssid):
                    return 9, "订阅已存在", media_info
                old = old_rss[0]
                # 季号或集数口径变化时重算总集/缺失集，并清空缺失集记录
                scope_changed = (str(old.SEASON) != rss_season_str
                                 or old.TOTAL_EP != total_ep
                                 or old.CURRENT_EP != current_ep)
                code = self.dbhelper.update_rss_tv(rid=rssid,
                                                   media_info=media_info,
                                                   total=total if scope_changed else None,
                                                   lack=lack if scope_changed else None,
                                                   rss_sites=rss_sites,
                                                   search_sites=search_sites,
                                                   over_edition=over_edition,
                                                   filter_restype=filter_restype,
                                                   filter_pix=filter_pix,
                                                   filter_team=filter_team,
                                                   filter_rule=filter_rule,
                                                   filter_include=filter_include,
                                                   filter_exclude=filter_exclude,
                                                   save_path=save_path,
                                                   download_setting=download_setting,
                                                   total_ep=total_ep,
                                                   current_ep=current_ep,
                                                   desc=media_info.overview,
                                                   note=self.gen_rss_note(media_info),
                                                   keyword=keyword)
                if code is False:
                    return -1, "更新订阅失败", media_info
                if code == 0 and scope_changed:
                    self.dbhelper.delete_rss_tv_episodes(rssid)
            else:
                code = self.dbhelper.insert_rss_tv(media_info=media_info,
                                                   total=total,
                                                   lack=lack,
                                                   state=state,
                                                   rss_sites=rss_sites,
                                                   search_sites=search_sites,
                                                   over_edition=over_edition,
                                                   filter_restype=filter_restype,
                                                   filter_pix=filter_pix,
                                                   filter_team=filter_team,
                                                   filter_rule=filter_rule,
                                                   filter_include=filter_include,
                                                   filter_exclude=filter_exclude,
                                                   save_path=save_path,
                                                   download_setting=download_setting,
                                                   total_ep=total_ep,
                                                   current_ep=current_ep,
                                                   desc=media_info.overview,
                                                   note=self.gen_rss_note(media_info),
                                                   keyword=keyword)
                if code is False:
                    code = -1
        else:
            # 电影
            if rssid:
                # 编辑订阅：原地更新，保留订阅ID、状态与洗版进度
                old_rss = self.dbhelper.get_rss_movies(rssid=rssid)
                if not old_rss:
                    return 1, "订阅不存在", media_info
                if self.dbhelper.is_exists_rss_movie(media_info.tmdb_id, exclude_rid=rssid):
                    return 9, "订阅已存在", media_info
                code = self.dbhelper.update_rss_movie(rid=rssid,
                                                      media_info=media_info,
                                                      rss_sites=rss_sites,
                                                      search_sites=search_sites,
                                                      over_edition=over_edition,
                                                      tc_cam=tc_cam,
                                                      filter_restype=filter_restype,
                                                      filter_pix=filter_pix,
                                                      filter_team=filter_team,
                                                      filter_rule=filter_rule,
                                                      filter_include=filter_include,
                                                      filter_exclude=filter_exclude,
                                                      save_path=save_path,
                                                      download_setting=download_setting,
                                                      desc=media_info.overview,
                                                      note=self.gen_rss_note(media_info),
                                                      keyword=keyword)
                if code is False:
                    return -1, "更新订阅失败", media_info
            else:
                code = self.dbhelper.insert_rss_movie(media_info=media_info,
                                                      state=state,
                                                      rss_sites=rss_sites,
                                                      search_sites=search_sites,
                                                      over_edition=over_edition,
                                                      tc_cam=tc_cam,
                                                      filter_restype=filter_restype,
                                                      filter_pix=filter_pix,
                                                      filter_team=filter_team,
                                                      filter_rule=filter_rule,
                                                      filter_include=filter_include,
                                                      filter_exclude=filter_exclude,
                                                      save_path=save_path,
                                                      download_setting=download_setting,
                                                      desc=media_info.overview,
                                                      note=self.gen_rss_note(media_info),
                                                      keyword=keyword)
                if code is False:
                    code = -1

        if code == 0:
            # 解发事件
            self.eventmanager.send_event(EventType.SubscribeAdd, {
                "media": media_info.to_dict(),
                "rssid": rssid,
                "is_edit": bool(rssid),
                "rss_sites": rss_sites,
                "search_sites": search_sites,
                "over_edition": over_edition,
                "tc_cam": tc_cam,
                "filter_restype": filter_restype,
                "filter_pix": filter_pix,
                "filter_team": filter_team,
                "filter_rule": filter_rule,
                "save_path": save_path,
                "download_setting": download_setting,
                "total_ep": total_ep,
                "current_ep": current_ep,
                "keyword": keyword
            })
            # 发送订阅成功消息
            if in_from:
                media_info.user_name = user_name
                self.message.send_rss_success_message(in_from=in_from, media_info=media_info)
            return code, "添加订阅成功", media_info
        elif code == 9:
            return code, "订阅已存在", media_info
        else:
            return code, "添加订阅失败", media_info

    def finish_rss_subscribe(self, rssid, media):
        """
        完成订阅
        :param rssid: 订阅ID
        :param media: 识别的媒体信息，发送消息使用
        """
        if not rssid or not media:
            return
        # 电影订阅
        rtype = "MOV" if media.type == MediaType.MOVIE else "TV"
        if media.type == MediaType.MOVIE:
            # 查询电影RSS数据
            rss = self.dbhelper.get_rss_movies(rssid=rssid)
            if not rss:
                return
            # 登记订阅历史
            self.dbhelper.insert_rss_history(rssid=rssid,
                                             rtype=rtype,
                                             name=rss[0].NAME,
                                             year=rss[0].YEAR,
                                             tmdbid=rss[0].TMDBID,
                                             image=media.get_poster_image(),
                                             desc=media.overview)

            # 删除订阅
            self.delete_subscribe(mtype=MediaType.MOVIE, rssid=rssid)

        # 电视剧订阅
        else:
            # 查询电视剧RSS数据
            rss = self.dbhelper.get_rss_tvs(rssid=rssid)
            if not rss:
                return
            total = rss[0].TOTAL_EP
            # 登记订阅历史
            self.dbhelper.insert_rss_history(rssid=rssid,
                                             rtype=rtype,
                                             name=rss[0].NAME,
                                             year=rss[0].YEAR,
                                             season=rss[0].SEASON,
                                             tmdbid=rss[0].TMDBID,
                                             image=media.get_poster_image(),
                                             desc=media.overview,
                                             total=total,
                                             start=rss[0].CURRENT_EP)
            # 删除订阅
            self.delete_subscribe(mtype=MediaType.TV, rssid=rssid)

        # 解发事件
        self.eventmanager.send_event(EventType.SubscribeFinished, {
            "media_info": media.to_dict(),
            "rssid": rssid
        })

        # 发送订阅完成的消息
        log.info(f"【Rss】{media.type.value} {media.get_title_string()} {media.get_season_string()} 订阅完成，删除订阅...")
        self.message.send_rss_finished_message(media_info=media)

    def get_subscribe_movies(self, rid=None, state=None):
        """
        获取电影订阅
        """
        ret_dict = {}
        rss_movies = self.dbhelper.get_rss_movies(rssid=rid, state=state)
        rss_sites_valid = self.sites.get_site_names(rss=True)
        search_sites_valid = self.indexer.get_user_indexer_names()
        for rss_movie in rss_movies:
            desc = rss_movie.DESC
            note = rss_movie.NOTE
            tmdbid = rss_movie.TMDBID
            rss_sites = JsonUtils.loads(rss_movie.RSS_SITES, default=[])
            search_sites = JsonUtils.loads(rss_movie.SEARCH_SITES, default=[])
            over_edition = rss_movie.OVER_EDITION == 1
            tc_cam = rss_movie.TC_CAM == 1
            filter_restype = rss_movie.FILTER_RESTYPE
            filter_pix = rss_movie.FILTER_PIX
            filter_team = rss_movie.FILTER_TEAM
            filter_rule = rss_movie.FILTER_RULE
            filter_include = rss_movie.FILTER_INCLUDE
            filter_exclude = rss_movie.FILTER_EXCLUDE
            download_setting = rss_movie.DOWNLOAD_SETTING
            save_path = rss_movie.SAVE_PATH
            keyword = rss_movie.KEYWORD
            # 兼容旧配置
            if desc and desc.find('{') != -1:
                desc = self.__parse_rss_desc(desc)
                rss_sites = desc.get("rss_sites")
                search_sites = desc.get("search_sites")
                over_edition = desc.get("over_edition") == 'Y'
                filter_restype = desc.get("restype")
                filter_pix = desc.get("pix")
                filter_team = desc.get("team")
                filter_rule = desc.get("rule")
                download_setting = ""
                save_path = ""
            if note:
                note_info = self.__parse_rss_desc(note)
            else:
                note_info = {}
            rss_sites = [site for site in rss_sites if site in rss_sites_valid]
            search_sites = [site for site in search_sites if site in search_sites_valid]
            ret_dict[str(rss_movie.ID)] = {
                "id": rss_movie.ID,
                "name": rss_movie.NAME,
                "year": rss_movie.YEAR,
                "tmdbid": rss_movie.TMDBID,
                "image": rss_movie.IMAGE,
                "overview": rss_movie.DESC,
                "rss_sites": rss_sites,
                "search_sites": search_sites,
                "over_edition": over_edition,
                "tc_cam": tc_cam,
                "filter_restype": filter_restype,
                "filter_pix": filter_pix,
                "filter_team": filter_team,
                "filter_rule": filter_rule,
                "filter_include": filter_include,
                "filter_exclude": filter_exclude,
                "save_path": save_path,
                "download_setting": download_setting,
                "state": rss_movie.STATE,
                "poster": note_info.get("poster"),
                "release_date": note_info.get("release_date"),
                "vote": note_info.get("vote"),
                "keyword": keyword

            }
        return ret_dict

    def get_subscribe_tvs(self, rid=None, state=None):
        ret_dict = {}
        rss_tvs = self.dbhelper.get_rss_tvs(rssid=rid, state=state)
        rss_sites_valid = self.sites.get_site_names(rss=True)
        search_sites_valid = self.indexer.get_user_indexer_names()
        for rss_tv in rss_tvs:
            desc = rss_tv.DESC
            note = rss_tv.NOTE
            tmdbid = rss_tv.TMDBID
            rss_sites = JsonUtils.loads(rss_tv.RSS_SITES, default=[])
            search_sites = JsonUtils.loads(rss_tv.SEARCH_SITES, default=[])
            over_edition = rss_tv.OVER_EDITION == 1
            filter_restype = rss_tv.FILTER_RESTYPE
            filter_pix = rss_tv.FILTER_PIX
            filter_team = rss_tv.FILTER_TEAM
            filter_rule = rss_tv.FILTER_RULE
            filter_include = rss_tv.FILTER_INCLUDE
            filter_exclude = rss_tv.FILTER_EXCLUDE
            download_setting = rss_tv.DOWNLOAD_SETTING
            save_path = rss_tv.SAVE_PATH
            total_ep = rss_tv.TOTAL_EP
            current_ep = rss_tv.CURRENT_EP
            keyword = rss_tv.KEYWORD
            # 兼容旧配置
            if desc and desc.find('{') != -1:
                desc = self.__parse_rss_desc(desc)
                rss_sites = desc.get("rss_sites")
                search_sites = desc.get("search_sites")
                over_edition = desc.get("over_edition") == 'Y'
                filter_restype = desc.get("restype")
                filter_pix = desc.get("pix")
                filter_team = desc.get("team")
                filter_rule = desc.get("rule")
                filter_include = desc.get("include")
                filter_exclude = desc.get("exclude")
                save_path = ""
                download_setting = ""
                total_ep = desc.get("total")
                current_ep = desc.get("current")
            if note:
                note_info = self.__parse_rss_desc(note)
            else:
                note_info = {}
            rss_sites = [site for site in rss_sites if site in rss_sites_valid]
            search_sites = [site for site in search_sites if site in search_sites_valid]
            ret_dict[str(rss_tv.ID)] = {
                "id": rss_tv.ID,
                "name": rss_tv.NAME,
                "year": rss_tv.YEAR,
                "season": rss_tv.SEASON,
                "tmdbid": rss_tv.TMDBID,
                "image": rss_tv.IMAGE,
                "overview": rss_tv.DESC,
                "rss_sites": rss_sites,
                "search_sites": search_sites,
                "over_edition": over_edition,
                "filter_restype": filter_restype,
                "filter_pix": filter_pix,
                "filter_team": filter_team,
                "filter_rule": filter_rule,
                "filter_include": filter_include,
                "filter_exclude": filter_exclude,
                "save_path": save_path,
                "download_setting": download_setting,
                "total": rss_tv.TOTAL,
                "lack": rss_tv.LACK,
                "total_ep": total_ep,
                "current_ep": current_ep,
                "state": rss_tv.STATE,
                "poster": note_info.get("poster"),
                "release_date": note_info.get("release_date"),
                "vote": note_info.get("vote"),
                "keyword": keyword
            }
        return ret_dict

    def get_web_search_args(self, rssid, mtype=None):
        """
        根据订阅配置生成网页搜索参数
        :param rssid: 订阅ID
        :param mtype: 媒体类型，为空时自动判断
        :return: 搜索参数，订阅不存在时返回 None
        """
        try:
            rssid = int(rssid)
        except (TypeError, ValueError):
            return None

        rss_info = None
        if mtype != MediaType.TV:
            rss_info = self.get_subscribe_movies(rid=rssid).get(str(rssid))
            if rss_info:
                mtype = MediaType.MOVIE
        if not rss_info and mtype != MediaType.MOVIE:
            rss_info = self.get_subscribe_tvs(rid=rssid).get(str(rssid))
            if rss_info:
                mtype = MediaType.TV
        if not rss_info:
            return None

        # 搜索词：订阅名称，剧集带上订阅的季
        content = rss_info.get("name") or ""
        season = str(rss_info.get("season") or "").lstrip("Ss")
        # 季号可以为 0（特别篇）
        if mtype != MediaType.MOVIE and season.isdigit() \
                and f"第{int(season)}季" not in content:
            content = f"{content} 第{int(season)}季"

        # 过滤条件：沿用订阅配置
        filters = {
            "restype": rss_info.get("filter_restype"),
            "pix": rss_info.get("filter_pix"),
            "team": rss_info.get("filter_team"),
            "rule": rss_info.get("filter_rule"),
            "include": rss_info.get("filter_include"),
            "exclude": rss_info.get("filter_exclude"),
            "site": rss_info.get("search_sites") or None,
            "tc_cam": rss_info.get("tc_cam")
        }
        filters = {key: value for key, value in filters.items()
                   if value not in (None, "", [])}

        return {
            "content": content,
            "keyword": rss_info.get("keyword"),
            "tmdbid": rss_info.get("tmdbid"),
            "media_type": mtype,
            "filters": filters or None
        }

    @staticmethod
    def __parse_rss_desc(desc):
        """
        解析订阅的JSON字段
        """
        if not desc:
            return {}
        return JsonUtils.loads(desc, default={}) or {}

    @staticmethod
    def gen_rss_note(media):
        """
        生成订阅的JSON备注信息
        :param media: 媒体信息
        :return: 备注信息
        """
        if not media:
            return {}
        note = {
            "poster": media.get_poster_image(),
            "release_date": media.release_date,
            "vote": media.vote_average
        }
        return json.dumps(note)

    def refresh_rss_metainfo(self):
        """
        定时将豆瓣订阅转换为TMDB的订阅，并更新订阅的TMDB信息
        """
        # 更新电影（包含已暂停的订阅）
        log.info("【Subscribe】开始刷新订阅TMDB信息...")
        rss_movies = self.get_subscribe_movies(state=['R', 'P'])
        for rss_info in rss_movies.values():
            rssid = rss_info.get("id")
            name = rss_info.get("name")
            year = rss_info.get("year") or ""
            tmdbid = rss_info.get("tmdbid")
            # 更新TMDB信息
            media_info = self.__get_media_info(tmdbid=tmdbid,
                                               name=name,
                                               year=year,
                                               mtype=MediaType.MOVIE,
                                               cache=False)
            if media_info and media_info.tmdb_id and media_info.title != name:
                log.info(f"【Subscribe】检测到TMDB信息变化，更新电影订阅 {name} 为 {media_info.title}")
                # 更新订阅信息
                self.dbhelper.update_rss_movie_tmdb(rid=rssid,
                                                    tmdbid=media_info.tmdb_id,
                                                    title=media_info.title,
                                                    year=media_info.year,
                                                    image=media_info.get_message_image(),
                                                    desc=media_info.overview,
                                                    note=self.gen_rss_note(media_info))
                # 清除TMDB缓存
                self.metahelper.delete_meta_data_by_tmdbid(media_info.tmdb_id)

        # 更新电视剧（包含已暂停的订阅）
        # 与订阅搜索共用锁，避免刷新过程中覆盖搜索读取的缺失集进度
        with lock:
            rss_tvs = self.get_subscribe_tvs(state=['R', 'P'])
            for rss_info in rss_tvs.values():
                rssid = rss_info.get("id")
                name = rss_info.get("name")
                year = rss_info.get("year") or ""
                tmdbid = rss_info.get("tmdbid")
                season = rss_info.get("season") or 1
                total = rss_info.get("total") or 0
                total_ep = rss_info.get("total_ep")
                lack = rss_info.get("lack") or 0
                # 更新TMDB信息
                media_info = self.__get_media_info(tmdbid=tmdbid,
                                                   name=name,
                                                   year=year,
                                                   mtype=MediaType.TV,
                                                   cache=False)
                if media_info and media_info.tmdb_id:
                    # 获取总集数
                    total_episode = self.media.get_tmdb_season_episodes_num(tv_info=media_info.tmdb_info,
                                                                            season=int(str(season).replace("S", "")))
                    # 设置总集数的，不更新集数
                    if total_ep:
                        total_episode = total_ep
                    if not total_episode:
                        continue
                    title_changed = name != media_info.title
                    total_changed = total_episode != total
                    if not title_changed and not total_changed:
                        continue
                    episodes = None
                    lack_episode = lack
                    if total_changed:
                        # 缺失集以登记薄为准：只丢弃超出新总集数的集，并追加新播出的集
                        episodes = self.dbhelper.get_rss_tv_episodes(rssid)
                        if episodes is None:
                            # 无登记薄时按已获取进度推算缺失集
                            start = total - lack + 1
                            if start < 1:
                                start = 1
                            episodes = list(range(start, total_episode + 1))
                        else:
                            episodes = [ep for ep in episodes if ep <= total_episode]
                            if total_episode > total:
                                episodes = sorted(set(episodes).union(range(total + 1, total_episode + 1)))
                        lack_episode = len(episodes)
                    if title_changed:
                        log.info(
                            f"【Subscribe】检测到TMDB信息变化，更新电视剧订阅 {name} 为 {media_info.title}，总集数为：{total_episode}")
                    else:
                        log.info(
                            f"【Subscribe】检测到TMDB信息变化，更新电视剧订阅 {name} 总集数为：{total_episode}")
                    # 更新订阅信息
                    self.dbhelper.update_rss_tv_tmdb(rid=rssid,
                                                     tmdbid=media_info.tmdb_id,
                                                     title=media_info.title,
                                                     year=media_info.year,
                                                     total=total_episode,
                                                     lack=lack_episode,
                                                     image=media_info.get_message_image(),
                                                     desc=media_info.overview,
                                                     note=self.gen_rss_note(media_info))
                    # 更新缺失季集
                    if episodes is not None:
                        self.dbhelper.update_rss_tv_episodes(rid=rssid, episodes=episodes)
                    # 清除TMDB缓存
                    self.metahelper.delete_meta_data_by_tmdbid(media_info.tmdb_id)
        log.info("【Subscribe】订阅TMDB信息刷新完成")

    def __get_media_info(self, tmdbid, name, year, mtype, cache=True):
        """
        综合返回媒体信息
        """
        if tmdbid and not str(tmdbid).startswith("DB:"):
            media_info = MetaInfo(title="%s %s".strip() % (name, year))
            tmdb_info = self.media.get_tmdb_info(mtype=mtype, tmdbid=tmdbid)
            media_info.set_tmdb_info(tmdb_info)
        else:
            media_info = self.media.get_media_info(title=f"{name} {year}", mtype=mtype, strict=True, cache=cache)
        return media_info

    def subscribe_search_all(self):
        """
        搜索R状态的所有订阅，由定时服务调用
        """
        self.subscribe_search(state="R")

    def subscribe_search(self, state="D"):
        """
        RSS订阅队列中状态的任务处理，先进行存量资源搜索，缺失的才标志为RSS状态，由定时服务调用
        """
        try:
            lock.acquire()
            # 处理电影
            self.subscribe_search_movie(state=state)
            # 处理电视剧
            self.subscribe_search_tv(state=state)
        finally:
            lock.release()

    def subscribe_search_movie(self, rssid=None, state='D'):
        """
        搜索电影RSS
        :param rssid: 订阅ID，未输入时搜索所有状态为D的，输入时搜索该ID任何状态的（已暂停的除外）
        :param state: 搜索的状态，默认为队列中才搜索
        """
        with lock:
            self._subscribe_search_movie(rssid=rssid, state=state)

    def _subscribe_search_movie(self, rssid=None, state='D'):
        """搜索电影RSS（调用方需持有订阅锁）"""
        if rssid:
            rss_movies = self.get_subscribe_movies(rid=rssid)
        else:
            rss_movies = self.get_subscribe_movies(state=state)
        if rss_movies:
            log.info(f"【Subscribe】共有 {len(rss_movies)} 个电影订阅需要搜索")
        for rss_info in rss_movies.values():
            # 已暂停的订阅不进行站点搜索
            if rss_info.get("state") == 'P':
                log.info(f"【Subscribe】电影 {rss_info.get('name')} 订阅已暂停，跳过搜索")
                continue
            # 搜索站点范围
            rssid = rss_info.get("id")
            # 未配置搜索站点时不做站点搜索；队列中或搜索异常中断的订阅转入订阅状态
            if not rss_info.get("search_sites"):
                if rss_info.get("state") in ('D', 'S'):
                    self._restore_rss_state_after_search(MediaType.MOVIE, rssid)
                continue
            name = rss_info.get("name")
            year = rss_info.get("year") or ""
            tmdbid = rss_info.get("tmdbid")
            over_edition = rss_info.get("over_edition")
            keyword = rss_info.get("keyword")

            # 开始搜索（搜索期间被暂停的订阅跳过）
            if not self._mark_rss_searching(MediaType.MOVIE, rssid):
                log.info(f"【Subscribe】电影 {name} 订阅已暂停，跳过搜索")
                continue

            try:
                # 识别
                media_info = self.__get_media_info(tmdbid, name, year, MediaType.MOVIE)
                # 未识别到媒体信息
                if not media_info or not media_info.tmdb_info:
                    self._restore_rss_state_after_search(MediaType.MOVIE, rssid)
                    continue
                media_info.set_download_info(download_setting=rss_info.get("download_setting"),
                                             save_path=rss_info.get("save_path"))
                # 自定义搜索词
                media_info.keyword = keyword
                # 非洗版的情况检查是否存在
                if not over_edition:
                    # 检查是否存在
                    exist_flag, no_exists, _ = self.downloader.check_exists_medias(meta_info=media_info)
                    # 已经存在
                    if exist_flag:
                        log.info(f"【Subscribe】电影 {media_info.get_title_string()} 已存在")
                        self.finish_rss_subscribe(rssid=rssid, media=media_info)
                        continue
                else:
                    # 洗版时按缺失来下载
                    no_exists = {}
                    # 把洗版标志加入搜索
                    media_info.over_edition = over_edition
                    # 将当前的优先级传入搜索
                    media_info.res_order = self.dbhelper.get_rss_overedition_order(rtype=media_info.type,
                                                                                   rssid=rssid)
                # 开始搜索
                filter_dict = {
                    "restype": rss_info.get('filter_restype'),
                    "pix": rss_info.get('filter_pix'),
                    "team": rss_info.get('filter_team'),
                    "rule": rss_info.get('filter_rule'),
                    "include": rss_info.get('filter_include'),
                    "exclude": rss_info.get('filter_exclude'),
                    "site": rss_info.get("search_sites"),
                    "tc_cam": rss_info.get("tc_cam")
                }
                search_result, _, _, _ = self.searcher.search_one_torrent(
                    media_info=media_info,
                    in_from=SearchType.RSS,
                    no_exists=no_exists,
                    sites=rss_info.get("search_sites"),
                    filters=filter_dict)
                if search_result:
                    # 洗版
                    if over_edition:
                        self.update_subscribe_over_edition(rtype=search_result.type,
                                                           rssid=rssid,
                                                           media=search_result)
                    elif self.switch_tc_cam_to_over_edition(rssid, search_result):
                        # 枪版尝鲜命中枪版，已转为 4K 洗版，订阅保留
                        continue
                    else:
                        log.info(f"【Subscribe】电影 {media_info.get_title_string()} 已搜索到资源并发起下载, 订阅任务完成")
                        self.finish_rss_subscribe(rssid=rssid, media=media_info)
                else:
                    self._restore_rss_state_after_search(MediaType.MOVIE, rssid)
            except Exception as err:
                self._restore_rss_state_after_search(MediaType.MOVIE, rssid)
                log.error(f"【Subscribe】电影 {name} 订阅搜索失败：{err!s}")
                continue

    def subscribe_search_tv(self, rssid=None, state="D"):
        """
        搜索电视剧RSS
        :param rssid: 订阅ID，未输入时搜索所有状态为D的，输入时检索该ID任何状态的（已暂停的除外）
        :param state: 检索的状态，默认为队列中才检索
        """
        with lock:
            self._subscribe_search_tv(rssid=rssid, state=state)

    def _subscribe_search_tv(self, rssid=None, state="D"):
        """搜索电视剧RSS（调用方需持有订阅锁）"""
        if rssid:
            rss_tvs = self.get_subscribe_tvs(rid=rssid)
        else:
            rss_tvs = self.get_subscribe_tvs(state=state)
        if rss_tvs:
            log.info(f"【Subscribe】共有 {len(rss_tvs)} 个电视剧订阅需要检索")
        for rss_info in rss_tvs.values():
            # 已暂停的订阅不进行站点检索
            if rss_info.get("state") == 'P':
                log.info(f"【Subscribe】电视剧 {rss_info.get('name')} 订阅已暂停，跳过检索")
                continue
            # 每个订阅单独维护缺失季集，避免同一剧集的多季订阅互相影响
            rss_no_exists = {}
            rssid = rss_info.get("id")
            # 未配置搜索站点时不做站点搜索；队列中或搜索异常中断的订阅转入订阅状态
            if not rss_info.get("search_sites"):
                if rss_info.get("state") in ('D', 'S'):
                    self._restore_rss_state_after_search(MediaType.TV, rssid)
                continue
            name = rss_info.get("name")
            year = rss_info.get("year") or ""
            tmdbid = rss_info.get("tmdbid")
            over_edition = rss_info.get("over_edition")
            keyword = rss_info.get("keyword")

            # 开始搜索（搜索期间被暂停的订阅跳过）
            if not self._mark_rss_searching(MediaType.TV, rssid):
                log.info(f"【Subscribe】电视剧 {name} 订阅已暂停，跳过检索")
                continue

            try:
                # 识别
                media_info = self.__get_media_info(tmdbid, name, year, MediaType.TV)
                # 未识别到媒体信息
                if not media_info or not media_info.tmdb_info:
                    self._restore_rss_state_after_search(MediaType.TV, rssid)
                    continue
                # 取下载设置
                media_info.set_download_info(download_setting=rss_info.get("download_setting"),
                                             save_path=rss_info.get("save_path"))
                # 从登记薄中获取缺失剧集
                season = 1
                if rss_info.get("season"):
                    season = int(str(rss_info.get("season")).replace("S", ""))
                # 订阅季
                media_info.begin_season = season
                # 订阅ID
                media_info.rssid = rssid
                # 自定义集数
                total_ep = rss_info.get("total")
                current_ep = rss_info.get("current_ep")
                # 自定义搜索词
                media_info.keyword = keyword
                # 表中记录的剩余订阅集数
                episodes = self.get_subscribe_tv_episodes(rss_info.get("id"))
                if episodes is None:
                    episodes = []
                    if current_ep:
                        episodes = list(range(int(current_ep), int(total_ep) + 1))
                # 非洗版时检查本地媒体库情况
                if not over_edition:
                    exist_flag, library_no_exists, _ = self.downloader.check_exists_medias(
                        meta_info=media_info,
                        total_ep={season: total_ep})
                    # 当前剧集已存在，跳过（不登记缺失季集）
                    if exist_flag:
                        # 已全部存在
                        if not library_no_exists or not library_no_exists.get(media_info.tmdb_id):
                            log.info(f"【Subscribe】电视剧 {media_info.get_title_string()} 订阅剧集已全部存在")
                            self.finish_rss_subscribe(rssid=rss_info.get("id"), media=media_info)
                        continue
                    # 登记当前订阅季的缺失集，再与媒体库缺失集取交集
                    TorrentUtils.add_no_exists(target=rss_no_exists,
                                               tmdb_id=media_info.tmdb_id,
                                               season=season,
                                               episodes=episodes,
                                               total_episodes=total_ep)
                    # 取交集做为缺失集
                    rss_no_exists = TorrentUtils.get_intersection_episodes(target=rss_no_exists,
                                                                           source=library_no_exists,
                                                                           title=media_info.tmdb_id)
                    if rss_no_exists.get(media_info.tmdb_id):
                        log.info(f"【Subscribe】{media_info.get_title_string()} 订阅缺失季集：{rss_no_exists.get(media_info.tmdb_id)}")
                else:
                    # 洗版时同样登记缺失季集，否则 batch 无法匹配到该季
                    TorrentUtils.add_no_exists(target=rss_no_exists,
                                               tmdb_id=media_info.tmdb_id,
                                               season=season,
                                               episodes=episodes,
                                               total_episodes=total_ep)
                    # 把洗版标志加入检索
                    media_info.over_edition = over_edition
                    # 将当前的优先级传入检索
                    media_info.res_order = self.dbhelper.get_rss_overedition_order(rtype=MediaType.TV, rssid=rssid)
                    
                # 开始检索
                filter_dict = {
                    "restype": rss_info.get('filter_restype'),
                    "pix": rss_info.get('filter_pix'),
                    "team": rss_info.get('filter_team'),
                    "rule": rss_info.get('filter_rule'),
                    "include": rss_info.get('filter_include'),
                    "exclude": rss_info.get('filter_exclude'),
                    "site": rss_info.get("search_sites")
                }
                search_result, no_exists, _, _ = self.searcher.search_one_torrent(media_info=media_info,
                                                                                  in_from=SearchType.RSS,
                                                                                  no_exists=rss_no_exists,
                                                                                  sites=rss_info.get("search_sites"),
                                                                                  filters=filter_dict)
                # 只关注当前订阅季的剩余缺失，其他季订阅不影响本订阅的完成判断
                left_season = TorrentUtils.get_no_exists_season(no_exists,
                                                                media_info.tmdb_id,
                                                                season)
                if search_result or not left_season:
                    # 洗版
                    if over_edition:
                        self.update_subscribe_over_edition(rtype=media_info.type,
                                                           rssid=rssid,
                                                           media=search_result)
                    else:
                        log.info(f"【Subscribe】{media_info.get_title_string()} 已无缺失剧集, 订阅任务完成")
                        self.finish_rss_subscribe(rssid=rssid, media=media_info)
                elif no_exists:
                    # 更新状态
                    self.update_subscribe_tv_lack(rssid=rssid,
                                                  media_info=media_info,
                                                  seasoninfo=[left_season])
            except Exception as err:
                log.error(f"【Subscribe】电视剧 {name} 订阅搜索失败：{err!s}")
                self._restore_rss_state_after_search(MediaType.TV, rssid)
                continue

    def _mark_rss_searching(self, rtype, rssid):
        """
        将订阅标记为搜索中，已暂停的订阅保持不变并返回False
        """
        rss = self.dbhelper.get_rss_movies(rssid=rssid) if rtype == MediaType.MOVIE \
            else self.dbhelper.get_rss_tvs(rssid=rssid)
        if rss and rss[0].STATE == 'P':
            return False
        self.update_rss_state(rtype=rtype, rssid=rssid, state='S')
        return True

    def _restore_rss_state_after_search(self, rtype, rssid):
        """
        搜索流程结束后恢复为订阅状态，已暂停的订阅保持暂停
        """
        rss = self.dbhelper.get_rss_movies(rssid=rssid) if rtype == MediaType.MOVIE \
            else self.dbhelper.get_rss_tvs(rssid=rssid)
        if rss and rss[0].STATE == 'P':
            return
        self.update_rss_state(rtype=rtype, rssid=rssid, state='R')

    def update_rss_state(self, rtype, rssid, state):
        """
        根据类型更新订阅状态
        :param rtype: 订阅类型
        :param rssid: 订阅ID
        :param state: 状态 R/D/S
        """
        if rtype == MediaType.MOVIE:
            self.dbhelper.update_rss_movie_state(rssid=rssid, state=state)
        else:
            self.dbhelper.update_rss_tv_state(rssid=rssid, state=state)

    def switch_tc_cam_to_over_edition(self, rssid, media):
        """
        枪版尝鲜的电影订阅命中枪版资源时，转为4K洗版订阅，不结束订阅
        :param rssid: 订阅ID
        :param media: 命中的资源媒体信息
        :return: 已转换返回True
        """
        if not rssid or not media \
                or media.type != MediaType.MOVIE \
                or not media.is_tc_cam():
            return False
        rss = self.dbhelper.get_rss_movies(rssid=rssid)
        if not rss or rss[0].TC_CAM != 1 or rss[0].OVER_EDITION == 1:
            return False
        self.dbhelper.update_rss_movie_over_edition(rssid=rssid, filter_pix="4k")
        self._restore_rss_state_after_search(MediaType.MOVIE, rssid)
        log.info("【Subscribe】电影 %s 命中枪版资源，转为 4K 洗版订阅", media.get_title_string())
        return True

    def update_subscribe_over_edition(self, rtype, rssid, media):
        """
        更新洗版订阅
        :param rtype: 订阅类型
        :param rssid: 订阅ID
        :param media: 含订阅信息的媒体信息
        :return 完成订阅返回True，否则返回False
        """
        if not rssid \
                or not media.res_order \
                or not media.filter_rule \
                or not media.res_order:
            return False
        # 更新订阅命中的优先级
        self.dbhelper.update_rss_filter_order(rtype=media.type,
                                              rssid=rssid,
                                              res_order=media.res_order)
        # 检查是否匹配最高优先级规则
        over_edition_order = self.filter.get_rule_first_order(rulegroup=media.filter_rule)
        if int(media.res_order) >= int(over_edition_order):
            log.info("【Subscribe】完成洗版订阅")
            self.finish_rss_subscribe(rssid=rssid, media=media)
            return True
        else:
            # 暂停的订阅保持暂停状态
            rss = self.dbhelper.get_rss_movies(rssid=rssid) if rtype == MediaType.MOVIE \
                else self.dbhelper.get_rss_tvs(rssid=rssid)
            if rss and rss[0].STATE == 'P':
                return False
            self.update_rss_state(rtype=rtype, rssid=rssid, state='R')
        return False

    def check_subscribe_over_edition(self, rtype, rssid, res_order):
        """
        检查洗版订阅的优先级
        :param rtype: 订阅类型
        :param rssid: 订阅ID
        :param res_order: 优先级
        :return 资源更优先返回True，否则返回False
        """
        pre_res_order = self.dbhelper.get_rss_overedition_order(rtype=rtype, rssid=rssid)
        if not pre_res_order:
            return True
        return int(pre_res_order) < int(res_order)

    def update_subscribe_tv_lack(self, rssid, media_info, seasoninfo):
        """
        更新电视剧订阅缺失集数
        """
        if not seasoninfo:
            return
        # 暂停的订阅仍会因 RSS 匹配而推进集数，但保持暂停状态
        rss = self.dbhelper.get_rss_tvs(rssid=rssid)
        if not rss:
            return
        if rss[0].STATE != 'P':
            self.dbhelper.update_rss_tv_state(rssid=rssid, state='R')
        for info in seasoninfo:
            if str(info.get("season")) == media_info.get_season_seq():
                if info.get("episodes"):
                    log.info("【Subscribe】更新电视剧 {} {} 缺失集数为 {}".format(
                        media_info.get_title_string(),
                        media_info.get_season_string(),
                        len(info.get("episodes"))))
                    self.dbhelper.update_rss_tv_lack(rssid=rssid, lack_episodes=info.get("episodes"))
                break

    def get_subscribe_tv_episodes(self, rssid):
        """
        查询数据库中订阅的电视剧缺失集数
        """
        return self.dbhelper.get_rss_tv_episodes(rssid)

    def check_history(self, tmdbid, season=None):
        """
        检查订阅历史是否存在
        """
        return self.dbhelper.check_rss_history(tmdbid, season)
    
    def check_movie_in_rss(self, tmdbid):
        """
        检查电影是否已在订阅
        """
        return self.dbhelper.is_exists_rss_movie(tmdbid)
    
    def check_tv_in_rss(self, tmdbid, season=None):
        """
        检查剧集是否已在订阅
        """
        return self.dbhelper.is_exists_rss_tv(tmdbid, season)
    
    def delete_subscribe(self, mtype, title=None, year=None, season=None, rssid=None, tmdbid=None):
        """
        删除电影订阅
        """
        if mtype == MediaType.MOVIE:
            return self.dbhelper.delete_rss_movie(title=title, year=year, rssid=rssid, tmdbid=tmdbid)
        else:
            return self.dbhelper.delete_rss_tv(title=title, season=season, rssid=rssid, tmdbid=tmdbid)

    def get_subscribe_index(self):
        """
        一次性载入订阅索引，供批量判断是否存在订阅，避免逐项查库
        """
        movies = self.dbhelper.get_rss_movies() or []
        tvs = self.dbhelper.get_rss_tvs() or []
        index = {
            # 名称 -> [(ID, TMDBID, YEAR)]
            "movies": {},
            # 名称 -> [(ID, TMDBID, YEAR, SEASON)]
            "tvs": {},
            "movie_by_tmdb": {},
            "tv_by_tmdb": {},
            "tv_by_tmdb_season": {},
        }
        for movie in movies:
            year = str(movie.YEAR) if movie.YEAR else None
            index["movies"].setdefault(movie.NAME, []).append(
                (movie.ID, movie.TMDBID, year))
            if movie.TMDBID:
                index["movie_by_tmdb"].setdefault(str(movie.TMDBID), movie.ID)
        for tv in tvs:
            year = str(tv.YEAR) if tv.YEAR else None
            season = str(tv.SEASON) if tv.SEASON else None
            index["tvs"].setdefault(tv.NAME, []).append(
                (tv.ID, tv.TMDBID, year, season))
            if tv.TMDBID:
                index["tv_by_tmdb"].setdefault(str(tv.TMDBID), tv.ID)
                if season:
                    index["tv_by_tmdb_season"].setdefault(
                        (str(tv.TMDBID), season), tv.ID)
        return index

    @staticmethod
    def __match_subscribe_id(exact, candidates, tmdbid):
        """
        按 TMDBID 精确命中优先，其次按名称候选中 TMDBID 为空或一致的记录
        """
        if exact:
            return exact
        if not candidates:
            return ""
        if tmdbid:
            for rid, rid_tmdbid in candidates:
                if not rid_tmdbid or rid_tmdbid == str(tmdbid):
                    return rid
            return ""
        return candidates[0][0]

    def get_subscribe_id(self, mtype,
                         title, year=None, season=None, tmdbid=None, index=None):
        """
        获取订阅ID
        :param index: 由 get_subscribe_index 生成的索引，传入时不再查库
        """
        if index is None:
            if mtype == MediaType.MOVIE:
                return self.dbhelper.get_rss_movie_id(title=title,
                                                      year=year,
                                                      tmdbid=tmdbid)
            return self.dbhelper.get_rss_tv_id(title=title,
                                               year=year,
                                               season=season,
                                               tmdbid=tmdbid)
        if not title:
            return ""
        if mtype == MediaType.MOVIE:
            exact = index["movie_by_tmdb"].get(str(tmdbid)) if tmdbid else None
            rows = index["movies"].get(title, [])
            if year:
                rows = [row for row in rows if row[2] == str(year)]
            candidates = [(row[0], row[1]) for row in rows]
            return self.__match_subscribe_id(exact, candidates, tmdbid)
        if tmdbid:
            if season:
                exact = index["tv_by_tmdb_season"].get((str(tmdbid), str(season)))
            else:
                exact = index["tv_by_tmdb"].get(str(tmdbid))
        else:
            exact = None
        rows = index["tvs"].get(title, [])
        if season:
            rows = [row for row in rows if row[3] == str(season)]
        if year:
            rows = [row for row in rows if row[2] == str(year)]
        candidates = [(row[0], row[1]) for row in rows]
        return self.__match_subscribe_id(exact, candidates, tmdbid)

    def truncate_rss_episodes(self):
        """
        清空订阅缺失集数
        """
        self.dbhelper.truncate_rss_episodes()
