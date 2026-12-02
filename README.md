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
python pipeline.py 素材.mp4 --highlight "キーワード1,キーワード2" --pad 3
python pipeline.py 楽曲.mp3 --mode music --skip-transcribe
```

## 動作環境
- Python 3.12 で動作確認
- FFmpeg が必要（PATHの通った場所に配置）
- 文字起こしは faster-whisper で動作確認済み。WhisperX（単語アライメント＋話者分離）は任意で、導入時は自動で優先されます

## 制限（正直な記載）
- 固有名詞は誤認識することがあります。辞書補正（PROPER_NOUN_DICT）で既知パターンは置換できますが、未知の人名・用語は直りません
- 話者分離は未導入です（Hugging Faceトークンとpyannoteの利用許諾が別途必要）
- 公式字幕が存在する素材では、公式字幕を正とする運用を推奨します

## ライセンス
未定
