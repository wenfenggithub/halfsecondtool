#!/usr/bin/env python3
"""
split_audio.py — 按段落(section)把整章音频再切成小段

读取 out/<stem>.sections.json(由 translate_md.py 生成,含每段词数占比),
按词数比例估算各段时间边界,再用 ffmpeg silencedetect 在边界附近吸附到最近的
停顿处(避免切在单词中间),无损切割 audio/<stem>.m4a → audio/<stem>/sec-N.m4a。

用法:
    ./split_audio.py                       # 处理 out/ 下全部 .sections.json
    ./split_audio.py out/00-prologue.sections.json
    ./split_audio.py --snap-window 3       # 边界吸附搜索窗口(秒),默认 2.5

切割后重跑 translate_md 不必要;段落音频存在时,章节页会自动引用。
若想让已生成的页面立即引用新切的段落音频,直接刷新页面即可(路径已预置)。
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys


def ffprobe_duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
         "-of", "csv=p=0", path])
    return float(out.decode().strip())


def detect_silences(path, noise="-30dB", min_dur=0.35):
    """返回静音区间中点列表(秒),用于边界吸附。"""
    proc = subprocess.run(
        ["ffmpeg", "-v", "info", "-i", path, "-af",
         f"silencedetect=noise={noise}:d={min_dur}", "-f", "null", "-"],
        stderr=subprocess.PIPE, stdout=subprocess.DEVNULL)
    log = proc.stderr.decode("utf-8", "ignore")
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", log)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", log)]
    mids = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else s
        mids.append((s + e) / 2.0)
    return sorted(mids)


def snap(t, silences, window):
    """把时间点 t 吸附到 window 秒内最近的静音中点;找不到则原样返回。"""
    best, bestd = None, window
    for s in silences:
        d = abs(s - t)
        if d <= bestd:
            best, bestd = s, d
    return best if best is not None else t


def split_one(sections_json, snap_window, noise):
    meta = json.load(open(sections_json, encoding="utf-8"))
    stem = meta["stem"]
    src = os.path.join("audio", stem + ".m4a")
    if not os.path.isfile(src):
        print(f"  · 无整章音频,跳过:{stem}")
        return 0
    secs = meta["sections"]
    if len(secs) <= 1:
        print(f"  · 仅 1 段,无需切割:{stem}")
        return 0

    dur = ffprobe_duration(src)
    silences = detect_silences(src, noise=noise)

    # 按词数占比累计出边界(0 .. dur),内部边界做静音吸附
    bounds = [0.0]
    acc = 0.0
    for s in secs[:-1]:
        acc += s["word_frac"]
        raw = acc * dur
        bounds.append(snap(raw, silences, snap_window))
    bounds.append(dur)
    # 保证单调递增
    for i in range(1, len(bounds)):
        if bounds[i] <= bounds[i - 1]:
            bounds[i] = min(bounds[i - 1] + 0.5, dur)

    outdir = os.path.join("audio", stem)
    os.makedirs(outdir, exist_ok=True)
    n = 0
    for i, s in enumerate(secs):
        a, b = bounds[i], bounds[i + 1]
        dst = os.path.join(outdir, f"{s['id']}.m4a")
        subprocess.check_call(
            ["ffmpeg", "-v", "error", "-y", "-ss", f"{a:.3f}", "-to", f"{b:.3f}",
             "-i", src, "-c", "copy", "-avoid_negative_ts", "make_zero", dst])
        n += 1
    print(f"  + {stem}: 切出 {n} 段 → {outdir}/  (总时长 {dur:.0f}s)")
    backfill_html(stem, secs)
    return n


def backfill_html(stem, secs):
    """把章节页里各段的『段落音频未切割』占位符替换为真实播放器。"""
    page = os.path.join("out", stem + ".html")
    if not os.path.isfile(page):
        return
    html = open(page, encoding="utf-8").read()
    changed = 0
    for s in secs:
        sid = s["id"]
        seg = os.path.join("audio", stem, sid + ".m4a")
        if not os.path.isfile(seg):
            continue
        player = (f'<audio class="sec-audio" controls preload="none" '
                  f'src="../audio/{stem}/{sid}.m4a"></audio>')
        # 定位该 section 的 sec-head,替换其中的占位 span(仅第一次出现)
        pat = re.compile(
            r'(<section class="section" id="' + re.escape(sid) +
            r'"[^>]*><div class="sec-head"><span class="sec-no">[^<]*</span>)'
            r'<span class="sec-range">段落音频未切割</span>')
        new, cnt = pat.subn(r'\1' + player, html, count=1)
        if cnt:
            html = new
            changed += 1
    if changed:
        open(page, "w", encoding="utf-8").write(html)
        print(f"    ↳ 回填 {changed} 个段落播放器到 {page}")


def main():
    ap = argparse.ArgumentParser(description="按段落切割章节音频")
    ap.add_argument("files", nargs="*", help="out/*.sections.json(默认全部)")
    ap.add_argument("--snap-window", type=float, default=2.5,
                    help="边界吸附到静音的搜索窗口(秒),默认 2.5")
    ap.add_argument("--noise", default="-30dB", help="静音判定阈值,默认 -30dB")
    args = ap.parse_args()

    targets = args.files or sorted(glob.glob("out/*.sections.json"))
    if not targets:
        sys.exit("未找到 sections.json。请先用 translate_md.py 翻译(会生成清单)。")
    total = 0
    for t in targets:
        total += split_one(t, args.snap_window, args.noise)
    print(f"完成:共切出 {total} 段音频。")


if __name__ == "__main__":
    main()
