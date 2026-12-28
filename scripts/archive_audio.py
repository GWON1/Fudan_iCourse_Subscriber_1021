"""Save the audio track of each released lecture, encrypting it for its owner."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit

import requests
from main import _check_session, login_with_retry
from src.api.icourse import ICourseClient


class Unavailable(Exception):
    pass


def supply_audio(client, course_id, sub_id, target, work):
    url = client.base_url + "/courseapi/v3/portal-home-setting/get-sub-info"
    r = client.vpn.get(url, params={"course_id": course_id, "sub_id": sub_id})
    if r.status_code != 200:
        raise Unavailable(f"listing HTTP {r.status_code}")
    record = r.json()
    if str(record.get("code")) != "0":
        raise Unavailable("playback not released for this account")
    info = record.get("data") or {}
    choices = [v.get("preview_url") for v in (info.get("video_list") or {}).values() if isinstance(v, dict)]
    choices.extend((info.get("playurl") or {}).values())
    urls = list(dict.fromkeys(u for u in choices if isinstance(u, str) and urlsplit(u).scheme in ("https", "http")))
    if not urls:
        raise Unavailable("no playback URL in the published player listing")
    media = work / "media.mp4"
    # The second published camera track commonly carries the classroom microphone.
    if len(urls) >= 2:
        urls[0], urls[1] = urls[1], urls[0]
    for u in urls:
        if urlsplit(u).path.lower().endswith((".m3u8", ".mpd")):
            continue  # Keep segmented playback in the official player.
        media.unlink(missing_ok=True)
        with client.vpn.get(u, stream=True, allow_redirects=False, timeout=(20, 75)) as stream:
            mime = stream.headers.get("Content-Type", "").split(";")[0].lower()
            if stream.status_code != 200:
                raise Unavailable(f"player response HTTP {stream.status_code} ({mime})")
            if mime not in {"video/mp4", "audio/mp4", "audio/mpeg", "audio/aac", "audio/wav", "audio/x-wav",
                            "audio/ogg", "video/webm", "audio/webm", "video/quicktime",
                            "application/octet-stream", "binary/octet-stream"}:
                continue
            size = stream.headers.get("Content-Length", "")
            if size.isdecimal() and int(size) + 700_000_000 > shutil.disk_usage(work).free:
                raise Unavailable("runner disk too small for this track")
            with media.open("wb") as sink:
                for block in stream.iter_content(1024 * 1024):
                    sink.write(block)
        details = probe(media)
        if any(s.get("codec_tag_string") in {"enca","encv"} for s in details["streams"]):
            raise Unavailable("official protected player required")
        audio = next((s for s in details["streams"] if s.get("codec_type") == "audio"), None)
        if not audio:
            continue
        dest = target.with_suffix(".m4a" if audio.get("codec_name") in {"aac","alac","mp3"} else ".mka")
        subprocess.run(["ffmpeg","-hide_banner","-nostdin","-loglevel","error","-y","-i",str(media),
                        "-map","0:a:0","-vn","-c:a","copy","-map_metadata","-1",str(dest)], check=True, stderr=subprocess.PIPE)
        actual = float(probe(dest)["format"]["duration"])
        expected = float(audio.get("duration") or actual)
        if actual < 1 or abs(expected-actual) > max(3, expected * 0.002):
            raise Unavailable("audio duration mismatch")
        # A released camera video can contain only room noise on its audio track.
        # Try the other published camera tracks before accepting an empty recording.
        audible = False
        for offset in (actual*0.2, actual*0.4, actual*0.6, actual*0.8):
            check = subprocess.run(
                ["ffmpeg", "-nostdin", "-hide_banner", "-ss", str(offset),
                 "-i", str(dest), "-t", "12", "-af", "volumedetect", "-f", "null", "-"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
            levels = re.findall(r"max_volume:\s*(-?[0-9.]+) dB",
                                check.stderr.decode("utf8", "replace"))
            if levels and float(levels[-1]) > -60:
                audible = True
                break
        if audible:
            return dest, actual
        dest.unlink(missing_ok=True)
    raise Unavailable("no audible track in the released camera recordings")


def probe(path):
    result = subprocess.run(["ffprobe","-v","error","-show_entries","format=duration:stream=codec_type,codec_name,codec_tag_string,duration","-of","json",str(path)],
                            capture_output=True,check=True)
    return json.loads(result.stdout)


def main():
    month = os.environ["ARCHIVE_MONTH"]
    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month):
        raise ValueError("Expected YYYY-MM")
    selected_day = os.environ.get("AUDIO_SAMPLE_DATE", "").strip()
    if selected_day and not re.fullmatch(re.escape(month) + r"-[0-9]{2}", selected_day):
        raise ValueError("Requested date must fall in the archive month")
    course_id = os.environ["COURSE_IDS"]
    out = Path("sealed-recordings")
    out.mkdir(exist_ok=True)
    report = []
    vpn = login_with_retry(max_attempts=3)
    client = ICourseClient(vpn)
    _check_session(client)
    course = client.get_course_detail(course_id)
    seen = set()
    with tempfile.TemporaryDirectory() as tmp:
        cert = Path(tmp,"recipient.crt")
        cert.write_text(os.environ["AUDIO_RECIPIENT_CERT"],encoding="ascii")
        for item in sorted(course["lectures"], key=lambda l: (l["date"],str(l["sub_id"]))):
            day, sid = item["date"], str(item["sub_id"])
            if not day.startswith(month+"-") or (selected_day and day != selected_day) or sid in seen:
                continue
            seen.add(sid)
            if not sid.isdecimal() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",day):
                raise ValueError("Invalid lecture metadata")
            row = {"date":day,"lecture":sid}
            try:
                if not item["has_playback"]:
                    raise Unavailable("no released playback")
                with tempfile.TemporaryDirectory(dir=tmp) as lecture_dir:
                    work = Path(lecture_dir)
                    target = work / f"{day}_{sid}"
                    _check_session(client)
                    try:
                        dest, duration = supply_audio(client, course_id, sid, target, work)
                    except (requests.RequestException, Unavailable):
                        if client.check_alive():
                            raise
                        _check_session(client)
                        dest, duration = supply_audio(client, course_id, sid, target, work)
                    with dest.open("rb") as audio:
                        checksum = hashlib.file_digest(audio,"sha256").hexdigest()
                    sealed = out / (dest.name + ".cms")
                    subprocess.run(["openssl","cms","-encrypt","-aes-256-gcm","-binary","-outform","DER","-in",str(dest),"-out",str(sealed),str(cert)],check=True)
                    row.update(status="saved",file=dest.name,seconds=round(duration,2),sha256=checksum)
            except Unavailable as exc:
                row.update(status="unavailable",reason=str(exc))
            except (requests.RequestException,subprocess.SubprocessError,OSError,ValueError) as exc:
                row.update(status="error",reason=type(exc).__name__)
            report.append(row)
            (out / "manifest.json").write_text(json.dumps(report,indent=2), encoding="utf8")
            print(day, row["status"], row.get("seconds",row.get("reason","")),flush=True)
    if not report:
        raise SystemExit("No scheduled lectures for month")

if __name__ == "__main__":
    main()
