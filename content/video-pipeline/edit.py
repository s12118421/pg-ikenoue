#!/usr/bin/env python3
"""撮って出し動画 → YouTube用に自動編集する。

やること:
  1. 文字起こし（faster-whisper）
  2. 台本と照合して、台本どおりに話した部分だけを残す
     - 言い直し: 同じ文を読み直したら、最後のテイクを採用
     - 言いよどみ・雑談・長い間: カット
  3. 台本の文字（正しい漢字）でテロップを焼き込む ＋ YouTube用字幕ファイル(.srt)
  4. 台本の [[図:N]] の位置で、4象限ボードの透過PNGを重ねる
  5. 音量をYouTube基準(-14 LUFS)にそろえる
  6. チャプター（概要欄用）とレポートを書き出す

使い方:
  python3 edit.py 動画.mp4 台本.md 出力フォルダ [--preview] [--no-subs] [--model small]
"""
import argparse, difflib, json, os, re, subprocess, sys, unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
FONT = "Noto Sans CJK JP"

# ---------- 台本の読み込み ----------
CUE = re.compile(r"\[\[図:([^\]]+)\]\]")

def parse_script(md: str):
    """台本mdから boards / 文(units) / チャプター を取り出す。"""
    boards = {}
    for m in re.finditer(r"```board\s*\n(.*?)```", md, re.S):
        b = json.loads(m.group(1))
        boards[b.get("id", str(len(boards) + 1))] = b
    start = md.find("## 台本")
    body = md[start:] if start >= 0 else md
    nxt = re.search(r"\n## (?!台本)", body[3:])
    if nxt:
        body = body[: nxt.start() + 3]
    sents, chapters, cues = [], [], []
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith("## ") or line.startswith("```") or line.startswith("|"):
            continue
        if line.startswith("### "):
            chapters.append((len(sents), re.sub(r"^\d+:\d+\s*", "", line[4:]).strip()))
            continue
        if line.startswith("**［") or line.startswith("［") or line.startswith("---"):
            continue  # 撮影指示・区切り
        line = line.lstrip(">").strip()
        # 行内の図キュー
        pos = 0
        for m in CUE.finditer(line):
            cues.append((len(sents) + len(split_sents(line[pos:m.start()])), m.group(1).strip()))
            pos = m.end()
        text = CUE.sub("", line).replace("**", "").strip()
        sents.extend(split_sents(text))
    return boards, sents, chapters, cues

def split_sents(text):
    parts = re.findall(r"[^。！？!?]+[。！？!?]?", text)
    return [p.strip() for p in parts if p.strip()]

# ---------- 照合用の正規化（読みがなに変換） ----------
_kks = None
def reading(s: str) -> str:
    global _kks
    if _kks is None:
        import pykakasi
        _kks = pykakasi.kakasi()
    s = unicodedata.normalize("NFKC", s).lower()
    s = "".join(x["hira"] for x in _kks.convert(s))
    return re.sub(r"[^\wぁ-ゖー]", "", s).replace("_", "")

# ---------- 文字起こし ----------
def transcribe(audio, model_name, prompt):
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    from faster_whisper import WhisperModel
    import numpy as np, wave
    with wave.open(audio) as wf:  # 16kHz mono s16 の wav を直接読む
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    m = WhisperModel(model_name, device="cpu", compute_type="int8")
    segs, _ = m.transcribe(pcm, language="ja", word_timestamps=True, vad_filter=True,
                           initial_prompt=prompt[:200], condition_on_previous_text=False)
    words = []
    for s in segs:
        for w in s.words or []:
            words.append({"t": w.word, "s": round(w.start, 3), "e": round(w.end, 3)})
        print(f"  {s.end:7.1f}s  {s.text[:40]}", flush=True)
    return words

def char_stream(words):
    T, ts, te = [], [], []
    for w in words:
        r = reading(w["t"])
        n = len(r)
        for i, ch in enumerate(r):
            T.append(ch)
            ts.append(w["s"] + (w["e"] - w["s"]) * i / max(n, 1))
            te.append(w["s"] + (w["e"] - w["s"]) * (i + 1) / max(n, 1))
    return "".join(T), ts, te

# ---------- 台本と照合 ----------
def make_units(sents, min_len=6):
    """短すぎる文は次の文とまとめて照合する。unit = (文indexリスト, 読み)"""
    units, cur, curr = [], [], ""
    for i, s in enumerate(sents):
        cur.append(i); curr += reading(s)
        if len(curr) >= min_len:
            units.append((cur, curr)); cur, curr = [], ""
    if cur:
        if units:
            units[-1] = (units[-1][0] + cur, units[-1][1] + curr)
        else:
            units.append((cur, curr))
    return units

def candidates(q, T, lo, hi, thr):
    L = len(q); out = []
    sm = difflib.SequenceMatcher(None, autojunk=False); sm.set_seq2(q)
    for j in range(lo, max(lo, min(hi, len(T) - max(3, L // 2)) + 1)):
        w = T[j:j + L]
        sm.set_seq1(w)
        if sm.real_quick_ratio() < thr or sm.quick_ratio() < thr:
            continue
        r = sm.ratio()
        if r >= thr:
            out.append((j, r))
    # 重ならない局所最大だけ残す
    out.sort(key=lambda x: -x[1]); keep = []
    for j, r in out:
        if all(abs(j - k) >= L * 0.6 for k, _ in keep):
            keep.append((j, r))
    return sorted(keep)

def span(q, T, j):
    w = T[j:j + int(len(q) * 1.3) + 2]
    blocks = [b for b in difflib.SequenceMatcher(None, w, q, autojunk=False).get_matching_blocks() if b.size]
    if not blocks:
        return j, j + len(q) - 1
    return j + blocks[0].a, j + blocks[-1].a + blocks[-1].size - 1

def align(units, T, ts, te, thr=0.55):
    res, p = [], 0
    for k, (idx, q) in enumerate(units):
        L = len(q)
        cands = candidates(q, T, p, p + 3 * L + 400, thr)
        if not cands:
            res.append(None); continue
        best = max(cands, key=lambda x: x[1])
        chosen = best
        if k + 1 < len(units):
            nq = units[k + 1][1]
            nc = candidates(nq, T, cands[0][0] + L // 2, cands[-1][0] + 3 * L + 200, thr)
            nfirst = nc[0][0] if nc else len(T)
            before = [c for c in cands if c[0] + L * 0.6 <= nfirst and c[1] >= best[1] - 0.2]
            if before:
                chosen = before[-1]  # 言い直しは最後のテイク
        a, b = span(q, T, chosen[0])
        res.append({"s": ts[a], "e": te[b], "ratio": round(chosen[1], 2),
                    "retakes": len([c for c in cands if c[0] < chosen[0]])})
        p = b + 1
    return res

# ---------- タイムライン ----------
def build_regions(units, al, dur, pre=0.12, post=0.22, keep_gap=0.35):
    times = []
    for k, a in enumerate(al):
        if a is not None:
            times.append([max(0, a["s"] - pre), min(dur, a["e"] + post)])
        else:  # 照合できなかった文は、前後の間をそのまま残す（レポートで確認）
            prev_e = next((al[i]["e"] for i in range(k - 1, -1, -1) if al[i]), 0)
            next_s = next((al[i]["s"] for i in range(k + 1, len(al)) if al[i]), dur)
            times.append([prev_e + post, max(prev_e + post, next_s - pre)])
    regions = []
    for s, e in sorted(times):
        if e - s < 0.05:
            continue
        if regions and s - regions[-1][1] <= keep_gap:
            regions[-1][1] = max(regions[-1][1], e)
        else:
            regions.append([s, e])
    return times, regions

def mapper(regions):
    def f(t):
        acc = 0.0
        for s, e in regions:
            if t < s:
                return acc
            if t <= e:
                return acc + t - s
            acc += e - s
        return acc
    return f

# ---------- テロップ ----------
def chunks(text, n=22):
    out, cur = [], ""
    for piece in re.split(r"(?<=[、。！？])", text):
        while len(piece) > n:
            out.append(cur + piece[: n - len(cur)]) if cur else out.append(piece[:n])
            piece = piece[n - len(cur):] if cur else piece[n:]
            cur = ""
        if len(cur) + len(piece) > n and cur:
            out.append(cur); cur = piece
        else:
            cur += piece
    if cur:
        out.append(cur)
    return [c for c in out if c.strip()]

def ts_ass(t):
    h, r = divmod(max(t, 0), 3600); m, s = divmod(r, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"

def ts_srt(t):
    ms = int(round(max(t, 0) * 1000)); h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

def write_subs(events, ass_path, srt_path):
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: T,{FONT},64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,6,0,2,60,60,56,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(head)
        for s, e, t in events:
            f.write(f"Dialogue: 0,{ts_ass(s)},{ts_ass(e)},T,,0,0,0,,{t}\n")
    with open(srt_path, "w", encoding="utf-8") as f:
        for i, (s, e, t) in enumerate(events, 1):
            f.write(f"{i}\n{ts_srt(s)} --> {ts_srt(e)}\n{t}\n\n")

# ---------- メイン ----------
def run(cmd, **kw):
    print("$", " ".join(map(str, cmd))[:160], flush=True)
    subprocess.run(cmd, check=True, **kw)

def probe_duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                         capture_output=True, text=True, check=True).stdout
    return float(out.strip())

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video"); ap.add_argument("script"); ap.add_argument("out")
    ap.add_argument("--model", default="small", help="tiny/base/small/medium（大きいほど正確で遅い）")
    ap.add_argument("--transcript", help="既存の文字起こしJSONを使う（テスト・再編集用）")
    ap.add_argument("--preview", action="store_true", help="720pで速く書き出す（確認用）")
    ap.add_argument("--no-subs", action="store_true", help="テロップを焼き込まない（.srtは出す）")
    a = ap.parse_args()
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)

    md = Path(a.script).read_text(encoding="utf-8")
    boards, sents, chapters, cues = parse_script(md)
    print(f"台本: {len(sents)}文 / 図 {len(boards)}枚 / キュー {len(cues)}個 / チャプター {len(chapters)}")
    dur = probe_duration(a.video)

    # 1. 文字起こし
    tj = out / "transcript.json"
    if a.transcript:
        words = json.loads(Path(a.transcript).read_text(encoding="utf-8"))
    elif tj.exists():
        words = json.loads(tj.read_text(encoding="utf-8")); print("文字起こし: 前回の結果を再利用")
    else:
        wav = out / "audio.wav"
        run(["ffmpeg", "-y", "-v", "error", "-i", a.video, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
        print("文字起こし中…")
        words = transcribe(str(wav), a.model, "".join(sents[:6]))
        wav.unlink()
    tj.write_text(json.dumps(words, ensure_ascii=False, indent=0), encoding="utf-8")

    # 2. 照合
    T, ts, te = char_stream(words)
    units = make_units(sents)
    al = align(units, T, ts, te)
    times, regions = build_regions(units, al, dur)
    fmap = mapper(regions)
    total = sum(e - s for s, e in regions)

    # 文ごとの出力上の時刻
    sent_t = {}
    for (idx, _), (s, e) in zip(units, times):
        for i in idx:
            sent_t[i] = (fmap(s), fmap(e))

    # 3. テロップ
    events = []
    for (idx, _), (s, e) in zip(units, times):
        text = "".join(sents[i] for i in idx)
        cs = chunks(text)
        os_, oe = fmap(s), fmap(e)
        n = sum(len(c) for c in cs) or 1
        t = os_
        for c in cs:
            d = (oe - os_) * len(c) / n
            events.append((t, t + d, c.rstrip("。")))
            t += d
    write_subs(events, out / "subs.ass", out / "captions.srt")

    # 4. 図（透過PNG）
    overlays = []
    if boards and cues:
        first = next(iter(boards))
        rendered = {}
        for bid, b in boards.items():
            d = out / "overlays" / bid
            cfgp = out / f"board_{bid}.json"
            cfgp.write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
            run(["node", str(HERE / "render_overlays.cjs"), str(cfgp), str(d)])
            rendered[bid] = d
        active = None
        def t_of(si):
            return sent_t.get(si, (total, total))[0] if si < len(sents) else total
        for si, label in cues:
            t0 = max(0, t_of(si) - 0.1)
            if active:
                overlays.append((active, active_t, t0))
                active = None
            if label in ("消す", "off"):
                continue
            bid, step = (label.split(":", 1) if ":" in label else (first, label))
            png = rendered[bid] / f"step{int(step)}.png"
            if png.exists():
                active, active_t = png, t0
        if active:
            overlays.append((active, active_t, total))

    # 5. 書き出し
    W, H = (1280, 720) if a.preview else (1920, 1080)
    sel = "+".join(f"between(t,{s:.3f},{e:.3f})" for s, e in regions)
    g = [f"[0:v]fps=30,select='{sel}',setpts=N/30/TB,scale={W}:{H}:force_original_aspect_ratio=decrease,"
         f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1[v0]",
         f"[0:a]aselect='{sel}',asetpts=N/SR/TB,loudnorm=I=-14:TP=-1.5:LRA=11[aout]"]
    last = "v0"
    for k, (png, s, e) in enumerate(overlays, 1):
        g.append(f"[{k}:v]scale={W}:{H},format=rgba[o{k}]")
        g.append(f"[{last}][o{k}]overlay=0:0:enable='between(t,{s:.3f},{e:.3f})'[v{k}]")
        last = f"v{k}"
    if not a.no_subs:
        ass = str((out / "subs.ass").resolve()).replace(":", r"\:")
        g.append(f"[{last}]subtitles='{ass}':original_size=1920x1080[vout]")
    else:
        g.append(f"[{last}]null[vout]")
    fg = out / "filter.txt"; fg.write_text(";\n".join(g), encoding="utf-8")
    inputs = ["-i", a.video]
    for png, _, _ in overlays:
        inputs += ["-loop", "1", "-t", f"{total + 1:.2f}", "-i", str(png)]
    final = out / ("preview.mp4" if a.preview else "final.mp4")
    run(["ffmpeg", "-y", "-v", "error", "-stats", *inputs, "-filter_complex_script", str(fg),
         "-map", "[vout]", "-map", "[aout]", "-t", f"{total:.3f}",
         "-c:v", "libx264", "-preset", "veryfast" if a.preview else "medium", "-crf", "23" if a.preview else "19",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", str(final)])

    # 6. チャプター・レポート
    lines = []
    for si, title in chapters:
        t = 0 if not lines else t_ch(sent_t, si, total)
        lines.append(f"{int(t // 60)}:{int(t % 60):02d} {title}")
    (out / "chapters.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    miss = [(idx, "".join(sents[i] for i in idx)) for (idx, _), x in zip(units, al) if x is None]
    weak = [("".join(sents[i] for i in idx), x["ratio"]) for (idx, _), x in zip(units, al) if x and x["ratio"] < 0.7]
    retakes = sum(x["retakes"] for x in al if x)
    rep = [f"# 編集レポート", "", f"- 元の長さ: {dur/60:.1f}分 → 完成: {total/60:.1f}分（{(1-total/dur)*100:.0f}%カット）",
           f"- 台本の文: {len(sents)}（照合できた単位 {len(units)-len(miss)}/{len(units)}）",
           f"- 言い直しとして捨てたテイク: {retakes}", f"- 図の表示: {len(overlays)}回", "",
           "## 要確認：照合できなかった文（前後をそのまま残しています）"]
    rep += [f"- {t}" for _, t in miss] or ["- なし"]
    rep += ["", "## 要確認：一致度が低い文（言い回しを変えた可能性）"]
    rep += [f"- ({r}) {t}" for t, r in weak] or ["- なし"]
    rep += ["", "## チャプター（概要欄に貼る）", "```", *lines, "```"]
    (out / "report.md").write_text("\n".join(rep) + "\n", encoding="utf-8")
    print("\n".join(rep[:6]))
    print(f"完成: {final}")

def t_ch(sent_t, si, total):
    return sent_t.get(si, (total, total))[0]

if __name__ == "__main__":
    main()
