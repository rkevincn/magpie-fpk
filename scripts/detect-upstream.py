#!/usr/bin/env python3
"""探测上游 yetone/magpie 的最新「可打包版本」并输出校验值。

用法:
    python3 scripts/detect-upstream.py magpie             # 最新可打包版本（X.Y.Z）
    python3 scripts/detect-upstream.py magpie-sha <ver>   # 该版本 magpie-cli-linux-amd64 的 sha256

设计要点（都是踩过的坑）：
  1. 不能取 releases/latest 了事 —— 要按「非 draft/prerelease + tag 形态 ^vX.Y.Z$ +
     资产存在」过滤后取版本号最大（published_at 会因发布 CI 乱序而失真，
     实测 7804 比 7805 晚发布），防止预发布/异常 tag 混入。
  2. sha256 优先读 release asset 的 digest 字段（新版 API 提供 sha256:<hex>），
     缺失时回退「下载资产现算」；两条都失败返回空（调用方视为硬失败，跳过本轮）。
  3. 所有 api.github.com 调用必须带 Authorization：runner 出口 IP 全平台共享，
     未鉴权走 60 次/小时 IP 配额，常被耗尽 → 403 → 静默失效。
  4. 只认 linux-amd64 资产：fnOS 本机与 CI 都是 x86_64，arm64 资产装了也跑不起来。
  5. 只跟「发布已沉淀」的版本：上游几乎每 commit 发一版（~80 版/天），逐版跟随
     只是空转。默认只认发布满 MAGPIE_SOAK_HOURS(24) 小时的版本 —— 盯的是 Release
     对应 commit 的年龄：commit 必先于发布，published_at 距今 ≥ soak ⇒ commit 距今
     ≥ soak，故用 published_at 预筛即达标，选中后再解析一次 commit 作双保险。设 0 关闭。
"""
import calendar
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

MAGPIE_REPO = "yetone/magpie"
ASSET = "magpie-cli-linux-amd64"
API = "https://api.github.com"
MAX_PAGES = 3  # 每页 100 条 × 3 页 ≈ 上游 2~3 天的发布量，足够覆盖 24h 沉淀窗口


def _get(url, timeout=60):
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "magpie-fpk-detect")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        req.add_header("Authorization", "token %s" % token)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _download_sha256(url, timeout=900):
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "magpie-fpk-detect")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and "github.com" in url:
        req.add_header("Authorization", "token %s" % token)
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _soak_hours():
    """沉淀窗口（小时）：盯 Release 对应 commit 的年龄，默认 24，设 0 关闭。"""
    raw = (os.environ.get("MAGPIE_SOAK_HOURS") or "").strip()
    try:
        val = float(raw)
    except ValueError:
        return 24.0
    return val if val >= 0 else 0.0


def _release_commit(repo, ver):
    """解析 vX.Y.Z 标签指向的 commit（sha 与提交时间）。Release 对不上 commit 就不跟随。"""
    try:
        d = json.loads(_get("%s/repos/%s/commits/v%s" % (API, repo, ver)))
    except Exception:
        return "", ""
    sha = (d.get("sha") or "")[:12]
    c = d.get("commit") or {}
    date = (c.get("committer") or {}).get("date") or (c.get("author") or {}).get("date") or ""
    return sha, date


def _age_hours(date_str):
    try:
        return (time.time() - calendar.timegm(time.strptime(date_str, "%Y-%m-%dT%H:%M:%SZ"))) / 3600.0
    except Exception:
        return None


def _latest_with_asset(repo, asset_name, soak_hours=0.0):
    """返回最新「带指定资产」的稳定版本号（无 v 前缀）。

    soak_hours > 0 时只认「发布已沉淀」的版本（设计要点 5）。最新几版都在
    沉淀窗口内时向后翻页（每页 100 条、最多 MAX_PAGES 页）。

    排序取「版本号最大」而非「published_at 最新」：上游每 commit 一版，版本号
    即 commit 顺序；发布 CI 会乱序完成（实测 7804 比 7805 晚发布 1.5 分钟），
    按 published_at 会选到旧代码。版本号相同时再比 published_at。
    """
    cutoff = ""
    if soak_hours > 0:
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - soak_hours * 3600.0))
    for page in range(1, MAX_PAGES + 1):
        data = json.loads(_get("%s/repos/%s/releases?per_page=100&page=%d" % (API, repo, page)))
        if not data:
            return ""
        cands = []
        for r in data:
            if r.get("prerelease") or r.get("draft"):
                continue
            m = re.match(r"^v(\d+\.\d+\.\d+)$", r.get("tag_name", ""))
            if not m:
                continue
            if asset_name not in [a.get("name", "") for a in r.get("assets", [])]:
                continue
            published = r.get("published_at") or ""
            if cutoff and published > cutoff:
                continue
            vt = tuple(int(x) for x in m.group(1).split("."))
            cands.append((vt, published, m.group(1)))
        if cands:
            cands.sort(reverse=True)
            return cands[0][2]
    return ""


def _asset_sha(repo, ver, asset_name):
    d = json.loads(_get("%s/repos/%s/releases/tags/v%s" % (API, repo, ver)))
    for a in d.get("assets", []):
        if a.get("name") == asset_name:
            dg = (a.get("digest") or "").replace("sha256:", "")
            if re.fullmatch(r"[0-9a-f]{64}", dg):
                return dg
            # 回退：下载资产现算（digest 缺失才会走到，代价可接受）
            return _download_sha256(a["browser_download_url"])
    return ""


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    if cmd == "magpie":
        soak = _soak_hours()
        v = _latest_with_asset(MAGPIE_REPO, ASSET, soak)
        if not v:
            print("未能解析出可打包的 magpie 版本（含 %.0fh 沉淀过滤）" % soak, file=sys.stderr)
            return 1
        if soak > 0:
            # 双保险：Release 必须解析出对应 commit，且 commit 年龄确实达标
            sha, date = _release_commit(MAGPIE_REPO, v)
            age = _age_hours(date)
            if not sha or age is None:
                print("v%s 解析不出对应 commit，不跟随" % v, file=sys.stderr)
                return 1
            if age < soak:
                print("v%s 对应 commit 仅 %.1fh（< %.0fh），不跟随" % (v, age, soak), file=sys.stderr)
                return 1
            print("跟随 v%s：commit %s（%.1fh 前）" % (v, sha, age), file=sys.stderr)
        print(v)
    elif cmd == "magpie-sha":
        if len(sys.argv) < 3:
            return 2
        s = _asset_sha(MAGPIE_REPO, sys.argv[2], ASSET)
        if not s:
            print("未能获取 sha256", file=sys.stderr)
            return 1
        print(s)
    else:
        print("未知子命令: %s" % cmd, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
