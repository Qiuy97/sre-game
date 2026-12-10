"""响应缓存：把静态不变的东西算一次，之后直接发字节。

## 为什么要有这一层

改完 YAML 解析之后，剩下的开销全在"每次请求都重算一遍同样的东西"上：

- 静态文件每次都重新读盘 + 重新 gzip（app.js 38KB，gzip 一次约 1ms）
- `/api/levels` 每次都把全部关卡重新载入并算摘要
- `/api/level?id=X` 每次都重新构造判据表、排除表、证据层再序列化

这些结果只跟**文件内容**有关，内容不变结果就不变。
所以缓存键用「内容的指纹」而不是时间戳：

    静态文件：  (路径, mtime, size)
    关卡列表：  全部关卡文件的 (路径, mtime, size) 序列
    单个关卡：  该关卡文件的 (路径, mtime, size) + 它引用的清单文件

文件一改，指纹就变，缓存自动失效——不会读到过期内容，
也不需要任何"记得手动清缓存"的纪律。

## 线程安全

HTTP 服务是多线程的。缓存用一把锁保护读改写，
但**锁只护字典本身，不护 builder**——builder 可能很慢，
在锁里跑会把并发请求串行化。做法是：
先在锁外算好，再进锁写入（后写覆盖先写，值相同，无副作用）。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import threading
from typing import Any, Callable, Dict, Optional, Tuple

# gzip 的固定压缩级别。比默认的 9 略低，但差距很小，
# 而缓存下来的字节可以一直复用。
GZIP_LEVEL = 6

_LOCK = threading.Lock()

# 静态文件缓存：路径 -> (指纹, 原始内容, gzip 内容, ETag)
_FILE_CACHE: Dict[str, Tuple[Tuple[str, float, int], bytes, bytes, str]] = {}

# JSON 响应缓存：缓存键 -> (指纹, 序列化后的字节)
_JSON_CACHE: Dict[str, Tuple[Any, bytes]] = {}


def file_fingerprint(path: str) -> Optional[Tuple[str, float, int]]:
    """取一个文件的指纹。文件不存在返回 None。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (os.path.abspath(path), st.st_mtime, st.st_size)


def file_entry(path: str) -> Tuple[bytes, bytes, str]:
    """返回静态文件的 (原始内容, gzip 内容, ETag)。

    文件改了（mtime 或 size 变了）就重新读、重新压。
    """
    fingerprint = file_fingerprint(path)
    if fingerprint is None:
        raise FileNotFoundError(path)
    with _LOCK:
        hit = _FILE_CACHE.get(path)
        if hit is not None and hit[0] == fingerprint:
            return hit[1], hit[2], hit[3]
    # 锁外做重活：读盘 + gzip 都不该在锁里做。
    with open(path, "rb") as fh:
        body = fh.read()
    # mtime=0 让 gzip 输出**逐字节确定**——否则每次压缩出来的
    # header 里的时间戳都不同，ETag 就会每次变，304 永远命中不了。
    gz = gzip.compress(body, compresslevel=GZIP_LEVEL, mtime=0)
    etag = '"%s"' % hashlib.sha256(body).hexdigest()[:24]
    with _LOCK:
        _FILE_CACHE[path] = (fingerprint, body, gz, etag)
    return body, gz, etag


def json_bytes(key: str, fingerprint: Any, builder: Callable[[], Any]) -> bytes:
    """返回某个 JSON 响应的序列化字节。

    fingerprint 是内容指纹。指纹没变就直接返回上次的字节，
    连 builder 都不调用——这是这一层最值钱的地方：
    序列化（json.dumps + gzip）本身也不便宜。

    builder 必须返回可 JSON 序列化的对象。
    """
    with _LOCK:
        hit = _JSON_CACHE.get(key)
        if hit is not None and hit[0] == fingerprint:
            return hit[1]
    payload = builder()
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    with _LOCK:
        _JSON_CACHE[key] = (fingerprint, raw)
    return raw


def clear() -> None:
    """清空所有缓存。改完关卡文件后如果想立刻生效可以调它。"""
    with _LOCK:
        _FILE_CACHE.clear()
        _JSON_CACHE.clear()
