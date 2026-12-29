# Processing engine

All processing uses **FFmpeg/FFprobe** (tested with FFmpeg 9.0.2 locally; Debian bookworm's FFmpeg 5.1 in the Docker image supports every filter used). Each tool is a function in `mtrends/media/operations.py` that validates parameters and builds an argv.

## Pipeline per job
1. **Input**: upload (validated, see SECURITY.md) or a signed output of an earlier job.
2. **Inspect**: `ffprobe -show_streams -show_format` → duration, streams, codecs, size. Rejects non-media and over-duration input.
3. **Run**: `ffmpeg -progress pipe:1 -nostats ...`. Progress = `out_time / expected duration`, reported as the job's `progress`. Timeout and cancellation kill the process (and its children).
4. **Verify**: the output is ffprobed; the result (`media`) is attached to the output so the UI can show real size/duration/resolution.
5. **Store**: output moved into storage; work directory deleted.

## Recipes

| Tool | What it does |
|---|---|
| convert | Video → H.264/AAC MP4, VP9/Opus WebM, MOV, MKV. Audio → MP3 (libmp3lame), WAV (PCM), AAC/M4A, FLAC, OGG (Vorbis), Opus. |
| compress | `quality` → CRF 23/28/32 with `veryfast`; or `target_mb` → two-pass-free bitrate calculation (`(target bits − audio bits) / duration`) with `-maxrate/-bufsize`, refusing impossible targets. Optional `max_height` downscale. `+faststart` for web playback. |
| trim | Accurate (re-encoded) trim between `start` and `end`; end clamped to duration. |
| crop / resize / rotate | `crop=`, `scale=` (even dimensions, aspect kept when one side given), `transpose`. |
| merge | Normalises each input to the same resolution/fps/sample rate, then `concat` filter. Audio-only merge supported. |
| audio-extract | Drops video, encodes to chosen format. |
| normalize | EBU R128 `loudnorm` to `target_lufs` (default −14, common streaming target). |
| thumbnail / frames | Seek + single frame; frames at an interval into a ZIP (capped). |
| gif | Two-step palette (`palettegen`/`paletteuse`) for good colours at small size. |
| split | Each clip encoded separately with exact `-ss/-t` windows. (The segment muxer was rejected: it can only cut at keyframes and produced a 38 s "30 s" clip in testing.) |
| whatsapp | MP4 under 16 MB (bitrate fitted to duration, ≤720p), 30 s Status clips (ZIP), MP3. |
| image | JPG/PNG/WebP conversion and resize via FFmpeg's image codecs. |
| inspect | Synchronous ffprobe summary. |

## Limits (configurable)
Upload size, download size, duration, merge inputs, GIF length/fps/width, frame count and clip count are all bounded; see ENVIRONMENT.md and `operations.py`.

## Performance notes
- `FFMPEG_THREADS` × `MAX_CONCURRENT_JOBS` should not exceed CPU cores.
- `veryfast` x264 preset trades a little size for speed; change it in `operations.py` if CPU is plentiful.
- Hardware encoders (NVENC/VAAPI/QSV) are not used: they need special hosts and the image stays portable.
