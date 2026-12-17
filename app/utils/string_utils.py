import ast
import bisect
import hashlib
import operator
import random
import re
import string
from datetime import datetime, timedelta

import cn2an
from dateutil.parser import isoparse
from dateutil.parser import parse as parse_date

import log
from app.utils import zhconv_compat as zhconv
from app.utils.time_utils import TimeUtils
from app.utils.types import MediaType

# 中文标点符号（内联自 zhon.hanzi.punctuation，避免额外依赖）
ZH_PUNC = (
    "＂＃＄％＆＇（）＊＋"
    "，－／：；＜＝＞＠［"
    "＼］＾＿｀｛｜｝～｟"
    "｠｢｣､　、〃〈〉《"
    "》「」『』【】〔〕〖"
    "〗〘〙〚〛〜〝〞〟〰"
    "〾〿–—‘’‛“”„"
    "‟…‧﹏﹑﹔·．！？"
    "｡。"
)

# 需要忽略的特殊字符
CONVERT_EMPTY_CHARS = r"[、.。,，・·:：;；!！'’\"“”()（）\[\]【】「」\-——\+\|\\_/&#～~]"

# 不可见格式字符：软连字符、零宽字符、方向控制符、BOM
_INVISIBLE_CHARS_RE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")

# 标题清理时去除的首尾字符集合（str.strip 的参数是字符集合，不是子串）
DEFAULT_CHARS_TO_STRIP = r'.-/\\&#_'

# 构建映射表（模块加载时执行一次）
_FULL_TO_HALF_MAP = {
    ord(chr(c + 0xFEE0)): c        # 全角可见字符 -> 半角
    for c in range(0x21, 0x7F)
}
_FULL_TO_HALF_MAP[0x3000] = 0x20   # 全角空格 -> 半角空格

CHINESE_TO_DIGIT = {
    "零": 0, 
    "一": 1, 
    "二": 2, 
    "三": 3, 
    "四": 4, 
    "五": 5, 
    "六": 6, 
    "七": 7, 
    "八": 8, 
    "九": 9
}

class StringUtils:

    _ARITH_OPS = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod,
    }

    @classmethod
    def eval_arithmetic(cls, expr):
        """
        计算只包含数字、+ - * / // % 与括号的算术表达式

        :raises ValueError: 表达式包含其它语法或运算无法完成
        """
        def _eval(node):
            if isinstance(node, ast.Expression):
                return _eval(node.body)
            if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) \
                    and not isinstance(node.value, bool):
                return node.value
            if isinstance(node, ast.BinOp) and type(node.op) in cls._ARITH_OPS:
                return cls._ARITH_OPS[type(node.op)](_eval(node.left), _eval(node.right))
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
                value = _eval(node.operand)
                return value if isinstance(node.op, ast.UAdd) else -value
            raise ValueError(f"不支持的表达式: {ast.dump(node)}")

        try:
            tree = ast.parse(expr, mode="eval")
        except SyntaxError as err:
            raise ValueError(str(err)) from err
        return _eval(tree)

    @staticmethod
    def num_filesize(text):
        """
        将文件大小文本转化为字节
        """
        if not text:
            return 0
        if not isinstance(text, str):
            text = str(text)
        if text.isdigit():
            return int(text)
        text = text.replace(",", "").replace(" ", "").upper()
        size = re.sub(r"[KMGTPI]*B?", "", text, flags=re.IGNORECASE)
        if not size:
            return 0
        try:
            size = float(size)
        except Exception as e:
            log.exception('num_filesize error:')
            return 0
        if text.find("PB") != -1 or text.find("PIB") != -1:
            size *= 1024 ** 5
        elif text.find("TB") != -1 or text.find("TIB") != -1:
            size *= 1024 ** 4
        elif text.find("GB") != -1 or text.find("GIB") != -1:
            size *= 1024 ** 3
        elif text.find("MB") != -1 or text.find("MIB") != -1:
            size *= 1024 ** 2
        elif text.find("KB") != -1 or text.find("KIB") != -1:
            size *= 1024
        return round(size)

    @staticmethod
    def str_timelong(time_sec):
        """
        将数字转换为时间描述
        """
        if not isinstance(time_sec, int) or not isinstance(time_sec, float):
            try:
                time_sec = float(time_sec)
            except Exception as e:
                log.exception('str_timelong error:')
                return ""
        d = [(0, '秒'), (60 - 1, '分'), (3600 - 1, '小时'), (86400 - 1, '天')]
        s = [x[0] for x in d]
        index = bisect.bisect_left(s, time_sec) - 1
        if index == -1:
            return str(time_sec)
        else:
            b, u = d[index]
        return str(round(time_sec / (b + 1))) + u

    @staticmethod
    def number_to_cn(an_input):
        """
        阿拉伯数字转中文数字
        """
        return cn2an.an2cn(an_input, "low")
    
    @staticmethod
    def cn_to_number(cn_input) -> int:
        """
        中文数字转阿拉伯数字
        """
        an_str = cn2an.cn2an(cn_input, mode='smart')
        return int(an_str)

    @staticmethod
    def contain_chinese(word):
        """
        判断是否含有中文
        """
        if isinstance(word, list):
            word = " ".join(word)
        chn = re.compile(r'[\u4e00-\u9fff]')
        return bool(chn.search(word))
    
    @staticmethod
    def contain_traditional_chinese(text: str) -> bool:
        """
        检查字符串是否至少包含一个非简体（即繁体或异体）字符
        """
        if not isinstance(text, str) or not text:
            return False
        return not zhconv.issimp(text)
    
    @staticmethod
    def is_japanese(word):
        jap = re.compile(r'[\u3040-\u309F\u30A0-\u30FF]')
        return bool(jap.search(word))

    @staticmethod
    def is_korean(word):
        kor = re.compile(r'[\uAC00-\uD7FF]')
        return bool(kor.search(word))

    @staticmethod
    def is_all_chinese(word):
        """
        判断是否全是中文
        """
        for ch in word:
            if ch == ' ':
                continue
            if '\u4e00' <= ch <= '\u9fff':
                continue
            else:
                return False
        return True

    @staticmethod
    def is_all_number(word):
        """
        判断是否全是数字
        """
        for ch in word:
            if ch == ' ':
                continue
            if ch.isdigit():
                continue
            else:
                return False
        return True

    @staticmethod
    def is_english_or_number(word):
        """
        判断是否全是英文和数字
        """
        eng = re.compile(r'^[a-zA-Z0-9\s]+$')
        return bool(eng.search(word))

    @staticmethod
    def is_alpha_numeric_punct(s):
        eng = re.compile(r'^[a-zA-Z0-9!"#$%&\'()*+,-./:;<=>?@[\]^_`{|}~]+$')
        return eng.search(s)
    
    @staticmethod
    def is_all_en_character(s: str) -> bool:
        # 正则表达式匹配字母、数字、空格、常见标点符号和特殊符号 @ 和 #
        pattern = r'^[a-zA-Z0-9\s.,!?;:\'"()\-@#]+$'
        return bool(re.fullmatch(pattern, s))

    @staticmethod
    def is_all_chinese_and_mark(text: str) -> bool:
        """
        判断字符串是否全部由中文字符或中/英文标点符号组成
        （不包含字母、数字、emoji 等）

        :param text: 待判断字符串
        :return: True/False
        """
        if not text:
            return False

        # 英文标点（string.punctuation）+ 中文标点（ZH_PUNC）
        allowed_punct = re.escape(ZH_PUNC + string.punctuation)

        # 匹配规则：
        # \u4e00-\u9fff 是中文基本区（汉字）
        pattern = f"^[\u4e00-\u9fff{allowed_punct}]+$"

        return bool(re.match(pattern, text))

    @staticmethod
    def xstr(s):
        """
        字符串None输出为空
        """
        return s if s else ''

    @staticmethod
    def str_sql(in_str):
        """
        转化SQL字符
        """
        return "" if not in_str else str(in_str)

    @staticmethod
    def str_int(text):
        """
        web字符串转int，文本中带标签时取其中的数字
        :param text:
        :return:
        """
        if not text:
            return 0
        value = str(text).strip().replace(',', '')
        try:
            return int(value)
        except ValueError:
            # 页面文本可能带标签，如“做种数:2”
            match = re.search(r"[-+]?\d+", value)
            if match:
                return int(match.group())
            log.debug(f"字符串转整数失败: {text!r}")
            return 0

    @staticmethod
    def str_float(text):
        """
        web字符串转float
        :param text:
        :return:
        """
        float_val = 0.0
        if not text:
            return 0.0
        try:
            text = text.strip().replace(',', '')
            if text:
                float_val = float(text)
            else:
                float_val = 0.0
        except Exception as e:
            log.exception('str_float error:')
        return float_val

    @staticmethod
    def handler_special_chars(text, replace_word="", allow_space=False):
        """
        忽略特殊字符
        """
        if not text:
            return text
        if not isinstance(text, list):
            text = re.sub(r"[\u200B-\u200D\uFEFF]",
                          "",
                          re.sub(rf"{CONVERT_EMPTY_CHARS}", replace_word, text),
                          flags=re.IGNORECASE)
            if not allow_space:
                return re.sub(r"\s+", "", text).translate(_FULL_TO_HALF_MAP)
            else:
                return re.sub(r"\s+", " ", text).strip().translate(_FULL_TO_HALF_MAP)
        else:
            return [StringUtils.handler_special_chars(x) for x in text]

    @staticmethod
    def str_filesize(size, pre=2):
        """
        将字节计算为文件大小描述（带单位的格式化后返回）
        """
        if size is None:
            return ""
        size = re.sub(r"\s|B|iB", "", str(size), flags=re.IGNORECASE)
        if size.replace(".", "").isdigit():
            try:
                size = float(size)
                d = [(1024 - 1, 'K'), (1024 ** 2 - 1, 'M'), (1024 ** 3 - 1, 'G'), (1024 ** 4 - 1, 'T')]
                s = [x[0] for x in d]
                index = bisect.bisect_left(s, size) - 1
                if index == -1:
                    return str(size) + "B"
                else:
                    b, u = d[index]
                return str(round(size / (b + 1), pre)) + u
            except Exception as e:
                log.exception('str_filesize error:')
                return ""
        if re.findall(r"[KMGTP]", size, re.IGNORECASE):
            return size
        else:
            return size + "B"

    @staticmethod
    def clear_file_name(name):
        if not name:
            return None
        return re.sub(r"[*?\\/\"<>~|]", "", name, flags=re.IGNORECASE).replace(":", "：")

    @staticmethod
    def remove_invisible_chars(text):
        """
        移除零宽字符、方向控制符、软连字符、BOM 等不可见格式字符
        """
        if not text:
            return text
        return _INVISIBLE_CHARS_RE.sub("", text)

    @staticmethod
    def get_keyword_from_string(content):
        """
        从搜索关键字中拆分中年份、季、集、类型
        """
        if not content:
            return None, None, None, None, None, None
        # 去掉查询中的电影或电视剧关键字
        if re.search(r'^电视剧|\s+电视剧|^动漫|\s+动漫', content):
            mtype = MediaType.TV
        else:
            mtype = None
        content = re.sub(r'^电影|^电视剧|^动漫|\s+电影|\s+电视剧|\s+动漫', '', content).strip()
        # 稍微切一下剧集吧
        season_num = None
        episode_num = None
        year = None
        season_re = re.search(r"第\s*([0-9一二三四五六七八九十]+)\s*季", content, re.IGNORECASE)
        if season_re:
            mtype = MediaType.TV
            season_num = StringUtils.cn_to_number(season_re.group(1))
        episode_re = re.search(r"第\s*([0-9一二三四五六七八九十百零]+)\s*集", content, re.IGNORECASE)
        if episode_re:
            mtype = MediaType.TV
            episode_num = StringUtils.cn_to_number(episode_re.group(1))
            if episode_num and not season_num:
                season_num = 1
        year_re = re.search(r"[\s(]+(\d{4})[\s)]*", content)
        if year_re:
            year = year_re.group(1)
        # 去掉 "xxx篇" 后缀（如番剧名）
        season_name = re.sub(
            r'([\s|.].*)(篇){1}', '',
            content,
            flags=re.IGNORECASE).strip()
        base_content = season_name if season_name and season_name != content else content
        # 去掉季、集、年份
        key_word = re.sub(
            r'第\s*[0-9一二三四五六七八九十]+\s*季|第\s*[0-9一二三四五六七八九十百零]+\s*集|[\s(]+(\d{4})[\s)]*', '',
            base_content,
            flags=re.IGNORECASE).strip()
        if key_word:
            key_word = re.sub(r'\s+', ' ', key_word)
        if not key_word:
            key_word = year

        return mtype, key_word, season_num, episode_num, year, content

    @staticmethod
    def generate_random_str(randomlength=16):
        """
        生成一个指定长度的随机字符串
        """
        random_str = ''
        base_str = 'ABCDEFGHIGKLMNOPQRSTUVWXYZabcdefghigklmnopqrstuvwxyz0123456789'
        length = len(base_str) - 1
        for i in range(randomlength):
            random_str += base_str[random.randint(0, length)]
        return random_str

    @staticmethod
    def get_time_stamp(date):
        tempsTime = None
        try:
            tempsTime = parse_date(date)
        except Exception as e:
            log.exception('get_time_stamp error:')
        return tempsTime

    @staticmethod
    def unify_datetime_str(datetime_str):
        """
        日期时间格式化 统一转成 2020-10-14 07:48:04 这种格式
        # 场景1: 带有时区的日期字符串 eg: Sat, 15 Oct 2022 14:02:54 +0800
        # 场景2: 中间带T的日期字符串 eg: 2020-10-14T07:48:04
        # 场景3: 中间带T的日期字符串 eg: 2020-10-14T07:48:04.208
        # 场景4: 日期字符串以GMT结尾 eg: Fri, 14 Oct 2022 07:48:04 GMT
        # 场景5: 日期字符串以UTC结尾 eg: Fri, 14 Oct 2022 07:48:04 UTC
        # 场景6: 日期字符串以Z结尾 eg: Fri, 14 Oct 2022 07:48:04Z
        # 场景7: 日期字符串为相对时间 eg: 1 month, 2 days ago
        :param datetime_str:
        :return:
        """
        # 传入的参数如果是None 或者空字符串 直接返回
        if not datetime_str:
            return datetime_str

        # 数字（如注册时间戳）转成字符串后统一解析
        if isinstance(datetime_str, (int, float)):
            datetime_str = str(datetime_str)
        try:
            return StringUtils.parse_time_string(datetime_str)
        except Exception:
            log.exception('unify_datetime_str error:')
            return datetime_str

    @staticmethod
    def timestamp_to_date(timestamp, date_format='%Y-%m-%d %H:%M:%S'):
        """
        时间戳转日期
        :param timestamp:
        :param date_format:
        :return:
        """
        if isinstance(timestamp, str) and not timestamp.isdigit():
            return timestamp
        try:
            return TimeUtils.timestamp_to_datetime(int(timestamp)).strftime(date_format)
        except Exception as e:
            log.exception('timestamp_to_date error:')
            return timestamp

    @staticmethod
    def convert_chinese_to_digit(chinese_str):
        # 将中文数字转换为阿拉伯数字
        digit_str = ''.join(str(CHINESE_TO_DIGIT.get(char, char)) for char in chinese_str)
        return int(digit_str) if digit_str.isdigit() else None

    @staticmethod
    def parse_relative_time(now, time_str):
        # 处理 today / yesterday
        word = time_str.strip().lower()
        if word in ("today", "yesterday"):
            return now - timedelta(days=1) if word == "yesterday" else now

        # 处理 "约X小时" 和 "约X分钟"
        match = re.match(r'约([零一二三四五六七八九\d]+)(小时|分钟)', time_str)
        if match:
            amount = StringUtils.convert_chinese_to_digit(match.group(1))
            if amount is None:
                raise ValueError("Unsupported time format")
            if '小时' in match.group(2):
                return now - timedelta(hours=amount)
            elif '分钟' in match.group(2):
                return now - timedelta(minutes=amount)

        # 处理 "X天"
        match = re.match(r'([零一二三四五六七八九\d]+)天', time_str)
        if match:
            days = StringUtils.convert_chinese_to_digit(match.group(1))
            if days is None:
                raise ValueError("Unsupported time format")
            return now - timedelta(days=days)

        # 处理 "今天 HH:mm" 和 "昨天 HH:mm"
        match = re.match(r'(今天|昨天)\s(\d{1,2}:\d{2})', time_str)
        if match:
            date_part = now if match.group(1) == '今天' else now - timedelta(days=1)
            time_part = match.group(2)
            return datetime.strptime(f"{date_part.strftime('%Y-%m-%d')} {time_part}", '%Y-%m-%d %H:%M')

        # 处理 "1 month, 2 days ago" / "a month ago" 这类英文相对时间，单位与数量最多两段
        match = re.match(
            r'(\d+|an?)\s+(month|day|week|year|hour|minute)s?'
            r'(?:\s*,?\s*(\d+)\s+(month|day|week|year|hour|minute)s?)?'
            r'\s+ago',
            time_str,
            re.IGNORECASE
        )
        if match:
            first = match.group(1)
            amount1 = int(first) if first.isdigit() else 1
            parts = ((match.group(2).lower(), amount1),)
            if match.group(3):
                parts += ((match.group(4).lower(), int(match.group(3))),)

            time_delta = timedelta()
            for unit, amount in parts:
                if unit == "day":
                    time_delta += timedelta(days=amount)
                elif unit == "week":
                    time_delta += timedelta(weeks=amount)
                elif unit == "month":
                    time_delta += timedelta(days=30 * amount)
                elif unit == "year":
                    time_delta += timedelta(days=365 * amount)
                elif unit == "hour":
                    time_delta += timedelta(hours=amount)
                elif unit == "minute":
                    time_delta += timedelta(minutes=amount)

            return now - time_delta

        return None

    @staticmethod
    def parse_time_string(time_str):

        if not time_str:
            return ''

        if not isinstance(time_str, str):
            time_str = str(time_str)

        now = TimeUtils.now()
        stripped = time_str.strip()

        # 优先处理相对时间格式
        try:
            relative_time = StringUtils.parse_relative_time(now, stripped)
        except ValueError:
            relative_time = None
        if relative_time:
            return relative_time.strftime('%Y-%m-%d %H:%M:%S')

        # 中文日期：2023年5月12日[ HH:MM[:SS]]
        cn_match = re.fullmatch(
            r'(\d{4})年(\d{1,2})月(\d{1,2})日(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?',
            stripped
        )
        if cn_match:
            values = [int(value) if value else 0 for value in cn_match.groups()]
            try:
                return datetime(*values).strftime('%Y-%m-%d %H:%M:%S')
            except ValueError as e:
                print(e)

        # 纯数字按 Unix 时间戳处理（秒/毫秒），部分站点注册时间返回时间戳
        if re.fullmatch(r'\d{10}(?:\.\d+)?|\d{13}', stripped):
            try:
                timestamp = float(stripped)
                if len(stripped.split('.', 1)[0]) == 13:
                    timestamp = timestamp / 1000
                return TimeUtils.timestamp_to_datetime(timestamp).strftime('%Y-%m-%d %H:%M:%S')
            except (ValueError, OSError, OverflowError) as e:
                print(e)

        try:
            # 使用 dateutil 解析绝对时间格式
            result_time = parse_date(time_str)
            return result_time.strftime('%Y-%m-%d %H:%M:%S')
        except (ValueError, TypeError) as e:
            print(e)

        # 处理 ISO 8601 格式的日期时间（带T、Z、毫秒）
        try:
            result_time = isoparse(time_str)
            return result_time.strftime('%Y-%m-%d %H:%M:%S')
        except (ValueError, TypeError) as e:
            print(e)

        log.warn(f"Unsupported time format: {time_str}")
        return time_str

    @staticmethod
    def to_bool(text, default_val: bool = False) -> bool:
        """
        字符串转bool
        :param text: 要转换的值
        :param default_val: 默认值
        :return:
        """
        if isinstance(text, str) and not text:
            return default_val
        if isinstance(text, bool):
            return text
        if isinstance(text, (int, float)):
            return text > 0
        return bool(isinstance(text, str) and text.lower() in ['y', 'true', '1'])

    @staticmethod
    def str_from_cookiejar(cj):
        """
        将cookiejar转换为字符串
        :param cj:
        :return:
        """
        return '; '.join(['='.join(item) for item in cj.items()])

    @staticmethod
    def str_title(s):
        """
        讲英文的首字母大写
        :param s: en_name string
        :return: string title
        """
        return s.title() if s else s

    @staticmethod
    def md5_hash(data):
        """
        MD5 HASH
        """
        if not data:
            return ""
        return hashlib.md5(str(data).encode()).hexdigest()

    @staticmethod
    def str_timehours(minutes):
        """
        将分钟转换成小时和分钟
        :param minutes:
        :return:
        """
        if not minutes:
            return ""
        hours = minutes // 60
        minutes = minutes % 60
        if hours:
            return f"{hours}小时{minutes}分"
        else:
            return f"{minutes}分钟"

    @staticmethod
    def str_to_datetime(date_str: str, formats: list[str] | None = None) -> datetime | None:
        """
        将字符串转换为 datetime 对象。

        参数:
            date_str (str): 要转换的日期字符串。
            formats (list[str], 可选): 支持的日期格式列表。
                如果未提供，将尝试自动识别常见格式。

        返回:
            datetime 或 None: 转换成功返回 datetime 对象，失败返回 None。
        """
        if not date_str or not isinstance(date_str, str):
            return None

        # 默认支持的常见日期时间格式
        if formats is None:
            formats = [
                "%Y-%m-%d %H:%M:%S",
                "%Y/%m/%d %H:%M:%S",
                "%Y-%m-%d %H:%M",
                "%Y/%m/%d %H:%M",
                "%Y-%m-%d",
                "%Y/%m/%d",
                "%Y%m%d%H%M%S",
                "%Y%m%d",
            ]

        for fmt in formats:
            try:
                return datetime.strptime(date_str.strip(), fmt)
            except ValueError:
                continue

        return None

    @staticmethod
    def str_amount(amount, curr="$"):
        """
        格式化显示金额
        """
        if not amount:
            return "0"
        return curr + format(amount, ",")

    @staticmethod
    def count_words(s):
        """
        计算字符串中包含的单词数量，只适用于简单的单行文本
        :param s: 要计算的字符串
        :return: 字符串中包含的单词数量
        """
        # 匹配英文单词
        if re.match(r'^[A-Za-z0-9\s]+$', s):
            # 如果是英文字符串，则按空格分隔单词，并计算单词数量
            num_words = len(s.split())
        else:
            # 如果不是英文字符串，则计算字符数量
            num_words = len(s)

        return num_words

    @staticmethod
    def split_text(text, max_length):
        """
        把文本拆分为固定字节长度的数组，优先按换行拆分，避免单词内拆分
        """
        if not text:
            yield ''
        # 分行
        lines = re.split('\n', text)
        buf = ''
        for line in lines:
            if len(line.encode('utf-8')) > max_length:
                # 超长行继续拆分
                blank = ""
                if re.match(r'^[A-Za-z0-9.\s]+', line):
                    # 英文行按空格拆分
                    parts = line.split()
                    blank = " "
                else:
                    # 中文行按字符拆分
                    parts = line
                part = ''
                for p in parts:
                    if len((part + p).encode('utf-8')) > max_length:
                        # 超长则Yield
                        yield (buf + part).strip()
                        buf = ''
                        part = f"{blank}{p}"
                    else:
                        part = f"{part}{blank}{p}"
                if part:
                    # 将最后的部分追加到buf
                    buf += part
            else:
                if len((buf + "\n" + line).encode('utf-8')) > max_length:
                    # buf超长则Yield
                    yield buf.strip()
                    buf = line
                else:
                    # 短行直接追加到buf
                    if buf:
                        buf = f"{buf}\n{line}"
                    else:
                        buf = line
        if buf:
            # 处理文本末尾剩余部分
            yield buf.strip()

    @staticmethod
    def is_one_month_ago(date_str):
        """
        判断日期是否早于一个月前
        """
        if not date_str:
            return False
        # 将日期字符串解析为日期对象
        date_obj = datetime.strptime(date_str, '%Y-%m-%d')
        # 计算当前日期和一个月前的日期
        today = TimeUtils.now()
        one_month_ago = today - timedelta(days=30)
        # 比较日期对象，判断是否早于一个月前
        return date_obj < one_month_ago

    @staticmethod
    def adjust_en_name(en_name):
        lst = en_name.split(' ')
        lst.reverse()
        return ' '.join(lst)

    @staticmethod
    def cut_from_spance(raw_text):
        index = raw_text.find(' ')
        if index > 0:
            return raw_text[:index]
        return raw_text

    @staticmethod
    def remve_redundant_symbol(title):
        # 需要替换的字符
        trans_table = str.maketrans({'[': '.', ']': '.', '「': '.', '』': '.'})
        rev_title = title.translate(trans_table)
        
        # 去除首尾指定字符
        rev_title = rev_title.strip(DEFAULT_CHARS_TO_STRIP)
        
        # 合并连续的点
        return re.sub(r"\.+", ".", rev_title).strip('.')\
    
    @staticmethod
    def clean_title(title, symbols_to_dot=None, chars_to_strip=None):
        """通用的标题清理函数"""
        if symbols_to_dot is None:
            symbols_to_dot = {'[', ']', '「', '』'}
        if chars_to_strip is None:
            chars_to_strip = DEFAULT_CHARS_TO_STRIP
        
        trans_table = str.maketrans({char: '.' for char in symbols_to_dot})
        cleaned = title.translate(trans_table).strip(chars_to_strip)
        return re.sub(r"\.+", ".", cleaned).strip('.')
    
    
    @staticmethod
    def is_string_ending_with_number(s):
        """
        判断字符串是否以数字结尾
        """
        return bool(re.match(r'.*\d$', s))
    
    @staticmethod
    def remove_numbers_from_end(s) -> tuple[str, int | None]:
        """
        拆分字符串与末尾数字
        - 返回 (去掉尾数的字符串, 末尾数字 or None)
        """
        m = re.search(r'(.*?)(\d+)\s*$', s)
        if not m:
            return s.strip(), None

        text, num = m.groups()
        return text.strip(), int(num)
    
    @staticmethod
    def is_string_and_not_empty(word):
        """
        判断是否是字符串并且字符串是否为空
        """
        return bool(isinstance(word, str) and word.strip())
        
    @staticmethod
    def is_public_url(url: str) -> bool:

        if not url:
            return False

        # 正则表达式：匹配以 http 或 https 开头的有效 URL
        regex = re.compile(
            r'^(http|https)://'  # 协议
            r'(([A-Za-z0-9-]+\.)+[A-Za-z]{2,6})'  # 域名
            r'(:\d+)?'  # 可选端口号
            r'(/[\w\-./?%&=]*)?$',  # 路径和查询参数
            re.IGNORECASE
        )
        
        # 检查是否符合 URL 格式
        if regex.match(url):
            # 排除非公网网址（如 localhost 和私有 IP 地址）
            private_domains = ['localhost', '127.0.0.1', '::1']
            private_ip_pattern = re.compile(r'^(10|172\.(1[6-9]|2[0-9]|3[01])|192\.168)\.')
            
            domain = url.split('//')[-1].split('/')[0].split(':')[0]
            
            if domain not in private_domains and not private_ip_pattern.match(domain):
                return True
        
        return False
    
    @staticmethod
    def split_and_strip(text: str, delimiter: str = "/") -> list:
        """
        将字符串按指定分隔符分割，对每个元素去除首尾空白，并丢弃去除后为空的元素。

        :param text: 要处理的字符串
        :param delimiter: 用于分割的分隔符
        :return: 去除首尾空白且非空的列表
        """
        if not text:
            return []
        return [part for p in text.split(delimiter) if (part := p.strip())]

    @staticmethod
    def split_and_filter(text: str, delimiter: str) -> list:
        """
        将字符串按指定分隔符分割，并移除空字符串。

        :param text: 要处理的字符串
        :param delimiter: 用于分割的分隔符
        :return: 分割后移除空字符串的列表
        """
        # 使用分隔符分割字符串
        parts = text.split(delimiter)
        # 移除空字符串
        return [part for part in parts if part]
    
    @staticmethod
    def insert_char_at_index(s, char, index):
        """
        在指定下标位置插入字符
        """
        return s[:index] + char + s[index:]
