# -*- coding: utf-8 -*-

"""文本归一化公共工具。

只放与平台无关、且在多个模块中完全同义的文本处理片段：
零宽字符、URL 归一/占位、全角点号、分隔线、整行话题判断。
"""

import re

# 零宽字符 / 变体选择符（微博、B站正文都常见）
ZW_TABLE = dict.fromkeys(map(ord, '\u200b\u200c\u200d\ufe0f\ufe0e'), None)
ZW_RANGE = r'\u200b-\u200f\ufeff'

# 带协议头 URL 或裸域名短链
URL_RE = re.compile(
    r'(?:https?://\S+)'
    r'|(?:(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?:/\S*)?)'
)
HTTP_URL_RE = re.compile(r'https?://\S+', re.I)
URL_PLACEHOLDER = '\x00URL\x00'

# 硬分隔线：em dash / box drawing；软分隔线：下划线 / 连字符
SEP_HARD_RE = re.compile(r'^[\u2014\u2500\u2501\u2015]{4,}\s*$')
SEP_SOFT_RE = re.compile(r'^[_\uFF3F\-\u2010\u2012]{4,}\s*$')
SEP_ANY_RE = re.compile(r'^[\u2014\u2500\u2501\u2015_\uFF3F\-\u2010\u2012]{4,}\s*$')

# 全角点号（仅比较键/链接识别使用，不改展示）
DOT_RE = re.compile(r'(?<=[A-Za-z0-9])\s*[\u3002\uff0e\uff61]\s*(?=[A-Za-z0-9])')

TAG_TOKEN_RE = re.compile(r'#[^#\n]{1,60}#')


def normalize_url_dots(text: str) -> str:
    return DOT_RE.sub('.', text or '')


def first_urls(text: str) -> set:
    """每行首个链接（全角点已归一），用于 URL 频次统计。"""
    out = set()
    for line in (text or '').split('\n'):
        found = URL_RE.findall(normalize_url_dots(line))
        if found:
            out.add(found[0].strip('\u200b\u200c\u200d \u3000'))
    return out


def match_key(line: str) -> str:
    """行匹配键：去零宽字符、链接归一为占位符、去全部空白。"""
    s = normalize_url_dots((line or '').translate(ZW_TABLE))
    s = URL_RE.sub(URL_PLACEHOLDER, s)
    return re.sub(r'\s+', '', s)


def is_blank_or_url_only(line: str) -> bool:
    s = (line or '').translate(ZW_TABLE).strip()
    if not s:
        return True
    return not URL_RE.sub('', s).replace(URL_PLACEHOLDER, '').strip()


def is_separator(line: str) -> bool:
    return bool(SEP_ANY_RE.match((line or '').strip()))


def is_tag_only(line: str) -> bool:
    """整行只是话题串（#a##b# / #a#），可含空白。"""
    t = (line or '').strip()
    if not t or '#' not in t:
        return False
    return TAG_TOKEN_RE.sub('', t).strip('# \u3000\t') == ''
