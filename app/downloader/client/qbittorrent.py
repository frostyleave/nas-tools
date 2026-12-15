import base64
import hashlib
import os
import re
import time
from urllib.parse import urlparse, urlunparse

import fastbencode
import qbittorrentapi

import log
from app.downloader.client._base import _IDownloadClient
from app.utils import AsyncRequestUtils, JsonUtils, SiteUtils, StringUtils
from app.utils.types import DownloaderType
from config import Config


class Qbittorrent(_IDownloadClient):
    # 下载器ID
    client_id = "qbittorrent"
    # 下载器类型
    client_type = DownloaderType.QB
    # 下载器名称
    client_name = DownloaderType.QB.value

    # 私有属性
    _client_config: dict
    _torrent_management = False
    # 异步请求使用的会话 Cookie
    _async_cookie_jar = None
    # 客户端实例，首次使用时建立连接
    _qbc = None

    ver = None
    host = None
    port = None
    username = None
    password = None
    name = "测试"

    def __init__(self, config):
        self._client_config = config
        self.download_dir = []
        self.init_config()

    def init_config(self):
        if self._client_config:
            self.host = self._client_config.get('host')
            self.port = int(self._client_config.get('port')) if str(self._client_config.get('port')).isdigit() else 0
            self.username = self._client_config.get('username')
            self.password = self._client_config.get('password')
            self.download_dir = self._client_config.get('download_dir') or []
            self.name = self._client_config.get('name') or ""
            # 种子管理模式
            self._torrent_management = self._client_config.get('torrent_management')
            if self._torrent_management not in ["default", "manual", "auto"]:
                self._torrent_management = "default"

    @classmethod
    def match(cls, ctype):
        return ctype in [cls.client_id, cls.client_type, cls.client_name]

    def get_type(self):
        return self.client_type

    @property
    def qbc(self):
        """
        获取客户端实例，未连接或连接失败时先建立连接
        """
        if not self._qbc:
            self.connect()
        return self._qbc

    def connect(self):
        """
        连接 qbittorrent，登录失败时保留空实例，下次访问再重试
        """
        if self._qbc or not (self.host and self.port):
            return
        self._qbc = self.__login_qbittorrent()
        if not self._qbc:
            return
        try:
            # 种子自动管理模式，根据下载路径设置为下载器设置分类
            self.init_torrent_management()
            # 设置未完成种子添加!qb后缀
            self._qbc.app_set_preferences({"incomplete_files_ext": True})
        except Exception:
            log.exception(f"【{self.client_name}】{self.name} 初始化种子管理出错：")

    def __login_qbittorrent(self):
        """
        连接qbittorrent
        :return: qbittorrent对象
        """
        try:
            # 登录
            qbt = qbittorrentapi.Client(host=self.host,
                                        port=self.port,
                                        username=self.username,
                                        password=self.password,
                                        VERIFY_WEBUI_CERTIFICATE=False,
                                        REQUESTS_ARGS={'timeout': (15, 60)})
            try:
                qbt.auth_log_in()
                self.ver = qbt.app_version()
            except qbittorrentapi.LoginFailed:
                log.exception(f"【{self.client_name}】{self.name} 登录出错：")
                return None
            return qbt
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 连接出错：")
            return None

    def get_status(self):
        if not self.qbc:
            return False
        try:
            return bool(self.qbc.transfer_info())
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 获取状态出错：")
            return False

    def init_torrent_management(self):
        """
        根据设置的标签，自动管理模式下自动创建QB分类
        """
        # 手动
        if self._torrent_management == "manual":
            return
        # 默认则查询当前下载器管理模式
        if self._torrent_management == "default" and not self.__get_qb_auto():
            return
        # 获取下载器目前的分类信息
        categories = self.__get_qb_category()
        # 更新下载器中分类设置
        for dir_item in self.download_dir:
            label = dir_item.get("label")
            save_path = dir_item.get("save_path")
            if not label or not save_path:
                continue
            # 查询分类是否存在
            category_item = categories.get(label)
            if not category_item:
                # 分类不存在，则创建
                self.__update_category(name=label, save_path=save_path)
            else:
                # 如果分类存在，但是路径不一致，则更新
                if os.path.normpath(category_item.get("savePath")) != os.path.normpath(save_path):
                    self.__update_category(name=label, save_path=save_path, is_edit=True)
                    
    def __get_qb_category(self):
        """
        查询下载器中已设置的分类
        """
        if not self.qbc:
            return {}
        return self.qbc.torrent_categories.categories or {}
    
    def __get_qb_auto(self):
        """
        查询下载器是否开启自动管理
        :return: 
        """
        if not self.qbc:
            return {}
        preferences = self.qbc.app_preferences() or {}
        return preferences.get("auto_tmm_enabled")

    def __update_category(self, name, save_path, is_edit=False):
        """
        更新分类
        """
        try:
            if is_edit:
                self.qbc.torrent_categories.edit_category(name=name, save_path=save_path)
                log.info(f"【{self.client_name}】{self.name} 更新分类：{name}，路径：{save_path}")
            else:
                self.qbc.torrent_categories.create_category(name=name, save_path=save_path)
                log.info(f"【{self.client_name}】{self.name} 创建分类：{name}，路径：{save_path}")
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 设置分类：{name}，路径：{save_path} 错误：")

    def __check_category(self, save_path=""):
        """
        自动种子管理模式下检查和设置分类
        """
        # 没有保存目录分类为None，不改变现状
        if not save_path:
            return None
        # 获取下载器中的分类信息，查询是否有匹配该目录的分类
        categories = self.__get_qb_category()
        for category_name, category_item in categories.items():
            catetory_path = category_item.get("savePath")
            if not catetory_path:
                continue
            if os.path.normpath(catetory_path) == os.path.normpath(save_path):
                return category_name
        return None

    @staticmethod
    def __match_tags(tags, required):
        """
        按 qb 返回的逗号分隔标签串做精确匹配
        """
        if not required:
            return True
        if not isinstance(required, list):
            required = [required]
        current = {t.strip() for t in (tags or "").split(",") if t.strip()}
        return all(t in current for t in required if t)

    def get_torrents(self, ids=None, status=None, tag=None):
        """
        获取种子列表
        return: 种子列表, 是否发生异常
        """
        if not self.qbc:
            return [], True
        try:
            torrents = self.qbc.torrents_info(torrent_hashes=ids,
                                              status_filter=status)
            if tag:
                results = [torrent for torrent in torrents
                           if self.__match_tags(torrent.get("tags"), tag)]
                return results or [], False
            return torrents or [], False
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 获取种子列表出错：")
            return [], True

    def _async_base_url(self):
        """
        拼接 Web API 基地址，port 未包含在 host 中时补上
        """
        host = (self.host or "").strip().rstrip("/")
        if not host:
            return ""
        if not host.startswith(("http://", "https://")):
            host = "http://" + host
        parsed = urlparse(host)
        netloc = parsed.netloc
        if self.port and not parsed.port:
            netloc = f"{netloc}:{self.port}"
        return urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))

    def _async_cookies(self):
        """
        异步请求携带的登录 Cookie
        """
        return dict(self._async_cookie_jar) if self._async_cookie_jar else None

    async def _async_login(self):
        """
        异步登录，成功后保存会话 Cookie 供后续请求使用
        """
        base_url = self._async_base_url()
        if not base_url:
            return False
        try:
            res = await AsyncRequestUtils(headers={
                "User-Agent": Config().get_ua(),
                "Referer": base_url
            }).request("post",
                       f"{base_url}/api/v2/auth/login",
                       data={"username": self.username, "password": self.password})
            if res is None:
                return False
            # 各版本登录成功返回 204 空响应，或 200 + "Ok."
            success = res.status_code == 204 \
                or (res.status_code == 200 and res.text.strip() in ("", "Ok.", "Ok"))
            if not success:
                log.warn(f"【{self.client_name}】{self.name} 异步登录失败，状态码: {res.status_code}")
                return False
            # 会话 Cookie 名称随版本变化（SID、QBT_SID_端口），统一解析全部 Cookie
            cookies = {}
            for cookie in res.headers.getall("Set-Cookie", []):
                matched = re.match(r"\s*([^=;]+)=([^;]*)", cookie)
                if matched:
                    cookies[matched.group(1).strip()] = matched.group(2).strip()
            self._async_cookie_jar = cookies or None
            return True
        except Exception:
            log.exception(f"【{self.client_name}】{self.name} 异步登录出错：")
            return False

    async def _async_torrents_info(self, params):
        """
        异步查询种子列表，未登录时先登录再重试
        """
        base_url = self._async_base_url()
        if not base_url:
            return None
        url = f"{base_url}/api/v2/torrents/info"
        req = AsyncRequestUtils(headers={
            "User-Agent": Config().get_ua(),
            "Referer": base_url
        })
        try:
            res = await req.get_res(url, params=params or None, cookies=self._async_cookies())
            if res is not None and res.status_code in (401, 403):
                self._async_cookie_jar = None
                if await self._async_login():
                    res = await req.get_res(url, params=params or None, cookies=self._async_cookies())
            if res is None or res.status_code != 200:
                return None
            return res.json()
        except Exception:
            log.exception(f"【{self.client_name}】{self.name} 异步获取种子列表出错：")
            return None

    async def get_torrents_async(self, ids=None, status=None, tag=None):
        """
        异步获取种子列表
        return: 种子列表, 是否发生异常
        """
        params = {}
        if ids:
            params["hashes"] = "|".join(str(x) for x in ids) if isinstance(ids, list) else str(ids)
        if status:
            params["filter"] = status
        torrents = await self._async_torrents_info(params)
        if torrents is None:
            return [], True
        if tag:
            if not isinstance(tag, list):
                tag = [tag]
            results = [torrent for torrent in torrents
                       if self.__match_tags(torrent.get("tags"), tag)]
            return results, False
        return torrents, False

    def get_completed_torrents(self, ids=None, tag=None):
        """
        获取已完成的种子（下载进度 100%，与是否暂停/做种状态无关）
        return: 种子列表, 如发生异常则返回None
        """
        if not self.qbc:
            return None
        # completed 过滤按下载进度判断，qB 各版本语义一致
        torrents, error = self.get_torrents(status="completed", ids=ids, tag=tag)
        return None if error else torrents or []

    def get_downloading_torrents(self, ids=None, tag=None):
        """
        获取正在下载的种子
        return: 种子列表, 如发生异常则返回None
        """
        if not self.qbc:
            return None
        torrents, error = self.get_torrents(ids=ids,
                                            status="downloading",
                                            tag=tag)
        return None if error else torrents or []

    def remove_torrents_tag(self, ids, tag):
        """
        移除种子Tag
        :param ids: 种子Hash列表
        :param tag: 标签内容
        """
        try:
            return self.qbc.torrents_remove_tags(tags=tag, torrent_hashes=ids)
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 移除种子tag出错: ")
            return False

    def set_torrents_status(self, ids, tags=None):
        """
        设置种子状态为已整理，以及是否强制做种
        """
        if not self.qbc:
            return
        try:
            # 打标签
            self.qbc.torrents_add_tags(tags="已整理", torrent_hashes=ids)
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 设置种子状态为已整理出错：")

    def torrents_set_force_start(self, ids):
        """
        设置强制作种
        """
        try:
            self.qbc.torrents_set_force_start(enable=True, torrent_hashes=ids)
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 设置强制做种出错：")

    def get_transfer_task(self, tag=None, match_path=False):
        """
        获取下载文件转移任务种子
        """
        # 处理下载完成的任务
        torrents = self.get_completed_torrents() or []
        trans_tasks = []
        for torrent in torrents:
            torrent_tags = torrent.get("tags") or ""
            # 含"已整理"tag的不处理
            if self.__match_tags(torrent_tags, "已整理"):
                continue
            # 开启标签隔离，未包含指定标签的不处理
            if tag and not self.__match_tags(torrent_tags, tag):
                continue
            path = torrent.get("save_path")
            # 无法获取下载路径的不处理
            if not path:
                continue
            true_path, replace_flag = self.get_replace_path(path, self.download_dir)
            # 开启目录隔离，未进行目录替换的不处理
            if match_path and not replace_flag:
                continue
            content_path = torrent.get("content_path")
            if content_path:
                trans_name = content_path.replace(path, "").replace("\\", "/")
                trans_name = trans_name.removeprefix('/')
            else:
                trans_name = torrent.get('name')
            trans_tasks.append({
                'path': os.path.join(true_path, trans_name).replace("\\", "/"),
                'id': torrent.get('hash')
            })
        return trans_tasks

    def get_remove_torrents(self, config=None):
        """
        获取自动删种任务种子
        """
        if not config:
            return []
        remove_torrents = []
        remove_torrents_ids = []
        torrents, error_flag = self.get_torrents(tag=config.get("filter_tags"))
        if error_flag:
            return []
        ratio = config.get("ratio")
        # 做种时间 单位：小时
        seeding_time = config.get("seeding_time")
        # 大小 单位：GB
        size = config.get("size")
        minsize = size[0] * 1024 * 1024 * 1024 if size else 0
        maxsize = size[-1] * 1024 * 1024 * 1024 if size else 0
        # 平均上传速度 单位 KB/s
        upload_avs = config.get("upload_avs")
        savepath_key = config.get("savepath_key")
        tracker_key = config.get("tracker_key")
        qb_state = config.get("qb_state")
        qb_category = config.get("qb_category")
        for torrent in torrents:
            date_done = torrent.completion_on if torrent.completion_on > 0 else torrent.added_on
            date_now = int(time.time())
            torrent_seeding_time = date_now - date_done if date_done else 0
            torrent_upload_avs = torrent.uploaded / torrent_seeding_time if torrent_seeding_time else 0
            if ratio and torrent.ratio <= ratio:
                continue
            if seeding_time and torrent_seeding_time <= seeding_time * 3600:
                continue
            if size and (torrent.size >= maxsize or torrent.size <= minsize):
                continue
            if upload_avs and torrent_upload_avs >= upload_avs * 1024:
                continue
            if savepath_key and not re.findall(savepath_key, torrent.save_path, re.IGNORECASE):
                continue
            if tracker_key and not re.findall(tracker_key, torrent.tracker, re.IGNORECASE):
                continue
            if qb_state and torrent.state not in qb_state:
                continue
            if qb_category and torrent.category not in qb_category:
                continue
            remove_torrents.append({
                "id": torrent.hash,
                "name": torrent.name,
                "site": SiteUtils.get_url_sld(torrent.tracker),
                "size": torrent.size
            })
            remove_torrents_ids.append(torrent.hash)
        if config.get("samedata") and remove_torrents:
            remove_torrents_plus = []
            for remove_torrent in remove_torrents:
                name = remove_torrent.get("name")
                size = remove_torrent.get("size")
                for torrent in torrents:
                    if torrent.name == name and torrent.size == size and torrent.hash not in remove_torrents_ids:
                        remove_torrents_plus.append({
                            "id": torrent.hash,
                            "name": torrent.name,
                            "site": SiteUtils.get_url_sld(torrent.tracker),
                            "size": torrent.size
                        })
            remove_torrents_plus += remove_torrents
            return remove_torrents_plus
        return remove_torrents

    def __get_last_add_torrentid_by_tag(self, tag, status=None):
        """
        根据种子的下载链接获取下载中或暂停的钟子的ID
        :return: 种子ID
        """
        try:
            torrents, _ = self.get_torrents(status=status, tag=tag)
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 根据种子的下载链接获取下载中或暂停的钟子的ID 出错：")
            return None
        if torrents:
            return torrents[0].get("hash")
        else:
            return None

    def get_torrent_id_by_tag(self, tag, status=None):
        """
        通过标签多次尝试获取刚添加的种子ID，并移除标签
        """
        torrent_id = None
        # QB添加下载后需要时间，最多重试5次，每次间隔5秒
        for i in range(5):
            torrent_id = self.__get_last_add_torrentid_by_tag(tag=tag,
                                                              status=status)
            if torrent_id:
                self.remove_torrents_tag(torrent_id, tag)
                break
            if i < 4:
                time.sleep(5)
        return torrent_id

    def add_torrent(self,
                    content,
                    is_paused=False,
                    download_dir=None,
                    tag=None,
                    category=None,
                    content_layout=None,
                    upload_limit=None,
                    download_limit=None,
                    ratio_limit=None,
                    seeding_time_limit=None,
                    cookie=None
                    ) -> tuple[bool, str | None]:
        """
        添加种子
        :param content: 种子urls或文件
        :param is_paused: 添加后暂停
        :param tag: 标签
        :param download_dir: 下载路径
        :param category: 分类
        :param content_layout: 布局
        :param upload_limit: 上传限速 Kb/s
        :param download_limit: 下载限速 Kb/s
        :param ratio_limit: 分享率限制
        :param seeding_time_limit: 做种时间限制
        :param cookie: 站点Cookie用于辅助下载种子
        :return: bool
        """
        if not self.qbc or not content:
            return False, None
        if isinstance(content, str):
            urls = content
            torrent_files = None
        else:
            urls = None
            torrent_files = content
        if download_dir:
            save_path = download_dir
            is_auto = False
        else:
            save_path = None
            is_auto = None
        if not category:
            category = None
        if tag:
            tags = tag
        else:
            tags = None
        if not content_layout:
            content_layout = None
        if upload_limit:
            upload_limit = int(upload_limit) * 1024
        else:
            upload_limit = None
        if download_limit:
            download_limit = int(download_limit) * 1024
        else:
            download_limit = None
        if ratio_limit:
            ratio_limit = round(float(ratio_limit), 2)
        else:
            ratio_limit = None
        if seeding_time_limit:
            seeding_time_limit = int(seeding_time_limit)
        else:
            seeding_time_limit = None

        try:
            # 读取设置的管理模式
            if is_auto is None:
                match self._torrent_management:
                    case "default":
                        if self.__get_qb_auto():
                            is_auto = True
                    case "auto":
                        is_auto = True
                    case "manual":
                        is_auto = False

            # 自动管理模式没有分类时，根据保存目录获取
            if is_auto and not category:
                category = self.__check_category(save_path)

            # 添加下载
            qbc_ret = self.qbc.torrents_add(urls=urls,
                                            torrent_files=torrent_files,
                                            save_path=save_path,
                                            category=category,
                                            is_paused=is_paused,
                                            tags=tags,
                                            content_layout=content_layout,
                                            upload_limit=upload_limit,
                                            download_limit=download_limit,
                                            ratio_limit=ratio_limit,
                                            seeding_time_limit=seeding_time_limit,
                                            use_auto_torrent_management=is_auto,
                                            cookie=cookie)

            if not qbc_ret:
                log.warn(f"【{self.client_name}】{self.name} 添加种子失败")
                return False, None

            # 5.2.x版本
            if not isinstance(qbc_ret, str):
                if hasattr(qbc_ret, 'added_torrent_ids') and hasattr(qbc_ret, 'success_count'):
                    success_count = qbc_ret.success_count
                    if success_count > 0:
                        added_torrent_ids = qbc_ret.added_torrent_ids
                        if added_torrent_ids:
                            return True, added_torrent_ids[0]
                        torrent_hash = self._get_torrent_hash(content)
                        return True, torrent_hash
                log.warn(f"【{self.client_name}】{self.name} 添加种子错误：{qbc_ret}")

            if qbc_ret.find('added_torrent_ids') > 0:
                ret_data = JsonUtils.loads(qbc_ret, default={})
                # 添加成功
                if ret_data and ret_data.get('success_count', 0) > 0:
                    # 优先取返回的id
                    added_torrent_ids = ret_data.get('added_torrent_ids', [])
                    if added_torrent_ids:
                        return True, added_torrent_ids[0]
                    torrent_hash = self._get_torrent_hash(content)
                    return True, torrent_hash
            
            success = str(qbc_ret).find("Ok") != -1
            if success:
                torrent_hash = self._get_torrent_hash(content)
                return True, torrent_hash
            
            log.warn(f"【{self.client_name}】{self.name} 添加种子错误：{qbc_ret}")
            return False, None
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 添加种子出错：")
            return False, None
        
    @staticmethod
    def _get_torrent_hash(content: str | bytes) -> str | None:
        """
        从磁力链接(str)或 .torrent 文件内容(bytes)中提取 v1 info hash
        """
        if isinstance(content, str):
            match = re.search(r'xt=urn:btih:([a-fA-F0-9]{40}|[a-zA-Z2-7]{32})', content)
            if not match:
                log.warn("在磁力链接字符串中未找到 v1 (btih) hash")
                return None
            value = match.group(1)
            # base32 编码的 hash 需要转换为十六进制
            if len(value) == 32:
                try:
                    return base64.b32decode(value.upper()).hex()
                except Exception:
                    log.exception("[qbittorrent]转换 base32 hash 失败:")
                    return None
            return value.lower()
        elif isinstance(content, bytes):
            try:
                torrent_data = fastbencode.bdecode(content)
                info_dict = torrent_data[b'info']
                info_bencoded = fastbencode.bencode(info_dict)
                hash_v1 = hashlib.sha1(info_bencoded).hexdigest()
                return hash_v1.lower()
            except Exception:
                log.exception("[qbittorrent]解析 torrent 文件内容失败:")
                return None
        else:
            log.error(f"输入类型错误: 需要 str 或 bytes, 但收到了 {type(content)}")
            return None

    def start_torrents(self, ids):
        if not self.qbc:
            return False
        try:
            return self.qbc.torrents_resume(torrent_hashes=ids)
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 开始下载出错：")
            return False

    def stop_torrents(self, ids):
        if not self.qbc:
            return False
        try:
            return self.qbc.torrents_pause(torrent_hashes=ids)
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 停止下载出错：")
            return False

    def delete_torrents(self, delete_file, ids):
        if not self.qbc:
            return False
        if not ids:
            return False
        try:
            self.qbc.torrents_delete(delete_files=delete_file, torrent_hashes=ids)
            return True
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 删除种子出错：")
            return False

    def get_files(self, tid):
        try:
            return self.qbc.torrents_files(torrent_hash=tid)
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 获取文件列表出错：")
            return None

    def set_files(self, **kwargs):
        """
        设置下载文件的状态，priority为0为不下载，priority为1为下载
        """
        if not kwargs.get("torrent_hash") or not kwargs.get("file_ids"):
            return False
        try:
            self.qbc.torrents_file_priority(torrent_hash=kwargs.get("torrent_hash"),
                                            file_ids=kwargs.get("file_ids"),
                                            priority=kwargs.get("priority"))
            return True
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 设置下载文件状态出错：")
            return False

    def set_torrent_tag(self, **kwargs):
        pass

    def get_download_dirs(self):
        if not self.qbc:
            return []
        ret_dirs = []
        try:
            categories = self.qbc.torrents_categories(requests_args={'timeout': (10, 30)}) or {}
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 获取下载文件夹出错：")
            return []
        for category in categories.values():
            if category and category.get("savePath") and category.get("savePath") not in ret_dirs:
                ret_dirs.append(category.get("savePath"))
        return ret_dirs

    def set_uploadspeed_limit(self, ids, limit):
        """
        设置上传限速，单位bytes/sec
        """
        if not self.qbc:
            return
        if not ids or not limit:
            return
        self.qbc.torrents_set_upload_limit(limit=int(limit),
                                           torrent_hashes=ids)

    def set_downloadspeed_limit(self, ids, limit):
        """
        设置下载限速，单位bytes/sec
        """
        if not self.qbc:
            return
        if not ids or not limit:
            return
        self.qbc.torrents_set_download_limit(limit=int(limit),
                                             torrent_hashes=ids)

    def change_torrent(self, **kwargs):
        """
        修改种子状态
        """
        pass

    def __format_progress(self, Torrents):
        """
        格式化下载进度
        """
        DispTorrents = []
        for torrent in Torrents:
            # 进度
            progress = round(torrent.get('progress') * 100, 1)
            total_size = int(torrent.get('size'))
            downloaded = int(torrent.get('completed'))
            sizeprogress = (f"{StringUtils.str_filesize(downloaded)}B / {StringUtils.str_filesize(total_size)}B").replace('BB', 'B')
            _dlspeed = '0'
            _upspeed = '0'
            if torrent.get('state') in ['pausedDL', 'stoppedDL']:
                state = "Stoped"
                speed = "已暂停"
            else:
                state = "Downloading"
                _dlspeed = StringUtils.str_filesize(torrent.get('dlspeed'))
                _upspeed = StringUtils.str_filesize(torrent.get('upspeed'))
                if progress >= 100:
                    speed = f"{chr(8595)}{_dlspeed}B/s {chr(8593)}{_upspeed}B/s"
                else:
                    eta = StringUtils.str_timelong(torrent.get('eta'))
                    speed = f"{chr(8595)}{_dlspeed}B/s {chr(8593)}{_upspeed}B/s {eta}"
                speed = speed.replace('BB', 'B')
            # 主键
            DispTorrents.append({
                'id': torrent.get('hash'),
                'name': torrent.get('name'),
                'speed': speed,
                'dlspeed': _dlspeed,
                'upspeed': _upspeed,
                'state': state,
                'progress': progress,
                'sizeprogress': sizeprogress
            })
        return DispTorrents

    def get_downloading_progress(self, tag=None, ids=None):
        """
        获取正在下载的种子进度
        """
        return self.__format_progress(self.get_downloading_torrents(tag=tag, ids=ids) or [])

    async def get_downloading_progress_async(self, tag=None, ids=None):
        """
        异步获取正在下载的种子进度
        """
        torrents, _ = await self.get_torrents_async(ids=ids, status="downloading", tag=tag)
        return self.__format_progress(torrents or [])

    def set_speed_limit(self, download_limit=None, upload_limit=None):
        """
        设置速度限制
        :param download_limit: 下载速度限制，单位KB/s
        :param upload_limit: 上传速度限制，单位kB/s
        """
        if not self.qbc:
            return
        download_limit = download_limit * 1024
        upload_limit = upload_limit * 1024
        try:
            if self.qbc.transfer.upload_limit != upload_limit:
                self.qbc.transfer.upload_limit = upload_limit
            if self.qbc.transfer.download_limit != download_limit:
                self.qbc.transfer.download_limit = download_limit
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 设置速度限制出错：")
            return False

    def recheck_torrents(self, ids):
        if not self.qbc:
            return False
        try:
            return self.qbc.torrents_recheck(torrent_hashes=ids)
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 检验种子出错：")
            return False

    def get_client_speed(self):
        if not self.qbc:
            return False
        try:
            transfer_info = self.qbc.transfer.info
            if transfer_info:
                return {
                    "up_speed": transfer_info.get('up_info_speed'),
                    "dl_speed": transfer_info.get('dl_info_speed')
                }
            return False
        except Exception as err:
            log.exception(f"【{self.client_name}】{self.name} 获取客户端速度出错：")
            return False
