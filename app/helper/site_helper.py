import os
import re
from typing import ClassVar

from lxml import etree

from app.utils import PathUtils, SystemUtils
from app.utils.constants import Constants
from app.utils.time_utils import TimeUtils


class SiteHelper:

    # 未登录页特征：密码输入框
    PASSWORD_INPUT_XPATH = "//input[@type='password']"
    # 已登录页特征：登出链接或表单
    LOGGED_IN_XPATHS: ClassVar[list[str]] = [
        '//a[contains(@href, "logout")'
        + ' or contains(@data-url, "logout")'
        + ' or contains(@href, "mybonus")'
        + ' or contains(@onclick, "logout")'
        + ' or contains(@href, "usercp")]',
        '//form[contains(@action, "logout")]'
    ]
    # 已登录页特征：用户信息面板
    USER_INFO_XPATH = '//div[@class="user-info-side"]'

    @classmethod
    def is_logged_in(cls, html_text):
        """
        判断站点是否已经登陆
        :param html_text:
        :return:
        """
        html = etree.HTML(html_text)
        if not html:
            return False
        # 存在明显的密码输入框，说明未登录
        if html.xpath(cls.PASSWORD_INPUT_XPATH):
            return False
        # 是否存在登出和用户面板等链接
        for xpath in cls.LOGGED_IN_XPATHS:
            if html.xpath(xpath):
                return True
        user_info_div = html.xpath(cls.USER_INFO_XPATH)
        return bool(user_info_div)

    @staticmethod
    def get_url_subtitle_name(disposition, url):
        """
        从站点下载请求中获取字幕文件名
        """
        fname = re.findall(r"filename=\"?(.+)\"?", disposition or "")
        if fname:
            fname = str(fname[0].encode('ISO-8859-1').decode()).split(";")[0].strip()
            fname = fname.removesuffix('"')
        elif url and os.path.splitext(url)[-1] in (Constants.RMT_SUBEXT + ['.zip']):
            fname = url.split("/")[-1]
        else:
            fname = str(TimeUtils.now())
        # 站点返回的文件名不可信，只保留文件名，防止路径穿越
        return PathUtils.safe_filename(fname)

    @staticmethod
    def transfer_subtitle(source_sub_file, media_file):
        """
        转移站点字幕
        """
        new_sub_file = f"{os.path.splitext(media_file)[0]}{os.path.splitext(source_sub_file)[-1]}"
        if os.path.exists(new_sub_file):
            return 1
        else:
            return SystemUtils.copy(source_sub_file, new_sub_file)

    @staticmethod
    def parse_cookies(cookies: list) -> str:
        """
        将浏览器返回的cookies转化为字符串
        """
        if not cookies:
            return ""
        cookie_str = ""
        for cookie in cookies:
            cookie_str += f"{cookie['name']}={cookie['value']}; "
        return cookie_str