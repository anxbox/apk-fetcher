#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
APK Fetcher — 通用 APK 搜索与下载工具（供 GitHub Actions 在境外网络运行）

用法：
  python apk_fetch.py search <关键词> [--limit N]
      → 从 Aptoide / F-Droid 等源搜索，输出候选 JSON 到 result.json

  python apk_fetch.py download <目标> [--version V] [--package P] [--out DIR]
      → 目标可以是：
          (a) 完整 http(s):// 下载链接（适合临时链接，每次换新即可）
          (b) 关键词（先 search，选最佳匹配下载）
          (c) 纯包名（按包名从多源下载）
        --version 可指定版本号或 versionCode

输出：
  result.json  —— 纯 JSON，含候选列表 / 下载结果 / MD5 / SHA256 / 大小
  downloads/   —— 下载到的 APK

依赖：仅 Python 标准库。
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
HEADERS = {"User-Agent": UA, "Accept": "application/json,text/html,*/*"}
RESULT_FILE = "result.json"


def log(msg):
    print("[apk-fetch] " + str(msg), file=sys.stderr, flush=True)


def http_get(url, timeout=45):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_get_json(url, timeout=45):
    raw = http_get(url, timeout)
    return json.loads(raw.decode("utf-8", "replace"))


def safe_filename(name, default="app.apk"):
    name = (name or "").strip()
    name = name.split("?")[0].split("/")[-1]
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name)
    if not name or name in (".", ".."):
        name = default
    if not name.lower().endswith(".apk"):
        name += ".apk"
    return name[:180]


# ---------------------------------------------------------------- 搜索源

def search_aptoide(keyword, limit=20):
    """Aptoide 公开搜索 API v7，返回候选列表。"""
    out = []
    url = "https://ws75.aptoide.com/api/7/apps/search?" + urllib.parse.urlencode(
        {"query": keyword, "limit": limit}
    )
    try:
        data = http_get_json(url)
        items = (data.get("data") or {}).get("list") or []
        for it in items:
            f = it.get("file") or {}
            path = f.get("path") or it.get("download_url") or ""
            if not path:
                continue
            out.append({
                "source": "aptoide",
                "name": it.get("name") or "",
                "package": it.get("package") or "",
                "version": str(it.get("version") or ""),
                "versionCode": str(it.get("vercode") or it.get("version_code") or ""),
                "size": f.get("size") or it.get("size") or 0,
                "md5": f.get("md5sum") or it.get("md5") or "",
                "download_url": path,
                "store": (it.get("store") or {}).get("name", ""),
            })
        log("Aptoide: %d 条候选" % len(out))
    except Exception as e:
        log("Aptoide 搜索失败: %s" % e)
    return out


def search_fdroid_package(package):
    """F-Droid 按精确包名查询（仅开源应用）。"""
    out = []
    if not package or "." not in package:
        return out
    url = "https://f-droid.org/api/v1/packages/" + urllib.parse.quote(package)
    try:
        data = http_get_json(url)
        pkgs = data.get("packages") or []
        for p in pkgs[:10]:
            apk = p.get("apkUrl") or ""
            if not apk:
                continue
            out.append({
                "source": "fdroid",
                "name": package,
                "package": package,
                "version": str(p.get("versionName") or ""),
                "versionCode": str(p.get("versionCode") or ""),
                "size": p.get("size") or 0,
                "md5": p.get("hash") or "",
                "download_url": apk if apk.startswith("http") else "https://f-droid.org" + apk,
                "store": "f-droid",
            })
        log("F-Droid: %d 条候选" % len(out))
    except Exception as e:
        log("F-Droid 查询失败: %s" % e)
    return out


def apkpure_by_package(package, version="latest"):
    """APKPure 按包名直链（302 到 CDN），作为兜底候选。"""
    if not package or "." not in package:
        return []
    v = version or "latest"
    url = "https://d.apkpure.com/b/APK/%s?version=%s" % (
        urllib.parse.quote(package), urllib.parse.quote(str(v))
    )
    return [{
        "source": "apkpure",
        "name": package,
        "package": package,
        "version": str(v),
        "versionCode": "",
        "size": 0,
        "md5": "",
        "download_url": url,
        "store": "apkpure",
    }]


def collect_candidates(keyword, limit=20, version=None):
    """按关键词/包名聚合多个源的候选，并做去重和排序。"""
    keyword = (keyword or "").strip()
    if not keyword:
        return []

    cands = search_aptoide(keyword, limit)

    looks_like_pkg = "." in keyword and not any(ch in keyword for ch in " ")
    if looks_like_pkg:
        cands += search_fdroid_package(keyword)
        cands += apkpure_by_package(keyword, version)

    # 如果 Aptoide 没结果但给了包名，再补 APKPure
    if not cands and looks_like_pkg:
        cands += apkpure_by_package(keyword, version)

    if version:
        v = str(version).strip()
        exact = [c for c in cands if v.lower() in (c["version"], c["versionCode"])]
        if exact:
            cands = exact

    # 去重：同 package + version + source
    seen = set()
    unique = []
    for c in cands:
        key = (c.get("package", ""), c.get("version", ""), c.get("source", ""))
        if key in seen:
            continue
        seen.add(key)
        unique.append(c)

    # 排序：包名精确匹配优先，其次有 MD5 的优先
    kw = keyword.lower()
    def score(c):
        s = 0
        if c.get("package", "").lower() == kw:
            s += 100
        elif kw in c.get("package", "").lower():
            s += 50
        if kw in c.get("name", "").lower():
            s += 30
        if c.get("md5"):
            s += 10
        return -s
    unique.sort(key=score)
    return unique


# ---------------------------------------------------------------- 下载

def download_file(url, out_dir, preferred_name=None, timeout=600):
    os.makedirs(out_dir, exist_ok=True)
    req = urllib.request.Request(url, headers=HEADERS)

    md5 = hashlib.md5()
    sha = hashlib.sha256()
    total = 0
    final_url = url
    filename = safe_filename(preferred_name or url)

    last_err = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                final_url = resp.geturl()
                cd = resp.headers.get("Content-Disposition", "")
                m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.I)
                if m:
                    filename = safe_filename(urllib.parse.unquote(m.group(1)))
                elif not preferred_name:
                    filename = safe_filename(os.path.basename(urllib.parse.urlparse(final_url).path))

                tmp = os.path.join(out_dir, filename + ".part")
                with open(tmp, "wb") as fh:
                    while True:
                        chunk = resp.read(1024 * 512)
                        if not chunk:
                            break
                        fh.write(chunk)
                        md5.update(chunk)
                        sha.update(chunk)
                        total += len(chunk)
                os.replace(tmp, os.path.join(out_dir, filename))
                break
        except Exception as e:
            last_err = e
            if attempt < 2:
                log("下载失败，%ds 后重试 (%d/3): %s" % (3 * (attempt + 1), attempt + 1, e))
                time.sleep(3 * (attempt + 1))
            else:
                raise last_err

    return {
        "file": os.path.join(out_dir, filename),
        "filename": filename,
        "bytes": total,
        "size_mb": round(total / 1024 / 1024, 2),
        "md5": md5.hexdigest(),
        "sha256": sha.hexdigest(),
        "final_url": final_url,
    }


# ---------------------------------------------------------------- 命令

def cmd_search(args):
    cands = collect_candidates(args.query, args.limit, args.version)
    result = {
        "mode": "search",
        "query": args.query,
        "count": len(cands),
        "candidates": cands,
    }
    with open(RESULT_FILE, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_download(args):
    query = (args.query or "").strip()
    cands = []
    chosen = None
    result = {"mode": "download", "query": query, "version": args.version or ""}

    if query.startswith("http://") or query.startswith("https://"):
        log("检测到完整 URL，直接下载")
        chosen = {
            "source": "direct-url",
            "name": query.split("/")[-1].split("?")[0],
            "package": "",
            "version": "",
            "versionCode": "",
            "size": 0,
            "md5": "",
            "download_url": query,
            "store": "direct",
        }
    else:
        cands = collect_candidates(query, args.limit, args.version)
        if args.package:
            exact = [c for c in cands if c["package"].lower() == args.package.lower()]
            if exact:
                cands = exact
        result["candidate_count"] = len(cands)
        if not cands:
            result["error"] = "没有找到匹配的 APK 候选"
            with open(RESULT_FILE, "w", encoding="utf-8") as fh:
                json.dump(result, fh, ensure_ascii=False, indent=2)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 2
        chosen = cands[0]
        log("选中候选: %s %s %s (%s)" % (
            chosen["name"], chosen["version"], chosen["package"], chosen["source"]
        ))

    try:
        dl = download_file(
            chosen["download_url"],
            args.out,
            preferred_name=args.filename or (
                ("%s-%s.apk" % (chosen["package"], chosen["version"]))
                if chosen.get("package") else None
            ),
        )
    except Exception as e:
        result["error"] = "下载失败: %s" % e
        result["chosen"] = chosen
        result["candidates"] = cands[:20]
        with open(RESULT_FILE, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 3

    result["chosen"] = chosen
    result["download"] = dl
    result["candidates"] = cands[:20]
    if chosen.get("md5"):
        result["md5_match"] = (chosen["md5"].lower() == dl["md5"].lower())
    else:
        result["md5_match"] = None

    with open(RESULT_FILE, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print(json.dumps(result, ensure_ascii=False, indent=2))

    log("完成: %s  %.2f MB  MD5=%s" % (dl["filename"], dl["size_mb"], dl["md5"]))
    return 0


def main():
    p = argparse.ArgumentParser(description="APK 搜索与下载（GitHub Actions 境外抓取用）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="按关键词搜索 APK 候选")
    s.add_argument("query", help="关键词或包名")
    s.add_argument("--limit", type=int, default=20, help="每源返回条数")
    s.add_argument("--version", default="", help="按版本/versionCode 过滤")
    s.set_defaults(func=cmd_search)

    d = sub.add_parser("download", help="下载 APK")
    d.add_argument("query", help="完整 URL / 关键词 / 包名")
    d.add_argument("--version", default="", help="指定版本或 versionCode")
    d.add_argument("--package", default="", help="精确包名（配合关键词使用）")
    d.add_argument("--filename", default="", help="指定保存文件名")
    d.add_argument("--out", default="downloads", help="输出目录")
    d.add_argument("--limit", type=int, default=20, help="搜索时候选条数")
    d.set_defaults(func=cmd_download)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
