import os
import json
import subprocess
from urllib.parse import urlparse, parse_qs
from google import genai
from google.genai import types
from youtube_transcript_api import YouTubeTranscriptApi

# 1. Inputs from GitHub Actions
YOUTUBE_URL = os.environ["YOUTUBE_URL"].strip()
CUSTOM_TRANSCRIPT = os.environ.get("CUSTOM_TRANSCRIPT", "").strip()
NUM_CLIPS = int(os.environ.get("NUM_CLIPS", "3"))

def get_video_id(url: str) -> str:
    parsed = urlparse(url)
    if parsed.hostname in ("youtu.be", "www.youtu.be"):
        return parsed.path.lstrip("/").split("/")[0]
    if "/shorts/" in parsed.path:
        return parsed.path.split("/shorts/")[1].split("/")[0]
    qs = parse_qs(parsed.query)
    if "v" in qs:
        return qs["v"][0]
    raise ValueError(f"Could not extract video ID from URL: {url}")

def format_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    cs = int((seconds - int(seconds)) * 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"

def fetch_transcript(video_id: str):
    if CUSTOM_TRANSCRIPT:
        # Spread pasted lines across 4-second blocks so captions still animate
        lines = [line.strip() for line in CUSTOM_TRANSCRIPT.splitlines() if line.strip()]
        return [
            {"text": line, "start": i * 4.0, "duration": 4.0}
            for i, line in enumerate(lines)
        ]

    # Use current YouTubeTranscriptApi instance method with fallback
    try:
        fetched = YouTubeTranscriptApi().fetch(video_id)
        return [
            {"text": snippet.text, "start": snippet.start, "duration": snippet.duration}
            for snippet in fetched
        ]
    except Exception:
        return YouTubeTranscriptApi.get_transcript(video_id)

def find_viral_clips(transcript_data):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    lines = [f"[{item['start']:.1f}s] {item['text']}" for item in transcript_data]
    full_text = "\n".join(lines)[:40000]

    prompt = f"""
You are an expert viral YouTube Shorts editor. Analyze this podcast transcript and pick the top {NUM_CLIPS} highest-retention segments.

Rules:
- Each clip must be between 25 and 58 seconds long.
- Start immediately on a curiosity-driven hook, bold claim, or emotional spike.
- Return ONLY a valid JSON array of objects with keys:
  - "title": short catchy title
  - "start": float start time in seconds
  - "end": float end time in seconds
  - "hook_text": short 3-5 word on-screen hook banner (UPPERCASE)

Transcript:
{full_text}
"""

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",

        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    return json.loads(response.text)

def escape_ass(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ").strip()

def create_ass_subtitle(transcript_data, start, end, hook_text, out_path):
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
    events = []
    if hook_text:
        hook_end = min(4.0, end - start)
        events.append(
            f"Dialogue: 1,0:00:00.00,{format_time(hook_end)},Hook,,0,0,0,,{escape_ass(hook_text.upper())}"
        )

    for item in transcript_data:
        t_start = float(item["start"])
        t_end = t_start + float(item["duration"])
        if t_end > start and t_start < end:
            rel_start = max(0.0, t_start - start)
            rel_end = min(end - start, t_end - start)
            text = escape_ass(item["text"].upper())
            if text:
                events.append(
                    f"Dialogue: 0,{format_time(rel_start)},{format_time(rel_end)},Default,,0,0,0,,{text}"
                )

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(events))

def main():
    os.makedirs("output", exist_ok=True)
    video_id = get_video_id(YOUTUBE_URL)
    print(f"Video ID: {video_id}")

    print("Fetching transcript...")
    transcript = fetch_transcript(video_id)

    print("Finding viral moments with Gemini...")
    clips = find_viral_clips(transcript)
    print("Selected clips:", json.dumps(clips, indent=2))

    print("Downloading source video...")
    subprocess.run([
        "yt-dlp",
        "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format", "mp4",
        "-o", "source.mp4",
        YOUTUBE_URL
    ], check=True)

    for idx, clip in enumerate(clips, 1):
        start = float(clip["start"])
        end = float(clip["end"])
        duration = max(5.0, end - start)
        hook_text = clip.get("hook_text", "")
        ass_file = f"clip_{idx}.ass"
        out_file = f"output/clip_{idx}_{video_id}.mp4"

        create_ass_subtitle(transcript, start, start + duration, hook_text, ass_file)

        # Cut, center-crop to 9:16 (1080x1920), and burn captions + hook banner
        vf_filter = f"crop=ih*9/16:ih,scale=1080:1920,ass={ass_file}"
        subprocess.run([
            "ffmpeg", "-y",
            "-ss", str(start),
            "-i", "source.mp4",
            "-t", str(duration),
            "-vf", vf_filter,
            "-c:v", "libx264", "-preset", "fast", "-crf", "22",
            "-c:a", "aac", "-b:a", "128k",
            out_file
        ], check=True)
        print(f"Rendered: {out_file}")

if __name__ == "__main__":
    main()
