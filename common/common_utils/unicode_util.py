# -*- coding: utf-8 -*-
"""Unicode 规整小工具：只处理「Python 字符串能装下、但下游按 UTF-8 编码会炸」的字符。

为什么单独一个模块（不放 rag_model / common_file_parser）
--------------------------------------------------------
代理字符的坑散落在解析、向量、图谱多条链路：文本送模型（OpenAI SDK 按 UTF-8 编码
请求体）、写 Neo4j（bolt 驱动按 UTF-8 打包字符串）都会因半截代理直接抛
``surrogates not allowed``。收在 common_utils 这个中立层，rag_model、parse_service、
graph_service 共用一份实现，不各自抄一遍、也不把整个解析包拖进只做检索的 API 进程。
"""
from __future__ import annotations


def fix_surrogates(text: str) -> str:
    """清掉无法按 UTF-8 编码的代理字符：合法代理对还原成原字符，落单的丢掉。

    解析引擎（按 UTF-16 取到的表情/数学符号等补充平面字符）偶尔留下半截代理码点
    （代理区 U+D800–U+DFFF）——Python 把它们当两个独立码点，默认 utf-8 编码器直接抛
    ``surrogates not allowed``。一条脏文本不是它自己失败：它会让同一批 embedding 请求
    整批报错、让整篇文档的图谱在写 Neo4j 时崩掉。

    修法走 utf-16 往返：``encode("utf-16", "surrogatepass")`` 原样吐出代理码元，
    ``decode("utf-16", "ignore")`` 再把合法代理对（如高位 U+D835 配低位 U+DC00）还原成
    U+1D400、把真正落单的代理丢弃——结果里不再有任何代理，重编 utf-8 必然成功。干净文本
    走 try 快路径原样返回，不为绝大多数文本付一次往返编码的代价。非字符串/空串原样交出。
    """
    if not isinstance(text, str) or not text:
        return text
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "ignore")


__all__ = ["fix_surrogates"]
