# video-prep-automation

動画素材を1つ渡すと、編集ソフトで仕上げる前の「下ごしらえ一式」を自動生成するPythonツールです。
字幕、文字起こし、音響解析マーカー、キーワード区間のラフカットまでを一括で出力します。

## できること
- 音声抽出（16kHz）、無音検出、ラウドネス計測（LUFS）— FFmpeg
- 単語時刻つき文字起こしと字幕SRT生成（1行18文字×最大2行、文節で改行）
- BPM・ビート・盛り上がり候補の解析 — librosa
- キーワード一致区間の特定とラフカットmp4の切り出し
- DaVinci Resolve用マーカー（CSV / EDL）の出力

## 出力
| ファイル | 内容 |
|---|---|
| subtitles.srt | 字幕 |
| transcript.json / .txt | 単語時刻つき文字起こし |
| markers.csv / markers.edl | ビート・無音・盛り上がりの位置 |
| audio_analysis.json | BPM、無音、盛り上がり候補 |
| highlights.json | キーワード一致区間の一覧 |
| clips/*.mp4 | キーワード区間のラフカット |
| report.md | 尺・LUFS・BPM等の要約 |

## 使い方
```bash
pip install -r requirements.txt
python pipeline.py 素材.mp4
python pipeline.py 配信アーカイブ.mp4 --highlight "やばい,すごい" --pad 3
python pipeline.py 楽曲.mp3 --mode music --skip-transcribe
```

### オプション
- `--highlight "語1,語2"`: キーワードに一致した区間を抽出し、ラフカットも作る
- `--dict 辞書.json`: 固有名詞辞書（誤認識の置換表）を指定する。下記参照
- `--chars 18` / `--lines 2`: 字幕の1行の最大文字数と最大行数
- `--mode talk|music`: musicではビートマーカーも全出力する

### 固有名詞辞書
人名や専門用語の誤認識は、外部JSONの対応表で自動修正できます。
VTuber切り抜き向けの雛形を同梱しています（`examples/proper_nouns.vtuber.json`、使い方は `examples/README.md`）。
指定しない場合は同フォルダの `proper_nouns.json`（初期状態は空）が使われます。

## 動作環境
- Python 3.12 で動作確認
- FFmpeg が必要（PATHの通った場所に配置）
- 文字起こしは faster-whisper で動作確認済み。WhisperX（単語アライメント＋話者分離）は任意で、導入時は自動で優先されます

## 制限（正直な記載）
- 固有名詞は誤認識することがあります。辞書（外部JSON）で既知パターンは置換できますが、未知の人名・用語は直りません
- 話者分離は未導入です（Hugging Faceトークンとpyannoteの利用許諾が別途必要）
- 公式字幕が存在する素材では、公式字幕を正とする運用を推奨します

## ライセンス
未定
