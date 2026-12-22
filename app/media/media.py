import difflib
import os
import random
import re
import traceback

from cachebox import TTLCache, cached
from lxml import etree

import log
from app.helper import MetaHelper
from app.media.bangumi import Bangumi
from app.media.douban import DouBan
from app.media.doubanapi.apiv2 import DoubanApi
from app.media.meta._base import MetaBase
from app.media.meta.metainfo import MetaInfo
from app.media.tmdbv3api import (
    TV,
    Discover,
    Episode,
    Movie,
    Person,
    Search,
    TMDb,
    TMDbException,
    Trending,
)
from app.utils import (
    EpisodeFormat,
    NumberUtils,
    PathUtils,
    RequestUtils,
    StringUtils,
    cacheman,
)
from app.utils import (
    zhconv_compat as zhconv,
)
from app.utils.commons import singleton
from app.utils.media_utils import MediaUtils
from app.utils.types import MatchMode, MediaType
from config import Config

# 季信息前缀
DB_SEASON_SUFFIX = r'[第]+[0-9一二三四五六七八九十\-\s]+[季期卷]'
# TMDB分级信息缓存：详情页概要与异步补全共用
_certification_cache = TTLCache(maxsize=512, global_ttl=6 * 3600)
# 分级优先地区（美国、中国、港台、日本）
_CERTIFICATION_COUNTRIES = ("US", "CN", "HK", "TW", "GB", "JP")
# 辅助识别参数
KEYWORD_SEARCH_WEIGHT_1 = [10, 3, 2, 0.5, 0.5]
KEYWORD_SEARCH_WEIGHT_2 = [10, 2, 1]
KEYWORD_SEARCH_WEIGHT_3 = [10, 2]
KEYWORD_STR_SIMILARITY_THRESHOLD = 0.2
KEYWORD_DIFF_SCORE_THRESHOLD = 30
KEYWORD_BLACKLIST = ['中字', '韩语', '双字', '中英', '日语', '双语', '国粤', 'HD', 'BD', '中日', '粤语', '完全版',
                    '法语', '西班牙语', 'HRHDTVAC3264', '未删减版', '未删减', '国语', '字幕组', '人人影视', 'www66ystv',
                    '人人影视制作', '英语', 'www6vhaotv', '无删减版', '完成版', '德意']

@singleton
class MediaService:

    _search_keyword = None
    _search_tmdbweb = None
    _default_language = None

    def __init__(self):
        self.init_config()

    def init_config(self):
        # 默认语言
        self._default_language = Config().get_config('media').get("tmdb_language", "zh") or "zh"
        # 实验室配置
        laboratory = Config().get_config('laboratory')
        # 辅助查询
        self._search_keyword = laboratory.get("search_keyword")
        # WEB辅助
        self._search_tmdbweb = laboratory.get("search_tmdbweb")


    def __set_language(self, tmdb_api:TMDb, language):
        """
        设置语言
        :param language: zh/en
        """
        if not tmdb_api:
            return
        if language:
            tmdb_api._language = language
    
    @staticmethod
    def __compare_tmdb_names(file_name, tmdb_names):
        """
        比较文件名是否匹配，忽略大小写和特殊字符
        :param file_name: 识别的文件名或者种子名
        :param tmdb_names: TMDB返回的译名
        :return: True or False
        """
        if not file_name or not tmdb_names:
            return False
        if not isinstance(tmdb_names, list):
            tmdb_names = [tmdb_names]

        file_names = []

        if (file_name.find(' ') > 0):
            part_name = file_name.split(" ")[0]
            file_names.append(StringUtils.handler_special_chars(part_name).upper())
            # 原标记包含繁体, 添加相应的简体
            if StringUtils.contain_traditional_chinese(part_name):
                file_names.append(zhconv.convert(part_name, "zh-hans"))

        format_name = StringUtils.handler_special_chars(file_name).upper()
        file_names.append(format_name)
        # 原标记包含繁体, 添加相应的简体
        if StringUtils.contain_traditional_chinese(format_name):
            file_names.append(zhconv.convert(format_name, "zh-hans"))
        
        for tmdb_name in tmdb_names:
            tmdb_name = StringUtils.handler_special_chars(tmdb_name).strip().upper()
            if tmdb_name in file_names:
                return True
            if StringUtils.contain_traditional_chinese(tmdb_name) and zhconv.convert(tmdb_name, "zh-hans") in file_names:
                return True
        return False

    def __search_tmdb_allnames(self, mtype: MediaType, tmdb_id):
        """
        搜索tmdb中所有的标题和译名，用于名称匹配
        :param mtype: 类型：电影、电视剧、动漫
        :param tmdb_id: TMDB的ID
        :return: 所有译名的清单
        """
        if not mtype or not tmdb_id:
            return {}, []
        ret_names = []
        tmdb_info = self.get_tmdb_info(mtype=mtype, tmdbid=tmdb_id)
        if not tmdb_info:
            return tmdb_info, []
        if mtype == MediaType.MOVIE:
            alternative_titles = tmdb_info.get("alternative_titles", {}).get("titles", [])
            for alternative_title in alternative_titles:
                title = alternative_title.get("title")
                if title and title not in ret_names:
                    ret_names.append(title)
            translations = tmdb_info.get("translations", {}).get("translations", [])
            for translation in translations:
                title = translation.get("data", {}).get("title")
                if title and title not in ret_names:
                    ret_names.append(title)
        else:
            alternative_titles = tmdb_info.get("alternative_titles", {}).get("results", [])
            for alternative_title in alternative_titles:
                name = alternative_title.get("title")
                if name and name not in ret_names:
                    ret_names.append(name)
            translations = tmdb_info.get("translations", {}).get("translations", [])
            for translation in translations:
                name = translation.get("data", {}).get("name")
                if name and name not in ret_names:
                    ret_names.append(name)
        return tmdb_info, ret_names

    def __search_tmdb(self, 
                      file_media_name,
                      search_type,
                      first_media_year=None,
                      media_year=None,
                      season_number=None):
        """
        搜索tmdb中的媒体信息，匹配返回一条尽可能正确的信息
        :param file_media_name: 检索的名称
        :param search_type: 类型：电影、电视剧、动漫
        :param first_media_year: 年份，如要是季集需要是首播年份(first_air_date)
        :param media_year: 当前季集年份
        :param season_number: 季集，整数
        :return: TMDB的INFO，同时会将search_type赋值到media_type中
        """
        if not file_media_name:
            return None
        # TMDB搜索
        serach_api = Search()
        info = {}
        if search_type == MediaType.MOVIE:
            year_range = [first_media_year]
            if first_media_year:
                year_range.append(str(int(first_media_year) + 1))
                year_range.append(str(int(first_media_year) - 1))
            for year in year_range:
                log.debug(f"【Meta】正在识别{search_type.value}：{file_media_name}, 年份={year} ...")
                info = self.__search_movie_by_name(serach_api, file_media_name, year)
                if info:
                    info['media_type'] = MediaType.MOVIE
                    log.info("【Meta】{} 识别到 电影：TMDBID={}, 名称={}, 上映日期={}".format(
                        file_media_name,
                        info.get('id'),
                        info.get('title'),
                        info.get('release_date')))
                    break
        else:
            # 有当前季和当前季集年份，使用精确匹配
            if media_year and season_number:
                log.debug(
                    f"【Meta】正在识别{search_type.value}：{file_media_name}, 季集={season_number}, 季集年份={media_year} ...")
                info = self.__search_tv_by_season(serach_api, file_media_name, media_year, season_number)
            if not info:
                log.debug(
                    f"【Meta】正在识别{search_type.value}：{file_media_name}, 年份={StringUtils.xstr(first_media_year)} ...")
                info = self.__search_tv_by_name(serach_api, file_media_name, first_media_year)
            if info:
                info['media_type'] = MediaType.TV
                log.info("【Meta】{} 识别到 电视剧：TMDBID={}, 名称={}, 首播日期={}".format(
                    file_media_name,
                    info.get('id'),
                    info.get('name'),
                    info.get('first_air_date')))
        # 返回
        if not info:
            log.info("【Meta】{} 以年份 {} 在TMDB中未找到{}信息!".format(
                file_media_name, StringUtils.xstr(first_media_year), search_type.value if search_type else ""))
        return info

    def __search_movie_by_name(self, serach_api:Search, file_media_name, first_media_year):
        """
        根据名称查询电影TMDB匹配
        :param file_media_name: 识别的文件名或种子名
        :param first_media_year: 电影上映日期
        :return: 匹配的媒体信息
        """
        try:
            if first_media_year:
                movies = serach_api.movies({"query": file_media_name, "year": first_media_year})
            else:
                movies = serach_api.movies({"query": file_media_name})
        except TMDbException as err:
            log.error(f"【Meta】连接TMDB出错：{err!s}")
            return None
        except Exception as e:
            log.error(f"【Meta】连接TMDB出错：{e!s}")
            return None

        if len(movies) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到相关电影信息!")
            return {}
        # 筛选过滤
        info = {}
        if first_media_year:
            for movie in movies:
                if movie.get('release_date'):
                    if self.__compare_tmdb_names(file_media_name, movie.get('title')) \
                            and movie.get('release_date')[0:4] == str(first_media_year):
                        return movie
                    if self.__compare_tmdb_names(file_media_name, movie.get('original_title')) \
                            and movie.get('release_date')[0:4] == str(first_media_year):
                        return movie
        else:
            for movie in movies:
                if self.__compare_tmdb_names(file_media_name, movie.get('title')) \
                        or self.__compare_tmdb_names(file_media_name, movie.get('original_title')):
                    return movie
        if not info:
            index = 0
            for movie in movies:
                if first_media_year:
                    if not movie.get('release_date'):
                        continue
                    if movie.get('release_date')[0:4] != str(first_media_year):
                        continue
                    index += 1
                    info, names = self.__search_tmdb_allnames(MediaType.MOVIE, movie.get("id"))
                    if self.__compare_tmdb_names(file_media_name, names):
                        return info
                else:
                    index += 1
                    info, names = self.__search_tmdb_allnames(MediaType.MOVIE, movie.get("id"))
                    if self.__compare_tmdb_names(file_media_name, names):
                        return info
                if index > 5:
                    break
        return {}

    def __search_tv_by_name(self, serach_api:Search, file_media_name, first_media_year):
        """
        根据名称查询电视剧TMDB匹配
        :param file_media_name: 识别的文件名或者种子名
        :param first_media_year: 电视剧的首播年份
        :return: 匹配的媒体信息
        """
        try:
            if first_media_year:
                tvs = serach_api.tv_shows({"query": file_media_name, "first_air_date_year": first_media_year})
            else:
                tvs = serach_api.tv_shows({"query": file_media_name})
            if len(tvs) == 0 and StringUtils.is_string_ending_with_number(file_media_name):
                search_name, year = StringUtils.remove_numbers_from_end(file_media_name)
                tvs = serach_api.tv_shows({"query": search_name})
                if len(tvs) > 0 :
                    file_media_name = search_name
                    first_media_year = year
        except TMDbException as err:
            log.error(f"【Meta】连接TMDB出错：{err!s}")
            return None
        except Exception as e:
            log.error(f"【Meta】连接TMDB出错：{e!s}")
            return None

        if len(tvs) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到相关剧集信息!")
            return {}
        else:
            info = {}
            if first_media_year:
                for tv in tvs:
                    lan_name = tv.get('name')
                    if lan_name == '重复词条':
                        continue
                    if tv.get('first_air_date'):
                        if self.__compare_tmdb_names(file_media_name, tv.get('name')) \
                                and tv.get('first_air_date')[0:4] == str(first_media_year):
                            return tv
                        if self.__compare_tmdb_names(file_media_name, tv.get('original_name')) \
                                and tv.get('first_air_date')[0:4] == str(first_media_year):
                            return tv
            else:
                for tv in tvs:
                    tmdb_names = []
                    lan_name = tv.get('name')
                    if lan_name == '重复词条':
                        continue
                    original_name = tv.get('original_name')
                    if lan_name:
                        tmdb_names.append(lan_name)
                    if original_name:
                        tmdb_names.append(original_name)

                    if self.__compare_tmdb_names(file_media_name, tmdb_names):
                        return tv
            if not info:
                index = 0
                for tv in tvs:
                    if tv.get('name') == '重复词条':
                        continue
                    if first_media_year:
                        if not tv.get('first_air_date'):
                            continue
                        if tv.get('first_air_date')[0:4] != str(first_media_year):
                            continue
                        index += 1
                        info, names = self.__search_tmdb_allnames(MediaType.TV, tv.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            return info
                    else:
                        index += 1
                        info, names = self.__search_tmdb_allnames(MediaType.TV, tv.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            info['alias'] = file_media_name
                            return info
                    if index > 5:
                        break
        return {}

    def __search_tv_by_season(self, serach_api:Search, file_media_name, media_year, season_number):
        """
        根据电视剧的名称和季的年份及序号匹配TMDB
        :param file_media_name: 识别的文件名或者种子名
        :param media_year: 季的年份
        :param season_number: 季序号
        :return: 匹配的媒体信息
        """

        def __season_match(tv_info, season_year):
            if not tv_info:
                return False
            try:
                seasons = self.get_tmdb_tv_seasons(tv_info=tv_info)
                for season in seasons:
                    if season.get("air_date") and season.get("season_number") is not None \
                        and season.get("air_date")[0:4] == str(season_year) \
                            and season.get("season_number") == int(season_number):
                        return True
            except Exception as e1:
                log.error(f"【Meta】连接TMDB出错：{e1}")
                return False
            return False

        try:
            tvs = serach_api.tv_shows({"query": file_media_name})
        except TMDbException as err:
            log.error(f"【Meta】连接TMDB出错：{err!s}")
            return None
        except Exception as e:
            log.error(f"【Meta】连接TMDB出错：{e!s}")
            return None

        if len(tvs) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到季{season_number}相关信息!")
            return {}

        for tv in tvs:
            if (self.__compare_tmdb_names(file_media_name, tv.get('name'))
                or self.__compare_tmdb_names(file_media_name, tv.get('original_name'))) \
                    and (tv.get('first_air_date') and tv.get('first_air_date')[0:4] == str(media_year)):
                return tv

        for tv in tvs[:5]:
            info, names = self.__search_tmdb_allnames(MediaType.TV, tv.get("id"))
            if not self.__compare_tmdb_names(file_media_name, names):
                continue
            if __season_match(tv_info=info, season_year=media_year):
                return info
        return {}

    def __search_multi_tmdb(self, serach_api:Search, file_media_name):
        """
        根据名称同时查询电影和电视剧，不带年份
        :param file_media_name: 识别的文件名或种子名
        :return: 匹配的媒体信息
        """
        try:
            multis = serach_api.multi({"query": file_media_name}) or []
        except TMDbException as err:
            log.error(f"【Meta】连接TMDB出错：{err!s}")
            return None
        except Exception as e:
            log.error(f"【Meta】连接TMDB出错：{e!s}")
            return None

        if len(multis) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到相关媒体息!")
            return {}
        else:
            info = {}
            for multi in multis:
                if multi.get("media_type") == "movie":
                    if self.__compare_tmdb_names(file_media_name, multi.get('title')) \
                            or self.__compare_tmdb_names(file_media_name, multi.get('original_title')):
                        info = multi
                elif multi.get("media_type") == "tv" and (
                        self.__compare_tmdb_names(file_media_name, multi.get('name'))
                        or self.__compare_tmdb_names(file_media_name, multi.get('original_name'))):
                    info = multi
            if not info:
                for multi in multis[:5]:
                    if multi.get("media_type") == "movie":
                        movie_info, names = self.__search_tmdb_allnames(MediaType.MOVIE, multi.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            info = movie_info
                    elif multi.get("media_type") == "tv":
                        tv_info, names = self.__search_tmdb_allnames(MediaType.TV, multi.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            info = tv_info
        # 返回
        if info:
            info['media_type'] = MediaType.MOVIE if info.get('media_type') in ['movie',
                                                                               MediaType.MOVIE] else MediaType.TV
        else:
            log.info(f"【Meta】{file_media_name} 在TMDB中未找到媒体信息!")
        return info

    @cached(cache=TTLCache(maxsize=512, global_ttl=3600), postprocess=None)
    def __search_tmdb_web(self, file_media_name, mtype: MediaType):
        """
        搜索TMDB网站，直接抓取结果，结果只有一条时才返回
        :param file_media_name: 名称
        """
        if not file_media_name:
            return None
        if StringUtils.contain_chinese(file_media_name):
            return {}
        log.info(f"【Meta】正在从TheDbMovie网站查询：{file_media_name} ...")
        tmdb_url = f"https://www.themoviedb.org/search?query={file_media_name}"
        res = RequestUtils(timeout=5).get_res(url=tmdb_url)
        if res and res.status_code == 200:
            html_text = res.text
            if not html_text:
                return None
            try:
                tmdb_links = []
                html = etree.HTML(html_text)
                if mtype == MediaType.TV:
                    links = html.xpath("//a[@data-id and @data-media-type='tv']/@href")
                else:
                    links = html.xpath("//a[@data-id]/@href")
                for link in links:
                    if not link or (not link.startswith("/tv") and not link.startswith("/movie")):
                        continue
                    if link not in tmdb_links:
                        tmdb_links.append(link)
                if len(tmdb_links) == 1:
                    tmdbinfo = self.get_tmdb_info(
                        mtype=MediaType.TV if tmdb_links[0].startswith("/tv") else MediaType.MOVIE,
                        tmdbid=tmdb_links[0].split("/")[-1])
                    if tmdbinfo:
                        if mtype == MediaType.TV and tmdbinfo.get('media_type') != MediaType.TV:
                            return {}
                        if tmdbinfo.get('media_type') == MediaType.MOVIE:
                            log.info("【Meta】{} 从WEB识别到 电影：TMDBID={}, 名称={}, 上映日期={}".format(
                                file_media_name,
                                tmdbinfo.get('id'),
                                tmdbinfo.get('title'),
                                tmdbinfo.get('release_date')))
                        else:
                            log.info("【Meta】{} 从WEB识别到 电视剧：TMDBID={}, 名称={}, 首播日期={}".format(
                                file_media_name,
                                tmdbinfo.get('id'),
                                tmdbinfo.get('name'),
                                tmdbinfo.get('first_air_date')))
                    return tmdbinfo
                elif len(tmdb_links) > 1:
                    log.info(f"【Meta】{file_media_name} TMDB网站返回数据过多：{len(tmdb_links)}")
                else:
                    log.info(f"【Meta】{file_media_name} TMDB网站未查询到媒体信息！")
            except Exception as err:
                print(str(err))
                return None
        return None

    def search_tmdb_person(self, name):
        """
        搜索TMDB演员信息
        """
        try:
            return self.__dict_tmdbpersons(Search().people({"query": name}))
        except Exception as err:
            print(str(err))
            return []

    def get_tmdb_info(self, 
                      mtype: MediaType,
                      tmdbid,
                      language=None,
                      append_to_response=None,
                      to_chinese=True):
        """
        给定TMDB号，查询一条媒体信息
        :param mtype: 类型：电影、电视剧、动漫，为空时都查（此时用不上年份）
        :param tmdbid: TMDB的ID，有tmdbid时优先使用tmdbid，否则使用年份和标题
        :param language: 语种
        :param append_to_response: 附加信息
        :param to_chinese: 是否转换中文标题
        """

        if mtype == MediaType.MOVIE:
            tmdb_info = self.__get_tmdb_movie_detail(tmdbid, append_to_response, language)
            if tmdb_info:
                tmdb_info['media_type'] = MediaType.MOVIE
        else:
            tmdb_info = self.__get_tmdb_tv_detail(tmdbid, append_to_response, language)
            if tmdb_info:
                tmdb_info['media_type'] = MediaType.TV

        if tmdb_info:
            # 转换genreid
            tmdb_info['genre_ids'] = self.__get_genre_ids_from_detail(tmdb_info.get('genres'))
            # 转换中文标题
            if to_chinese:
                tmdb_info = self.__update_tmdbinfo_cn_title(tmdb_info)

        return tmdb_info

    def __update_tmdbinfo_cn_title(self, tmdb_info):
        """
        更新TMDB信息中的中文名称
        """
        # 查找中文名
        org_title = tmdb_info.get("title") \
            if tmdb_info.get("media_type") == MediaType.MOVIE \
            else tmdb_info.get("name")
        if not StringUtils.contain_chinese(org_title) \
                and self._default_language == 'zh':
            cn_title = self.__get_tmdb_chinese_title(tmdbinfo=tmdb_info)
            if cn_title and cn_title != org_title:
                if tmdb_info.get("media_type") == MediaType.MOVIE:
                    tmdb_info['title'] = cn_title
                else:
                    tmdb_info['name'] = cn_title
        return tmdb_info

    def get_tmdb_infos(self, title, year=None, mtype: MediaType = None, page=1):
        """
        查询名称中有关键字的所有的TMDB信息并返回
        """
        if not title:
            return []
        if not mtype and not year:
            results = self.__search_multi_tmdbinfos(title)
        else:
            if not mtype:
                results = list(
                    set(self.__search_movie_tmdbinfos(title, year)).union(set(self.__search_tv_tmdbinfos(title, year))))
                # 组合结果的情况下要排序
                results = sorted(results,
                                 key=lambda x: x.get("release_date") or x.get("first_air_date") or "0000-00-00",
                                 reverse=True)
            elif mtype == MediaType.MOVIE:
                results = self.__search_movie_tmdbinfos(title, year)
            else:
                results = self.__search_tv_tmdbinfos(title, year)
        return results[(page - 1) * 20:page * 20]

    def match_tmdb_tv_by_title(self, title, year=None):
        """
        轻量匹配：按名称在 TMDB 中查找一部剧集
        仅用于 Bangumi 每日放送等只需要 TMDB 基础信息（ID/成人标记）的场景
        :param title: 剧集名称
        :param year: 首播年份
        :return: TMDB 搜索结果（dict）或 None
        """
        if not title:
            return None

        def __norm_name(name):
            name = zhconv.convert(str(name or ""), "zh-hans")
            return re.sub(r"[\s:：·・!！?？,，.。~～\-—_（）()【】\[\]《》<>]+", "", name).lower()

        search_api = Search()
        try:
            results = search_api.tv_shows({"query": title, "first_air_date_year": year}) if year else []
            if not results:
                results = search_api.tv_shows({"query": title}) or []
        except Exception as err:
            log.error(f"【Meta】查询TMDB剧集[{title}]失败：{err!s}")
            return None

        if not results:
            return None

        norm_title = __norm_name(title)
        if not norm_title:
            return None

        # 名称完全一致优先
        exact = [tv for tv in results
                 if __norm_name(tv.get("name")) == norm_title
                 or __norm_name(tv.get("original_name")) == norm_title]
        # 名称互相包含，兼容“第N季”等后缀差异
        fuzzy = [tv for tv in results
                 if norm_title in __norm_name(tv.get("name"))
                 or __norm_name(tv.get("name")) in norm_title]

        candidates = exact or fuzzy
        if not candidates:
            return None

        # 多个候选优先取首播年份一致的；模糊匹配仍无法唯一确定时放弃，避免匹配错误
        if year:
            same_year = [tv for tv in candidates
                         if str(tv.get("first_air_date") or "")[:4] == str(year)]
            if len(same_year) == 1 or (same_year and not exact):
                return same_year[0]
        if len(candidates) == 1 or exact:
            return candidates[0]
        return None

    def __search_multi_tmdbinfos(self, title):
        """
        同时查询模糊匹配的电影、电视剧TMDB信息
        """
        if not title:
            return []
        ret_infos = []
        multis = Search().multi({"query": title}) or []
        for multi in multis:
            if multi.get("media_type") in ["movie", "tv"]:
                multi['media_type'] = MediaType.MOVIE if multi.get("media_type") == "movie" else MediaType.TV
                ret_infos.append(multi)
        return ret_infos

    def __search_movie_tmdbinfos(self, title, year):
        """
        查询模糊匹配的所有电影TMDB信息
        """
        if not title:
            return []
        ret_infos = []
        if year:
            movies = Search().movies({"query": title, "year": year}) or []
        else:
            movies = Search().movies({"query": title}) or []
        for movie in movies:
            if title in movie.get("title"):
                movie['media_type'] = MediaType.MOVIE
                ret_infos.append(movie)
        return ret_infos

    def __search_tv_tmdbinfos(self, title, year):
        """
        查询模糊匹配的所有电视剧TMDB信息
        """
        if not title:
            return []
        ret_infos = []
        if year:
            tvs = Search().tv_shows({"query": title, "first_air_date_year": year}) or []
        else:
            tvs = Search().tv_shows({"query": title}) or []
        for tv in tvs:
            if title in tv.get("name"):
                tv['media_type'] = MediaType.TV
                ret_infos.append(tv)
        return ret_infos

    def __make_cache_key(self, meta_info):
        """
        生成缓存的key
        """
        if not meta_info:
            return None
        
        if meta_info.year:
            return self.___make_cache_key(meta_info.type, meta_info.get_name(), meta_info.year, meta_info.begin_season)

        return self.___make_cache_key(meta_info.type, meta_info.get_name(), meta_info.get_en_name, meta_info.begin_season)

    def ___make_cache_key(self, mtype, name, year, begin_season):
        """
        生成缓存的key
        """
        return f"[{mtype.value}]{name}-{year}-{begin_season}"

    def get_cache_info(self, meta_info):
        """
        根据名称查询是否已经有缓存
        """
        if not meta_info:
            return {}
        return MetaHelper().get_meta_data_by_key(self.__make_cache_key(meta_info))

    def get_media_info(self, 
                       title,
                       subtitle=None,
                       mtype=None,
                       strict=None,
                       cache=True,
                       language=None,
                       chinese=True,
                       append_to_response=None,
                       meta_info = None,
                       no_extra=False):
        """
        只有名称信息，判别是电影还是电视剧并搜刮TMDB信息，用于种子名称识别
        :param title: 种子名称
        :param subtitle: 种子副标题
        :param mtype: 类型：电影、电视剧、动漫
        :param strict: 是否严格模式，为true时，不会再去掉年份再查一次
        :param cache: 是否使用缓存，默认TRUE
        :param language: 语言
        :param chinese: 原标题为英文时是否从别名中搜索中文名称
        :param append_to_response: 额外查询的信息
        :return: 带有TMDB信息的MetaInfo对象
        """
        if not title:
            return None
        # 识别
        meta_info = meta_info if meta_info else MetaInfo(title, subtitle=subtitle, no_extra=no_extra)
        if not meta_info.get_name() or not meta_info.type:
            log.warn(f"【Meta】{meta_info.org_string} 未识别出有效信息！")
            return None
        if mtype and not meta_info.type:
            meta_info.type = mtype

        search_name = meta_info.get_name()
        en_name = meta_info.get_en_name()
        # 没有年份、但有英文名时, 结合英文名搜索
        if not meta_info.year and en_name and en_name != search_name:
            search_name = f'{search_name} {en_name}'

        # 查询tmdb数据
        file_media_info = self.query_tmdb_info(search_name, meta_info.type, meta_info.year,
                                               meta_info.begin_season, append_to_response, chinese, strict, cache)
        
        # 没有查询出tmdb数据, 尝试从副标题中识别
        if not file_media_info and subtitle:
            sub_meta_info = MetaInfo(subtitle)
            sub_meta_name = sub_meta_info.get_name()
            if sub_meta_name != search_name:
                file_media_info = self.query_tmdb_info(sub_meta_name, meta_info.type, meta_info.year,
                                                       meta_info.begin_season, append_to_response, chinese, strict, cache)
                
        # 赋值TMDB信息并返回
        meta_info.set_tmdb_info(file_media_info)
        # 根据TMDB信息修正文件剧集信息
        self.fix_file_season_by_tmdb_info(meta_info)

        return meta_info
    
    @staticmethod
    def get_rmt_match_mode() -> MatchMode:
        """
        获取匹配模式
        """
        app = Config().get_config('app')
        rmt_match_mode = app.get('rmt_match_mode')
        if rmt_match_mode and rmt_match_mode.upper() == "STRICT":
            return MatchMode.STRICT
        return MatchMode.NORMAL

    # 从tmdb查询电影信息(名称准确时可调用)
    def query_tmdb_info(self, 
                        name, 
                        mtype, 
                        year=None, 
                        begin_season=None,
                        append_to_response=None, 
                        chinese=True, 
                        strict=None, 
                        cache=True):

        # 计算缓存key
        media_key = self.___make_cache_key(mtype, name, year, begin_season)

        # 缓存没有或者强制不使用缓存
        if cache:
            cache_info = MetaHelper().get_meta_data_by_key(media_key)
            if cache_info.get("id"):
                file_media_info = self.get_tmdb_info(mtype=cache_info.get("type"),
                                                     tmdbid=cache_info.get("id"),
                                                     to_chinese=chinese,
                                                     append_to_response=append_to_response)
                if file_media_info:
                    return file_media_info

        # 缓存没有查询到，从接口查询
        serach_api = Search()
        if mtype != MediaType.TV and mtype != MediaType.ANIME and not year:
            file_media_info = self.__search_multi_tmdb(serach_api, file_media_name=name)
        else:
            rmt_match_mode = self.get_rmt_match_mode()
            if mtype == MediaType.TV or mtype == MediaType.ANIME:
                # 确定是电视
                file_media_info = self.__search_tmdb(file_media_name=name,
                                                     first_media_year=year,
                                                     search_type=mtype,
                                                     media_year=year,
                                                     season_number=begin_season)
                if not file_media_info and year and rmt_match_mode == MatchMode.NORMAL and not strict:
                    # 非严格模式下去掉年份再查一次
                    file_media_info = self.__search_tmdb(file_media_name=name, search_type=mtype)
            else:
                # 有年份先按电影查
                file_media_info = self.__search_tmdb(file_media_name=name, first_media_year=year,
                                                     search_type=MediaType.MOVIE)
                # 没有再按电视剧查
                if not file_media_info:
                    file_media_info = self.__search_tmdb(file_media_name=name, first_media_year=year,
                                                         search_type=MediaType.TV)
                if not file_media_info and rmt_match_mode == MatchMode.NORMAL and not strict:
                    # 非严格模式下去掉年份和类型再查一次
                    file_media_info = self.__search_multi_tmdb(serach_api, file_media_name=name)
        if not file_media_info and self._search_tmdbweb:
            # 从网站查询
            file_media_info = self.__search_tmdb_web(file_media_name=name, mtype=mtype)
            
        if not file_media_info and self._search_keyword:
            # 关键字猜测：缓存记录名称与是否电影
            cached_supply = cacheman["tmdb_supply"].get(name)
            if cached_supply:
                cache_name, is_movie = cached_supply
            else:
                cache_name, is_movie = self.__search_engine(name)
                # 仅缓存有结果的关键字
                if cache_name:
                    cacheman["tmdb_supply"][name] = (cache_name, is_movie)
            if cache_name:
                log.info(f"【Meta】开始辅助查询：{cache_name} ...")
                if is_movie:
                    file_media_info = self.__search_tmdb(file_media_name=cache_name, search_type=MediaType.MOVIE)
                else:
                    file_media_info = self.__search_multi_tmdb(serach_api, file_media_name=cache_name)
        # 补充全量信息
        if file_media_info and not file_media_info.get("genres"):
            file_media_info = self.get_tmdb_info(mtype=file_media_info.get("media_type"),
                                                 tmdbid=file_media_info.get("id"),
                                                 to_chinese=chinese,
                                                 append_to_response=append_to_response)
        # 保存到缓存
        if file_media_info is not None:
            self.__insert_media_cache(media_key=media_key,
                                      file_media_info=file_media_info)
        return file_media_info

        
    # 根据tmdb_info查询结果进行季集修正
    def fix_file_season_by_tmdb_info(self, meta_info: MetaBase):

        tmdb_info = meta_info.tmdb_info
        if not tmdb_info or not meta_info or meta_info.type == MediaType.MOVIE:
            return

        # 当前剧集的大于1季
        if tmdb_info.number_of_seasons > 1:
            search_name = meta_info.get_name()
            # 搜索结果中含有别名，表明做过名称修正
            if tmdb_info.get('alias'):
                alias = tmdb_info.get('alias')
                if search_name != alias:
                    if StringUtils.is_alpha_numeric_punct(alias):
                        meta_info.en_name = alias
                    else:
                        meta_info.cn_name = alias
                    left_str = search_name.replace(alias, '').strip()
                    if left_str and left_str.isdigit():
                        meta_info.begin_season = int(left_str)

            # 未识别出季集信息（季号 0 为特别篇，属于已识别）
            if meta_info.begin_season is None:
                if meta_info.cn_name and tmdb_info.name != meta_info.cn_name:
                    self._fix_when_name_different(meta_info, tmdb_info)
                elif '篇' in meta_info.rev_string:
                    self._fix_when_has_season_name(meta_info, tmdb_info)
                    return
        
        # 季集数调整
        self._try_adjust_season_info(meta_info)
    
    # 名称信息不同
    def _fix_when_name_different(self, meta_info, tmdb_info):

        # 移除元文件名中的中文名和英文名
        cn_name = meta_info.cn_name.replace(tmdb_info.name,'')
        if meta_info.en_name:
            cn_name = cn_name.replace(meta_info.en_name, '')
        
        # 如果没有剩余部分，则不用修正
        if not cn_name:
            return

        try:
            x = StringUtils.cn_to_number(cn_name)
            if x <= 1 or x > tmdb_info.number_of_seasons:
                return
            x = int(x)
            # 找到对应季集信息，检查年份是否匹配
            if meta_info.year:
                match_season = next(filter(lambda t: t.season_number == x and t.air_date.startswith(meta_info.year), tmdb_info.seasons), None)
                if match_season:
                    meta_info.begin_season = match_season.season_number
                    # 集数修正
                    if meta_info.end_episode and meta_info.end_episode - meta_info.begin_episode > match_season.episode_count:
                        meta_info.end_episode = None
                    return
                match_season = next(filter(lambda t: t.air_date.startswith(meta_info.year), tmdb_info.seasons), None)
                if match_season:
                    meta_info.begin_season = match_season.season_number
                    # 集数修正
                    if meta_info.end_episode and meta_info.end_episode - meta_info.begin_episode > match_season.episode_count:
                        meta_info.end_episode = None
                    elif meta_info.begin_episode and meta_info.begin_episode > match_season.episode_count:
                        pre_total = sum(x.episode_count for x in filter(lambda t: t.season_number > 0 and t.season_number < match_season.season_number, tmdb_info.seasons))
                        meta_info.begin_episode -= pre_total
                    return
            else:
                meta_info.begin_season = x
        except:
            if '篇' in meta_info.rev_string:
                self._fix_when_has_season_name(meta_info, tmdb_info)
            return

    # 名称中包含季名称
    def _fix_when_has_season_name(self, meta_info, tmdb_info):
        rev_string = meta_info.rev_string
        if StringUtils.contain_traditional_chinese(meta_info.rev_string):
            rev_string = zhconv.convert(meta_info.rev_string, "zh-hans")

        match_season = next(filter(lambda t: t.name in rev_string, tmdb_info.seasons), None)
        if match_season:
            meta_info.begin_season = match_season.season_number
            # 集数修正
            if meta_info.end_episode and meta_info.end_episode - meta_info.begin_episode > match_season.episode_count:
                meta_info.end_episode = None
            elif meta_info.begin_episode and meta_info.begin_episode > match_season.episode_count:
                pre_total = sum(x.episode_count for x in filter(lambda t: t.season_number > 0 and t.season_number < match_season.season_number, tmdb_info.seasons))
                meta_info.begin_episode -= pre_total
   
    def _try_adjust_season_info(self, media_info: MetaBase):
        """
        如果集数大于当前季，则把集数减去当前季的总集数，季数+1
        """
        if media_info.type == MediaType.MOVIE or not media_info:
            return
        # 季号 0 为特别篇，仅在名称中没有特别篇标识时才按第1季处理
        rev_string = (media_info.rev_string or "").lower()
        if media_info.begin_season is None \
            or (media_info.begin_season == 0
                and not any(key in rev_string for key in ('s00', '第0季', '第零季', '特别篇'))):
            media_info.begin_season = 1

        if not media_info.begin_episode or not media_info.tmdb_info:
            return
        
        tmdb_info = media_info.tmdb_info
        season_count = len(tmdb_info.seasons)
        if season_count <= 0:
            return
        
        if season_count == 1:
            # 当季全集
            if self._is_all_season(tmdb_info.seasons[0], media_info.begin_episode, media_info.end_episode):
                media_info.begin_episode = None
                media_info.end_episode = None
            return
        
        # 资源发布时间
        data_pubtime = StringUtils.str_to_datetime(media_info.pubdate)
        if not data_pubtime:
            return

        # 季集信息不匹配修正
        while True:
            match_season = next(filter(lambda x: x.season_number == media_info.begin_season, tmdb_info.seasons), None)
            if not match_season:
                return
            if media_info.begin_episode <= match_season.episode_count:
                # 当季全集
                if self._is_all_season(match_season, media_info.begin_episode, media_info.end_episode):
                    media_info.begin_episode = None
                    media_info.end_episode = None
                elif not media_info.end_season and media_info.end_episode \
                    and tmdb_info.number_of_seasons and tmdb_info.number_of_seasons > media_info.begin_season \
                    and media_info.begin_episode == 1 and media_info.end_episode > match_season.episode_count:
                    # 可能多季集合，尝试下探
                    episode_count = media_info.end_episode - match_season.episode_count
                    ss = media_info.begin_season + 1
                    next_season = next(filter(lambda x: x.season_number == ss, tmdb_info.seasons), None)
                    while next_season:
                        air_date = StringUtils.str_to_datetime(next_season.air_date)
                        # 资源发布时间大于剧集发布时间
                        if not air_date or air_date > data_pubtime:
                            break
                        episode_count -= next_season.episode_count
                        if episode_count == 0:
                            media_info.end_season = ss
                            media_info.begin_episode = None
                            media_info.end_episode = None
                            break
                        if episode_count < 0:
                            break
                        # 还有剩余集数，继续下探
                        ss += 1
                        next_season = next(filter(lambda x: x.season_number == ss, tmdb_info.seasons), None)
                return
            # 是否有下一季
            next_season = next(filter(lambda x: x.season_number == match_season.season_number + 1, tmdb_info.seasons), None)
            if not next_season:
                return
            air_date = StringUtils.str_to_datetime(next_season.air_date)
            # 资源发布时间大于剧集发布时间
            if not air_date or air_date > data_pubtime:
                return
            # 如果有下一季则下推
            media_info.begin_season = match_season.season_number + 1
            media_info.begin_episode -= match_season.episode_count
            if media_info.end_episode:
                media_info.end_episode -= match_season.episode_count

    def _is_all_season(self, season_info, file_begin_episode: int, file_end_episode: int) -> bool:
        """
        是否为该季全集
        """
        if not file_begin_episode or not file_end_episode or not season_info:
            return False
        return file_begin_episode == 1 and file_end_episode == season_info.episode_count


    def __insert_media_cache(self, media_key, file_media_info):
        """
        将TMDB信息插入缓存
        """
        meta_helper = MetaHelper()
        if file_media_info:
            # 缓存标题
            cache_title = file_media_info.get(
                "title") if file_media_info.get(
                "media_type") == MediaType.MOVIE else file_media_info.get("name")
            # 缓存年份
            cache_year = file_media_info.get('release_date') if file_media_info.get(
                "media_type") == MediaType.MOVIE else file_media_info.get('first_air_date')
            if cache_year:
                cache_year = cache_year[:4]
            meta_helper.update_meta_data({
                media_key: {
                    "id": file_media_info.get("id"),
                    "type": file_media_info.get("media_type"),
                    "year": cache_year,
                    "title": cache_title,
                    "poster_path": file_media_info.get("poster_path"),
                    "backdrop_path": file_media_info.get("backdrop_path"),
                    "alias": file_media_info.get("alias")
                }
            })
        else:
            meta_helper.update_meta_data({media_key: {'id': 0}})

    def get_media_info_on_files(self,
                                file_list,
                                tmdb_info=None,
                                media_type=None,
                                season=None,
                                episode_format: EpisodeFormat = None,
                                chinese=True,
                                append_to_response=None):
        """
        根据文件清单，搜刮TMDB信息，用于文件名称的识别
        :param file_list: 文件清单，如果是列表也可以是单个文件，也可以是一个目录
        :param tmdb_info: 如有传入TMDB信息则以该TMDB信息赋于所有文件，否则按名称从TMDB搜索，用于手工识别时传入
        :param media_type: 媒体类型：电影、电视剧、动漫，如有传入以该类型赋于所有文件，否则按名称从TMDB搜索并识别
        :param season: 季号，如有传入以该季号赋于所有文件，否则从名称中识别
        :param episode_format: EpisodeFormat
        :param language: 语言
        :param chinese: 原标题为英文时是否从别名中搜索中文名称
        :param append_to_response: 附加信息
        :return: 带有TMDB信息的每个文件对应的MetaInfo对象字典
        """

        # 返回结果
        return_media_infos = {}
        
        meta_helper = MetaHelper()
        serach_api = Search()

        rmt_match_mode = self.get_rmt_match_mode()

        # 不是list的转为list
        if not isinstance(file_list, list):
            file_list = [file_list]
        # 遍历每个文件，看得出来的名称是不是不一样，不一样的先搜索媒体信息
        for file_path in file_list:
            try:
                if not os.path.exists(file_path):
                    log.warn(f"【Meta】{file_path} 不存在")
                    continue
                # 解析媒体名称
                # 先用自己的名称
                file_name = os.path.basename(file_path)
                parent_name = os.path.basename(os.path.dirname(file_path))
                parent_parent_name = os.path.basename(PathUtils.get_parent_paths(file_path, 2))
                # 过滤掉蓝光原盘目录下的子文件
                if not os.path.isdir(file_path) and PathUtils.get_bluray_dir(file_path):
                    log.info(f"【Meta】{file_path} 跳过蓝光原盘文件：")
                    continue
                # 没有自带TMDB信息
                if not tmdb_info:
                    # 识别名称
                    meta_info = MetaInfo(title=file_name)
                    # 识别不到则使用上级的名称
                    if not meta_info.get_name() or not meta_info.year:
                        parent_info = MetaInfo(parent_name)
                        if not parent_info.get_name() or not parent_info.year:
                            parent_parent_info = MetaInfo(parent_parent_name)
                            parent_info.type = parent_parent_info.type if parent_parent_info.type and parent_info.type != MediaType.TV else parent_info.type
                            parent_info.cn_name = parent_parent_info.cn_name if parent_parent_info.cn_name else parent_info.cn_name
                            parent_info.en_name = parent_parent_info.en_name if parent_parent_info.en_name else parent_info.en_name
                            parent_info.year = parent_parent_info.year if parent_parent_info.year else parent_info.year
                            parent_info.begin_season = NumberUtils.max_ele(parent_info.begin_season,
                                                                           parent_parent_info.begin_season)
                        if not meta_info.get_name():
                            meta_info.cn_name = parent_info.cn_name
                            meta_info.en_name = parent_info.en_name
                        if not meta_info.year:
                            meta_info.year = parent_info.year
                        if parent_info.type and parent_info.type == MediaType.TV \
                                and meta_info.type != MediaType.TV:
                            meta_info.type = parent_info.type
                        if meta_info.type == MediaType.TV:
                            meta_info.begin_season = NumberUtils.max_ele(parent_info.begin_season,
                                                                         meta_info.begin_season)
                    if not meta_info.get_name() or not meta_info.type:
                        log.warn(f"【Rmt】{meta_info.org_string} 未识别出有效信息！")
                        continue
                    # 区配缓存及TMDB
                    media_key = self.__make_cache_key(meta_info)
                    if not meta_helper.get_meta_data_by_key(media_key):
                        # 没有缓存数据
                        file_media_info = self.__search_tmdb(file_media_name=meta_info.get_name(),
                                                             first_media_year=meta_info.year,
                                                             search_type=meta_info.type,
                                                             media_year=meta_info.year,
                                                             season_number=meta_info.begin_season)
                        if not file_media_info and rmt_match_mode == MatchMode.NORMAL:
                            # 去掉年份再查一次，有可能是年份错误
                            file_media_info = self.__search_tmdb(file_media_name=meta_info.get_name(),
                                                                 search_type=meta_info.type)
                        if not file_media_info and self._search_keyword:
                            # 关键字猜测：缓存记录名称与是否电影
                            cached_supply = cacheman["tmdb_supply"].get(meta_info.get_name())
                            if cached_supply:
                                cache_name, is_movie = cached_supply
                            else:
                                cache_name, is_movie = self.__search_engine(meta_info.get_name())
                                # 仅缓存有结果的关键字
                                if cache_name:
                                    cacheman["tmdb_supply"][meta_info.get_name()] = (cache_name, is_movie)
                            if cache_name:
                                log.info(f"【Meta】开始辅助查询：{cache_name} ...")
                                if is_movie:
                                    file_media_info = self.__search_tmdb(file_media_name=cache_name,
                                                                         search_type=MediaType.MOVIE)
                                else:
                                    file_media_info = self.__search_multi_tmdb(serach_api, file_media_name=cache_name)
                        # 补全TMDB信息
                        if file_media_info and not file_media_info.get("genres"):
                            file_media_info = self.get_tmdb_info(mtype=file_media_info.get("media_type"),
                                                                 tmdbid=file_media_info.get("id"),
                                                                 to_chinese=chinese,
                                                                 append_to_response=append_to_response)
                        # 保存到缓存
                        if file_media_info is not None:
                            self.__insert_media_cache(media_key=media_key,
                                                      file_media_info=file_media_info)
                    else:
                        # 使用缓存信息
                        cache_info = meta_helper.get_meta_data_by_key(media_key)
                        if cache_info.get("id"):
                            file_media_info = self.get_tmdb_info(mtype=cache_info.get("type"),
                                                                 tmdbid=cache_info.get("id"),
                                                                 to_chinese=chinese,
                                                                 append_to_response=append_to_response)
                        else:
                            # 缓存为未识别
                            file_media_info = None
                    # 赋值TMDB信息
                    meta_info.set_tmdb_info(file_media_info)
                    self.fix_file_season_by_tmdb_info(meta_info)
                # 自带TMDB信息
                else:
                    meta_info = MetaInfo(title=file_name, mtype=media_type)
                    meta_info.set_tmdb_info(tmdb_info)
                    self.fix_file_season_by_tmdb_info(meta_info)
                    # 季号 0 为特别篇，需与未指定季（空值）区分
                    if season not in (None, "") and meta_info.type != MediaType.MOVIE:
                        meta_info.begin_season = int(season)
                    if episode_format:
                        begin_ep, end_ep, part = episode_format.split_episode(file_name)
                        if begin_ep is not None:
                            meta_info.begin_episode = begin_ep
                            meta_info.part = part
                        if end_ep is not None:
                            meta_info.end_episode = end_ep
                    # 加入缓存
                    self._save_rename_cache(file_name, tmdb_info)
                # 按文件路程存储
                return_media_infos[file_path] = meta_info
            except Exception as err:
                print(str(err))
                log.error(f"【Rmt】发生错误：{err!s} - {traceback.format_exc()}")
        # 循环结束
        return return_media_infos

    def __dict_tmdbpersons(self, infos, chinese=True):
        """
        TMDB人员信息转为字典
        """
        if not infos:
            return []
        ret_infos = []
        for info in infos:
            if chinese:
                name = self._get_tmdbperson_chinese_name(person_id=info.get("id")) or info.get("name")
            else:
                name = info.get("name")
            tmdbid = info.get("id")
            image = Config().get_tmdbimage_url(info.get("profile_path"), prefix="h632") \
                if info.get("profile_path") else ""
            ret_infos.append({
                "id": tmdbid,
                "name": name,
                "role": info.get("name") if info.get("name") != name else "",
                "image": image
            })
        return ret_infos
    
    @staticmethod
    def __dict_dbinfos(infos, mtype=None, poster_filter=False):

        if not infos:
            return []
        
        ret_infos = []
        for info in infos:

            image = ''
            pic_info = info.get('pic')
            if pic_info:
                image = pic_info.get('normal') if pic_info.get('normal') else pic_info.get('large')

            if poster_filter and not image:
                continue

            doubanId = 'DB:' + info.get('id')
            title = info.get('title')
            typestr = 'TV' if info.get('type') == 'tv' else 'MOV'
            media_type = '电影' if typestr == 'MOV' else '剧集'
            vote = info.get('rating', {}).get('value', 0)
            overview = info.get('card_subtitle')

            ret_infos.append({
                'id': doubanId,
                'orgid': doubanId,
                'tmdbid': doubanId,
                'title': title,
                'type': typestr,
                'media_type': media_type,
                'vote': vote,
                'image': image,
                'overview': overview
            })


        return ret_infos

    @staticmethod
    def __dict_tmdbinfos(infos, mtype=None, poster_filter=False):
        """
        TMDB电影信息转为字典
        """
        if not infos:
            return []
        ret_infos = []
        for info in infos:
            tmdbid = info.get("id")
            vote = round(float(info.get("vote_average")), 1) if info.get("vote_average") else 0,
            image = Config().get_tmdbimage_url(info.get("poster_path"))
            if poster_filter and not image:
                continue
            overview = info.get("overview")
            if mtype:
                media_type = mtype.value
                year = info.get("release_date")[0:4] if info.get(
                    "release_date") and mtype == MediaType.MOVIE else info.get(
                    "first_air_date")[0:4] if info.get(
                    "first_air_date") else ""
                typestr = 'MOV' if mtype == MediaType.MOVIE else 'TV'
                title = info.get("title") if mtype == MediaType.MOVIE else info.get("name")
            else:
                media_type = MediaType.MOVIE.value if info.get("media_type") == "movie" else MediaType.TV.value
                year = info.get("release_date")[0:4] if info.get("release_date") and info.get(
                    "media_type") == "movie" else info.get(
                    "first_air_date")[0:4] if info.get(
                    "first_air_date") else ""
                typestr = 'MOV' if info.get("media_type") == "movie" else 'TV'
                title = info.get("title") if info.get("media_type") == "movie" else info.get("name")

            if typestr == 'TV' and len(info.get('genre_ids')) > 0 and 16 in info.get('genre_ids'):
                typestr = 'ANI'
                media_type = MediaType.ANIME.value

            ret_infos.append({
                'id': tmdbid,
                'orgid': tmdbid,
                'tmdbid': tmdbid,
                'title': title,
                'type': typestr,
                'media_type': media_type,
                'year': year,
                'vote': vote,
                'image': image,
                'overview': overview
            })

        return ret_infos

    def get_tmdb_hot_movies(self, page=1):
        """
        获取热门电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        return self.__dict_tmdbinfos(Movie().popular(page), MediaType.MOVIE)

    def get_tmdb_hot_tvs(self, page=1):
        """
        获取热门电视剧
        :param page: 第几页
        :return: TMDB信息列表
        """
        return self.__dict_tmdbinfos(TV().popular(page), MediaType.TV)

    def get_tmdb_new_movies(self, page=1):
        """
        获取最新电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        return self.__dict_tmdbinfos(Movie().now_playing(page), MediaType.MOVIE)

    def get_tmdb_new_tvs(self, page=1):
        """
        获取最新电视剧
        :param page: 第几页
        :return: TMDB信息列表
        """
        return self.__dict_tmdbinfos(TV().on_the_air(page), MediaType.TV)

    def get_tmdb_upcoming_movies(self, page):
        """
        获取即将上映电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        return self.__dict_tmdbinfos(Movie().upcoming(page), MediaType.MOVIE)

    def get_tmdb_trending_all_week(self, page=1):
        """
        获取趋势榜单
        :param page: 第几页
        :return: TMDB信息列表
        """
        return self.__dict_tmdbinfos(Trending().all_week(page=page))

    def get_tmdb_trending_movie_week(self, page=1):
        """
        获取本周电影趋势榜单
        :param page: 第几页
        :return: TMDB信息列表
        """
        return self.__dict_tmdbinfos(Trending().movie_week(page=page))

    def get_tmdb_trending_tv_week(self, page=1):
        """
        获取本周电视剧趋势榜单
        :param page: 第几页
        :return: TMDB信息列表
        """
        return self.__dict_tmdbinfos(Trending().tv_week(page=page))
    
    def __get_tmdb_movie_detail(self, tmdbid, append_to_response=None, language=None):
        """
        获取电影的详情
        :param tmdbid: TMDB ID
        :return: TMDB信息
        """
        """
        {
          "adult": false,
          "backdrop_path": "/r9PkFnRUIthgBp2JZZzD380MWZy.jpg",
          "belongs_to_collection": {
            "id": 94602,
            "name": "穿靴子的猫（系列）",
            "poster_path": "/anHwj9IupRoRZZ98WTBvHpTiE6A.jpg",
            "backdrop_path": "/feU1DWV5zMWxXUHJyAIk3dHRQ9c.jpg"
          },
          "budget": 90000000,
          "genres": [
            {
              "id": 16,
              "name": "动画"
            },
            {
              "id": 28,
              "name": "动作"
            },
            {
              "id": 12,
              "name": "冒险"
            },
            {
              "id": 35,
              "name": "喜剧"
            },
            {
              "id": 10751,
              "name": "家庭"
            },
            {
              "id": 14,
              "name": "奇幻"
            }
          ],
          "homepage": "",
          "id": 315162,
          "imdb_id": "tt3915174",
          "original_language": "en",
          "original_title": "Puss in Boots: The Last Wish",
          "overview": "时隔11年，臭屁自大又爱卖萌的猫大侠回来了！如今的猫大侠（安东尼奥·班德拉斯 配音），依旧幽默潇洒又不拘小节、数次“花式送命”后，九条命如今只剩一条，于是不得不请求自己的老搭档兼“宿敌”——迷人的软爪妞（萨尔玛·海耶克 配音）来施以援手来恢复自己的九条生命。",
          "popularity": 8842.129,
          "poster_path": "/rnn30OlNPiC3IOoWHKoKARGsBRK.jpg",
          "production_companies": [
            {
              "id": 33,
              "logo_path": "/8lvHyhjr8oUKOOy2dKXoALWKdp0.png",
              "name": "Universal Pictures",
              "origin_country": "US"
            },
            {
              "id": 521,
              "logo_path": "/kP7t6RwGz2AvvTkvnI1uteEwHet.png",
              "name": "DreamWorks Animation",
              "origin_country": "US"
            }
          ],
          "production_countries": [
            {
              "iso_3166_1": "US",
              "name": "United States of America"
            }
          ],
          "release_date": "2022-12-07",
          "revenue": 260725470,
          "runtime": 102,
          "spoken_languages": [
            {
              "english_name": "English",
              "iso_639_1": "en",
              "name": "English"
            },
            {
              "english_name": "Spanish",
              "iso_639_1": "es",
              "name": "Español"
            }
          ],
          "status": "Released",
          "tagline": "",
          "title": "穿靴子的猫2",
          "video": false,
          "vote_average": 8.614,
          "vote_count": 2291
        }
        """
        movie_api = Movie()
        self.__set_language(movie_api, language)
        try:
            log.info(f"【Meta】正在查询TMDB电影：{tmdbid} ...")
            tmdbinfo = movie_api.details(tmdbid, append_to_response)
            if tmdbinfo:
                log.info(f"【Meta】{tmdbid} 查询结果：{tmdbinfo.get('title')}")
            return tmdbinfo or {}
        except Exception as e:
            print(str(e))
            return None

    def __get_tmdb_tv_detail(self, tmdbid, append_to_response=None, language=None):
        """
        获取电视剧的详情
        :param tmdbid: TMDB ID
        :return: TMDB信息
        """
        """
        {
          "adult": false,
          "backdrop_path": "/uDgy6hyPd82kOHh6I95FLtLnj6p.jpg",
          "created_by": [
            {
              "id": 35796,
              "credit_id": "5e84f06a3344c600153f6a57",
              "name": "Craig Mazin",
              "gender": 2,
              "profile_path": "/uEhna6qcMuyU5TP7irpTUZ2ZsZc.jpg"
            },
            {
              "id": 1295692,
              "credit_id": "5e84f03598f1f10016a985c0",
              "name": "Neil Druckmann",
              "gender": 2,
              "profile_path": "/bVUsM4aYiHbeSYE1xAw2H5Z1ANU.jpg"
            }
          ],
          "episode_run_time": [],
          "first_air_date": "2023-01-15",
          "genres": [
            {
              "id": 18,
              "name": "剧情"
            },
            {
              "id": 10765,
              "name": "Sci-Fi & Fantasy"
            },
            {
              "id": 10759,
              "name": "动作冒险"
            }
          ],
          "homepage": "https://www.hbo.com/the-last-of-us",
          "id": 100088,
          "in_production": true,
          "languages": [
            "en"
          ],
          "last_air_date": "2023-01-15",
          "last_episode_to_air": {
            "air_date": "2023-01-15",
            "episode_number": 1,
            "id": 2181581,
            "name": "当你迷失在黑暗中",
            "overview": "在一场全球性的流行病摧毁了文明之后，一个顽强的幸存者负责照顾一个 14 岁的小女孩，她可能是人类最后的希望。",
            "production_code": "",
            "runtime": 81,
            "season_number": 1,
            "show_id": 100088,
            "still_path": "/aRquEWm8wWF1dfa9uZ1TXLvVrKD.jpg",
            "vote_average": 8,
            "vote_count": 33
          },
          "name": "最后生还者",
          "next_episode_to_air": {
            "air_date": "2023-01-22",
            "episode_number": 2,
            "id": 4071039,
            "name": "虫草变异菌",
            "overview": "",
            "production_code": "",
            "runtime": 55,
            "season_number": 1,
            "show_id": 100088,
            "still_path": "/jkUtYTmeap6EvkHI4n0j5IRFrIr.jpg",
            "vote_average": 10,
            "vote_count": 1
          },
          "networks": [
            {
              "id": 49,
              "name": "HBO",
              "logo_path": "/tuomPhY2UtuPTqqFnKMVHvSb724.png",
              "origin_country": "US"
            }
          ],
          "number_of_episodes": 9,
          "number_of_seasons": 1,
          "origin_country": [
            "US"
          ],
          "original_language": "en",
          "original_name": "The Last of Us",
          "overview": "不明真菌疫情肆虐之后的美国，被真菌感染的人都变成了可怕的怪物，乔尔（Joel）为了换回武器答应将小女孩儿艾莉（Ellie）送到指定地点，由此开始了两人穿越美国的漫漫旅程。",
          "popularity": 5585.639,
          "poster_path": "/nOY3VBFO0VnlN9nlRombnMTztyh.jpg",
          "production_companies": [
            {
              "id": 3268,
              "logo_path": "/tuomPhY2UtuPTqqFnKMVHvSb724.png",
              "name": "HBO",
              "origin_country": "US"
            },
            {
              "id": 11073,
              "logo_path": "/aCbASRcI1MI7DXjPbSW9Fcv9uGR.png",
              "name": "Sony Pictures Television Studios",
              "origin_country": "US"
            },
            {
              "id": 23217,
              "logo_path": "/kXBZdQigEf6QiTLzo6TFLAa7jKD.png",
              "name": "Naughty Dog",
              "origin_country": "US"
            },
            {
              "id": 115241,
              "logo_path": null,
              "name": "The Mighty Mint",
              "origin_country": "US"
            },
            {
              "id": 119645,
              "logo_path": null,
              "name": "Word Games",
              "origin_country": "US"
            },
            {
              "id": 125281,
              "logo_path": "/3hV8pyxzAJgEjiSYVv1WZ0ZYayp.png",
              "name": "PlayStation Productions",
              "origin_country": "US"
            }
          ],
          "production_countries": [
            {
              "iso_3166_1": "US",
              "name": "United States of America"
            }
          ],
          "seasons": [
            {
              "air_date": "2023-01-15",
              "episode_count": 9,
              "id": 144593,
              "name": "第 1 季",
              "overview": "",
              "poster_path": "/aUQKIpZZ31KWbpdHMCmaV76u78T.jpg",
              "season_number": 1
            }
          ],
          "spoken_languages": [
            {
              "english_name": "English",
              "iso_639_1": "en",
              "name": "English"
            }
          ],
          "status": "Returning Series",
          "tagline": "",
          "type": "Scripted",
          "vote_average": 8.924,
          "vote_count": 601
        }
        """
        try:
            tv_api = TV()
            self.__set_language(tv_api, language)
            log.info(f"【Meta】正在查询TMDB电视剧：{tmdbid} ...")
            tmdbinfo = tv_api.details(tmdbid, append_to_response)
            if tmdbinfo:
                log.info(f"【Meta】{tmdbid} 查询结果：{tmdbinfo.get('name')}")
            return tmdbinfo or {}
        except Exception as e:
            print(str(e))
            return None

    def get_tmdb_tv_season_detail(self, tmdbid, season: int):
        """
        获取电视剧季的详情
        :param tmdbid: TMDB ID
        :param season: 季，数字
        :return: TMDB信息
        """
        """
        {
          "_id": "5e614cd3357c00001631a6ef",
          "air_date": "2023-01-15",
          "episodes": [
            {
              "air_date": "2023-01-15",
              "episode_number": 1,
              "id": 2181581,
              "name": "当你迷失在黑暗中",
              "overview": "在一场全球性的流行病摧毁了文明之后，一个顽强的幸存者负责照顾一个 14 岁的小女孩，她可能是人类最后的希望。",
              "production_code": "",
              "runtime": 81,
              "season_number": 1,
              "show_id": 100088,
              "still_path": "/aRquEWm8wWF1dfa9uZ1TXLvVrKD.jpg",
              "vote_average": 8,
              "vote_count": 33,
              "crew": [
                {
                  "job": "Writer",
                  "department": "Writing",
                  "credit_id": "619c370063536a00619a08ee",
                  "adult": false,
                  "gender": 2,
                  "id": 35796,
                  "known_for_department": "Writing",
                  "name": "Craig Mazin",
                  "original_name": "Craig Mazin",
                  "popularity": 15.211,
                  "profile_path": "/uEhna6qcMuyU5TP7irpTUZ2ZsZc.jpg"
                },
              ],
              "guest_stars": [
                {
                  "character": "Marlene",
                  "credit_id": "63c4ca5e5f2b8d00aed539fc",
                  "order": 500,
                  "adult": false,
                  "gender": 1,
                  "id": 1253388,
                  "known_for_department": "Acting",
                  "name": "Merle Dandridge",
                  "original_name": "Merle Dandridge",
                  "popularity": 21.679,
                  "profile_path": "/lKwHdTtDf6NGw5dUrSXxbfkZLEk.jpg"
                }
              ]
            },
          ],
          "name": "第 1 季",
          "overview": "",
          "id": 144593,
          "poster_path": "/aUQKIpZZ31KWbpdHMCmaV76u78T.jpg",
          "season_number": 1
        }
        """
        try:
            log.info(f"【Meta】正在查询TMDB电视剧：{tmdbid}，季：{season} ...")
            tmdbinfo = TV().season_details(tmdbid, season)
            return tmdbinfo or {}
        except Exception as e:
            print(str(e))
            return {}

    def get_tmdb_tv_seasons_byid(self, tmdbid):
        """
        根据TMDB查询TMDB电视剧的所有季
        """
        if not tmdbid:
            return []
        return self.get_tmdb_tv_seasons(
            tv_info=self.__get_tmdb_tv_detail(
                tmdbid=tmdbid
            )
        )

    @staticmethod
    def get_tmdb_tv_seasons(tv_info):
        """
        查询TMDB电视剧的所有季
        :param tv_info: TMDB 的季信息
        :return: 带有season_number、episode_count 的每季总集数的字典列表
        """
        """
        "seasons": [
            {
              "air_date": "2006-01-08",
              "episode_count": 11,
              "id": 3722,
              "name": "特别篇",
              "overview": "",
              "poster_path": "/snQYndfsEr3Sto2jOmkmsQuUXAQ.jpg",
              "season_number": 0
            },
            {
              "air_date": "2005-03-27",
              "episode_count": 9,
              "id": 3718,
              "name": "第 1 季",
              "overview": "",
              "poster_path": "/foM4ImvUXPrD2NvtkHyixq5vhPx.jpg",
              "season_number": 1
            }
        ]
        """
        if not tv_info:
            return []
        ret_info = []
        for info in tv_info.get("seasons") or []:
            # 季号 0 为特别篇，不能用真假值判断
            if info.get("season_number") is None or not info.get("episode_count"):
                continue
            ret_info.append({
                "air_date": info.get("air_date"),
                "episode_count": info.get("episode_count"),
                "id": info.get("id"),
                "name": info.get("name"),
                "overview": info.get("overview"),
                "poster_path": Config().get_tmdbimage_url(info.get("poster_path")) if info.get("poster_path") else "",
                "season_number": info.get("season_number")
            })
        ret_info.reverse()
        return ret_info

    def get_tmdb_season_episodes(self, tmdbid, season: int):
        """
        :param: tmdbid: TMDB ID
        :param: season: 季号
        """
        """
        从TMDB的季集信息中获得某季的集信息
        """
        """
        "episodes": [
            {
              "air_date": "2023-01-15",
              "episode_number": 1,
              "id": 2181581,
              "name": "当你迷失在黑暗中",
              "overview": "在一场全球性的流行病摧毁了文明之后，一个顽强的幸存者负责照顾一个 14 岁的小女孩，她可能是人类最后的希望。",
              "production_code": "",
              "runtime": 81,
              "season_number": 1,
              "show_id": 100088,
              "still_path": "/aRquEWm8wWF1dfa9uZ1TXLvVrKD.jpg",
              "vote_average": 8,
              "vote_count": 33
            },
          ]
        """
        if not tmdbid:
            return []
        season_info = self.get_tmdb_tv_season_detail(tmdbid=tmdbid, season=season)
        if not season_info:
            return []
        ret_info = []
        for info in season_info.get("episodes") or []:
            ret_info.append({
                "air_date": info.get("air_date"),
                "episode_number": info.get("episode_number"),
                "id": info.get("id"),
                "name": info.get("name"),
                "overview": info.get("overview"),
                "production_code": info.get("production_code"),
                "runtime": info.get("runtime"),
                "season_number": info.get("season_number"),
                "show_id": info.get("show_id"),
                "still_path": Config().get_tmdbimage_url(info.get("still_path")) if info.get("still_path") else "",
                "vote_average": info.get("vote_average")
            })
        ret_info.reverse()
        return ret_info

    def get_tmdb_backdrop(self, mtype, tmdbid):
        """
        获取TMDB的背景图
        """
        if not tmdbid:
            return ""
        tmdbinfo = self.get_tmdb_info(mtype=mtype,
                                      tmdbid=tmdbid,
                                      append_to_response="images",
                                      to_chinese=False)
        if not tmdbinfo:
            return ""
        results = self.get_tmdb_backdrops(tmdbinfo=tmdbinfo, original=False)
        return results[0] if results else ""

    def get_tmdb_certification(self, tmdbid, mtype=None):
        """
        获取TMDB分级信息（电影取上映分级，剧集取内容分级）
        """
        if not tmdbid:
            return ""
        cache_key = f"{mtype}:{tmdbid}"
        cached = _certification_cache.get(cache_key)
        if cached is not None:
            return cached

        try:
            candidates = {}
            if mtype == MediaType.MOVIE:
                results = Movie().release_dates(tmdbid).get("results") or []
                for item in results:
                    country = str(item.get("iso_3166_1") or "").upper()
                    certs = [str(release.get("certification") or "").strip()
                             for release in item.get("release_dates") or []]
                    certs = [cert for cert in certs if cert]
                    if certs:
                        candidates.setdefault(country, certs[0])
            else:
                results = TV().content_ratings(tmdbid).get("results") or []
                for item in results:
                    country = str(item.get("iso_3166_1") or "").upper()
                    rating = str(item.get("rating") or "").strip()
                    if rating:
                        candidates.setdefault(country, rating)

            certification = ""
            for country in _CERTIFICATION_COUNTRIES:
                if candidates.get(country):
                    certification = candidates[country]
                    break
            if not certification and candidates:
                certification = next(iter(candidates.values()))
        except Exception as err:
            log.error(f"【Meta】获取TMDB分级信息失败：{tmdbid} {err!s}")
            certification = ""

        _certification_cache[cache_key] = certification
        return certification

    @staticmethod
    def get_tmdb_logo(tmdbinfo):
        """
        获取TMDB标题徽标（清版 Logo）地址
        """
        if not tmdbinfo:
            return ""
        logos = (tmdbinfo.get("images") or {}).get("logos") or []
        logos = [logo for logo in logos if logo.get("file_path")]
        if not logos:
            return ""

        def logo_rank(logo):
            lang = str(logo.get("iso_639_1") or "").lower()
            if lang in ("zh", "cn", "zh-cn", "zh-hans", "zh-hant"):
                lang_rank = 0
            elif lang == "en":
                lang_rank = 1
            elif lang:
                lang_rank = 2
            else:
                lang_rank = 3
            file_path = str(logo.get("file_path") or "").lower()
            # SVG 矢量优先，其次按投票数排序
            svg_rank = 0 if file_path.endswith(".svg") else 1
            vote = float(logo.get("vote_average") or 0)
            return lang_rank, svg_rank, -vote

        best = sorted(logos, key=logo_rank)[0]
        return Config().get_tmdbimage_url(best.get("file_path"), prefix="original")

    @staticmethod
    def get_tmdb_backdrops(tmdbinfo, original=True):
        """
        获取TMDB的背景图
        """
        """
        {
          "backdrops": [
            {
              "aspect_ratio": 1.778,
              "height": 2160,
              "iso_639_1": "en",
              "file_path": "/qUroDlCDUMwRWbkyjZGB9THkMgZ.jpg",
              "vote_average": 5.312,
              "vote_count": 1,
              "width": 3840
            },
            {
              "aspect_ratio": 1.778,
              "height": 2160,
              "iso_639_1": "en",
              "file_path": "/iyxvxEQIfQjzJJTfszZxmH5UV35.jpg",
              "vote_average": 0,
              "vote_count": 0,
              "width": 3840
            },
            {
              "aspect_ratio": 1.778,
              "height": 720,
              "iso_639_1": "en",
              "file_path": "/8SRY6IcMKO1E5p83w7bjvcqklp9.jpg",
              "vote_average": 0,
              "vote_count": 0,
              "width": 1280
            },
            {
              "aspect_ratio": 1.778,
              "height": 1080,
              "iso_639_1": "en",
              "file_path": "/erkJ7OxJWFdLBOcn2MvIdhTLHTu.jpg",
              "vote_average": 0,
              "vote_count": 0,
              "width": 1920
            }
          ]
        }
        """
        if not tmdbinfo:
            return []
        prefix_url = Config().get_tmdbimage_url(r"%s", prefix="original") \
            if original else Config().get_tmdbimage_url(r"%s")
        backdrops = tmdbinfo.get("images", {}).get("backdrops") or []
        result = [prefix_url % backdrop.get("file_path") for backdrop in backdrops]
        result.append(prefix_url % tmdbinfo.get("backdrop_path"))
        return result

    @staticmethod
    def get_tmdb_season_episodes_num(tv_info, season: int):
        """
        从TMDB的季信息中获得具体季有多少集
        :param season: 季号，数字
        :param tv_info: 已获取的TMDB季的信息
        :return: 该季的总集数
        """
        if not tv_info:
            return 0
        seasons = tv_info.get("seasons")
        if not seasons:
            return 0
        for sea in seasons:
            if sea.get("season_number") == int(season):
                return int(sea.get("episode_count"))
        return 0

    @staticmethod
    def __dict_media_crews(crews):
        """
        字典化媒体工作人员
        """
        return [{
            "id": crew.get("id"),
            "gender": crew.get("gender"),
            "known_for_department": crew.get("known_for_department"),
            "name": crew.get("name"),
            "original_name": crew.get("original_name"),
            "popularity": crew.get("popularity"),
            "image": Config().get_tmdbimage_url(crew.get("profile_path"), prefix="h632"),
            "credit_id": crew.get("credit_id"),
            "department": crew.get("department"),
            "job": crew.get("job"),
            "profile": 'https://www.themoviedb.org/person/{}'.format(crew.get('id'))
        } for crew in crews or []]

    @staticmethod
    def __dict_media_casts(casts):
        """
        字典化媒体演职人员
        """
        return [{
            "id": cast.get("id"),
            "gender": cast.get("gender"),
            "known_for_department": cast.get("known_for_department"),
            "name": cast.get("name"),
            "original_name": cast.get("original_name"),
            "popularity": cast.get("popularity"),
            "image": Config().get_tmdbimage_url(cast.get("profile_path"), prefix="h632"),
            "cast_id": cast.get("cast_id"),
            "role": cast.get("character"),
            "credit_id": cast.get("credit_id"),
            "order": cast.get("order"),
            "profile": 'https://www.themoviedb.org/person/{}'.format(cast.get('id'))
        } for cast in casts or []]

    @staticmethod
    def get_tmdb_directors_actors(tmdbinfo):
        """
        查询导演和演员
        :param tmdbinfo: TMDB元数据
        :return: 导演列表，演员列表
        """
        """
        "cast": [
          {
            "adult": false,
            "gender": 2,
            "id": 3131,
            "known_for_department": "Acting",
            "name": "Antonio Banderas",
            "original_name": "Antonio Banderas",
            "popularity": 60.896,
            "profile_path": "/iWIUEwgn2KW50MssR7tdPeFoRGW.jpg",
            "cast_id": 2,
            "character": "Puss in Boots (voice)",
            "credit_id": "6052480e197de4006bb47b9a",
            "order": 0
          }
        ],
        "crew": [
          {
            "adult": false,
            "gender": 2,
            "id": 5524,
            "known_for_department": "Production",
            "name": "Andrew Adamson",
            "original_name": "Andrew Adamson",
            "popularity": 9.322,
            "profile_path": "/qqIAVKAe5LHRbPyZUlptsqlo4Kb.jpg",
            "credit_id": "63b86b2224b33300a0585bf1",
            "department": "Production",
            "job": "Executive Producer"
          }
        ]
        """
        if not tmdbinfo:
            return [], []
        _credits = tmdbinfo.get("credits")
        if not _credits:
            return [], []
        directors = []
        actors = []
        for cast in MediaService.__dict_media_casts(_credits.get("cast")):
            if cast.get("known_for_department") == "Acting":
                actors.append(cast)
        for crew in MediaService.__dict_media_crews(_credits.get("crew")):
            if crew.get("job") == "Director":
                directors.append(crew)
        return directors, actors

    def get_tmdb_cats(self, mtype, tmdbid):
        """
        获取TMDB的演员列表
        :param: mtype: 媒体类型
        :param: tmdbid: TMDBID
        """
        try:
            if mtype == MediaType.MOVIE:
                return self.__dict_media_casts(Movie().credits(tmdbid).get("cast"))
            else:
                return self.__dict_media_casts(TV().credits(tmdbid).get("cast"))
        except Exception as err:
            print(str(err))
        return []

    @staticmethod
    def get_tmdb_genres_names(tmdbinfo):
        """
        从TMDB数据中获取风格名称
        """
        """
        "genres": [
            {
              "id": 16,
              "name": "动画"
            },
            {
              "id": 28,
              "name": "动作"
            },
            {
              "id": 12,
              "name": "冒险"
            },
            {
              "id": 35,
              "name": "喜剧"
            },
            {
              "id": 10751,
              "name": "家庭"
            },
            {
              "id": 14,
              "name": "奇幻"
            }
          ]
        """
        if not tmdbinfo:
            return ""
        genres = tmdbinfo.get("genres") or []
        genres_list = [genre.get("name") for genre in genres]
        return genres_list if genres_list else []

    def get_tmdb_en_title(self, media_info):
        """
        获取TMDB的英文名称
        """
        tmdb_info = media_info.tmdb_info
        if not tmdb_info:
            tmdb_info = self.get_tmdb_info(mtype=media_info.type,
                                        tmdbid=media_info.tmdb_id,
                                        language="en",
                                        to_chinese=False)
        if tmdb_info:
            return tmdb_info.get("title") if media_info.type == MediaType.MOVIE else tmdb_info.get("name")
        return None

    def get_episode_title(self, media_info):
        """
        获取剧集的标题
        """
        if media_info.type == MediaType.MOVIE:
            return None

        if media_info.tmdb_id:
            if not media_info.begin_episode:
                return None
            episodes = self.get_tmdb_season_episodes(tmdbid=media_info.tmdb_id,
                                                     season=int(media_info.get_season_seq()))
            for episode in episodes:
                if episode.get("episode_number") == media_info.begin_episode:
                    return episode.get("name")
        return None

    def get_movie_similar(self, tmdbid, page=1):
        """
        查询类似电影
        """
        try:
            movies = Movie().similar(movie_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(movies, MediaType.MOVIE)
        except Exception as e:
            print(str(e))
            return []

    def get_movie_recommendations(self, tmdbid, page=1):
        """
        查询电影关联推荐
        """
        try:
            # 豆瓣
            if str(tmdbid).startswith("DB:"):
                if page > 1:
                    return []
                doubanid = tmdbid[3:].split(',')[0]
                movies = DoubanApi().movie_recommendations(doubanid)
                return self.__dict_dbinfos(movies)

            movies = Movie().recommendations(movie_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(movies, MediaType.MOVIE)
        except Exception as e:
            print(str(e))
            return []

    def get_tv_similar(self, tmdbid, page=1):
        """
        查询类似电视剧
        """
        try:
            tvs = TV().similar(tv_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(tvs, MediaType.TV)
        except Exception as e:
            print(str(e))
            return []

    def get_tv_recommendations(self, tmdbid, page=1):
        """
        查询电视剧关联推荐
        """
        try:
            # 豆瓣
            if str(tmdbid).startswith("DB:"):
                if page > 1:
                    return []
                doubanid = tmdbid[3:].split(',')[0]
                tvs = DoubanApi().tv_recommendations(doubanid)
                return self.__dict_dbinfos(tvs)
            
            tvs = TV().recommendations(tv_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(tvs, MediaType.TV)
        except Exception as e:
            print(str(e))
            return []

    def get_tmdb_discover(self, mtype, params=None, page=1):
        """
        浏览电影、电视剧（复杂过滤条件）
        """
        try:
            if mtype == MediaType.MOVIE:
                movies = Discover().discover_movies(params=params, page=page)
                return self.__dict_tmdbinfos(infos=movies, mtype=mtype, poster_filter=True)
            elif mtype == MediaType.TV or mtype == MediaType.ANIME:
                tvs = Discover().discover_tv_shows(params=params, page=page)
                return self.__dict_tmdbinfos(infos=tvs, mtype=mtype, poster_filter=True)
        except Exception as e:
            print(str(e))
        return []

    def get_tmdb_discover_movies_pages(self, params=None):
        """
        获取电影浏览的总页数
        """
        try:
            return Discover().discover_movies_pages(params=params)
        except Exception as e:
            print(str(e))
        return 0

    def get_person_medias(self, personid, mtype=None, page=1):
        """
        查询人物相关影视作品
        """
        try:
            result = []
            # 豆瓣人物(姓名或id)
            if str(personid).startswith("DB:"):
                douban_api = DoubanApi()
                personid = personid[3:].split(',')[0]
                if personid.isdigit():
                    movies = douban_api.celebrity_works(personid).get("works") or []
                    # celebrity_works 接口返回结构多了一层subject
                    movies = [x.get("subject") for x in movies]
                else:
                    movies = douban_api.movie_search(personid).get("subjects") or []
                if movies:
                    for item in movies:
                        movie_item = self.__convert_douban_stuct_to_tmdb(item)
                        result.append(movie_item)
            else:
                person_proxy = Person()
                if mtype == MediaType.MOVIE:
                    movies = person_proxy.movie_credits(person_id=personid) or []
                    result = self.__dict_tmdbinfos(movies, mtype)
                elif mtype:
                    tvs = person_proxy.tv_credits(person_id=personid) or []
                    result = self.__dict_tmdbinfos(tvs, mtype)
                else:
                    medias = person_proxy.combined_credits(person_id=personid) or []
                    result = self.__dict_tmdbinfos(medias)
            if result:
                return result[(page - 1) * 20: page * 20]
        except Exception as e:
            print(str(e))
        return []
    
    def __convert_douban_stuct_to_tmdb(self, douban_item):
        """
        豆瓣结构转换为tmdb结构
        """
        movie_item = {}

        douban_id = 'DB:' + douban_item.get('id')                       
        movie_item['id'] = douban_id
        movie_item['orgid'] = douban_id
        movie_item['tmdbid'] = douban_id
        movie_item['title'] = douban_item.get('title')

        subtype = douban_item.get('subtype')
        if subtype == 'tv':
            if douban_item.get('genres') and '动画' in douban_item.get('genres') :
                movie_item['type'] = 'ANI'
                movie_item['media_type'] = '动漫'
            else:
                movie_item['type'] = 'TV'
                movie_item['media_type'] = '电视剧'
        else:
            movie_item['type'] = 'MOV'
            movie_item['media_type'] = '电影'

        movie_item['image'] = douban_item.get("images", {}).get('large') or ""
        movie_item['vote'] = douban_item.get("rating", {}).get("average") or ""
        movie_item['year'] = douban_item.get("year")
        movie_item['overview'] = douban_item.get("summary")

        return movie_item

    @staticmethod
    def __search_engine(feature_name):
        """
        辅助识别关键字
        """
        is_movie = False
        if not feature_name:
            return None, is_movie
        # 剔除不必要字符
        feature_name = re.compile(r"^\w+字幕[组社]?", re.IGNORECASE).sub("", feature_name)
        backlist = sorted(KEYWORD_BLACKLIST, key=lambda x: len(x), reverse=True)
        for single in backlist:
            feature_name = feature_name.replace(single, " ")
        if not feature_name:
            return None, is_movie

        def cal_score(strongs, r_dict):
            for i, s in enumerate(strongs):
                if len(strongs) < 5:
                    if i < 2:
                        score = KEYWORD_SEARCH_WEIGHT_3[0]
                    else:
                        score = KEYWORD_SEARCH_WEIGHT_3[1]
                elif len(strongs) < 10:
                    if i < 2:
                        score = KEYWORD_SEARCH_WEIGHT_2[0]
                    else:
                        score = KEYWORD_SEARCH_WEIGHT_2[1] if i < (len(strongs) >> 1) else KEYWORD_SEARCH_WEIGHT_2[2]
                else:
                    if i < 2:
                        score = KEYWORD_SEARCH_WEIGHT_1[0]
                    else:
                        score = KEYWORD_SEARCH_WEIGHT_1[1] if i < (len(strongs) >> 2) else KEYWORD_SEARCH_WEIGHT_1[
                            2] if i < (
                                len(strongs) >> 1) \
                            else KEYWORD_SEARCH_WEIGHT_1[3] if i < (len(strongs) >> 2 + len(strongs) >> 1) else \
                            KEYWORD_SEARCH_WEIGHT_1[
                                4]
                if r_dict.__contains__(s.lower()):
                    r_dict[s.lower()] += score
                    continue
                r_dict[s.lower()] = score

        bing_url = f"https://www.cn.bing.com/search?q={feature_name}&qs=n&form=QBRE&sp=-1"
        baidu_url = f"https://www.baidu.com/s?ie=utf-8&tn=baiduhome_pg&wd={feature_name}"
        res_bing = RequestUtils(timeout=5).get_res(url=bing_url)
        res_baidu = RequestUtils(timeout=5).get_res(url=baidu_url)
        ret_dict = {}
        if res_bing and res_bing.status_code == 200:
            html_text = res_bing.text
            if html_text:
                html = etree.HTML(html_text)
                strongs_bing = list(
                    filter(lambda x: (0 if not x else difflib.SequenceMatcher(None, feature_name,
                                                                              x).ratio()) > KEYWORD_STR_SIMILARITY_THRESHOLD,
                           (x.text for x in html.cssselect(
                               "#sp_requery strong, #sp_recourse strong, #tile_link_cn strong, .b_ad .ad_esltitle~div strong, h2 strong, .b_caption p strong, .b_snippetBigText strong, .recommendationsTableTitle+.b_slideexp strong, .recommendationsTableTitle+table strong, .recommendationsTableTitle+ul strong, .pageRecoContainer .b_module_expansion_control strong, .pageRecoContainer .b_title>strong, .b_rs strong, .b_rrsr strong, #dict_ans strong, .b_listnav>.b_ans_stamp>strong, #b_content #ans_nws .na_cnt strong, .adltwrnmsg strong"))))
                if strongs_bing:
                    title = html.xpath("//aside//h2[@class = \" b_entityTitle\"]/text()")
                    if len(title) > 0:
                        t = re.compile(r"\s*\(\d{4}\)$").sub("", title[0])
                        ret_dict[t] = 200
                        if html.xpath("//aside//div[@data-feedbk-ids = \"Movie\"]"):
                            is_movie = True
                    cal_score(strongs_bing, ret_dict)
        if res_baidu and res_baidu.status_code == 200:
            html_text = res_baidu.text
            if html_text:
                html = etree.HTML(html_text)
                ems = list(
                    filter(lambda x: (0 if not x else difflib.SequenceMatcher(None, feature_name,
                                                                              x).ratio()) > KEYWORD_STR_SIMILARITY_THRESHOLD,
                           (x.text for x in html.cssselect("em"))))
                if len(ems) > 0:
                    cal_score(ems, ret_dict)
        if not ret_dict:
            return None, False
        ret = sorted(ret_dict.items(), key=lambda d: d[1], reverse=True)
        guess_kw = ([k[0] for i, k in enumerate(ret) if i < 4])
        log.info(f"【Meta】推断关键字为: {guess_kw} ...")
        if len(ret) == 1:
            keyword = ret[0][0]
        else:
            pre = ret[0]
            nextw = ret[1]
            if nextw[0].find(pre[0]) > -1:
                if (int(pre[1]) >= 100
                        or int(pre[1]) - int(nextw[1]) > KEYWORD_DIFF_SCORE_THRESHOLD
                        or nextw[0].replace(pre[0], "").strip() == pre[0]):
                    keyword = pre[0] # # 满分、分差超过阈值或重复时选分高的
                elif pre[0].isdigit():
                    keyword = nextw[0] # 纯数字不选
                else:
                    keyword = nextw[0]

            else:
                keyword = pre[0]
        log.info(f"【Meta】选择关键字为: {keyword} ")
        return keyword, is_movie

    @staticmethod
    def __get_genre_ids_from_detail(genres):
        """
        从TMDB详情中获取genre_id列表
        """
        if not genres:
            return []
        genre_ids = []
        for genre in genres:
            genre_ids.append(genre.get('id'))
        return genre_ids

    @staticmethod
    def __get_tmdb_chinese_title(tmdbinfo):
        """
        从别名中获取中文标题
        """
        if not tmdbinfo:
            return None
        if tmdbinfo.get("media_type") == MediaType.MOVIE:
            alternative_titles = tmdbinfo.get("alternative_titles", {}).get("titles", [])
        else:
            alternative_titles = tmdbinfo.get("alternative_titles", {}).get("results", [])
        for alternative_title in alternative_titles:
            iso_3166_1 = alternative_title.get("iso_3166_1")
            if iso_3166_1 == "CN":
                title = alternative_title.get("title")
                if title and StringUtils.contain_chinese(title) and StringUtils.contain_traditional_chinese(title) == False:
                    return title
        return tmdbinfo.get("title") if tmdbinfo.get("media_type") == MediaType.MOVIE else tmdbinfo.get("name")

    def _get_tmdbperson_chinese_name(self, person_id=None, person_info=None):
        """
        查询TMDB人物中文名称
        """
        if not person_info and not person_id:
            return ""

        # 所有别名
        all_names = []
        try:
            if not person_info:
                person_info = Person().details(person_id)
            if person_info:
                aka_names = person_info.get("also_known_as", []) or []
                aka_names.append(person_info.get('name'))
            else:
                return ""
        except Exception as err:
            print(str(err))
            return ""
        for aka_name in aka_names:
            if StringUtils.contain_chinese(aka_name):
                all_names.append(aka_name)

        if len(all_names) == 1:
            return all_names[0]
        
        if len(all_names) > 1:
            for alter_name in all_names:
                # 繁体
                if StringUtils.contain_traditional_chinese(alter_name):
                    continue
                return alter_name
            
        return all_names[0]

    def get_tmdbperson_aka_names(self, person_id):
        """
        查询人物别名
        """
        try:
            person_proxy = Person()
            aka_names = person_proxy.details(person_id).get("also_known_as", []) or []
            return aka_names
        except Exception as err:
            print(str(err))
            return []

    def get_random_discover_backdrop(self):
        """
        获取TMDB热门电影随机一张背景图
        """
        try:
            medias = Discover().discover_movies(params={"sort_by": "popularity.desc"})
            if medias:
                # 随机一个电影
                media = random.choice(medias)
                img_url = Config().get_tmdbimage_url(media.get("backdrop_path"), prefix="original") \
                    if media.get("backdrop_path") else ''
                img_title = media.get('title', '')
                img_link = f"https://www.themoviedb.org/movie/{media.get('id')}" if media.get('id') else ''
                return img_url, img_title, img_link
        except Exception as err:
            print(str(err))
        return '', '', ''

    def _save_rename_cache(self, file_name, cache_info):
        """
        将手动识别的信息加入缓存
        """
        if not file_name or not cache_info:
            return
        meta_info = MetaInfo(title=file_name)
        self.__insert_media_cache(self.__make_cache_key(meta_info), cache_info)


    def merge_media_info(self, target, source):
        """
        将soruce中有效的信息合并到target中并返回
        """
        target.set_tmdb_info(source.tmdb_info)
        target.fanart_poster = source.get_poster_image()
        target.fanart_backdrop = source.get_backdrop_image()
        target.set_download_info(download_setting=source.download_setting,
                                 save_path=source.save_path)
        # 根据查询结果进行季集修正
        self.fix_file_season_by_tmdb_info(target)

        return target


    @staticmethod
    def get_detail_url(mtype, tmdbid):
        """
        获取TMDB/豆瓣详情页地址
        """
        if not tmdbid:
            return ""
        if str(tmdbid).startswith("DB:"):
            return "https://movie.douban.com/subject/{}".format(str(tmdbid).replace("DB:", ""))
        elif mtype == MediaType.MOVIE:
            return f"https://www.themoviedb.org/movie/{tmdbid}"
        else:
            return f"https://www.themoviedb.org/tv/{tmdbid}"

    def get_episode_images(self, tv_id, season_id, episode_id, orginal=False):
        """
        获取剧集中某一集封面
        """
        if not tv_id or not season_id or not episode_id:
            return ""
        res = Episode().images(tv_id, season_id, episode_id)
        if res:
            if orginal:
                return Config().get_tmdbimage_url(res[-1].get("file_path"), prefix="original")
            else:
                return Config().get_tmdbimage_url(res[-1].get("file_path"))
        else:
            return ""

    def get_mediainfo_from_id(self, mediaid, mtype=None, wait=False):
        """
        根据TMDB/豆瓣/BANGUMI获取媒体信息
        """
        if not mediaid:
            return None

        mediaService = MediaService()
        media_info = None
        if str(mediaid).startswith("DB:"):
            # 豆瓣
            doubanid = mediaid[3:].split(',')[0]
            douban_info = DouBan().get_douban_detail(doubanid=doubanid, mtype=mtype, wait=wait)
            if not douban_info:
                return None
            
            title = douban_info.get("title")
            year = douban_info.get("year")

            if not mtype and douban_info.get("subtype"):
                subtype = douban_info.get("subtype")
                mtype = MediaType.TV if subtype == 'tv' else MediaType.MOVIE

            begin_season = None
            # 剧集类型，去掉标题中的季信息
            if mtype == MediaType.TV and re.search(rf'{DB_SEASON_SUFFIX}', title, flags=re.IGNORECASE):
                title, begin_season = MediaUtils.resolve_douban_season_tag(title)

            # 匹配TMDB数据
            tmdb_info = mediaService.query_tmdb_info(title, mtype, year, begin_season, append_to_response="all")
            if not tmdb_info:
                log.warn(f"【Douban】根据名称[{title}]查询tmdb数据失败")
                original_title = douban_info.get("original_title")
                if original_title:
                    log.info(f"【Douban】尝试根据别名[{original_title}]查询tmdb数据")
                    tmdb_info = mediaService.query_tmdb_info(original_title, mtype, year, begin_season, append_to_response="all")
                    if not tmdb_info:
                        log.warn(f"【Douban】尝试根据别名[{original_title}]查询tmdb数据失败")
                    else:
                        log.info(f"【Douban】根据别名[{original_title}]查询tmdb数据成功")

            if not tmdb_info:
                return None
            
            media_title = MediaUtils.get_tmdb_title(tmdb_info, title)
            media_info = MetaInfo(title=media_title)
            media_info.set_tmdb_info(tmdb_info)
            media_info.begin_season = begin_season
            media_info.douban_id = doubanid
            media_info.douban_vote = douban_info.get('rating', {}).get('average', 0)

            return media_info # 豆瓣资源, 数据已全部补全, 可直接返回

        # BANGUMI 动漫, 需要补全TMDB信息
        if str(mediaid).startswith("BG:"):
            bangumiid = str(mediaid)[3:]
            bangumi_info = Bangumi().detail(bid=bangumiid)
            if not bangumi_info:
                return None
            # 先使用中文名检索
            title = bangumi_info.get("name_cn")
            year = bangumi_info.get("date")[:4] if bangumi_info.get("date") else ""
            media_info = mediaService.get_media_info(title=f"{title} {year}".strip(),
                                                     mtype=MediaType.ANIME,
                                                     append_to_response="all")
            # 使用默认名称检索
            if not media_info or not media_info.tmdb_info:
                title = bangumi_info.get("name")
                media_info = mediaService.get_media_info(title=f"{title} {year}",
                                                         mtype=MediaType.ANIME,
                                                         append_to_response="all")
        else:
            # TMDB ID, 查询TMDB详情
            tmdb_info = mediaService.get_tmdb_info(tmdbid=mediaid, mtype=mtype, append_to_response="all")
            if not tmdb_info:
                return None
            title = MediaUtils.get_tmdb_title(tmdb_info)
            media_info = MetaInfo(title)
            media_info.set_tmdb_info(tmdb_info)
        
        # 豆瓣信息补全
        if media_info:
            self._fill_douban_info(media_info)

        return media_info
    

    def _fill_douban_info(self, media_info:MetaBase):
        """
        补全豆瓣信息: 豆瓣id, 剧集名称
        """

        imdb_id = media_info.imdb_id
        if not imdb_id:
            return
        try:
            doubanapi = DouBan()
            douban_info = doubanapi.search_douban_info_by_imdbid(imdb_id)
            if not douban_info:
                return
            doubanid = douban_info.get("id")
            if not doubanid:
                return

            if not str(doubanid).isdigit():
                doubanid = re.search(r"\d+", doubanid).group(0)
            media_info.douban_id = doubanid
            media_info.douban_vote = douban_info.get('rating', {}).get('average', 0)

        except Exception as err:
            log.exception('[Web]补全豆瓣信息失败: ')