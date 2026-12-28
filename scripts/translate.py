#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""translate.py —— 把英文新闻标题翻成中文,写回 data.js 的 `zh` 字段。纯标准库。

为什么不用 digest.py 那条 LLM 路线：digest 要 claude 订阅或 API key，本机两个都没有，
于是「中文标题」一直是空的。这里走免 key 的机器翻译通道，够用且零成本：
  · 主通道 Google translate 免费端点（gtx），稳定、快、译文自然
  · 备通道 MyMemory 公共 API（匿名有每日额度，只在主通道失败时兜底）
  · 命中缓存直接返回，重复标题不会再发一次请求

可以单独跑：
    python scripts/translate.py            # 补齐 data.js 里所有缺中文的英文标题
    python scripts/translate.py --stats    # 只看缓存与待译数量
fetch.py 抓完会自动调用（见 fetch.py 末尾），所以日常只需跑抓取。
"""
import hashlib, json, os, re, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA_JS = os.path.join(ROOT, "data.js")
CACHE = os.path.join(ROOT, ".translate_cache.json")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/141.0 Safari/537.36")
TIMEOUT = 8
WORKERS = 6
CJK = re.compile(r"[\u4e00-\u9fff]")


def is_enough_zh(title):
    """标题里已经有汉字就不用翻（中日混排、中文源原样返回）。"""
    return bool(CJK.search(title or ""))


def _key(text):
    return hashlib.sha1(text.strip().encode("utf-8")).hexdigest()


def _google(text):
    url = "https://translate.googleapis.com/translate_a/single?" + urllib.parse.urlencode({
        "client": "gtx", "sl": "auto", "tl": "zh-CN", "dt": "t", "q": text})
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        j = json.loads(r.read().decode("utf-8", "replace"))
    return "".join(seg[0] for seg in j[0] if seg and seg[0]).strip()


def _mymemory(text):
    if len(text) > 480:                                   # 该接口单次上限约 500 字符
        text = text[:480]
    url = "https://api.mymemory.translated.net/get?" + urllib.parse.urlencode({
        "q": text, "langpair": "en|zh-CN"})
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        j = json.loads(r.read().decode("utf-8", "replace"))
    out = (j.get("responseData") or {}).get("translatedText") or ""
    return out.strip() if j.get("responseStatus") in (200, "200") else ""


PROVIDERS = [("google", _google), ("mymemory", _mymemory)]


def translate_one(text):
    """单条翻译：按通道顺序试，全失败返回空串（调用方保留英文原文）。"""
    text = re.sub(r"\s+", " ", (text or "")).strip()
    if not text:
        return ""
    for name, fn in PROVIDERS:
        try:
            out = fn(text)
            if out and not out.lower().startswith("<"):
                return out
        except Exception:
            continue
    return ""


def load_cache():
    try:
        return json.load(open(CACHE, encoding="utf-8"))
    except Exception:
        return {}


def save_cache(cache):
    tmp = CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    os.replace(tmp, CACHE)


def translate_texts(texts, workers=WORKERS, verbose=True):
    """批量翻译（带缓存）。返回 {原文: 中文}，失败的不出现在结果里。"""
    cache = load_cache()
    todo = []
    for t in texts:
        t = re.sub(r"\s+", " ", (t or "")).strip()
        if not t or is_enough_zh(t):
            continue
        if _key(t) not in cache and t not in todo:
            todo.append(t)

    if verbose:
        print("  待译标题 %d 条（命中缓存 %d 条）" % (len(todo), len(texts) - len(todo)))

    done = [0]
    lock = __import__("threading").Lock()

    def work(t):
        zh = translate_one(t)
        if zh:
            with lock:
                cache[_key(t)] = zh
                done[0] += 1
                if done[0] % 20 == 0:
                    save_cache(cache)          # 中途落盘，进程被杀也不白跑
        return t, zh

    if todo:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(work, todo))
        save_cache(cache)

    if verbose and todo:
        print("  新译 %d 条，失败 %d 条" % (done[0], len(todo) - done[0]))

    out = {}
    for t in texts:
        t = re.sub(r"\s+", " ", (t or "")).strip()
        zh = cache.get(_key(t)) if t else None
        if zh:
            out[t] = zh
    return out


def apply_to_industries(industries, verbose=True):
    """给每个赛道的条目补 `zh`。已有 zh 的不动（可能是 LLM 翻的，质量更好）。"""
    items = [it for ind in industries for it in ind.get("items", []) if not (it.get("zh") or "").strip()]
    if not items:
        if verbose:
            print("  全部条目已有中文标题，无需翻译")
        return 0
    mapping = translate_texts([it.get("title", "") for it in items], verbose=verbose)
    n = 0
    for it in items:
        t = re.sub(r"\s+", " ", (it.get("title") or "")).strip()
        if t in mapping:
            it["zh"] = mapping[t]
            n += 1
    return n


def main():
    args = sys.argv[1:]
    if "--stats" in args:
        cache = load_cache()
        txt = open(DATA_JS, encoding="utf-8").read()
        data = json.loads(txt[txt.index("{"):txt.rindex("}") + 1])
        items = [it for ind in data["industries"] for it in ind.get("items", [])]
        en = [it for it in items if not is_enough_zh(it.get("title", ""))]
        miss = [it for it in en if not (it.get("zh") or "").strip()]
        print("条目 %d · 英文 %d · 缺中文 %d · 缓存 %d 条" % (len(items), len(en), len(miss), len(cache)))
        return

    txt = open(DATA_JS, encoding="utf-8").read()
    data = json.loads(txt[txt.index("{"):txt.rindex("}") + 1])
    print("补齐中文标题 …")
    n = apply_to_industries(data["industries"])
    data["has_zh"] = True
    tmp = DATA_JS + ".tmp"          # 原子替换，避免中途退出写出半截 data.js
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("// data.js —— 各行业源真实数据(最近%d天,北京时间,新→旧)。fetch.py 抓取 → translate.py 补中文标题。\n"
                % data.get("recent_days", 7))
        f.write("window.DATA = " + json.dumps(data, ensure_ascii=False, indent=1) + ";\n")
    os.replace(tmp, DATA_JS)
    print("写入完成：本次补上 %d 条中文标题" % n)


if __name__ == "__main__":
    main()
