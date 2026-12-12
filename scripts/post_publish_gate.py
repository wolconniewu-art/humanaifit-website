#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""post_publish_gate.py — 文章发布完成门槛。

检查四件事，全部通过才返回 0：
  1. 中文文章页 200，且页面含标题（防软 404）
  2. 英文文章页 200，且页面含标题
  3. 中英文博客列表页都能找到该 slug
  4. Buttondown 存在对应通知，且状态为 sent
  5. 当月“已发布文章清单”已登记（中英标题 + 日期）

用法：
  python3 scripts/post_publish_gate.py <slug>
  python3 scripts/post_publish_gate.py <slug> --wait 180
  python3 scripts/post_publish_gate.py <slug> --notification-subject "近期文章回顾"

设计原则：宁可报错，不静默放过。失败时给出可执行的修复提示。
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SITE = "https://www.humanaifit.com"
DEFAULT_CONTENT_DIR = "/mnt/c/Connie/OpenClaw/内容创作/文章_网站"
UA = "Mozilla/5.0 (compatible; humanAIfit-publish-gate/1.0)"


def fetch(url, timeout=25, attempts=3):
    """Fetch with retries for transient network failures (not for HTTP 4xx)."""
    last_err = ""
    for i in range(attempts):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read(300000).decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            if e.code < 500:
                return e.code, ""
            last_err = f"HTTP {e.code}"
        except Exception as e:
            last_err = str(e)
        if i < attempts - 1:
            time.sleep(2)
    return 0, last_err


def read_title(path):
    text = Path(path).read_text(encoding="utf-8")
    m = re.search(r'\btitle\s*=\s*"((?:[^"\\]|\\.)*)"', text)
    if not m:
        m = re.search(r'\btitle\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    if not m:
        return ""
    return m.group(1).replace('\\"', '"')


def read_date(path):
    text = Path(path).read_text(encoding="utf-8")
    m = re.search(r'articleDate\s*=\s*[\'"]([^\'"]+)[\'"]', text)
    return m.group(1) if m else ""


def buttondown_key():
    key = os.environ.get("BUTTONDOWN_API_KEY", "").strip()
    if key:
        return key
    f = os.path.expanduser("~/.buttondown_key")
    if os.path.exists(f):
        return open(f).read().strip()
    return ""


def bd_get(path, key):
    req = urllib.request.Request("https://api.buttondown.com/v1" + path)
    req.add_header("Authorization", "Token " + key)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return {}


def find_notification(key, subject_contains):
    """Return the newest matching email across the first 3 pages."""
    if not key:
        return None
    for page in range(1, 4):
        d = bd_get(f"/emails?page={page}", key)
        results = d.get("results", []) if isinstance(d, dict) else []
        if not results:
            break
        for e in results:
            subj = e.get("subject") or ""
            if subject_contains and subject_contains in subj:
                return e
    return None


def latest_list_file(content_dir):
    p = Path(content_dir)
    if not p.exists():
        return None
    files = [
        f for f in p.glob("网站已发布文章清单_*.xlsx")
        if "原始备份" not in f.name and "_V2" not in f.name
    ]
    if not files:
        return None

    def version_key(f):
        m = re.search(r"_(\d{8})", f.stem)
        return (m.group(1) if m else "00000000", f.stat().st_mtime)

    return max(files, key=version_key)


def list_has(file, title_zh, title_en, date):
    try:
        import openpyxl
    except ImportError:
        return False, "未安装 openpyxl"
    try:
        wb = openpyxl.load_workbook(file, data_only=True)
        ws = wb["网站文章清单"]
    except Exception as e:
        return False, f"无法读取 {file.name}: {e}"
    for idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if len(row) < 5:
            continue
        if (row[1] or "").strip() == title_zh and (row[2] or "").strip() == title_en:
            if not date or (row[4] or "").strip() == date:
                return True, f"{file.name} 第 {idx} 行"
    return False, f"{file.name} 未找到「{title_zh}」/「{title_en}」{(' @ ' + date) if date else ''}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("slug")
    ap.add_argument("--title-zh", default="")
    ap.add_argument("--title-en", default="")
    ap.add_argument("--date", default="")
    ap.add_argument("--wait", type=int, default=180, help="等待通知变为 sent 的秒数")
    ap.add_argument("--notification-subject", default="", help="用于匹配通知主题的关键词；默认用中文标题")
    ap.add_argument("--content-dir", default=os.environ.get("HUMANAIFIT_CONTENT_DIR", DEFAULT_CONTENT_DIR))
    args = ap.parse_args()

    base = Path(__file__).resolve().parent.parent
    zh_path = base / "src/pages/blog" / f"{args.slug}.astro"
    en_path = base / "src/pages/en/blog" / f"{args.slug}.astro"
    if not zh_path.exists() or not en_path.exists():
        print(f"❌ 文章文件不存在: {zh_path} / {en_path}")
        return 1

    title_zh = args.title_zh or read_title(zh_path)
    title_en = args.title_en or read_title(en_path)
    date = args.date or read_date(zh_path)
    if not title_zh or not title_en:
        print("❌ 标题读取失败，无法核对")
        return 1

    results = []

    # 1/2 pages
    for label, url, title in [
        ("page.zh", f"{SITE}/blog/{args.slug}/", title_zh),
        ("page.en", f"{SITE}/en/blog/{args.slug}/", title_en),
    ]:
        code, body = fetch(url)
        ok = code == 200 and title in body
        detail = f"HTTP {code}" + (f" ({body[:60]})" if code == 0 and body else "")
        if code == 200 and title not in body:
            detail += "，页面未含标题（疑似软 404）"
        results.append((label, ok, detail))

    # 3 blog indexes
    for label, url in [("index.zh", f"{SITE}/blog/"), ("index.en", f"{SITE}/en/blog/")]:
        code, body = fetch(url)
        ok = code == 200 and args.slug in body
        detail = f"HTTP {code}" + (f" ({body[:60]})" if code == 0 and body else "")
        if code == 200 and args.slug not in body:
            detail += "，列表页未含该 slug"
        results.append((label, ok, detail))

    # 4 notification
    key = buttondown_key()
    needle = args.notification_subject or title_zh
    email = find_notification(key, needle)
    deadline = time.time() + max(args.wait, 0)
    while email and (email.get("status") in ("scheduled", "sending", "queued")) and time.time() < deadline:
        time.sleep(10)
        email = find_notification(key, needle)
    if not email:
        results.append(("notification", False, f"未找到主题含「{needle}」的通知"))
    elif email.get("status") == "sent":
        results.append(("notification", True, f"sent, id={email.get('id')}"))
    else:
        results.append(("notification", False, f"状态为 {email.get('status')}，不是 sent（id={email.get('id')}）"))

    # 5 list
    lf = latest_list_file(args.content_dir)
    if not lf:
        results.append(("list", False, f"未找到清单文件: {args.content_dir}"))
    else:
        ok, detail = list_has(lf, title_zh, title_en, date)
        results.append(("list", ok, detail))

    print(f"== 发布完成门槛: {args.slug} ==")
    for label, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {label:12s} {detail}")
    fails = [r for r in results if not r[1]]
    print(f"summary: pass={len(results)-len(fails)} fail={len(fails)}")
    if fails:
        print("\n修复提示：")
        if any(x[0].startswith(("page", "index")) for x in fails):
            print("- 页面/列表未通过：检查构建与部署，确认不是软 404。")
        if any(x[0] == "notification" for x in fails):
            print("- 通知未通过：确认发布流程 Step 5 已执行；Buttondown 状态必须是 sent。")
        if any(x[0] == "list" for x in fails):
            print(f"- 清单未通过：更新 {args.content_dir} 下最新清单的中英标题与日期后重跑。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
