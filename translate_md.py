#!/usr/bin/env python3
"""
translate_md.py — 英文 Markdown 章节 → 音标 + 中文翻译 HTML(命令行版)

每个单词上方标 IPA 音标,英文句子下方附整句中文翻译。
与 translator.html 使用同一套 prompt / 渲染逻辑,便于批量调用。

用法示例
--------
  # 单文件
  export DEEPSEEK_API_KEY=sk-xxx
  ./translate_md.py chapters/01-the-half-second-tells-the-truth.md

  # 批量(输出到 out/ 目录)
  ./translate_md.py chapters/*.md -o out/

  # 换服务商 / 模型 / 音标
  ./translate_md.py ch.md --provider openai --model gpt-4o --accent american

环境变量(按服务商)
  DEEPSEEK_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY
也可用 --api-key 直接传。
"""
import argparse
import concurrent.futures as cf
import html
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error

# ----------------------------- providers -----------------------------
PROVIDERS = {
    "deepseek": {
        "url": "https://api.deepseek.com/chat/completions",
        "model": "deepseek-chat",
        "env": "DEEPSEEK_API_KEY",
        "style": "openai",
    },
    "openai": {
        "url": "https://api.openai.com/v1/chat/completions",
        "model": "gpt-4o",
        "env": "OPENAI_API_KEY",
        "style": "openai",
    },
    "claude": {
        "url": "https://api.anthropic.com/v1/messages",
        "model": "claude-sonnet-4-6",
        "env": "ANTHROPIC_API_KEY",
        "style": "anthropic",
    },
}

# ----------------------------- markdown parsing -----------------------------
def clean_inline(s):
    s = re.sub(r"\*\*(.*?)\*\*", r"\1", s)
    s = re.sub(r"\*(.*?)\*", r"\1", s)
    s = re.sub(r"__(.*?)__", r"\1", s)
    s = re.sub(r"_(.*?)_", r"\1", s)
    s = re.sub(r"`(.*?)`", r"\1", s)
    s = re.sub(r"\[(.*?)\]\(.*?\)", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_blocks(md):
    blocks, para = [], []

    def flush():
        if para:
            blocks.append({"type": "p", "text": " ".join(para).strip()})
            para.clear()

    for raw in md.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if not line:
            flush()
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            flush()
            blocks.append({"type": "h", "level": len(m.group(1)), "text": clean_inline(m.group(2))})
            continue
        m = re.match(r"^>\s?(.*)$", line)
        if m:
            flush()
            blocks.append({"type": "quote", "text": clean_inline(m.group(1))})
            continue
        m = re.match(r"^[-*+]\s+(.*)$", line)
        if m:
            flush()
            blocks.append({"type": "li", "text": clean_inline(m.group(1))})
            continue
        para.append(clean_inline(line))
    flush()
    return [b for b in blocks if b["text"]]


# ----------------------------- prompt -----------------------------
def build_prompt(blocks, accent):
    if accent == "american":
        accent_desc = ("美式发音的国际音标(IPA),使用美式音标符号"
                       "(例如 car → /kɑːr/,water → /ˈwɑːtɚ/)")
    else:
        accent_desc = ("国际音标(IPA),采用英式音标符号体系标注"
                       "(例如 car → /kɑː/,water → /ˈwɔːtə/),读音以美式发音为准")
    payload = [{"id": i, "text": b["text"]} for i, b in enumerate(blocks)]
    return f"""你是一个专业的英汉双语标注助手。下面给你若干英文文本块(JSON 数组,每项有 id 和 text)。

对每个文本块,请:
1. 按句子拆分 text。
2. 对每个句子,把它拆成 token(单词与标点)。对每个"单词" token,标注它的{accent_desc}。标点、数字等非单词 token 的 ipa 留空字符串 ""。
3. 给出整句自然、通顺的简体中文翻译。

严格只输出 JSON,不要任何解释或 markdown 代码块。格式如下:
{{"blocks":[{{"id":0,"sentences":[{{"en":"原始英文句子","tokens":[{{"t":"Water","ipa":"ˈwɔːtə"}},{{"t":"is","ipa":"ɪz"}},{{"t":".","ipa":""}}],"zh":"水是……。"}}]}}]}}

注意:
- tokens 里的 t 拼接起来应能还原原句,顺序不能乱。
- ipa 不要带斜杠 /,只写音标符号本身。
- 保持 id 与输入对应。

输入:
{json.dumps(payload, ensure_ascii=False)}"""


# ----------------------------- API call -----------------------------
def _repair_json(t):
    """保守修复模型偶发的非法 JSON。只处理低风险情形:
    - 尾随逗号 ,] ,}
    - 换行分隔的相邻值/对象间缺逗号(行尾是 " 数字 ] }, 下一行以 " { [ 开头)
    不触碰同一行内的字符串内容,避免破坏正文标点。"""
    t = re.sub(r",\s*([\]}])", r"\1", t)                      # 尾随逗号
    t = re.sub(r'([\"\d\]}])[ \t]*\n[ \t]*([\"{\[])', r"\1,\n\2", t)  # 跨行缺逗号
    return t


def extract_json(text):
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.I)
    t = re.sub(r"```\s*$", "", t, flags=re.I)
    s, e = t.find("{"), t.rfind("}")
    if s >= 0 and e > s:
        t = t[s:e + 1]
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        return json.loads(_repair_json(t))  # 兜底:修复常见语法错误后重试


def call_llm(prompt, provider, model, key, timeout=180, retries=4):
    p = PROVIDERS[provider]
    if p["style"] == "anthropic":
        headers = {
            "content-type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
        }
        body = {"model": model, "max_tokens": 8000,
                "messages": [{"role": "user", "content": prompt}]}
    else:
        headers = {"content-type": "application/json", "authorization": "Bearer " + key}
        body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2, "response_format": {"type": "json_object"}}

    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(p["url"], json.dumps(body).encode(), headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.load(resp)
            if p["style"] == "anthropic":
                content = "".join(c.get("text", "") for c in data.get("content", []))
            else:
                content = data["choices"][0]["message"]["content"]
            return extract_json(content)
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(1.5 * (2 ** attempt))  # 1.5s, 3s, 6s …
    raise last_err


# ----------------------------- HTML rendering -----------------------------
CSS = """
:root{--bg:#f6f5f1;--panel:#fff;--ink:#1c1b19;--muted:#6b6862;--line:#e3e0d8;--accent:#0a7d63;--ipa:#b45309;--zh:#1d4ed8;}
*{box-sizing:border-box;}
body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;font-size:16px;line-height:1.5;padding:28px;}
#output{max-width:900px;margin:0 auto;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:30px 34px;}
.doc-h1{font-size:26px;margin:6px 0 20px;}
.doc-h2{font-size:21px;margin:26px 0 12px;}
.doc-h3{font-size:18px;margin:22px 0 10px;}
.blk{margin:0 0 20px;}
.blk.list{padding-left:6px;}
.bullet{color:var(--muted);margin-right:6px;}
.quote{border-left:3px solid var(--accent);padding-left:14px;color:#333;}
.enline{line-height:2.9;}
ruby{ruby-align:center;margin:0 1px;}
rt{font-size:.68em;color:var(--ipa);font-weight:500;font-family:"Gentium Plus","Charis SIL","Times New Roman",serif;letter-spacing:.2px;padding-bottom:3px;}
.zh{color:var(--zh);font-size:.95em;margin-top:2px;line-height:1.6;}
/* ---- 段落子导航 ---- */
#subnav{position:sticky;top:0;z-index:6;background:var(--panel);border-bottom:1px solid var(--line);
  margin:-30px -34px 20px;padding:10px 34px;display:flex;flex-wrap:wrap;gap:6px;align-items:center;}
#subnav .lbl{font-size:12px;color:var(--muted);font-weight:600;margin-right:4px;}
#subnav a{font-size:13px;text-decoration:none;color:var(--ink);border:1px solid var(--line);
  border-radius:6px;padding:3px 9px;background:#fbfaf7;}
#subnav a:hover{border-color:var(--accent);color:var(--accent);}
.section{scroll-margin-top:70px;padding-top:6px;}
.sec-head{display:flex;align-items:center;gap:10px;margin:26px 0 6px;padding-top:8px;border-top:1px dashed var(--line);}
.section:first-of-type .sec-head{border-top:0;margin-top:4px;}
.sec-no{font-size:12px;font-weight:700;color:var(--accent);background:var(--accent-soft,#e6f2ee);
  border-radius:20px;padding:2px 10px;white-space:nowrap;}
.sec-audio{flex:1;height:30px;max-width:420px;}
.sec-range{font-size:11px;color:var(--muted);}
""".strip()


def is_punct(tok):
    ipa = (tok.get("ipa") or "").strip()
    return (not ipa) and re.fullmatch(r"[^A-Za-z0-9]+", tok.get("t", "") or "") is not None


def render_sentence(sent):
    parts = ['<div class="enline">']
    first = True
    for tok in sent.get("tokens", []):
        t = html.escape(tok.get("t", ""))
        punct = is_punct(tok)
        if not first and not punct:
            parts.append(" ")
        if punct:
            parts.append(t)
        else:
            ipa = tok.get("ipa", "")
            rt = ("/" + html.escape(ipa) + "/") if ipa else ""
            parts.append(f"<ruby>{t}<rt>{rt}</rt></ruby>")
        first = False
    parts.append("</div>")
    parts.append(f'<div class="zh">{html.escape(sent.get("zh", ""))}</div>')
    return "".join(parts)


def render_block(meta, sentences):
    typ = meta["type"]
    if typ == "h":
        cls = "blk doc-h" + str(min(meta["level"], 3))
    elif typ == "quote":
        cls = "blk quote"
    elif typ == "li":
        cls = "blk list"
    else:
        cls = "blk"
    inner = ""
    if typ == "li":
        inner += '<span class="bullet">•</span>'
    inner += "".join(render_sentence(s) for s in sentences)
    return f'<div class="{cls}">{inner}</div>'


def build_html(title, body_html, stem=None, sections=None):
    audio_css = ""
    audio_bar = ""
    if stem and os.path.isfile(os.path.join("audio", stem + ".m4a")):
        audio_css = ("#audiobar{position:sticky;top:0;z-index:7;background:#fbfaf7;"
                     "border-bottom:1px solid var(--line);margin:-30px -34px 0;"
                     "padding:12px 34px;display:flex;align-items:center;gap:12px;}"
                     "#audiobar .lbl{font-size:12px;color:var(--muted);font-weight:600;white-space:nowrap;}"
                     "#audiobar audio{flex:1;height:34px;}"
                     "#subnav{top:59px;}")  # 子导航吸顶时让开整章播放器
        audio_bar = ('<!--AUDIO-PLAYER--><div id="audiobar"><span class="lbl">🔊 整章朗读</span>'
                     f'<audio controls preload="none" src="../audio/{stem}.m4a"></audio></div>')
    # 段落子导航
    subnav = ""
    if sections and len(sections) > 1:
        links = "".join(
            f'<a href="#sec-{i}">第 {i} 段</a>'
            for i in range(1, len(sections) + 1))
        subnav = f'<nav id="subnav"><span class="lbl">段落跳转</span>{links}</nav>'
    return (f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1.0">'
            f'<title>{html.escape(title)}</title><style>{CSS}{audio_css}</style></head>'
            f'<body><div id="output">{audio_bar}{subnav}{body_html}</div></body></html>')


# ----------------------------- per-file driver -----------------------------
def translate_file(path, args, key):
    md = open(path, encoding="utf-8").read()
    blocks = parse_blocks(md)
    if not blocks:
        raise ValueError("未解析到可翻译内容")

    rendered = [None] * len(blocks)
    bs = max(1, args.batch_size)
    batches = [(i, blocks[i:i + bs]) for i in range(0, len(blocks), bs)]

    def do_batch(start, batch):
        prompt = build_prompt(batch, args.accent)
        result = call_llm(prompt, args.provider, args.model, key, args.timeout)
        by_id = {rb.get("id"): rb.get("sentences", []) for rb in result.get("blocks", [])}
        out = {}
        for k, meta in enumerate(batch):
            sents = by_id.get(k) or by_id.get(start + k) or []
            if not sents:
                sents = [{"en": meta["text"],
                          "tokens": [{"t": w, "ipa": ""} for w in meta["text"].split()],
                          "zh": "(未返回翻译)"}]
            out[start + k] = {"meta": meta, "sentences": sents}
        return out

    def do_batch_resilient(start, batch):
        """整批解析失败时,降级为逐块单独翻译,最大程度救回可翻译的块。"""
        try:
            return do_batch(start, batch)
        except Exception:
            if len(batch) == 1:
                raise                       # 单块仍失败 → 交给上层标记
            out = {}
            for k, meta in enumerate(batch):
                try:
                    out.update(do_batch(start + k, [meta]))
                except Exception as e:
                    out[start + k] = {"meta": meta, "sentences": [],
                                      "error": str(e)}
            return out

    errors = 0
    with cf.ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        futs = {ex.submit(do_batch_resilient, s, b): (s, b) for s, b in batches}
        done_batches = 0
        for fut in cf.as_completed(futs):
            s, b = futs[fut]
            try:
                for gi, data in fut.result().items():
                    rendered[gi] = data
            except Exception as e:
                errors += 1
                for k, meta in enumerate(b):
                    rendered[s + k] = {"meta": meta, "sentences": [], "error": str(e)}
            done_batches += 1
            print(f"  [{os.path.basename(path)}] {done_batches}/{len(batches)} 批", file=sys.stderr)

    title = next((b["text"] for b in blocks if b["type"] == "h"),
                 os.path.splitext(os.path.basename(path))[0])
    stem = os.path.splitext(os.path.basename(path))[0]

    # 按 ~N 句把各 block 归入段落(section);标题块不计入句数,跟随其后的正文
    sections = split_into_sections(rendered, args.sents_per_section)
    body_html = render_sections(sections, stem)
    manifest = build_sections_manifest(sections, stem)
    return build_html(title, body_html, stem, sections), errors, manifest


# ----------------------------- 分段逻辑 -----------------------------
def word_count(sent):
    return sum(1 for t in sent.get("tokens", []) if not is_punct(t))


def split_into_sections(rendered, per_section):
    """把有序的 block 数据切成段落。每段累计到 ~per_section 句时,在下一个块边界收尾;
    标题块(h)总是开启新段(作为该段起点)。"""
    sections = []
    cur = None
    for item in rendered:
        if item is None:
            continue
        meta = item["meta"]
        sents = item.get("sentences", [])
        is_head = meta["type"] == "h"
        if cur is None:
            cur = {"blocks": [], "sent_count": 0, "word_count": 0}
        # 遇到标题 且 当前段已有内容 → 先收尾,标题起新段
        if is_head and cur["sent_count"] > 0:
            sections.append(cur)
            cur = {"blocks": [], "sent_count": 0, "word_count": 0}
        cur["blocks"].append(item)
        cur["sent_count"] += len(sents)
        cur["word_count"] += sum(word_count(s) for s in sents)
        # 达到句数阈值,收尾(标题块不触发收尾,避免标题与正文分离)
        if not is_head and cur["sent_count"] >= per_section:
            sections.append(cur)
            cur = None
    if cur and cur["blocks"]:
        sections.append(cur)
    # 过滤纯空段
    return [s for s in sections if s["blocks"]]


def section_label(sec):
    """取该段第一个标题作为标题,否则取首句英文前几词。"""
    for item in sec["blocks"]:
        if item["meta"]["type"] == "h":
            return item["meta"]["text"]
    for item in sec["blocks"]:
        for s in item.get("sentences", []):
            words = [t["t"] for t in s.get("tokens", []) if not is_punct(t)]
            if words:
                snippet = " ".join(words[:6])
                return snippet + ("…" if len(words) > 6 else "")
    return "(段落)"


def render_block_data(item):
    if item.get("error") is not None:
        return render_block(item["meta"], []) + \
            f'<div style="color:#b91c1c;font-size:13px">⚠ 翻译失败:{html.escape(item["error"])}</div>'
    return render_block(item["meta"], item.get("sentences", []))


def render_sections(sections, stem):
    has_audio = os.path.isfile(os.path.join("audio", stem + ".m4a"))
    parts = []
    for i, sec in enumerate(sections, 1):
        sid = f"sec-{i}"
        label = html.escape(section_label(sec))
        # 段落音频(若已切割存在)
        seg_path = os.path.join("audio", stem, f"{sid}.m4a")
        audio_el = ""
        if os.path.isfile(seg_path):
            audio_el = (f'<audio class="sec-audio" controls preload="none" '
                        f'src="../audio/{stem}/{sid}.m4a"></audio>')
        elif has_audio:
            audio_el = '<span class="sec-range">段落音频未切割</span>'
        head = (f'<div class="sec-head"><span class="sec-no">第 {i} 段</span>'
                f'{audio_el}</div>')
        inner = "".join(render_block_data(it) for it in sec["blocks"])
        parts.append(f'<section class="section" id="{sid}" data-label="{label}">{head}{inner}</section>')
    return "".join(parts)


def build_sections_manifest(sections, stem):
    total_words = sum(s["word_count"] for s in sections) or 1
    secs = []
    for i, sec in enumerate(sections, 1):
        secs.append({
            "id": f"sec-{i}",
            "index": i,
            "label": section_label(sec),
            "sent_count": sec["sent_count"],
            "word_count": sec["word_count"],
            "word_frac": sec["word_count"] / total_words,
        })
    return {"stem": stem, "total_words": total_words,
            "sents_per_section": None, "sections": secs}


# ----------------------------- CLI -----------------------------
def main():
    ap = argparse.ArgumentParser(description="英文 Markdown → 音标 + 中文翻译 HTML")
    ap.add_argument("files", nargs="+", help="输入的 .md 文件(支持多个 / 通配符)")
    ap.add_argument("-o", "--out", default=".", help="输出目录(默认当前目录)")
    ap.add_argument("--provider", choices=list(PROVIDERS), default="deepseek")
    ap.add_argument("--model", default=None, help="模型名(默认按服务商)")
    ap.add_argument("--accent", choices=["british", "american"], default="british")
    ap.add_argument("--api-key", default=None, help="API Key(默认读对应环境变量)")
    ap.add_argument("--batch-size", type=int, default=3, help="每次请求的段落数")
    ap.add_argument("--sents-per-section", type=int, default=20,
                    help="每个页面段落(section)约多少句,默认 20")
    ap.add_argument("--concurrency", type=int, default=4, help="并发请求数")
    ap.add_argument("--timeout", type=int, default=180)
    args = ap.parse_args()

    prov = PROVIDERS[args.provider]
    if args.model is None:
        args.model = prov["model"]
    key = args.api_key or os.environ.get(prov["env"], "")
    if not key:
        sys.exit(f"错误:未提供 API Key。请设置环境变量 {prov['env']} 或用 --api-key。")

    os.makedirs(args.out, exist_ok=True)
    total_err = 0
    for path in args.files:
        if not os.path.isfile(path):
            print(f"跳过(非文件):{path}", file=sys.stderr)
            continue
        print(f"翻译 {path} …", file=sys.stderr)
        try:
            html_out, errs, manifest = translate_file(path, args, key)
        except Exception as e:
            print(f"  失败:{e}", file=sys.stderr)
            total_err += 1
            continue
        stem = os.path.splitext(os.path.basename(path))[0]
        dst = os.path.join(args.out, stem + ".html")
        open(dst, "w", encoding="utf-8").write(html_out)
        # 写段落清单(供 split_audio.py 对齐切割音频)
        manifest["sents_per_section"] = args.sents_per_section
        with open(os.path.join(args.out, stem + ".sections.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=1)
        nsec = len(manifest["sections"])
        print(f"  → {dst}  ({nsec} 段)" + (f"  ({errs} 批失败)" if errs else ""), file=sys.stderr)
        total_err += errs

    print("全部完成" + (f",但有 {total_err} 处错误" if total_err else " ✓"), file=sys.stderr)
    sys.exit(1 if total_err else 0)


if __name__ == "__main__":
    main()
