import ast
import re
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import STATE_STOPPED
from apscheduler.triggers.cron import CronTrigger

import log
from app.downloader import Downloader
from app.helper import DbHelper
from app.indexer.client.builtin import BuiltinIndexer
from app.indexer.manager import IndexerManager
from app.media.meta import MetaInfo
from app.message import MessageService
from app.models.model import BrushedTorrentUpdate, UserSiteConf
from app.modules.filter import Filter
from app.sites import SiteConf, SitesManager
from app.utils import StringUtils, TimeUtils
from app.utils.commons import singleton
from app.utils.scheduler_utils import DEFAULT_JOB_DEFAULTS
from app.utils.types import BrushDeleteType
from config import Config

# 刷流删除的检查时间间隔
BRUSH_REMOVE_TORRENTS_INTERVAL = 300


def _parse_rule(text: str | None) -> dict:
    """
    解析数据库中的刷流规则（以 Python 字典字面量存储）
    """
    if not text:
        return {}
    try:
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        log.warn(f"【Brush】刷流规则格式有误：{text}")
        return {}
    return value if isinstance(value, dict) else {}


@singleton
class BrushTaskV2:

    message = None
    sites = None
    siteconf = None
    filter = None
    dbhelper = None
    downloader = None
    indexer = None

    _brush_tasks: dict
    _qb_client = "qbittorrent"
    _tr_client = "transmission"

    _scheduler : BackgroundScheduler | None = None

    def __init__(self):
        self.init_config()

    def init_config(self):
        self.dbhelper = DbHelper()
        self.message = MessageService()
        self.sites = SitesManager()
        self.siteconf = SiteConf()
        self.filter = Filter()
        self.downloader = Downloader()
        self.indexer = BuiltinIndexer()
        # 移除现有任务
        self.stop_service()
        # 读取刷流任务列表
        self.load_brushtasks()

        if not self._brush_tasks:
            log.info("[刷流]暂未配置刷流任务")
            return
        
        # 启动任务
        self._scheduler = BackgroundScheduler(timezone=Config().get_timezone(),
                                              executors={"default": ThreadPoolExecutor(5)},
                                              job_defaults=DEFAULT_JOB_DEFAULTS)
        scheduler_jobs = []
        for task in self._brush_tasks.values():
            # 任务状态：Y-正常, S-停止下载新种, N-完全停止
            task_state = task.get("state")
            if task_state == 'Y' and task.get("interval"):
                cron = str(task.get("interval")).strip()
                if cron.isdigit():
                    job_item = self._scheduler.add_job(func=self.check_task_rss,
                                                       args=[task.get("id")],
                                                       trigger='interval',
                                                       seconds=int(cron) * 60,
                                                       name='[刷流]' + task.get("name"))
                    if job_item:
                        scheduler_jobs.append(job_item)
                elif cron.count(" ") == 4:
                    try:
                        job_item = self._scheduler.add_job(func=self.check_task_rss,
                                                           args=[task.get("id")],
                                                           trigger=CronTrigger.from_crontab(cron),
                                                           name='[刷流]' + task.get("name"))
                        if job_item:
                            scheduler_jobs.append(job_item)
                    except Exception as err:
                        log.error(f"任务 {task.get('name')} 运行周期格式不正确：{err!s}")
                else:
                    log.error(f"任务 {task.get('name')} 运行周期格式不正确")

        if scheduler_jobs:
            # 增加删种任务
            self._scheduler.add_job(func=self.remove_tasks_torrents,
                                    trigger='interval',
                                    seconds=BRUSH_REMOVE_TORRENTS_INTERVAL,
                                    name='[刷流]删种任务')
            # 启动
            self._scheduler.start()
            # 打印
            self._scheduler.print_jobs()

    
    def load_brushtasks(self):
        """
        从数据库加载刷流任务
        """
        self._brush_tasks = {}
        brushtasks = self.dbhelper.get_brushtasks()
        if not brushtasks:
            return
        # 一次查询所有任务的总体积
        totalsizes = self.dbhelper.get_brushtask_totalsizes()
        # 加载任务到内存
        for task in brushtasks:
            site_info = self.sites.get_site(siteid=task.SITE)
            if not site_info:
                continue

            site_url = site_info.strict_url

            downloader_info = self.downloader.get_downloader_conf(task.DOWNLOADER)
            total_size = round(totalsizes.get(str(task.ID), 0) / (1024 ** 3), 1)
            self._brush_tasks[str(task.ID)] = {
                "id": task.ID,
                "name": task.NAME,
                "site": site_info.name,
                "site_id": task.SITE,
                "interval": task.INTEVAL,
                "label": task.LABEL,
                "savepath": task.SAVEPATH,
                "state": task.STATE,
                "downloader": task.DOWNLOADER,
                "downloader_name": downloader_info.get("name") if downloader_info else None,
                "transfer": task.TRANSFER == "Y",
                "sendmessage": task.SENDMESSAGE == "Y",
                "free": task.FREELEECH,
                "rss_rule": _parse_rule(task.RSS_RULE),
                "remove_rule": _parse_rule(task.REMOVE_RULE),
                "seed_size": task.SEED_SIZE,
                "total_size": total_size,
                "rss_url": task.RSSURL if task.RSSURL else site_info.rssurl,
                "rss_url_show": task.RSSURL,
                "download_count": task.DOWNLOAD_COUNT,
                "remove_count": task.REMOVE_COUNT,
                "download_size": StringUtils.str_filesize(task.DOWNLOAD_SIZE),
                "upload_size": StringUtils.str_filesize(task.UPLOAD_SIZE),
                "lst_mod_date": task.LST_MOD_DATE,
                "site_url": site_url
            }

    def get_brushtask_info(self, taskid=None):
        """
        读取刷流任务列表（任务变更时会由 init_config 重新加载）
        """
        if taskid:
            return self._brush_tasks.get(str(taskid)) or {}
        else:
            return self._brush_tasks.values()

    def check_task_rss(self, taskid):
        """
        浏览站点最新资源并添加下载, 由定时服务调用
        :param taskid: 刷流任务的ID
        """
        if not taskid:
            return
        # 任务信息
        taskinfo = self.get_brushtask_info(taskid)
        if not taskinfo:
            return
        # 任务属性
        task_name = taskinfo.get("name")

        state = taskinfo.get("state")
        if state != 'Y':
            log.info(f"【Brush】刷流任务 {task_name} 已停止下载新种!")
            return
        
        # 查询站点信息
        site_id = taskinfo.get("site_id")
        site_info = self.sites.get_site(siteid=site_id)
        if not site_info:
            log.error(f"【Brush】刷流任务 {task_name} 的站点已不存在, 无法刷流!")
            return
        
        site_name = site_info.name
        if not site_info.indexer_id:
            log.error(f"【Brush】刷流站点 {site_name} 的站索引器匹配失败, 无法刷流!")
            return
        
        # rss地址
        if not site_info.rssurl:
            log.error(f"【Brush】站点 {site_name} 未配置 RSS 地址, 无法刷流!")
            return
               
        # 下载器参数
        downloader_id = taskinfo.get("downloader")
        downloader_cfg = self.downloader.get_downloader_conf(downloader_id)
        if not downloader_cfg:
            log.error(f"【Brush】任务 {task_name} 下载器不存在, 无法刷流!")
            return

        rss_rule = taskinfo.get("rss_rule")
        max_dlcount = rss_rule.get("dlcount")
        # 本轮只查询一次下载数、总体积，后续在内存中累加，避免每个候选种子都查一遍
        downloading_count = self.__get_downloading_count(downloader_id) if max_dlcount else None
        if max_dlcount and downloading_count is None:
            log.error(f"【Brush】任务 {task_name} 下载器 {taskinfo.get('downloader_name')} 无法连接")
            return
        total_size = self.dbhelper.get_brushtask_totalsize(taskid) or 0

        # 检查是否达到保种体积
        if not self.__is_allow_new_torrent(taskinfo=taskinfo,
                                           dlcount=max_dlcount,
                                           total_size=total_size,
                                           downloading_count=downloading_count):
            return

        site_indexer = IndexerManager().build_indexer_conf(url=site_info.strict_url, site_conf=site_info)
        if not site_indexer:
            log.error(f"【Brush】刷流站点 {site_name} 的站索引器获取失败, 无法刷流!")
            return

        log.info(f"【Brush】开始站点 {site_name} 的刷流任务：{task_name}...")

        fail, result_aaray = self.indexer.search_torrents(indexer=site_indexer)
        if fail:
            log.error(f"【Brush】{task_name} 获取站点资源列表失败!")
            return
        if len(result_aaray) == 0:
            log.warn(f"【Brush】{site_name} 未下载到站点资源列表")
            return
        else:
            log.info(f"【Brush】{site_name} 本次查询到的站点资源数: {len(result_aaray)}")

        # 同时下载数
        success_count = 0
        new_torrent_count = 0
        if max_dlcount and downloading_count is not None:
            new_torrent_count = int(max_dlcount) - int(downloading_count)

        # 本轮已见过的种子链接，避免同一次查询结果重复处理
        seen_enclosures = set()

        for item in result_aaray:
            try:
                # 种子名
                torrent_name = item.get('title')
                # 种子链接
                enclosure = item.get('enclosure')
                # 种子大小
                size = item.get('size')

                if enclosure in seen_enclosures:
                    log.debug(f"【Brush】{torrent_name} 已处理过")
                    continue
                seen_enclosures.add(enclosure)

                # 检查种子是否符合选种规则
                if not self.__check_rss_rule(rss_rule=rss_rule,
                                             title=torrent_name,
                                             torrent_size=size,
                                             siteid=site_id,
                                             torrent=item):
                    continue
                # 检查能否添加当前种子, 判断是否超过保种体积大小
                if not self.__is_allow_new_torrent(taskinfo=taskinfo,
                                                   dlcount=max_dlcount,
                                                   torrent_size=size,
                                                   total_size=total_size,
                                                   downloading_count=downloading_count):
                    continue
                # 检查是否已处理过
                if self.is_torrent_handled(enclosure=enclosure):
                    log.info(f"【Brush】{torrent_name} 已在刷流任务中")
                    continue
                # 开始下载
                log.debug(f"【Brush】{torrent_name} 符合条件, 开始下载...")
                if self.__download_torrent(taskinfo=taskinfo,
                                           rss_rule=rss_rule,
                                           site_info=site_info,
                                           title=torrent_name,
                                           enclosure=enclosure,
                                           size=size):
                    # 计数
                    success_count += 1
                    # 本地累计下载数与保种体积，后续判断直接使用
                    if downloading_count is not None:
                        downloading_count += 1
                    if size:
                        try:
                            total_size += int(float(size))
                        except (TypeError, ValueError) as e:
                            print(e)
                    # 添加种子后不能超过最大下载数量
                    if max_dlcount and success_count >= new_torrent_count:
                        break

                    # 再判断一次
                    if not self.__is_allow_new_torrent(taskinfo=taskinfo,
                                                       dlcount=max_dlcount,
                                                       total_size=total_size,
                                                       downloading_count=downloading_count):
                        break
            except Exception as err:
                log.exception('【Brush】刷流种子过滤出错: ')
                continue
        log.info(f"【Brush】任务 {task_name} 本次添加了 {success_count} 个下载")

    def remove_tasks_torrents(self):
        """
        根据条件检查所有任务下载完成的种子, 按条件进行删除, 并更新任务数据
        由定时服务调用
        """

        def __send_message(_task_name, _delete_type, _torrent_name, _download_name, _torrent_size,
                           _download_size, _upload_size, _ratio, _add_time):
            """
            发送删种消息
            """
            _msg_title = f"【刷流任务 {_task_name} 删除做种】"
            _msg_text = f"下载器名：{_download_name}\n" \
                        f"种子名称：{_torrent_name}\n" \
                        f"种子大小：{_torrent_size}\n" \
                        f"已下载量：{_download_size}\n" \
                        f"已上传量：{_upload_size}\n" \
                        f"分享比率：{_ratio}\n" \
                        f"添加时间：{_add_time}\n" \
                        f"删除时间：{TimeUtils.now_str()}\n" \
                        f"删除规则：{_delete_type.value}"
            self.message.send_brushtask_remove_message(title=_msg_title, text=_msg_text)

        # 遍历所有任务
        for taskid, taskinfo in self._brush_tasks.items():
            if taskinfo.get("state") == 'N':
                continue
            try:
                # 总上传量
                total_uploaded = 0
                # 总下载量
                total_downloaded = 0
                # 可以删种的种子
                delete_ids = []
                # 需要更新状态的种子
                update_torrents = []
                # 任务信息
                task_name = taskinfo.get("name")
                downloader_id = taskinfo.get("downloader")
                remove_rule = taskinfo.get("remove_rule")
                sendmessage = taskinfo.get("sendmessage")

                # 当前任务种子详情
                task_torrents = self.get_brushtask_torrents(taskid)
                torrent_ids = [item.DOWNLOAD_ID for item in task_torrents if item.DOWNLOAD_ID]
                # 避免种子被全删, 没有种子ID的不处理
                if not torrent_ids:
                    continue
                # 下载器参数
                downloader_cfg = self.downloader.get_downloader_conf(downloader_id)
                if not downloader_cfg:
                    log.warn(f"【Brush】任务 {task_name} 下载器不存在")
                    continue
                # 下载器的类型
                downloader_type = downloader_cfg.get("type")
                # 查询下载器中下载完成的所有种子
                torrents = self.downloader.get_completed_torrents(downloader_id=downloader_id,
                                                                  ids=torrent_ids)
                # 有错误不处理了, 避免误删种子
                if torrents is None:
                    log.warn(f"【Brush】任务 {task_name} 获取下载完成种子失败")
                    continue
                # 被手动从下载器删除的种子列表
                remove_torrent_ids = list(
                    set(torrent_ids).difference(
                        {(torrent.get("hash")
                              if downloader_type == 'qbittorrent'
                              else str(torrent.hashString)) for torrent in torrents}))
                # 完成的种子
                for torrent in torrents:
                    torrent_info = self.__get_torrent_dict(downloader_type=downloader_type,
                                                           torrent=torrent)
                    # ID
                    torrent_id = torrent_info.get("id")
                    # 总上传量
                    total_uploaded += torrent_info.get("uploaded")
                    # 总下载量
                    total_downloaded += torrent_info.get("downloaded")
                    # 种子名称
                    torrent_name = torrent.get('name')
                    # 下载器名称
                    downlaod_name = downloader_cfg.get("name")
                    # 种子大小
                    torrent_size = StringUtils.str_filesize(torrent_info.get("total_size"))
                    # 已下载
                    download_size = StringUtils.str_filesize(torrent_info.get("downloaded"))
                    # 已上传
                    upload_size = StringUtils.str_filesize(torrent_info.get("uploaded"))
                    # 分享率
                    torrent_ratio = round(torrent_info.get("ratio") or 0, 2)
                    # 种子添加时间
                    add_time = torrent_info.get("add_time")
                    # 做种时间
                    seeding_time = torrent_info.get("seeding_time")
                    # 上传量
                    uploaded = torrent_info.get("uploaded")
                    # 下载量
                    downloaded = torrent_info.get("downloaded")
                    # 平均上传速度
                    avg_upspeed = torrent_info.get("avg_upspeed")
                    # 未活跃时间
                    iatime = torrent_info.get("iatime")
                    # 判断是否符合删除条件
                    need_delete, delete_type = self.__check_remove_rule(remove_rule=remove_rule,
                                                                        seeding_time=seeding_time,
                                                                        ratio=torrent_ratio,
                                                                        uploaded=uploaded,
                                                                        avg_upspeed=avg_upspeed,
                                                                        iatime=iatime)
                    if need_delete:
                        log.info(f"【Brush】{torrent_name} 做种达到删种条件：{delete_type.value}, 删除任务...")
                        if sendmessage:
                            __send_message(_task_name=task_name,
                                           _delete_type=delete_type,
                                           _torrent_name=torrent_name,
                                           _download_name=downlaod_name,
                                           _torrent_size=torrent_size,
                                           _download_size=download_size,
                                           _upload_size=upload_size,
                                           _ratio=torrent_ratio,
                                           _add_time=add_time)

                        if torrent_id not in delete_ids:
                            delete_ids.append(torrent_id)
                            update_torrents.append(BrushedTorrentUpdate(
                                uploaded=uploaded,
                                downloaded=downloaded,
                                task_id=taskid,
                                torrent_id=torrent_id))
                # 检查下载中状态的
                torrents = self.downloader.get_downloading_torrents(downloader_id=downloader_id,
                                                                    ids=torrent_ids)
                # 有错误不处理了, 避免误删种子
                if torrents is None:
                    log.warn(f"【BRUSH】任务 {task_name} 获取下载中种子失败")
                    continue
                # 更新手动从下载器删除的种子列表
                remove_torrent_ids = list(
                    set(remove_torrent_ids).difference(
                        {(torrent.get("hash")
                              if downloader_type == 'qbittorrent'
                              else str(torrent.hashString)) for torrent in torrents}))
                # 下载中的种子
                for torrent in torrents:
                    torrent_info = self.__get_torrent_dict(downloader_type=downloader_type,
                                                           torrent=torrent)
                    # ID
                    torrent_id = torrent_info.get("id")
                    # 总上传量
                    total_uploaded += torrent_info.get("uploaded")
                    # 总下载量
                    total_downloaded += torrent_info.get("downloaded")
                    # 分享率 上传量 / 种子大小
                    ratio = float(torrent_info.get("uploaded")) / float(torrent_info.get("total_size"))
                    # 种子名称
                    torrent_name = torrent.get('name')
                    # 下载器名称
                    downlaod_name = downloader_cfg.get("name")
                    # 种子大小
                    torrent_size = StringUtils.str_filesize(torrent_info.get("total_size"))
                    # 已下载
                    download_size = StringUtils.str_filesize(torrent_info.get("downloaded"))
                    # 已上传
                    upload_size = StringUtils.str_filesize(torrent_info.get("uploaded"))
                    # 分享率
                    torrent_ratio = round(torrent_info.get("ratio") or 0, 2)
                    # 种子添加时间
                    add_time = torrent_info.get("add_time")
                    # 下载耗时
                    dltime = torrent_info.get("dltime")
                    # 平均上传速度
                    avg_upspeed = torrent_info.get("avg_upspeed")
                    # 未活跃时间
                    iatime = torrent_info.get("iatime")
                    # 上传量
                    uploaded = torrent_info.get("uploaded")
                    # 下载量
                    downloaded = torrent_info.get("downloaded")
                    # 判断是否符合删除条件
                    need_delete, delete_type = self.__check_remove_rule(remove_rule=remove_rule,
                                                                        ratio=ratio,
                                                                        dltime=dltime,
                                                                        avg_upspeed=avg_upspeed,
                                                                        iatime=iatime)
                    if need_delete:
                        log.info(f"【Brush】{torrent_name} 达到删种条件：{delete_type.value}, 删除下载任务...")
                        if sendmessage:
                            __send_message(_task_name=task_name,
                                           _delete_type=delete_type,
                                           _torrent_name=torrent_name,
                                           _download_name=downlaod_name,
                                           _torrent_size=torrent_size,
                                           _download_size=download_size,
                                           _upload_size=upload_size,
                                           _ratio=torrent_ratio,
                                           _add_time=add_time)

                        if torrent_id not in delete_ids:
                            delete_ids.append(torrent_id)
                            update_torrents.append(BrushedTorrentUpdate(
                                uploaded=uploaded,
                                downloaded=downloaded,
                                task_id=taskid,
                                torrent_id=torrent_id))

                # 手工删除的种子, 清除对应记录
                if remove_torrent_ids:
                    log.info(f"【Brush】任务 {task_name} 的这些下载任务在下载器中不存在, 将删除任务记录：{remove_torrent_ids}")
                    for remove_torrent_id in remove_torrent_ids:
                        self.dbhelper.delete_brushtask_torrent(taskid, remove_torrent_id)

                # 删除下载器种子
                if delete_ids:
                    self.downloader.delete_torrents(downloader_id=downloader_id,
                                                    ids=delete_ids,
                                                    delete_file=True)
                    # 检验下载器中种子是否已经删除
                    time.sleep(5)
                    torrents = self.downloader.get_torrents(downloader_id=downloader_id, ids=delete_ids)
                    if torrents is None:
                        delete_ids = []
                        update_torrents = []
                    else:
                        for torrent in torrents:
                            torrent_info = self.__get_torrent_dict(downloader_type=downloader_type,
                                                                   torrent=torrent)
                            # ID
                            torrent_id = torrent_info.get("id")
                            # 依然存在下载器的种子移出删除列表
                            if torrent_id in delete_ids:
                                delete_ids.remove(torrent_id)
                    if delete_ids:
                        # 更新种子状态为已删除
                        update_torrents = [ut for ut in update_torrents
                                           if ut.torrent_id in delete_ids]
                        self.dbhelper.update_brushtask_torrent_state(update_torrents)
                        log.info(f"【Brush】任务 {task_name} 共删除 {len(delete_ids)} 个刷流下载任务")
                    else:
                        log.info(f"【Brush】任务 {task_name} 本次检查未删除下载任务")
                # 更新上传下载量和删除种子数
                self.dbhelper.add_brushtask_upload_count(brush_id=taskid,
                                                         upload_size=total_uploaded,
                                                         download_size=total_downloaded,
                                                         remove_count=len(delete_ids) + len(remove_torrent_ids))
            except Exception as e:
                log.exception('【Brush】按条件删除种子出错: ')

    def __is_allow_new_torrent(self, taskinfo, dlcount, torrent_size=None,
                               total_size=None, downloading_count=None):
        """
        检查是否还能添加新的下载

        :param total_size: 当前保种体积，传入时不再查询数据库
        :param downloading_count: 当前下载数，传入时不再查询下载器
        """
        if not taskinfo:
            return False
        # 判断大小
        seed_size = taskinfo.get("seed_size") or None
        task_name = taskinfo.get("name")
        downloader_name = taskinfo.get("downloader_name")
        if total_size is None:
            total_size = self.dbhelper.get_brushtask_totalsize(taskinfo.get("id"))
        if torrent_size and seed_size and float(torrent_size) + int(total_size) >= (float(seed_size) + 5) * 1024 ** 3:
            log.warn(f"【Brush】刷流任务 {task_name} 当前保种体积 {round(int(total_size) / (1024 ** 3), 1)}GB, 种子大小 {round(int(torrent_size) / (1024 ** 3), 1)}GB, 不添加刷流任务")
            return False
        if seed_size and float(seed_size) * 1024 ** 3 <= int(total_size):
            log.warn(f"【Brush】刷流任务 {task_name} 当前保种体积 {round(int(total_size) / 1024 / 1024 / 1024, 1)}GB, 不再新增下载")
            return False
        # 检查正在下载的任务数
        if dlcount:
            if downloading_count is None:
                log.error(f"【Brush】任务 {task_name} 下载器 {downloader_name} 无法连接")
                return False
            if int(downloading_count) >= int(dlcount):
                log.warn(f"【Brush】下载器 {downloader_name} 正在下载任务数：{downloading_count}, 超过设定上限, 暂不添加下载")
                return False
        return True

    def __get_downloading_count(self, downloader_id):
        """
        查询当前正在下载的任务数，下载器不可用时返回 None
        """
        torrents = self.downloader.get_downloading_torrents(downloader_id=downloader_id)
        if torrents is None:
            return None
        return len(torrents)

    def __download_torrent(self,
                           taskinfo,
                           rss_rule,
                           site_info:UserSiteConf,
                           title,
                           enclosure,
                           size
                           ):
        """
        添加下载任务, 更新任务数据
        :param taskinfo: 任务信息
        :param rss_rule: rss规则
        :param site_info: 站点信息
        :param title: 种子名称
        :param enclosure: 种子地址
        :param size: 种子大小
        """
        if not enclosure:
            return False
        # 站点流控
        if self.sites.check_ratelimit(site_info.id):
            return False
        taskid = taskinfo.get("id")
        taskname = taskinfo.get("name")
        transfer = taskinfo.get("transfer")
        sendmessage = taskinfo.get("sendmessage")
        downloader_id = taskinfo.get("downloader")
        download_limit = rss_rule.get("downspeed")
        upload_limit = rss_rule.get("upspeed")
        download_dir = taskinfo.get("savepath")
        tag = taskinfo.get("label").split(',') if taskinfo.get("label") else None
        # 标签
        if not transfer:
            if tag:
                tag += ["已整理"]
            else:
                tag = ["已整理"]
        # 开始下载
        meta_info = MetaInfo(title=title)
        meta_info.set_torrent_info(site=site_info.name,
                                   enclosure=enclosure,
                                   size=size)
        _, download_id, retmsg = self.downloader.download(
            media_info=meta_info,
            tag=tag,
            downloader_id=downloader_id,
            download_dir=download_dir,
            download_setting="-2",
            download_limit=download_limit,
            upload_limit=upload_limit
        )
        if not download_id:
            # 下载失败
            log.warn(f"【Brush】{taskname} 添加下载任务出错：{title}, "
                     f"错误原因：{retmsg or '下载器添加任务失败'}, "
                     f"种子链接：{enclosure}")
            return False
        else:
            # 下载成功
            log.info(f"【Brush】成功添加下载：{title}")
            if sendmessage:
                # 下载器参数
                downloader_cfg = self.downloader.get_downloader_conf(downloader_id)
                # 下载器名称
                downlaod_name = downloader_cfg.get("name")
                msg_title = f"【刷流任务 {taskname} 新增下载】"
                msg_text = f"下载器名：{downlaod_name}\n" \
                           f"种子名称：{title}\n" \
                           f"种子大小：{StringUtils.str_filesize(size)}\n" \
                           f"添加时间：{TimeUtils.now_str()}"
                self.message.send_brushtask_added_message(title=msg_title, text=msg_text)

        # 插入种子数据
        if self.dbhelper.insert_brushtask_torrent(brush_id=taskid,
                                                  title=title,
                                                  enclosure=enclosure,
                                                  downloader=downloader_id,
                                                  download_id=download_id,
                                                  size=size):
            # 更新下载次数
            self.dbhelper.add_brushtask_download_count(brush_id=taskid)
        else:
            log.info(f"【Brush】{title} 已下载过")

        return True

    def __check_rss_rule(self,
                         rss_rule,
                         title,
                         torrent_size,
                         siteid,
                         torrent):
        """
        检查种子是否符合刷流过滤条件
        :param rss_rule: 过滤条件字典
        :param title: 种子名称
        :param torrent_url: 种子页面地址
        :param torrent_size: 种子大小
        :param siteid: 站点ID
        :param torrent: 种子信息
        :return: 是否命中
        """
        if not rss_rule:
            return True
        # 检查种子大小
        try:
            if rss_rule.get("size"):
                rule_sizes = rss_rule.get("size").split("#")
                if rule_sizes[0] and len(rule_sizes) > 1 and rule_sizes[1]:
                    min_max_size = rule_sizes[1].split(',')
                    min_size = min_max_size[0]
                    if len(min_max_size) > 1:
                        max_size = min_max_size[1]
                    else:
                        max_size = 0
                    if rule_sizes[0] == "gt" and float(torrent_size) < float(min_size) * 1024 ** 3:
                        return False
                    if rule_sizes[0] == "lt" and float(torrent_size) > float(min_size) * 1024 ** 3:
                        return False
                    if rule_sizes[0] == "bw" and not float(min_size) * 1024 ** 3 < float(torrent_size) < float(
                            max_size) * 1024 ** 3:
                        return False

            # 检查包含规则
            if rss_rule.get("include") and not re.search(r"{}".format(rss_rule.get("include")), title):
                return False

            # 检查排除规则
            if rss_rule.get("exclude") and re.search(r"{}".format(rss_rule.get("exclude")), title):
                    return False

            # 站点流控
            if self.sites.check_ratelimit(siteid):
                return False

            downloadvolumefactor = round(float(torrent.get('downloadvolumefactor')), 1) if torrent.get(
            'downloadvolumefactor') is not None else 1.0

            uploadvolumefactor = round(float(torrent.get('uploadvolumefactor')), 1) if torrent.get(
            'uploadvolumefactor') is not None else 1.0

            # 检查免费状态
            if rss_rule.get("free") == "FREE":
                if downloadvolumefactor != 0:
                    log.debug(f"【Brush】{title} 不是一个FREE资源, 跳过")
                    return False
            elif rss_rule.get("free") == "2XFREE" and uploadvolumefactor < 2:
                log.debug(f"【Brush】{title} 不是一个2XFREE资源, 跳过")
                return False

            # 检查HR状态
            if rss_rule.get("hr") and torrent.get("hr"):
                log.debug("【Brush】这是一个H&R资源, 跳过")
                return False

            # 检查做种人数
            if rss_rule.get("peercount"):
                torrent_peer_count = int(torrent.get('seeders', '0'))
                # 兼容旧版本
                peercount_str = rss_rule.get("peercount")
                if not peercount_str:
                    peercount_str = "#"
                elif "#" not in peercount_str:
                    peercount_str = "lt#" + peercount_str
                else:
                    pass
                peer_counts = peercount_str.split("#")
                if len(peer_counts) >= 2 and peer_counts[1]:
                    min_max_count = peer_counts[1].split(',')
                    min_count = int(min_max_count[0])
                    if len(min_max_count) > 1:
                        max_count = int(min_max_count[1])
                    else:
                        max_count = sys.maxsize
                    if peer_counts[0] == "gt" and torrent_peer_count <= min_count:
                        log.debug(f"【Brush】{title} `判断做种数, 判断条件: peer_count:{torrent_peer_count} {peer_counts[0]} threshold:{min_count}")
                        return False
                    if peer_counts[0] == "lt" and torrent_peer_count >= min_count:
                        log.debug(f"【Brush】{title} `判断做种数, 判断条件: peer_count:{torrent_peer_count} {peer_counts[0]} threshold:{min_count}")
                        return False
                    if peer_counts[0] == "bw" and not (min_count <= torrent_peer_count <= max_count):
                        log.debug(f"【Brush】{title} `判断做种数, 判断条件: left:{min_count} {peer_counts[0]} peer_count:{torrent_peer_count} {peer_counts[0]} right:{max_count}")
                        return False

            # 检查发布时间
            pubdate = torrent.get('pubdate')
            if rss_rule.get("pubdate") and pubdate:
                rule_pubdates = rss_rule.get("pubdate").split("#")
                if len(rule_pubdates) >= 2 and rule_pubdates[1]:
                    min_max_pubdates = rule_pubdates[1].split(',')
                    min_pubdate = min_max_pubdates[0]
                    max_pubdate = min_max_pubdates[1] if len(min_max_pubdates) > 1 else None

                    localtz = ZoneInfo(Config().get_timezone())
                    # 索引器返回的发布时间是字符串，统一解析为本地时间
                    if isinstance(pubdate, str):
                        try:
                            file_pubdate = datetime.strptime(
                                StringUtils.parse_time_string(pubdate),
                                '%Y-%m-%d %H:%M:%S').replace(tzinfo=localtz)
                        except ValueError:
                            file_pubdate = None
                    elif pubdate.tzinfo is None:
                        file_pubdate = pubdate.replace(tzinfo=localtz)
                    else:
                        file_pubdate = pubdate.astimezone(localtz)
                    if not file_pubdate:
                        log.debug(f'【Brush】{title} 无法解析发布时间: {pubdate}')
                        return False

                    localnowtime = datetime.now().astimezone(localtz)
                    pudate_hour = int(localnowtime.timestamp() - file_pubdate.timestamp()) / 3600

                    log.debug(f'【Brush】种子发布时间: {file_pubdate.isoformat()}, 当前时间：{localnowtime.isoformat()}, 时间间隔：{pudate_hour:f} hour')
                    
                    if rule_pubdates[0] == "lt" and pudate_hour >= float(min_pubdate):
                        log.debug(f"【Brush】{title} `判断发布时间, 判断条件: pubdate: {rule_pubdates[0]} {float(min_pubdate)}")
                        return False
                    if rule_pubdates[0] == "gt" and pudate_hour <= float(min_pubdate):
                        log.debug(f"【Brush】{title} `判断发布时间, 判断条件: pubdate: {rule_pubdates[0]} {float(min_pubdate)}")
                        return False
                    if rule_pubdates[0] == "bw" and (not max_pubdate or not (float(min_pubdate) <= pudate_hour <= float(max_pubdate))):
                        log.debug(f"【Brush】{title} `判断发布时间, 判断条件: pubdate: {rule_pubdates[0]} {float(min_pubdate)} {float(max_pubdate or 0)}")
                        return False

        except Exception as err:
            log.exception('【Brush】检查种子是否符合刷流过滤条件出错: ')
            # 规则异常时拒绝该种子，避免放过本应过滤的资源
            return False

        return True

    @staticmethod
    def __check_remove_rule(remove_rule,
                            seeding_time=None,
                            ratio=None,
                            uploaded=None,
                            dltime=None,
                            avg_upspeed=None,
                            iatime=None):
        """
        检查是否符合删种规则
        :param remove_rule: 删种规则
        :param seeding_time: 做种时间
        :param ratio: 分享率
        :param uploaded: 上传量
        :param dltime: 下载耗时
        :param avg_upspeed: 上传平均速度
        :param iatime: 未活动时间
        """
        if not remove_rule:
            return False
        try:
            if remove_rule.get("time") and seeding_time:
                rule_times = remove_rule.get("time").split("#")
                if rule_times[0] and len(rule_times) > 1 and rule_times[1] and float(seeding_time) > float(rule_times[1]) * 3600:
                    return True, BrushDeleteType.SEEDTIME
            if remove_rule.get("ratio") and ratio:
                rule_ratios = remove_rule.get("ratio").split("#")
                if rule_ratios[0] and len(rule_ratios) > 1 and rule_ratios[1] and float(ratio) > float(rule_ratios[1]):
                    return True, BrushDeleteType.RATIO
            if remove_rule.get("uploadsize") and uploaded:
                rule_uploadsizes = remove_rule.get("uploadsize").split("#")
                if rule_uploadsizes[0] and len(rule_uploadsizes) > 1 and rule_uploadsizes[1] and float(uploaded) > float(rule_uploadsizes[1]) * 1024 ** 3:
                    return True, BrushDeleteType.UPLOADSIZE
            if remove_rule.get("dltime") and dltime:
                rule_times = remove_rule.get("dltime").split("#")
                if rule_times[0] and len(rule_times) > 1 and rule_times[1] and float(dltime) > float(rule_times[1]) * 3600:
                    return True, BrushDeleteType.DLTIME
            if remove_rule.get("avg_upspeed") and avg_upspeed:
                rule_avg_upspeeds = remove_rule.get("avg_upspeed").split("#")
                if rule_avg_upspeeds[0] and len(rule_avg_upspeeds) > 1 and rule_avg_upspeeds[1] and float(avg_upspeed) < float(rule_avg_upspeeds[1]) * 1024:
                    return True, BrushDeleteType.AVGUPSPEED
            if remove_rule.get("iatime") and iatime:
                rule_times = remove_rule.get("iatime").split("#")
                if rule_times[0] and len(rule_times) > 1 and rule_times[1] and float(iatime) > float(rule_times[1]) * 3600:
                    return True, BrushDeleteType.IATIME
        except Exception as err:
            log.exception('【Brush】检查是否符合删种规则出错: ')
        return False, BrushDeleteType.NOTDELETE

    @staticmethod
    def __get_torrent_dict(downloader_type, torrent):

        # 当前时间戳
        date_now = int(time.time())

        if downloader_type == "qbittorrent":
            # ID
            torrent_id = torrent.get("hash")
            # 下载时间
            dltime = date_now - torrent.get("added_on") if torrent.get("added_on") else 0
            # 做种时间
            seeding_time = date_now - torrent.get("completion_on") if torrent.get("completion_on") else 0
            # 分享率
            ratio = torrent.get("ratio") or 0
            # 上传量
            uploaded = torrent.get("uploaded") or 0
            # 平均上传速度 Byte/s
            if dltime:
                avg_upspeed = int(uploaded / dltime)
            else:
                avg_upspeed = uploaded
            # 已未活动 秒
            iatime = date_now - torrent.get("last_activity") if torrent.get("last_activity") else 0
            # 下载量
            downloaded = torrent.get("downloaded")
            # 种子大小
            total_size = torrent.get("total_size")
            # 添加时间
            add_time = TimeUtils.timestamp_to_str(torrent.get("added_on") or 0)

        else:

            # ID
            torrent_id = torrent.hashString
            # 做种时间
            if hasattr(torrent, "date_done") and torrent.date_done and torrent.date_done.timestamp() >= 1:
                seeding_time = date_now - int(torrent.date_done.timestamp())
            else:
                seeding_time = 0
            # 下载耗时
            if not torrent.date_added or torrent.date_added.timestamp() < 1:
                dltime = 0
            else:
                dltime = date_now - int(torrent.date_added.timestamp())
            # 下载量
            downloaded = int(torrent.total_size * torrent.progress / 100)
            # 分享率
            ratio = torrent.ratio or 0
            # 上传量
            uploaded = int(downloaded * torrent.ratio)
            # 平均上传速度
            if dltime:
                avg_upspeed = int(uploaded / dltime)
            else:
                avg_upspeed = uploaded
            # 未活动时间
            if not torrent.date_active or torrent.date_active.timestamp() < 1:
                iatime = 0
            else:
                iatime = date_now - int(torrent.date_active.timestamp())
            # 种子大小
            total_size = torrent.total_size
            # 添加时间
            add_time = TimeUtils.timestamp_to_str(torrent.date_added.timestamp() if torrent.date_added else 0)

        return {
            "id": torrent_id,
            "seeding_time": seeding_time,
            "ratio": ratio,
            "uploaded": uploaded,
            "downloaded": downloaded,
            "avg_upspeed": avg_upspeed,
            "iatime": iatime,
            "dltime": dltime,
            "total_size": total_size,
            "add_time": add_time
        }

    def stop_service(self):
        """
        停止定时服务
        """
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.state != STATE_STOPPED:
                    self._scheduler.shutdown()
        except Exception as e:
            log.exception('【Brush】停止定时服务出错: ')

    def update_brushtask(self, brushtask_id, item):
        """
        新增刷种任务
        """
        ret = self.dbhelper.update_brushtask(brushtask_id, item)
        self.init_config()
        return ret

    def delete_brushtask(self, brushtask_id):
        """
        删除刷种任务
        """
        ret = self.dbhelper.delete_brushtask(brushtask_id)
        self.init_config()
        return ret

    def update_brushtask_state(self, state, brushtask_id=None):
        """
        更新刷种任务状态
        """
        ret = self.dbhelper.update_brushtask_state(tid=brushtask_id, state=state)
        self.init_config()
        return ret

    def get_brushtask_torrents(self, brush_id, active=True):
        """
        获取刷种任务的种子列表
        """
        return self.dbhelper.get_brushtask_torrents(brush_id, active)

    def is_torrent_handled(self, enclosure):
        """
        判断种子是否已经处理过
        """
        return self.dbhelper.get_brushtask_torrent_by_enclosure(enclosure)
