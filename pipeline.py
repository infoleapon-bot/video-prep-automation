#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
動画制作 下ごしらえ自動化パイプライン
FFmpeg（抽出・解析・カット） × WhisperX系（単語時刻つき文字起こし）
× librosa（ビート・音響解析）を1本に繋ぐ。

入力は動画/音声ファイル1つ。出力は DaVinci Resolve にそのまま渡せる一式:
  subtitles.srt        字幕 (既定: 1行18文字 × 最大2行、文節の切れ目で改行)
  transcript.json      単語ごとの時刻 + セグメント (話者分離時は speaker 付き)
  transcript.txt       読みやすい文字起こし (時刻 + 話者)
  markers.csv/.edl     ビート位置・無音区間・盛り上がりを DaVinci マーカーに
  audio_analysis.json  BPM / ビート / 無音 / 音量 (LUFS) の解析結果まとめ
  highlights.json      キーワード一致区間の一覧 (--highlight 指定時)
  clips/clip_*.mp4     キーワード区間のラフカット (--highlight 指定時)
  report.md            その回の要約レポート

使い方:
  python pipeline.py 素材.mp4
  python pipeline.py 配信アーカイブ.mp4 --highlight "やばい,すごい" --pad 3
  python pipeline.py 楽曲.mp3 --mode music
  python pipeline.py 対談.mp4 --engine whisperx --diarize   # 要 HF トークン

エンジンについて:
  --engine auto (既定) は whisperx が入っていれば whisperx、
  無ければ faster-whisper (単語時刻つき) に自動で落ちる。
  WhisperX の話者分離 (--diarize) は HuggingFace トークン (環境変数 HF_TOKEN)
  と pyannote の利用許諾が別途必要。
"""
import argparse
import json
import math
import os
import re
import subprocess
import sys

# ---------------------------------------------------------------- proper nouns
# 固有名詞の辞書補正: 文字起こしが取り違えやすい人名・専門用語を、
# 文字起こし直後に置換する。辞書はコードに埋め込まず外部 JSON で持つ。
#   使い方: --dict 辞書.json で指定する。指定がなければ、このスクリプトと
#   同じフォルダの proper_nouns.json (既定は空) を読む。
#   形式: {"誤認識": "正しい表記", ...} の単純な対応表。
#   自分の分野の素材で実際に起きた誤認識を実測して足していく運用が前提。
#   サンプル: examples/proper_nouns.vtuber.json (VTuber切り抜き向け雛形)
PROPER_NOUN_DICT = {}

def load_proper_nouns(path=None):
    """辞書 JSON を読み込む。無ければ空辞書 (補正なし) を返す。"""
    candidates = []
    if path:
        candidates.append(path)
    else:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "proper_nouns.json"))
    for cand in candidates:
        if cand and os.path.exists(cand):
            with open(cand, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                print(f"    固有名詞辞書: {cand} ({len(data)} 件)")
                return {str(k): str(v) for k, v in data.items()}
    return {}

def apply_proper_noun_dict(text):
    """辞書の誤り→正を長い順に置換する。"""
    for wrong, right in sorted(PROPER_NOUN_DICT.items(), key=lambda kv: -len(kv[0])):
        text = text.replace(wrong, right)
    return text

# ---------------------------------------------------------------- utilities

def run(cmd, **kw):
    print("  $", " ".join(str(c) for c in cmd[:6]), "..." if len(cmd) > 6 else "")
    return subprocess.run(cmd, capture_output=True, text=True, **kw)

def tc(seconds, fps=30):
    """秒 → HH:MM:SS:FF (DaVinci マーカー用)"""
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600); m = int((seconds % 3600) // 60)
    s = int(seconds % 60); f = int(round((seconds - int(seconds)) * fps))
    if f >= fps: f = fps - 1
    return f"{h:02d}:{m:02d}:{s:02d}:{f:02d}"

def srt_time(seconds):
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600); m = int((seconds % 3600) // 60)
    s = int(seconds % 60); ms = int(round((seconds - int(seconds)) * 1000))
    if ms >= 1000: ms = 999
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

def dump(obj, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)

# ---------------------------------------------------------------- stage 1: ffmpeg

def stage_ffmpeg(src, outdir):
    print("[1/4] FFmpeg: プローブ / 音声抽出 / 無音・音量解析")
    probe = run(["ffprobe", "-v", "quiet", "-print_format", "json",
                 "-show_format", "-show_streams", src])
    info = json.loads(probe.stdout or "{}")
    dump(info, os.path.join(outdir, "probe.json"))
    duration = float(info.get("format", {}).get("duration", 0) or 0)

    wav = os.path.join(outdir, "audio_16k.wav")
    run(["ffmpeg", "-y", "-v", "error", "-i", src,
         "-vn", "-ac", "1", "-ar", "16000", wav])

    # 無音区間 (silencedetect: -45dB / 0.6秒以上)
    sil = run(["ffmpeg", "-i", src, "-af",
               "silencedetect=noise=-45dB:d=0.6", "-f", "null", "-"])
    silences, cur = [], None
    for line in (sil.stderr or "").splitlines():
        m1 = re.search(r"silence_start: ([\d.]+)", line)
        m2 = re.search(r"silence_end: ([\d.]+)", line)
        if m1: cur = float(m1.group(1))
        if m2 and cur is not None:
            silences.append({"start": round(cur, 3), "end": round(float(m2.group(1)), 3),
                             "duration": round(float(m2.group(1)) - cur, 3)})
            cur = None
    dump(silences, os.path.join(outdir, "silences.json"))

    # 音量 (loudnorm 計測モード: 統合ラウドネス等)
    ln = run(["ffmpeg", "-i", src, "-af", "loudnorm=print_format=json",
              "-f", "null", "-"])
    loudness = {}
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", ln.stderr or "", re.S)
    if m:
        try: loudness = json.loads(m.group(0))
        except Exception: loudness = {}
    return {"duration": duration, "wav": wav, "silences": silences,
            "loudness": loudness}

# ---------------------------------------------------------------- stage 2: transcribe

def transcribe_whisperx(wav, model, diarize):
    import whisperx
    device = "cpu"
    m = whisperx.load_model(model, device, compute_type="int8", language="ja")
    audio = whisperx.load_audio(wav)
    result = m.transcribe(audio, batch_size=8, language="ja")
    align_model, meta = whisperx.load_align_model(language_code="ja", device=device)
    result = whisperx.align(result["segments"], align_model, meta, audio, device,
                            return_char_alignments=False)
    if diarize:
        from whisperx.diarize import DiarizationPipeline, assign_word_speakers
        pipe = DiarizationPipeline(use_auth_token=os.environ.get("HF_TOKEN"), device=device)
        result = assign_word_speakers(pipe(wav), result)
    segs = []
    for s in result.get("segments", []):
        words = [{"word": w.get("word", ""), "start": w.get("start"),
                  "end": w.get("end")} for w in s.get("words", [])
                 if w.get("start") is not None]
        segs.append({"start": s.get("start"), "end": s.get("end"),
                     "text": (s.get("text") or "").strip(),
                     "speaker": s.get("speaker"), "words": words})
    return segs, "whisperx"

def transcribe_faster_whisper(wav, model):
    from faster_whisper import WhisperModel
    m = WhisperModel(model, device="cpu", compute_type="int8")
    try:
        segments, _info = m.transcribe(wav, language="ja", word_timestamps=True,
                                       vad_filter=True)
    except TypeError:
        # PyAV のバージョン不整合でファイル読み込みが壊れる環境向け:
        # 音声を配列で直接渡すと PyAV を経由しない
        import librosa
        audio, _sr = librosa.load(wav, sr=16000, mono=True)
        segments, _info = m.transcribe(audio, language="ja", word_timestamps=True,
                                       vad_filter=True)
    segs = []
    for s in segments:
        words = [{"word": w.word, "start": round(w.start, 3), "end": round(w.end, 3)}
                 for w in (s.words or [])]
        segs.append({"start": round(s.start, 3), "end": round(s.end, 3),
                     "text": s.text.strip(), "speaker": None, "words": words})
    return segs, "faster-whisper"

def stage_transcribe(wav, outdir, engine, model, diarize):
    print("[2/4] 文字起こし (単語時刻つき)")
    segs, used = [], None
    order = ["whisperx", "faster-whisper"] if engine == "auto" else [engine]
    for eng in order:
        try:
            if eng == "whisperx":
                segs, used = transcribe_whisperx(wav, model, diarize)
            elif eng == "faster-whisper":
                segs, used = transcribe_faster_whisper(wav, model)
            break
        except ImportError:
            print(f"    {eng} は未インストールのためスキップ")
            continue
    if used is None:
        print("    文字起こしエンジンが無いためスキップ (transcript は空)")
        segs = []
    # 固有名詞の辞書補正 (セグメント文面に適用。SRT・ハイライトにも効く)
    for s in segs:
        s["text"] = apply_proper_noun_dict(s.get("text") or "")
    dump({"engine": used, "segments": segs}, os.path.join(outdir, "transcript.json"))
    with open(os.path.join(outdir, "transcript.txt"), "w", encoding="utf-8") as f:
        for s in segs:
            spk = f"[{s['speaker']}] " if s.get("speaker") else ""
            f.write(f"[{srt_time(s['start'])[:8]}] {spk}{s['text']}\n")
    print(f"    engine={used} segments={len(segs)}")
    return segs, used

# ---------------------------------------------------------------- SRT (18文字×2行)

def bunsetsu_chunks(text):
    """文節っぽい塊に割る。janome があれば形態素ベース、無ければ規則ベース。"""
    try:
        from janome.tokenizer import Tokenizer
        tk = Tokenizer()
        chunks, cur = [], ""
        for tok in tk.tokenize(text):
            cur += tok.surface
            pos = tok.part_of_speech.split(",")[0]
            if pos in ("助詞", "助動詞", "記号") or tok.surface in "、。！？":
                chunks.append(cur); cur = ""
        if cur: chunks.append(cur)
        return [c for c in chunks if c]
    except Exception:
        return [p for p in re.split(r"(?<=[、。！？])", text) if p]

def split_for_srt(text, max_chars=18, max_lines=2):
    """テキストを (1行max_chars × max_lines) 以内のキュー文字列リストに割る。
    返す各要素は改行入りの表示文字列。"""
    limit = max_chars * max_lines
    chunks = bunsetsu_chunks(text)
    cues, cur = [], ""
    for ch in chunks:
        if len(cur) + len(ch) <= limit:
            cur += ch
        else:
            if cur: cues.append(cur)
            while len(ch) > limit:  # 塊自体が長い場合は強制分割
                cues.append(ch[:limit]); ch = ch[limit:]
            cur = ch
    if cur: cues.append(cur)
    # 各キューを最大2行に整形 (行は文節境界で折る)
    out = []
    for cue in cues:
        if len(cue) <= max_chars:
            out.append(cue); continue
        parts = bunsetsu_chunks(cue)
        line1, rest = "", ""
        for p in parts:
            if len(line1) + len(p) <= max_chars and not rest:
                line1 += p
            else:
                rest += p
        if not line1 or len(rest) > max_chars:  # 折れない場合は単純に半分
            mid = len(cue) // 2
            line1, rest = cue[:mid], cue[mid:]
        out.append(line1 + "\n" + rest)
    return out

def stage_srt(segs, outdir, max_chars=18, max_lines=2):
    print(f"[3/4] 字幕SRT生成 ({max_chars}文字×{max_lines}行 / 単語時刻で同期)")
    cues = []  # (start, end, text)
    for s in segs:
        words = [w for w in s.get("words", []) if w.get("start") is not None]
        if words:
            # 単語を文節塊にまとめ直し、塊単位でキュー化すると時刻が正確になる
            limit = max_chars * max_lines
            cur_words, cur_text = [], ""
            def flush():
                if cur_words:
                    cues.append((cur_words[0]["start"], cur_words[-1]["end"],
                                 "".join(w["word"] for w in cur_words).strip()))
            for w in words:
                if cur_text and len(cur_text) + len(w["word"]) > limit:
                    flush(); cur_words, cur_text = [], ""
                cur_words.append(w); cur_text += w["word"]
                if w["word"].rstrip().endswith(("。", "！", "？")) and len(cur_text) >= 12:
                    flush(); cur_words, cur_text = [], ""
            flush()
        else:
            parts = split_for_srt(s["text"], max_chars, max_lines)
            if not parts: continue
            total = max(1, sum(len(p.replace("\n", "")) for p in parts))
            t = s["start"]
            for p in parts:
                dur = (s["end"] - s["start"]) * (len(p.replace("\n", "")) / total)
                cues.append((t, t + dur, p.replace("\n", "")))
                t += dur
    # 36文字を超えたキューは捨てずに時刻を比例配分して分割する
    expanded = []
    for st, en, text in cues:
        text = apply_proper_noun_dict(text)  # 単語ベースで作ったキュー文面にも辞書を適用
        parts = split_for_srt(text, max_chars, max_lines)
        if len(parts) <= 1:
            expanded.append((st, en, parts[0] if parts else text)); continue
        total = max(1, sum(len(p.replace("\n", "")) for p in parts))
        t = st
        for p in parts:
            d = (en - st) * (len(p.replace("\n", "")) / total)
            expanded.append((t, t + d, p)); t += d
    lines = []
    for i, (st, en, body) in enumerate(expanded, 1):
        lines.append(f"{i}\n{srt_time(st)} --> {srt_time(max(en, st + 0.4))}\n{body}\n")
    path = os.path.join(outdir, "subtitles.srt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"    cues={len(cues)}")
    return cues

# ---------------------------------------------------------------- stage 4: librosa

def stage_librosa(wav, outdir, silences, mode):
    print("[4/4] librosa: ビート / 立ち上がり / エネルギー解析")
    result = {"available": False}
    markers = []  # (time, type, label, color)
    try:
        import librosa
        import numpy as np
        y, sr = librosa.load(wav, sr=22050, mono=True)
        tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
        beat_times = librosa.frames_to_time(beat_frames, sr=sr)
        bpm = float(np.atleast_1d(tempo)[0]) if len(np.atleast_1d(tempo)) else 0.0
        onset = librosa.onset.onset_detect(y=y, sr=sr, units="time")
        rms = librosa.feature.rms(y=y)[0]
        frame_t = librosa.frames_to_time(range(len(rms)), sr=sr)
        # 1秒ごとの平均エネルギー → 上位区間を「盛り上がり」として拾う
        energy_1s = []
        dur = len(y) / sr
        for sec in range(int(dur)):
            idx = (frame_t >= sec) & (frame_t < sec + 1)
            if idx.any(): energy_1s.append((sec, float(rms[idx].mean())))
        peaks = []
        if energy_1s:
            vals = sorted(v for _, v in energy_1s)
            thresh = vals[int(len(vals) * 0.85)] if len(vals) >= 5 else vals[-1]
            peaks = [sec for sec, v in energy_1s if v >= thresh]
        result = {"available": True, "bpm": round(bpm, 1),
                  "beat_count": int(len(beat_times)),
                  "beat_times": [round(float(t), 3) for t in beat_times],
                  "onset_count": int(len(onset)),
                  "onset_times": [round(float(t), 3) for t in onset],
                  "energy_peak_seconds": peaks}
        if mode == "music":
            for t in beat_times:
                markers.append((float(t), "beat", f"beat {bpm:.0f}bpm", "Blue"))
        for sec in peaks:
            markers.append((float(sec), "energy_peak", "盛り上がり候補", "Red"))
    except ImportError:
        print("    librosa 未インストールのためスキップ")
    for s in silences:
        if s["duration"] >= 1.0:
            markers.append((s["start"], "silence",
                            f"無音 {s['duration']:.1f}s", "Yellow"))
    markers.sort(key=lambda x: x[0])
    dump(result, os.path.join(outdir, "audio_analysis.json"))
    with open(os.path.join(outdir, "markers.csv"), "w", encoding="utf-8") as f:
        f.write("time_seconds,timecode,type,label,color\n")
        for t, typ, label, color in markers:
            f.write(f"{t:.3f},{tc(t)},{typ},{label},{color}\n")
    with open(os.path.join(outdir, "markers.edl"), "w", encoding="utf-8") as f:
        f.write("TITLE: pipeline markers\nFCM: NON-DROP FRAME\n\n")
        for i, (t, typ, label, color) in enumerate(markers, 1):
            f.write(f"{i:03d}  AX       V     C        {tc(t)} {tc(t + 0.04)} "
                    f"{tc(t)} {tc(t + 0.04)}\n |M:{label} |C:ResolveColor{color}\n\n")
    if result.get("available"):
        print(f"    BPM={result['bpm']} beats={result['beat_count']} "
              f"onsets={result['onset_count']} peaks={len(result['energy_peak_seconds'])}")
    return result, markers

# ---------------------------------------------------------------- highlights & rough cut

def to_reading(text):
    """janome の読み (ひらがな化) を返す。表記ゆれ対策の照合用。
    例: 「意味が分かりません」と「意味がわかりません」を同一視できる。"""
    try:
        from janome.tokenizer import Tokenizer
        tk = Tokenizer()
        out = ""
        for tok in tk.tokenize(text):
            r = tok.reading if tok.reading and tok.reading != "*" else tok.surface
            out += "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in r)
        return out
    except Exception:
        return text

def stage_highlights(src, segs, outdir, keywords, pad):
    hits = []
    kw_readings = {kw: to_reading(kw) for kw in keywords}
    for s in segs:
        reading = to_reading(s["text"])
        for kw in keywords:
            if kw and (kw in s["text"] or kw_readings[kw] in reading):
                hits.append({"keyword": kw, "start": max(0.0, s["start"] - pad),
                             "end": s["end"] + pad, "text": s["text"]})
    hits.sort(key=lambda h: h["start"])
    merged = []
    for h in hits:
        if merged and h["start"] <= merged[-1]["end"]:
            merged[-1]["end"] = max(merged[-1]["end"], h["end"])
            kws = merged[-1]["keyword"].split("/")
            if h["keyword"] not in kws:
                merged[-1]["keyword"] += "/" + h["keyword"]
        else:
            merged.append(dict(h))
    dump(merged, os.path.join(outdir, "highlights.json"))
    if merged:
        cdir = os.path.join(outdir, "clips"); os.makedirs(cdir, exist_ok=True)
        for i, h in enumerate(merged, 1):
            out = os.path.join(cdir, f"clip_{i:03d}.mp4")
            run(["ffmpeg", "-y", "-v", "error", "-ss", f"{h['start']:.3f}",
                 "-i", src, "-t", f"{h['end'] - h['start']:.3f}",
                 "-c:v", "libx264", "-crf", "18", "-c:a", "aac", out])
            h["clip"] = os.path.basename(out)
        dump(merged, os.path.join(outdir, "highlights.json"))
    print(f"    highlights={len(merged)}")
    return merged

# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="動画 下ごしらえ自動化パイプライン")
    ap.add_argument("input")
    ap.add_argument("--out", default=None, help="出力先 (既定: output/<ファイル名>)")
    ap.add_argument("--mode", choices=["talk", "music"], default="talk",
                    help="talk=字幕中心 / music=ビートマーカーも全出力")
    ap.add_argument("--engine", choices=["auto", "whisperx", "faster-whisper"],
                    default="auto")
    ap.add_argument("--model", default="small", help="Whisperモデル (既定 small)")
    ap.add_argument("--diarize", action="store_true", help="話者分離 (whisperx + HF_TOKEN)")
    ap.add_argument("--highlight", default="", help="キーワード (カンマ区切り) で区間抽出+ラフカット")
    ap.add_argument("--pad", type=float, default=3.0, help="ハイライト前後の余白秒")
    ap.add_argument("--dict", default=None, dest="dict_path",
                    help="固有名詞辞書 JSON のパス (既定: 同フォルダの proper_nouns.json)")
    ap.add_argument("--chars", type=int, default=18, help="字幕1行の最大文字数 (既定 18)")
    ap.add_argument("--lines", type=int, default=2, help="字幕の最大行数 (既定 2)")
    ap.add_argument("--skip-transcribe", action="store_true")
    args = ap.parse_args()

    global PROPER_NOUN_DICT
    PROPER_NOUN_DICT = load_proper_nouns(args.dict_path)

    src = os.path.abspath(args.input)
    if not os.path.exists(src):
        sys.exit(f"入力が見つかりません: {src}")
    stem = os.path.splitext(os.path.basename(src))[0]
    outdir = args.out or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "output", stem)
    os.makedirs(outdir, exist_ok=True)
    print(f"入力: {src}\n出力: {outdir}")

    ff = stage_ffmpeg(src, outdir)
    segs, engine = ([], None) if args.skip_transcribe else stage_transcribe(
        ff["wav"], outdir, args.engine, args.model, args.diarize)
    if segs:
        stage_srt(segs, outdir, max_chars=args.chars, max_lines=args.lines)
    analysis, _markers = stage_librosa(ff["wav"], outdir, ff["silences"], args.mode)
    keywords = [k.strip() for k in args.highlight.split(",") if k.strip()]
    hits = stage_highlights(src, segs, outdir, keywords, args.pad) if keywords else []

    loud = ff["loudness"]
    with open(os.path.join(outdir, "report.md"), "w", encoding="utf-8") as f:
        f.write(f"# 解析レポート: {stem}\n\n")
        f.write(f"- 尺: {ff['duration']:.1f} 秒\n")
        f.write(f"- 文字起こし: {engine or 'なし'} / セグメント {len(segs)}\n")
        if loud:
            f.write(f"- 統合ラウドネス: {loud.get('input_i', '?')} LUFS / "
                    f"True Peak {loud.get('input_tp', '?')} dB\n")
        f.write(f"- 無音区間 (0.6秒以上): {len(ff['silences'])} か所 / "
                f"合計 {sum(s['duration'] for s in ff['silences']):.1f} 秒\n")
        if analysis.get("available"):
            f.write(f"- BPM: {analysis['bpm']} / ビート {analysis['beat_count']} / "
                    f"立ち上がり {analysis['onset_count']}\n")
            f.write(f"- 盛り上がり候補: {analysis['energy_peak_seconds']} 秒地点\n")
        if hits:
            f.write("\n## ハイライト区間\n\n")
            for h in hits:
                f.write(f"- [{tc(h['start'])} - {tc(h['end'])}] "
                        f"「{h['keyword']}」 {h['text'][:60]}\n")
        f.write("\n## DaVinci への渡し方\n\n"
                "1. 素材と subtitles.srt をメディアプールへ (SRTは字幕トラックとして読み込み)\n"
                "2. markers.edl をタイムラインへ読み込むとビート/無音/盛り上がりがマーカーになる\n"
                "3. clips/ のラフカットは当たり素材として先行確認用\n")
    print(f"\n完了 → {outdir}")

if __name__ == "__main__":
    main()
