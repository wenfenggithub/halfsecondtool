#!/usr/bin/env python3
"""
batch_align.py — 章节音频「翻译 → 精确对齐」一条龙批处理

对每个章节自动串起以下步骤(与手动流程一致):
  1. 翻译       调 translate_md.py 生成 out/<stem>.html + <stem>.sections.json
                (已存在则默认跳过,用 --retranslate 强制重跑)
  2. 初切       调 split_audio.py 按词数比例初切 + 回填 HTML 播放器
  3. 转写       faster-whisper 词级时间戳(整章一次,模型只加载一次)
  4. 对齐       以每段 label(首句)为锚点,顺序模糊匹配定位真实起点,
                再吸附到附近静音中点(不切在词中间)
  5. 重切       用真实边界无损重切 audio/<stem>/sec-N.m4a
  6. 去旁白     末段若为 "Further reading" 或锚点落在旁白结束之后 → 判为无旁白,
                删除其切片并把 HTML 播放器替换为说明文字
  7. 复核       对齐分数低的段自动转写开头核对,报告统一打印

用法
----
  export DEEPSEEK_API_KEY=sk-xxx
  ./batch_align.py                 # 处理所有「有整章音频但尚未切段」的章节
  ./batch_align.py 04              # 只处理第 4 章
  ./batch_align.py 04-08 25 26     # 范围 + 单章混合
  ./batch_align.py --retranslate 04
  ./batch_align.py --no-translate 04   # 跳过翻译(用于已翻译、只想重对齐)
  ./batch_align.py --dry-run 04        # 只对齐、打印边界,不动音频/HTML

无整章音频的附录章(21-24)只做翻译、自动跳过音频步骤。
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)

SNAP_WINDOW = 2.5           # 边界吸附到静音的搜索窗口(秒)
NOISE = "-30dB"             # 静音阈值
SIL_MINDUR = 0.30          # 静音最短时长(秒)
LOW_SCORE = 0.72           # 对齐分数低于此值 → 自动复核并标 ⚠️
NOTE_HTML = '<span class="sec-range">（延伸阅读，原书无独立朗读）</span>'

_model = None
def get_model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel
        print("  · 加载 whisper 模型 (small.en)…", flush=True)
        _model = WhisperModel("small.en", device="cpu", compute_type="int8")
    return _model


# ---------------------------- 基础工具 ----------------------------
def ffprobe_dur(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
         "-of", "csv=p=0", path])
    return float(out.decode().strip())


def detect_silences(path):
    """返回静音区间 [(start,end),...]"""
    p = subprocess.run(
        ["ffmpeg", "-v", "info", "-i", path, "-af",
         f"silencedetect=noise={NOISE}:d={SIL_MINDUR}", "-f", "null", "-"],
        stderr=subprocess.PIPE, stdout=subprocess.DEVNULL)
    log = p.stderr.decode("utf-8", "ignore")
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", log)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", log)]
    return list(zip(starts, ends))


def snap(t, sils):
    """把时间点 t 吸附到 window 秒内、结束点最接近 t 的静音中点。"""
    cand = [(s, e) for (s, e) in sils if t - SNAP_WINDOW <= e <= t + 0.5]
    cand.sort(key=lambda se: abs(se[1] - t))
    return (cand[0][0] + cand[0][1]) / 2.0 if cand else t - 0.20


def norm(s):
    return re.sub(r"[^a-z0-9 ]", " ", s.lower()).split()


def transcribe(audio):
    """整章转写 → (toks[(word,start)], last_end)"""
    model = get_model()
    segs, _ = model.transcribe(audio, word_timestamps=True, vad_filter=False)
    toks, last_end = [], 0.0
    for seg in segs:
        if seg.words:
            for w in seg.words:
                last_end = w.end
                for t in norm(w.word):
                    toks.append((t, w.start))
    return toks, last_end


def find_anchor(stream, toks, phrase, frm):
    """从 frm 起模糊匹配 phrase,返回 (score, start_time, idx, matched_text)。"""
    pat = norm(phrase)
    n = len(pat)
    if n == 0 or frm >= len(stream):
        return 0.0, None, frm, ""
    best = None
    for i in range(frm, len(stream) - n + 1):
        sc = sum(1 for a, b in zip(stream[i:i+n], pat) if a == b) / n
        if best is None or sc > best[0]:
            best = (sc, i)
        if sc == 1.0:
            break
    sc, i = best
    return sc, toks[i][1], i, " ".join(stream[i:i+n])


def clean_label(label):
    """段 label 去掉截断省略号,作为锚点短语。"""
    return label.rstrip("… .").replace("…", " ")


# ---------------------------- 步骤封装 ----------------------------
def run_translate(stem, accent, retranslate):
    j = os.path.join("out", stem + ".sections.json")
    if os.path.isfile(j) and not retranslate:
        print(f"  · 已翻译,跳过:{stem}")
        return True
    md = os.path.join("chapters", stem + ".md")
    if not os.path.isfile(md):
        print(f"  ! 缺少 md,跳过:{md}")
        return False
    if not os.environ.get("DEEPSEEK_API_KEY"):
        sys.exit("  ! 未设置 DEEPSEEK_API_KEY,无法翻译。请先 export。")
    print(f"  · 翻译中:{stem} …", flush=True)
    # translate_md.py 只要有一批失败就返回非零;这里以产物是否生成为准,
    # 若 HTML 内出现「翻译失败」占位批,自动整章重译一次(最多 2 次)。
    html_path = os.path.join("out", stem + ".html")
    for attempt in range(1, 3):
        subprocess.run(
            [sys.executable, "translate_md.py", md, "-o", "out/",
             "--provider", "deepseek", "--accent", accent])
        if not os.path.isfile(j) or not os.path.isfile(html_path):
            return False
        failed = "⚠ 翻译失败" in open(html_path, encoding="utf-8").read()
        if not failed:
            return True
        print(f"  · 有失败批,重译第 {attempt} 次…", flush=True)
    # 两次仍有失败批:保留产物但提示
    print(f"  ! {stem} 仍有失败批,已保留产物(可稍后 --retranslate 重跑)")
    return True


def run_split(stem):
    """初切 + 回填 HTML(复用 split_audio.py)。"""
    subprocess.run([sys.executable, "split_audio.py",
                    os.path.join("out", stem + ".sections.json")],
                   check=True)


def replace_html_player(stem, index):
    """把第 index 段的音频播放器替换为『无独立朗读』说明。"""
    p = os.path.join("out", stem + ".html")
    if not os.path.isfile(p):
        return False
    h = open(p, encoding="utf-8").read()
    sid = f"sec-{index}"
    pat = re.compile(
        r'(<span class="sec-no">第 ' + str(index) +
        r' 段</span>)<audio class="sec-audio"[^>]*src="\.\./audio/' +
        re.escape(stem) + r'/' + sid + r'\.m4a"></audio>')
    new, cnt = pat.subn(r'\1' + NOTE_HTML, h, count=1)
    if cnt:
        open(p, "w", encoding="utf-8").write(new)
    return bool(cnt)


def verify_start(seg_path):
    model = get_model()
    segs, _ = model.transcribe(seg_path)
    for s in segs:
        return s.text.strip()
    return ""


# ---------------------------- 单章处理 ----------------------------
def process_chapter(stem, accent, retranslate, do_translate, dry_run):
    rep = {"stem": stem, "status": "", "sections": [], "notes": []}

    # 1) 翻译
    if do_translate:
        if not run_translate(stem, accent, retranslate):
            rep["status"] = "翻译失败/跳过"
            return rep
    j = os.path.join("out", stem + ".sections.json")
    if not os.path.isfile(j):
        rep["status"] = "无 sections.json"
        return rep

    meta = json.load(open(j, encoding="utf-8"))
    secs = meta["sections"]

    audio = os.path.join("audio", stem + ".m4a")
    if not os.path.isfile(audio):
        rep["status"] = "已翻译(无整章音频,跳过对齐)"
        return rep
    if len(secs) <= 1:
        rep["status"] = "仅 1 段,无需对齐"
        return rep

    # 2) 初切(建 segdir + 回填 HTML 播放器)
    if not dry_run:
        run_split(stem)

    # 3) 转写
    print(f"  · 转写中:{stem} …", flush=True)
    toks, last_end = transcribe(audio)
    stream = [t[0] for t in toks]
    dur = ffprobe_dur(audio)
    sils = detect_silences(audio)

    # 4) 对齐:sec-1 恒从 0 开始;sec-2.. 用 label 锚点顺序匹配。
    #    关键原则:低分匹配【不】等于无旁白 —— 转写词差异会造成低分,
    #    此时改用词数比例估算边界兜底,绝不删音频。
    #    只有满足以下【任一】才判"无旁白",且仅对【尾部连续段】成立:
    #      · label 是 Further reading (fr=True)
    #      · 该段及其后所有段的锚点都落在旁白物理结束(last_end)之后
    n = len(secs)
    # 词数比例累计边界(估算兜底用)
    frac_bounds = [0.0]
    acc = 0.0
    for s in secs[:-1]:
        acc += s.get("word_frac", 1.0 / n)
        frac_bounds.append(acc * dur)

    # 先为每段(sec-2..)求锚点匹配结果
    # 理智门:中分锚点(可能是重复短语/结构标题的假命中)只有当其时间落在
    # 词数比例估算的容差窗口内才「可信」。逐字全命中(≥HI_SCORE)通常可信,
    # 但【单词/极短标题】(如 "Reason" "Emotion" "ARISE")在旁白里遍地都是,
    # 即便 score=1.0 也是假命中 —— 故高分免检仅对「足够长的短语」生效,
    # 短标签一律要过距离门。不可信锚点【不】推进搜索指针。
    HI_SCORE = 0.90                 # 视为逐字命中
    LONG_LABEL = 4                  # 词数≥此值才允许高分免距离检
    TOL = max(90.0, 0.15 * dur)     # 锚点与词数估算允许的最大偏差(秒)
    anchors = [None] * n     # anchors[idx] = (score, t, i, mtext, trusted)
    frm = 0
    for idx in range(1, n):
        label = clean_label(secs[idx]["label"].strip())
        sc, t, i, mtext = find_anchor(stream, toks, label, frm)
        trusted = False
        if t is not None and sc >= 0.45:
            near = abs(t - frac_bounds[idx]) <= TOL
            long_label = len(norm(label)) >= LONG_LABEL
            # 短标题(单词/极短)在旁白里遍地都是,无论分数多高都不可信,一律插值。
            # 仅长短语可作定位支柱:时间接近估算、或逐字高分命中。
            trusted = long_label and (near or sc >= HI_SCORE)
        anchors[idx] = (sc, t, i, mtext, trusted)
        if trusted:                          # 仅可信锚点推进搜索指针
            frm = i + 1

    # 判定"无旁白"起点 narrated:从末尾往前,连续满足"无旁白"的段
    def is_unnarrated(idx):
        label = secs[idx]["label"].strip().lower()
        if label.startswith("further reading"):
            return True
        sc, t, i, mtext, trusted = anchors[idx]
        # 只有【可信】锚点落在旁白物理结束之后,才算该段无对应旁白。
        # 不可信锚点(假命中)不能作为「无旁白」的依据。
        if t is None or not trusted:
            return False
        return t > last_end - 1.0

    narrated = n
    for idx in range(n - 1, 0, -1):
        if is_unnarrated(idx):
            narrated = idx
        else:
            break

    # 组装 narrated 段的起点。
    # 可信锚点直接用(吸附静音);不可信/未命中的段,在其【前后最近的可信锚点】
    # 之间按各段词数比例插值分布 —— 而非用可能被长段污染的全局词数估算。
    # 这样即便中间连续几段都没锚点(如结构小标题不朗读),也能被两侧锚点夹住、
    # 均匀落位,不会挤成 0.5s 碎片。
    trust_t = [0.0] + [None] * (narrated - 1)   # 各段可信起点(index 对齐 sec)
    for idx in range(1, narrated):
        sc, t, i, mtext, trusted = anchors[idx]
        if trusted:
            trust_t[idx] = snap(t, sils)

    # 词数累计(用于两锚点间按比例插值)
    wc = [max(1, secs[k].get("word_count", 1)) for k in range(narrated)]

    starts = [0.0]
    scores = [1.0]
    matched = ["(章节开头)"]
    for idx in range(1, narrated):
        if trust_t[idx] is not None:
            starts.append(trust_t[idx])
            scores.append(anchors[idx][0])
            matched.append(anchors[idx][3])
            continue
        # 找左右最近的可信锚点(左含起点 0,右含末尾 dur)
        lo = idx - 1
        while lo > 0 and trust_t[lo] is None:
            lo -= 1
        hi = idx + 1
        while hi < narrated and trust_t[hi] is None:
            hi += 1
        left_t = trust_t[lo] if trust_t[lo] is not None else 0.0
        right_t = trust_t[hi] if (hi < narrated and trust_t[hi] is not None) else dur
        # 在 [lo, hi) 段区间按词数比例分摊
        span_wc = sum(wc[lo:hi]) or 1
        frac = sum(wc[lo:idx]) / span_wc
        est = left_t + (right_t - left_t) * frac
        starts.append(snap(est, sils))
        scores.append(anchors[idx][0] if anchors[idx][1] is not None else 0.0)
        matched.append(f"(插值 @ {est:.0f}s, 夹于 sec-{lo+1}~sec-{hi if hi<narrated else n})")
        rep["notes"].append(
            f"{secs[idx]['id']}「{secs[idx]['label'][:26]}」无可信锚点"
            f"(score={anchors[idx][0]:.2f}) → 锚点间插值 {est:.0f}s")
    for idx in range(narrated, n):
        rep["notes"].append(
            f"{secs[idx]['id']}「{secs[idx]['label'][:26]}」判为无旁白(尾部)")

    # 保证起点单调递增
    for k in range(1, len(starts)):
        if starts[k] <= starts[k-1]:
            starts[k] = min(starts[k-1] + 0.5, dur)

    # 5) 重切 narrated 段:边界 = starts + [dur]
    bounds = starts + [dur]
    if not dry_run:
        bak = os.path.join("audio", stem + ".bak_batch")
        segdir = os.path.join("audio", stem)
        if os.path.isdir(segdir) and not os.path.isdir(bak):
            shutil.copytree(segdir, bak)
        for k in range(narrated):
            a, b = bounds[k], bounds[k+1]
            dst = os.path.join(segdir, f"sec-{k+1}.m4a")
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-ss", f"{a:.3f}", "-to",
                 f"{b:.3f}", "-i", audio, "-c", "copy",
                 "-avoid_negative_ts", "make_zero", dst], check=True)

    # 6) 处理无旁白尾段(删切片 + 改 HTML)
    for idx in range(narrated, len(secs)):
        sid = secs[idx]["id"]
        index = secs[idx]["index"]
        if not dry_run:
            seg = os.path.join("audio", stem, f"{sid}.m4a")
            if os.path.isfile(seg):
                os.remove(seg)
            replace_html_player(stem, index)

    # 7) 复核:低分段转写开头核对
    for k in range(1, narrated):
        s = secs[k]
        entry = {"id": s["id"], "start": round(bounds[k], 2),
                 "len": round(bounds[k+1]-bounds[k], 1),
                 "score": round(scores[k], 2), "label": s["label"][:40],
                 "check": ""}
        if scores[k] < LOW_SCORE and not dry_run:
            first = verify_start(os.path.join("audio", stem, f"{s['id']}.m4a"))
            entry["check"] = first[:60]
        rep["sections"].append(entry)

    rep["status"] = f"OK · {narrated} 段有旁白 / 共 {len(secs)} 段 · 时长 {dur:.0f}s"
    return rep


# ---------------------------- 章节选择 ----------------------------
def all_stems():
    return sorted(os.path.basename(p)[:-3]
                  for p in glob.glob("chapters/[0-9]*.md"))


def expand_specs(specs):
    stems = all_stems()
    by_num = {s[:2]: s for s in stems}
    picked = []
    for spec in specs:
        for part in spec.split(","):
            part = part.strip()
            m = re.match(r"^(\d{2})-(\d{2})$", part)
            if m:                                   # 范围 04-08
                for n in range(int(m.group(1)), int(m.group(2)) + 1):
                    k = f"{n:02d}"
                    if k in by_num:
                        picked.append(by_num[k])
            elif re.match(r"^\d{2}$", part):        # 单章 04
                if part in by_num:
                    picked.append(by_num[part])
            elif part in stems:                     # 全名
                picked.append(part)
            else:
                print(f"  ! 无法识别章节:{part}")
    # 去重保序
    seen, out = set(), []
    for s in picked:
        if s not in seen:
            seen.add(s); out.append(s)
    return out


def default_pending():
    """默认:有整章音频、但尚未切段(无 segdir)的章节。"""
    out = []
    for s in all_stems():
        if os.path.isfile(f"audio/{s}.m4a") and not os.path.isdir(f"audio/{s}"):
            out.append(s)
    return out


# ---------------------------- 报告 ----------------------------
def print_report(reports):
    print("\n" + "=" * 64)
    print("批处理总报告")
    print("=" * 64)
    for r in reports:
        print(f"\n■ {r['stem']}  —  {r['status']}")
        for e in r["sections"]:
            flag = " ⚠️" if e["score"] < LOW_SCORE else ""
            line = (f"    {e['id']:6} start={e['start']:8.2f}s "
                    f"len={e['len']:6.1f}s score={e['score']:.2f}{flag}  "
                    f"{e['label']}")
            print(line)
            if e["check"]:
                print(f"           ↳ 复核起句: {e['check']!r}")
        for n in r["notes"]:
            print(f"    · {n}")
    print("\n完成。低分段(⚠️)建议人工听一下确认。")


def main():
    ap = argparse.ArgumentParser(description="章节音频翻译+精确对齐批处理")
    ap.add_argument("specs", nargs="*",
                    help="章节:04 / 04-08 / 04,05 / 全名(默认:所有待切段章节)")
    ap.add_argument("--accent", choices=["british", "american"],
                    default="british")
    ap.add_argument("--retranslate", action="store_true", help="强制重翻译")
    ap.add_argument("--no-translate", action="store_true",
                    help="跳过翻译(仅重对齐已翻译章节)")
    ap.add_argument("--dry-run", action="store_true",
                    help="只对齐并打印边界,不改音频/HTML")
    args = ap.parse_args()

    stems = expand_specs(args.specs) if args.specs else default_pending()
    if not stems:
        sys.exit("没有匹配的章节。")
    print(f"将处理 {len(stems)} 章:{', '.join(stems)}\n")

    reports = []
    for i, stem in enumerate(stems, 1):
        print(f"[{i}/{len(stems)}] {stem}")
        try:
            reports.append(process_chapter(
                stem, args.accent, args.retranslate,
                do_translate=not args.no_translate, dry_run=args.dry_run))
        except Exception as e:
            reports.append({"stem": stem, "status": f"异常: {e}",
                            "sections": [], "notes": []})
            print(f"  ! 异常: {e}")
    print_report(reports)


if __name__ == "__main__":
    main()
