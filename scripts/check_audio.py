"""Test a short audio sample from the normal, released course playback listing."""
import json
import os
import subprocess
import tempfile
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from main import login_with_retry
from src.ai.transcriber import Transcriber
from src.api.icourse import ICourseClient


def main():
    day = date.fromisoformat(os.environ["AUDIO_SAMPLE_DATE"]).isoformat()
    course_id = os.environ["COURSE_IDS"]
    vpn = login_with_retry(max_attempts=2)
    client = ICourseClient(vpn)
    course = client.get_course_detail(course_id)
    lectures = [lec for lec in course["lectures"] if lec["date"] == day and lec["has_playback"]]
    if len(lectures) != 1:
        raise SystemExit("No unique released playback for the selected day")
    response = vpn.get(client.base_url + "/courseapi/v3/portal-home-setting/get-sub-info",
                       params={"course_id": course_id, "sub_id": lectures[0]["sub_id"]})
    if response.status_code != 200:
        raise SystemExit(f"School playback listing HTTP {response.status_code}")
    result = response.json()
    if str(result.get("code")) != "0":
        raise SystemExit(f"School has not returned a released playback listing (code {result.get('code')})")
    info = result.get("data") or {}
    choices = [v.get("preview_url") for v in (info.get("video_list") or {}).values() if isinstance(v, dict)]
    choices.extend((info.get("playurl") or {}).values())
    urls = [v for v in choices if isinstance(v, str) and urlsplit(v).scheme in ("http", "https")
            and urlsplit(v).path.lower().endswith(".mp4")]
    if not urls:
        raise SystemExit("No ordinary MP4 playback link in the published listing")
    print(f"{day}: published MP4 link present; checking media response", flush=True)
    with tempfile.TemporaryDirectory() as work:
        for track, url in enumerate(dict.fromkeys(urls), 1):
            if track > 5:
                break
            media = Path(work, "lecture.mp4")
            with vpn.get(url, stream=True, allow_redirects=False, timeout=(15, 45)) as stream:
                kind = stream.headers.get("Content-Type", "").split(";")[0].lower()
                print(f"Track {track}: HTTP {stream.status_code}, media type {kind}", flush=True)
                if stream.status_code != 200 or kind not in {"video/mp4", "audio/mp4", "application/octet-stream", "binary/octet-stream"}:
                    raise SystemExit("School player access required; no audio sample obtained")
                size = 0
                with media.open("wb") as out:
                    for chunk in stream.iter_content(1024 * 1024):
                        size += len(chunk)
                        if size > 2 * 1024 ** 3:
                            raise SystemExit("Recording exceeds download limit")
                        out.write(chunk)
            info = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                   "stream=codec_type,codec_name,codec_tag_string:format=duration",
                                   "-of", "json", str(media)], capture_output=True, timeout=90)
            meta = json.loads(info.stdout or "{}")
            streams = meta.get("streams", [])
            if info.returncode:
                raise SystemExit(f"Track {track}: received {size} bytes but container could not be read")
            if any(t.get("codec_tag_string") in {"enca", "encv"} for t in streams):
                raise SystemExit("Recording requires official protected playback")
            duration = float(meta.get("format", {}).get("duration") or 0)
            codecs = [(t.get("codec_type"), t.get("codec_name")) for t in streams]
            print(f"Track {track}: {size} bytes; duration {duration:.1f}s; streams {codecs}", flush=True)
            if not any(t.get("codec_type") == "audio" for t in streams):
                continue
            sample = Path(work, "sample.wav")
            start = min(600, int(duration / 4))
            parsed = subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", str(start),
                                     "-i", str(media), "-t", "90", "-map", "0:a:0", "-ac", "1", "-ar", "16000", str(sample)],
                                    capture_output=True, timeout=90)
            if parsed.returncode or not sample.exists() or sample.stat().st_size < 32000:
                raise SystemExit(f"Track {track}: declared audio stream could not be decoded")
            print(f"Decoded {(sample.stat().st_size - 44) / 32000:.1f}s of audio", flush=True)
            transcript, _ = Transcriber().transcribe_video(str(sample))
            if not transcript.strip():
                raise SystemExit("Audio decoded but no speech recognized")
            print(f"Audio sample transcribed: {len(transcript.strip())} characters")
            return
        raise SystemExit("No audio stream in the tested released MP4 tracks")

if __name__ == "__main__":
    main()
