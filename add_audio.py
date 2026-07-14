#!/usr/bin/env python3
"""
add_audio.py — 给 out/ 里的章节 HTML 顶部注入音频播放器

对每个 out/<stem>.html,若存在 audio/<stem>.m4a,则在正文顶部插入一个
吸顶播放器条(HTML5 <audio>,浏览器原生支持)。幂等:重复运行不会重复插入。

用法:
    ./add_audio.py            # 处理 out/ 下全部
    ./add_audio.py out/00-prologue.html
"""
import os
import re
import sys
import glob

MARK = "<!--AUDIO-PLAYER-->"

PLAYER_CSS = """
#audiobar{position:sticky;top:0;z-index:5;background:#fbfaf7;border-bottom:1px solid var(--line);
  margin:-30px -34px 22px;padding:12px 34px;display:flex;align-items:center;gap:12px;}
#audiobar .lbl{font-size:12px;color:var(--muted);font-weight:600;white-space:nowrap;}
#audiobar audio{flex:1;height:34px;}
@media(max-width:600px){#audiobar{margin:-30px -18px 18px;padding:10px 18px;flex-wrap:wrap;}}
"""


def player_html(stem):
    src = "../audio/" + stem + ".m4a"
    return (f'{MARK}<div id="audiobar"><span class="lbl">🔊 章节朗读</span>'
            f'<audio controls preload="none" src="{src}"></audio></div>')


def process(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    audio = os.path.join("audio", stem + ".m4a")
    if not os.path.isfile(audio):
        return "no-audio"
    html = open(path, encoding="utf-8").read()
    if MARK in html:
        # refresh existing player (in case path/markup changed)
        html = re.sub(r'<div id="audiobar">.*?</div>\s*', "", html, flags=re.S)
        html = html.replace(MARK, "")
    # inject CSS once
    if "#audiobar{" not in html:
        html = html.replace("</style>", PLAYER_CSS + "</style>", 1)
    # inject player right after <div id="output">
    html = re.sub(r'(<div id="output">)', r"\1" + player_html(stem), html, count=1)
    open(path, "w", encoding="utf-8").write(html)
    return "ok"


def main():
    targets = sys.argv[1:] or sorted(glob.glob("out/*.html"))
    stats = {"ok": 0, "no-audio": 0}
    for p in targets:
        r = process(p)
        stats[r] = stats.get(r, 0) + 1
        if r == "ok":
            print(f"  + 播放器 → {p}")
        else:
            print(f"  · 无音频,跳过 → {p}")
    print(f"完成:{stats['ok']} 个已注入,{stats['no-audio']} 个无对应音频")


if __name__ == "__main__":
    main()
