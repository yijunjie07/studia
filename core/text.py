# -*- coding: utf-8 -*-
"""Plain text out of the HTML that platforms put in titles, questions and options."""
import html as html_module
import re
from typing import Optional


def clean_html_text(text: Optional[str]) -> str:
    """去掉 HTML 标签和不可见控制字符，保留纯文本"""
    if not text:
        return ""
    text = str(text)
    # 先把 br/p 换成换行，避免句子粘连
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
    text = re.sub(r'</p\s*>', '\n', text, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    text = html_module.unescape(text)
    for ch in ('​', '‌', '‍', '﻿',
               '‎', '‏', '‪', '‫', '‬', '‭', '‮'):
        text = text.replace(ch, '')
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()
