import glob
import json
import os
import re
import subprocess
import time
from urllib.parse import parse_qs, urlparse

from google import genai
from google.genai import types
from youtube_transcript_api import YouTubeTranscriptApi

# Inputs from GitHub Actions
YOUTUBE_URL = os.environ["YOUTUBE_URL"].strip()
CUSTOM_TRANSCRIPT = os.environ.get("CUSTOM_TRANSCRIPT", "").strip()
NUM_CLIPS = int(os.environ.get("NUM_CLIPS", "3"))

GEMINI_MODEL = "gemini-3.5-flash-lite"


def get_video_id(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("youtu.be", "www.youtu.be"):
        return parsed.path.lstrip("/").split("/")[0]
    if "/shorts/" in parsed.path:
        return parsed.path.split("/shorts/")[1].split("/")[0]
    qs = parse_qs(parsed.query)
    if "v" in qs and qs["v"]:
        return qs["v"][0]
    raise ValueError(f"Could not extract video ID from URL: {url}")


def format_ass_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    cs = int(round((seconds - int(seconds)) * 100))
    if cs == 100:
        cs = 0
        s += 1
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def parse_vtt(vtt_path: str) -> list[dict]:
    with open(vtt_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()

    time_re = re.compile(
        r"(?:(\d+):)?(\d+):(\d+(?:[.,]\d+)?)\s*-->\s*(?:(\d+):)?(\d+):(\d+(?:[.,]\d+)?)"
    )
    entries = []
    for block in re.split(r"\n\s*\n", content):
        match = time_re.search(block)
        if not match:
            continue
        sh, sm, ss, eh, em, es = match.groups()
        start = (int(sh or 0) * 3600) + (int(sm) * 60) + float(ss.replace(",", "."))
        end = (int(eh or 0) * 3600) + (int(em) * 60) + float(es.replace(",", "."))
        lines = [
            re.sub(r"<[^>]+>", "", line).strip()
            for line in block.splitlines()
            if "-->" not in line and not line.strip().isdigit()
        ]
        text = re.sub(r"\s+", " ", " ".join(line for line in lines if line)).strip()
        if text:
            entries.append({
                "text": text,
                "start": start,
                "duration": max(0.5, end - start),
            })
    return entries


def fetch_transcript(video_id: str) -> list[dict]:
    if CUSTOM_TRANSCRIPT:
        lines = [line.strip() for line in CUSTOM_TRANSCRIPT.splitlines() if line.strip()]
        return [
            {"text": line, "start": i * 4.0, "duration": 4.0}
            for i, line in enumerate(lines)
        ]

    try:
        fetched = YouTubeTranscriptApi().fetch(video_id)
        items = [
            {
                "text": snippet.text,
                "start": float(snippet.start),
                "duration": float(snippet.duration),
            }
            for snippet in fetched
        ]
        if items:
            return items
    except Exception as exc:
        print(f"youtube-transcript-api failed ({exc}); trying yt-dlp subtitles...")

    subprocess.run(
        [
            "yt-dlp",
            "--write-auto-sub",
            "--write-sub",
            "--sub-lang",
            "en",
            "--skip-download",
            "-o",
            "subs",
            YOUTUBE_URL,
        ],
        check=False,
    )

    for path in sorted(glob.glob("subs*.vtt")):
        parsed = parse_vtt(path)
        if parsed:
            return parsed

    raise RuntimeError(
        "Could not fetch transcript. Paste it into CUSTOM_TRANSCRIPT and re-run."
    )


def find_viral_clips(transcript_data: list[dict]) -> list[dict]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

    client = genai.Client(api_key=api_key)
    transcript_lines = [
        f"[{item['start']:.1f}s] {item['text']}" for item in transcript_data
    ]
    full_text = "\n".join(transcript_lines)[:40000]

    prompt = f"""You are a viral YouTube Shorts editor. Pick the top {NUM_CLIPS} highest-retention segments from this transcript.

Rules:
- Each clip must be between 25 and 58 seconds long.
- Start immediately on a curiosity hook, bold claim, or emotional spike.
- Return ONLY a valid JSON array of objects with keys:
  - "title": short catchy title
  - "start": float start time in seconds
  - "end": float end time in seconds
  - "hook_text": 3-5 word uppercase hook banner

Transcript:
{full_text}
"""

    last_err = None
    for attempt in range(1, 5):
        try:
            response = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json"
                ),
            )
            data = json.loads(response.text)
            if isinstance(data, list) and data:
                return data
            raise ValueError("Gemini returned an empty or non-list clip plan.")
        except Exception as exc:
            last_err = exc
            msg = str(exc)
            if ("503" in msg or "UNAVAILABLE" in msg or "429" in msg) and attempt < 4:
                delay = 2**attempt
                print(f"Gemini busy (attempt {attempt}/4); retrying in {delay}s...")
                time.sleep(delay)
                continue
            raise
    raise last_err


def escape_ass(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("{", "(")
        .replace("}", ")")
        .replace("\n", " ")
        .strip()
    )


def create_ass_subtitle(
    transcript_data: list[dict],
    start: float,
    end: float,
    hook_text: str,
    out_path: str,
) -> None:
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,68,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,2,70,70,420,1
Style: Hook,Arial,64,&H0000FFFF,&H00FFFFFF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,3,6,0,8,60,60,180,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    duration = max(1.0, end - start)
    events = []

    if hook_text:
        hook_end = min(4.0, duration)
        events.append(
            f"Dialogue: 1,0:00:00.00,{format_ass_time(hook_end)},Hook,,0,0,0,,{escape_ass(hook_text.upper())}"
        )

    for item in transcript_data:
        t_start = float(item["start"])
        t_end = t_start + float(item["duration"])
        if t_end > start and t_start < end:
            rel_start = max(0.0, t_start - start)
            rel_end = min(duration, t_end - start)
            clean_text = escape_ass(item["text"].upper())
            if clean_text and rel_end > rel_start:
                events.append(
                    f"Dialogue: 0,{format_ass_time(rel_start)},{format_ass_time(rel_end)},Default,,0,0,0,,{clean_text}"
                )

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(events))


def download_source_video(out_path: str = "source.mp4") -> bool:
    subprocess.run(
        [
            "yt-dlp",
            "-U",
            "-4",
            "--extractor-args",
            "youtube:player_client=android,web",
            "-f",
            "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "--merge-output-format",
            "mp4",
            "-o",
            out_path,
            YOUTUBE_URL,
        ],
        check=False,
    )
    return os.path.exists(out_path) and os.path.getsize(out_path) > 0


def main() -> None:
    os.makedirs("output", exist_ok=True)
    video_id = get_video_id(YOUTUBE_URL)
    print(f"Video ID: {video_id}")

    transcript = fetch_transcript(video_id)
    clips = find_viral_clips(transcript)

    plan_path = os.path.join("output", f"clips_{video_id}.json")
    with open(plan_path, "w", encoding="utf-8") as f:
        json.dump(clips, f, indent=2)
    print(f"Saved clip plan: {plan_path}")

    if not download_source_video("source.mp4"):
        raise RuntimeError(
            f"YouTube blocked video download on the GitHub Actions IP. "
            f"Download the clip plan from artifact ({plan_path}) and render locally/in CapCut."
        )

    for idx, clip in enumerate(clips, 1):
        start = float(clip["start"])
        end = float(clip["end"])
        duration = max(5.0, end - start)
        hook_text = str(clip.get("hook_text", ""))

        ass_file = f"clip_{idx}.ass"
        out_file = os.path.join("output", f"clip_{idx}_{video_id}.mp4")

        create_ass_subtitle(transcript, start, start + duration, hook_text, ass_file)

        vf_filter = f"crop=ih*9/16:ih,scale=1080:1920,ass={ass_file}"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                str(start),
                "-i",
                "source.mp4",
                "-t",
                str(duration),
                "-vf",
                vf_filter,
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "22",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                out_file,
            ],
            check=True,
        )
        print(f"Rendered: {out_file}")


if __name__ == "__main__":
    main()
