#!/usr/bin/env python3
"""
gen_index.py — 扫描 chapters/ 与 out/,生成整本连读入口 index.html

左侧目录树(前言 / 正文 / 后记 分组,标注已译/待译),右侧 iframe 连读。
每翻译新章节后重跑一次即可刷新目录状态:
    ./gen_index.py
"""
import os
import re
import json
import html

CH = "chapters"
OUT = "out"
INDEX = "index.html"


def group_of(stem):
    if stem.startswith("00"):
        return "前言"
    num = stem.split("-", 1)[0]
    if num.isdigit() and 1 <= int(num) <= 19:
        return "正文"
    return "后记"


def build_manifest():
    items = []
    for fn in sorted(os.listdir(CH)):
        if not fn.endswith(".md") or fn == "README.md":
            continue
        stem = fn[:-3]
        md = open(os.path.join(CH, fn), encoding="utf-8").read()
        m = re.search(r"^#\s+(.*)$", md, re.M)
        title = m.group(1).strip() if m else stem
        done = os.path.isfile(os.path.join(OUT, stem + ".html"))
        items.append({"stem": stem, "title": title, "done": done,
                      "group": group_of(stem)})
    return items


HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>The Half Second · 双语音标连读</title>
<style>
  :root{--bg:#f6f5f1;--panel:#fff;--ink:#1c1b19;--muted:#8a877f;--line:#e3e0d8;
        --accent:#0a7d63;--accent-soft:#e6f2ee;--sidebar:#fbfaf7;}
  *{box-sizing:border-box;}
  html,body{margin:0;height:100%;}
  body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
       color:var(--ink);background:var(--bg);display:flex;height:100vh;overflow:hidden;}

  /* ---- sidebar ---- */
  #sidebar{width:320px;min-width:220px;max-width:520px;background:var(--sidebar);
           border-right:1px solid var(--line);display:flex;flex-direction:column;height:100%;}
  #sidebar header{padding:18px 18px 12px;border-bottom:1px solid var(--line);}
  #sidebar h1{font-size:16px;margin:0;}
  #sidebar .sub{font-size:12px;color:var(--muted);margin-top:4px;}
  #search{margin:12px 18px 6px;padding:7px 10px;border:1px solid var(--line);border-radius:7px;font-size:13px;}
  #tree{flex:1;overflow-y:auto;padding:6px 10px 24px;}
  .grp{margin-top:12px;}
  .grp-title{font-size:11px;font-weight:700;letter-spacing:.06em;color:var(--muted);
             text-transform:uppercase;padding:4px 8px;cursor:pointer;user-select:none;display:flex;align-items:center;gap:6px;}
  .grp-title .caret{transition:transform .15s;font-size:10px;}
  .grp.collapsed .caret{transform:rotate(-90deg);}
  .grp.collapsed .grp-items{display:none;}
  .item{display:flex;align-items:flex-start;gap:8px;padding:7px 9px;border-radius:7px;
        cursor:pointer;font-size:13px;line-height:1.35;color:#2a2a28;}
  .item:hover{background:#efeee9;}
  .item.active{background:var(--accent-soft);color:var(--accent);font-weight:600;}
  .item.disabled{color:#bcb9b1;cursor:not-allowed;}
  .item .dot{flex:none;margin-top:2px;font-size:11px;}
  .item.done .dot{color:var(--accent);}
  .item.todo .dot{color:#cfccc3;}
  .item .no{flex:none;color:var(--muted);font-variant-numeric:tabular-nums;min-width:20px;}
  .item.active .no{color:var(--accent);}

  /* ---- main ---- */
  #main{flex:1;display:flex;flex-direction:column;height:100%;}
  #bar{height:48px;flex:none;display:flex;align-items:center;gap:10px;padding:0 16px;
       background:var(--panel);border-bottom:1px solid var(--line);}
  #bar .now{font-size:14px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
  #bar .spacer{flex:1;}
  #bar button{font:inherit;font-size:13px;padding:6px 12px;border:1px solid var(--line);
              background:#fff;border-radius:7px;cursor:pointer;}
  #bar button:disabled{opacity:.4;cursor:not-allowed;}
  #frameWrap{flex:1;position:relative;}
  iframe{width:100%;height:100%;border:0;background:#fff;}
  #empty{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
         color:var(--muted);font-size:15px;text-align:center;padding:40px;}
  #toggle{display:none;}
  @media(max-width:720px){
    #sidebar{position:absolute;z-index:20;height:100%;box-shadow:2px 0 12px rgba(0,0,0,.12);transform:translateX(0);transition:transform .2s;}
    body.nav-hidden #sidebar{transform:translateX(-100%);}
    #toggle{display:inline-block;}
  }
</style>
</head>
<body>
  <aside id="sidebar">
    <header>
      <h1>The Half Second</h1>
      <div class="sub">双语 · 音标连读 &nbsp;|&nbsp; <span id="stat"></span></div>
    </header>
    <input id="search" placeholder="搜索章节…">
    <nav id="tree"></nav>
  </aside>
  <main id="main">
    <div id="bar">
      <button id="toggle" title="目录">☰</button>
      <button id="prev">← 上一章</button>
      <div class="now" id="now">选择左侧章节开始阅读</div>
      <div class="spacer"></div>
      <button id="next">下一章 →</button>
    </div>
    <div id="frameWrap">
      <iframe id="frame" title="章节内容"></iframe>
      <div id="empty">← 从左侧目录选择一章开始阅读</div>
    </div>
  </main>

<script>
const OUT_DIR = "out/";
const DATA = __DATA__;

const tree = document.getElementById("tree");
const frame = document.getElementById("frame");
const empty = document.getElementById("empty");
const nowEl = document.getElementById("now");
const stat = document.getElementById("stat");

const readable = DATA.filter(d => d.done);
stat.textContent = `已译 ${readable.length}/${DATA.length}`;

// group order
const ORDER = ["前言", "正文", "后记"];
const groups = {};
DATA.forEach((d, i) => { d._idx = i; (groups[d.group] ||= []).push(d); });

let current = null;

function chapNo(stem){ const n = stem.split("-")[0]; return /^\\d+$/.test(n) ? String(parseInt(n)) : ""; }

ORDER.forEach(g => {
  if (!groups[g]) return;
  const gEl = document.createElement("div"); gEl.className = "grp"; gEl.dataset.grp = g;
  const gt = document.createElement("div"); gt.className = "grp-title";
  gt.innerHTML = `<span class="caret">▼</span> ${g} <span style="color:var(--muted);font-weight:400">(${groups[g].length})</span>`;
  gt.onclick = () => gEl.classList.toggle("collapsed");
  gEl.appendChild(gt);
  const box = document.createElement("div"); box.className = "grp-items";
  groups[g].forEach(d => {
    const el = document.createElement("div");
    el.className = "item " + (d.done ? "done" : "todo disabled");
    el.dataset.stem = d.stem;
    el.dataset.title = d.title.toLowerCase();
    const no = chapNo(d.stem);
    el.innerHTML = `<span class="dot">${d.done ? "✓" : "○"}</span>`
      + `<span class="no">${no}</span><span class="tt">${escapeHtml(d.title)}</span>`;
    if (d.done) el.onclick = () => open(d);
    else el.title = "尚未翻译";
    d._el = el;
    box.appendChild(el);
  });
  gEl.appendChild(box);
  tree.appendChild(gEl);
});

function escapeHtml(s){return s.replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));}

function open(d){
  if (!d.done) return;
  current = d;
  frame.src = OUT_DIR + d.stem + ".html";
  empty.style.display = "none";
  nowEl.textContent = d.title;
  document.querySelectorAll(".item.active").forEach(e => e.classList.remove("active"));
  d._el.classList.add("active");
  d._el.scrollIntoView({block:"nearest"});
  location.hash = d.stem;
  updateNav();
  frame.contentWindow?.scrollTo?.(0,0);
}

function updateNav(){
  const i = readable.indexOf(current);
  document.getElementById("prev").disabled = i <= 0;
  document.getElementById("next").disabled = i < 0 || i >= readable.length - 1;
}
document.getElementById("prev").onclick = () => { const i = readable.indexOf(current); if (i>0) open(readable[i-1]); };
document.getElementById("next").onclick = () => { const i = readable.indexOf(current); if (i>=0 && i<readable.length-1) open(readable[i+1]); };

document.addEventListener("keydown", e => {
  if (e.target.id === "search") return;
  if (e.key === "ArrowLeft" || e.key === "[") document.getElementById("prev").click();
  if (e.key === "ArrowRight" || e.key === "]") document.getElementById("next").click();
});

// search filter
document.getElementById("search").oninput = e => {
  const q = e.target.value.trim().toLowerCase();
  DATA.forEach(d => {
    const hit = !q || d.title.toLowerCase().includes(q);
    d._el.style.display = hit ? "" : "none";
  });
};

// mobile toggle
document.getElementById("toggle").onclick = () => document.body.classList.toggle("nav-hidden");

// open from hash or first readable
const start = DATA.find(d => d.stem === location.hash.slice(1) && d.done) || readable[0];
if (start) open(start); else empty.textContent = "还没有已翻译的章节。请先用 translate_md.py 翻译。";
</script>
</body>
</html>
"""


def main():
    manifest = build_manifest()
    out = HTML.replace("__DATA__", json.dumps(manifest, ensure_ascii=False))
    with open(INDEX, "w", encoding="utf-8") as f:
        f.write(out)
    done = sum(1 for m in manifest if m["done"])
    print(f"已生成 {INDEX} — {done}/{len(manifest)} 章已翻译")


if __name__ == "__main__":
    main()
