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


def published_tracks(client, course_id, sub_id):
    url = client.base_url + "/courseapi/v3/portal-home-setting/get-sub-info"
    r = client.vpn.get(url, params={"course_id": course_id, "sub_id": sub_id})
    if r.status_code != 200:
        raise Unavailable(f"listing HTTP {r.status_code}")
    record = r.json()
    if str(record.get("code")) != "0":
        raise Unavailable("playback not released for this account")
    info = record.get("data") or {}
    urls = listed_urls(info)
    if not urls:
        raise Unavailable("no playback URL in the published player listing")
    return urls


def listed_urls(info):
    choices = [v.get("preview_url") for v in (info.get("video_list") or {}).values() if isinstance(v, dict)]
    choices.extend((info.get("playurl") or {}).values())
    urls = list(dict.fromkeys(u for u in choices if isinstance(u, str) and urlsplit(u).scheme in ("https", "http")))
    return urls


def supply_audio(client, course_id, sub_id, target, work, urls=None):
    urls = urls or published_tracks(client, course_id, sub_id)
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


def catalog_course(client, spec, month):
    """Only select one exact teacher/title with lectures in the requested term."""
    import sqlite3
    from src.runtime import config

    title, sep, teacher = spec.removeprefix("catalog:").partition("|")
    if not (sep and title.strip() and teacher.strip()):
        raise SystemExit("Expected catalog:title|teacher")
    title, teacher = title.strip(), teacher.strip()
    year = int(month[:4])
    fall = int(month[-2:]) >= 8
    start = year if fall else year - 1
    term_name = f"{start}-{start+1}{1 if fall else 2}"
    def same(row):
        return (str(row.get("title") or "").strip() == title
                and str(row.get("teacher") or row.get("realname") or "").strip() == teacher)
    ids = set()
    if Path("data/icourse.db").is_file():
        with sqlite3.connect("file:data/icourse.db?mode=ro", uri=True) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='all_courses'").fetchone():
                ids.update(str(r[0]) for r in db.execute(
                    "SELECT course_id FROM all_courses WHERE trim(term)=? AND trim(title)=? AND trim(teacher)=?",
                    (term_name, title, teacher)))
    if not ids:
        print("No exact cached match. Checking course center for the requested title.", flush=True)
        url = client.base_url + "/portal/courseapi/v3/multi-search/get-course-list"
        query = {"tenant":config.TENANT_CODE, "title":title, "page":1, "per_page":100}
        response = client.vpn.get(url, params=query)
        response.raise_for_status()
        listing = response.json()
        if listing.get("code") != 0:
            raise SystemExit("Course center query unavailable")
        entries = (listing.get("data") or {}).get("list", [])
        found = [r for r in entries if same(r)]
        print("Matches by title and teacher:",len(found), "current term:",term_name, flush=True)
        ids.update(str(r.get("id") or r.get("course_id")) for r in found
                   if str(r.get("term_name","")).strip() == term_name)
        if not ids and not any(str(r.get("term_name","")).strip() == term_name for r in entries):
            for item in client.discover_terms():
                if item["name"].strip() == term_name:
                    ids.update(str(r["course_id"]) for r in client.list_semester_courses(item["code"]) if same(r))
                    break
    if len(ids) != 1 or not re.fullmatch("[0-9]+", next(iter(ids))):
        raise SystemExit(f"Requested term has {len(ids)} matches. Need one exact class.")
    cid = ids.pop()
    course = client.get_course_detail(cid)
    if not same(course):
        raise SystemExit("Course details did not confirm teacher and title")
    dates = [i["date"] for i in course["lectures"]]
    print("Verified title and teacher. Scheduled lectures:",len(dates), "marked for playback:",
          sum(bool(i["has_playback"]) for i in course["lectures"]),flush=True)
    print("By month:",{m:sum(d.startswith(m) for d in dates) for m in sorted({d[:7] for d in dates})},flush=True)
    return cid, course



def sample_pair(client, course_id, course, day, cert, out, work):
    """Export one authorized lecture, including every published slide change."""
    import io
    import time
    import zipfile
    from PIL import Image
    from src.runtime import config

    lectures = sorted((x for x in course["lectures"] if x["has_playback"]),
                      key=lambda x: (x["date"] != day, x["date"]))
    if not lectures or lectures[0]["date"] != day:
        raise SystemExit("Requested lecture not released")
    first = lectures[0]
    checks = []
    selected = None
    for entry in lectures:
        sid = str(entry["sub_id"])
        status = {"date": entry["date"]}
        checks.append(status)
        try:
            urls = published_tracks(client, course_id, sid)
            urls = [u for u in urls if not urlsplit(u).path.lower().endswith((".m3u8", ".mpd"))]
            status["tracks"] = len(urls)
            if not urls:
                continue
            pages = client.get_ppt_list(course_id, sid)
            status["slides"] = len(pages)
            if pages:
                selected = entry, urls, pages
                break
        except Unavailable as exc:
            status["reason"] = str(exc)
        except (ValueError, RuntimeError, requests.RequestException) as exc:
            status["reason"] = type(exc).__name__
        time.sleep(0.3)
    if selected is None:
        selected = first, [], client.get_ppt_list(course_id, str(first["sub_id"]))
    entry, urls, pages = selected
    report = {"date": entry["date"], "slide_count": len(pages), "slides": [],
              "listed_lectures": len(course["lectures"]), "with_replay": len(lectures),
              "availability": checks, "audio": None}
    packet = work / "sample.zip"
    with zipfile.ZipFile(packet, "w") as z:
        if urls:
            try:
                dest, duration = supply_audio(client, course_id, str(entry["sub_id"]),
                                              work / "recording", work, urls=urls)
                z.write(dest, dest.name)
                report["audio"] = {"file": dest.name, "seconds": round(duration, 3),
                                   "sha256": hashlib.sha256(dest.read_bytes()).hexdigest()}
            except (Unavailable, ValueError, OSError, subprocess.SubprocessError,
                    requests.RequestException) as exc:
                report["audio_error"] = str(exc) if isinstance(exc, Unavailable) else type(exc).__name__
        print("Audio saved:", bool(report["audio"]), "Slide entries:", len(pages), flush=True)
        for number, page in enumerate(pages, 1):
            sec = int(page["created_sec"])
            row = {"number": number, "sec": sec, "created_ms": int(page["created_ms"])}
            report["slides"].append(row)
            url = page["pptimgurl"]
            for attempt in range(3):
                try:
                    get = client.vpn.get_raw if url.startswith(config.WEBVPN_BASE) else client.vpn.get
                    r = get(url, timeout=18)
                    r.raise_for_status()
                    data = r.content
                    with Image.open(io.BytesIO(data)) as im:
                        ext = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}[im.format]
                        im.load()
                        size = list(im.size)
                    name = f"slides/{number:04d}_{sec:06d}.{ext}"
                    z.writestr(name, data)
                    row.update(file=name, pixels=size, sha256=hashlib.sha256(data).hexdigest())
                    row.pop("error", None)
                    break
                except (requests.RequestException, KeyError, ValueError, OSError) as exc:
                    row["error"] = type(exc).__name__
                    if attempt == 0 and not client.check_alive():
                        _check_session(client)
                    if attempt < 2:
                        time.sleep(1 + attempt)
            if number % 20 == 0:
                print("Processed", number, "slide entries", flush=True)
        z.writestr("index.json", json.dumps(report, indent=2))
    print("Verified images:", sum("file" in x for x in report["slides"]), flush=True)
    seal_sample(packet, work, out, cert)


def seal_sample(packet, work, out, cert):
    encrypted = work / "sample.cms"
    subprocess.run(["openssl", "cms", "-encrypt", "-aes-256-gcm", "-binary",
                    "-outform", "DER", "-in", str(packet), "-out", str(encrypted),
                    str(cert)], check=True)
    with encrypted.open("rb") as src:
        digest = hashlib.file_digest(src, "sha256").hexdigest()
    shutil.move(encrypted, out / "sample.cms")
    (out / "manifest.json").write_text(json.dumps({"sha256": digest}), encoding="ascii")


def compare_day(client, spec, day, out):
    """Compare published player access for two courses in one authenticated session."""
    import sqlite3
    import zipfile

    target, title, teacher = spec.removeprefix("compare:").split("|")
    with sqlite3.connect("file:data/icourse.db?mode=ro", uri=True) as db:
        ((reference,),) = db.execute("SELECT course_id FROM courses WHERE trim(title)=? AND trim(teacher)=?",
                                   (title.strip(), teacher.strip())).fetchall()
    if not all(re.fullmatch("[0-9]+", x) for x in [target, str(reference)]):
        raise ValueError("Invalid course selection")

    def states(obj):
        names = r"play|permission|access|allow|auth|limit|student|enroll|join|audit|open|view|watch|share|publish|download|visible|record|review|select|apply|video|buy|public|learn|right|status|attend"
        return {k: v for k, v in obj.items() if re.search(names, k, re.I)
                and re.fullmatch("[A-Za-z_]{2,60}", k)
                and re.fullmatch(r"(?i)true|false|-?[0-9]{1,3}", str(v))}

    def listing(route, **params):
        r = client.vpn.get(client.base_url + "/courseapi/v3/" + route, params=params)
        r.raise_for_status()
        response = r.json()
        data = response.get("data") or {}
        status = {"flags": states(data) if isinstance(data, dict) else {}}
        code = str(response.get("code"))
        status["code"] = code if re.fullmatch("-?[0-9]{1,8}", code) else "unknown"
        for key in ("msg", "message", "tip", "reason"):
            msg = str(response.get(key) or "")
            if re.fullmatch(r"[\u4e00-\u9fff ，。！、]{2,80}", msg):
                status[key] = msg
        return status, data if code == "0" and isinstance(data, dict) else {}

    result = {"date": day}
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        packet = work / "sample.zip"
        with zipfile.ZipFile(packet, "w") as z:
            for label, cid in [("target", target), ("reference", str(reference))]:
                row = result[label] = {}
                try:
                    course = client.get_course_detail(cid)
                    (lecture,) = [v for v in course["lectures"] if v["date"] == day]
                    sid = str(lecture["sub_id"])
                    row["replay"] = lecture["has_playback"]
                    row["course"], detail = listing("multi-search/get-course-detail", course_id=cid)
                    for months in detail.get("sub_list", {}).values():
                        for days in months.values():
                            for items in days.values():
                                for item in items:
                                    if str(item.get("id")) == sid:
                                        row["lecture"] = states(item)
                    if not row["replay"]:
                        continue
                    row["player"], player = listing("portal-home-setting/get-sub-info",
                                                     course_id=cid, sub_id=sid)
                    row["tracks"] = 0
                    if not player:
                        continue
                    urls = listed_urls(player)
                    row["tracks"] = len(urls)
                    if label != "target":
                        continue
                    if urls:
                        try:
                            path, seconds = supply_audio(client, cid, sid, work / "recording", work, urls)
                            z.write(path, path.name)
                            row["audio_seconds"] = round(seconds, 3)
                        except Unavailable as exc:
                            row["audio_error"] = str(exc)
                    segments = client.get_transcript_segments(sid)
                    row["official_captions"] = len(segments) if segments is not None else None
                    if segments:
                        z.writestr("captions.json", json.dumps(segments, ensure_ascii=False))
                except (ValueError, RuntimeError, requests.RequestException, OSError, subprocess.SubprocessError) as exc:
                    row["error"] = type(exc).__name__
            z.writestr("status.json", json.dumps(result, ensure_ascii=False, indent=2))
        cert = work / "recipient.crt"
        cert.write_text(os.environ["AUDIO_RECIPIENT_CERT"], encoding="ascii")
        seal_sample(packet, work, out, cert)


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
    if selected_day and course_id.startswith("compare:"):
        return compare_day(client, course_id, selected_day, out)
    if course_id.startswith("catalog:"):
        course_id, course = catalog_course(client, course_id, month)
    else:
        course = client.get_course_detail(course_id)
    seen = set()
    with tempfile.TemporaryDirectory() as tmp:
        cert = Path(tmp,"recipient.crt")
        cert.write_text(os.environ["AUDIO_RECIPIENT_CERT"],encoding="ascii")
        if selected_day:
            return sample_pair(client, course_id, course, selected_day, cert, out, Path(tmp))
        if os.environ["COURSE_IDS"].startswith("catalog:"):
            # Provide the course page to the owner even if no replay is available.
            subprocess.run(["openssl","cms","-encrypt","-aes-256-gcm","-binary",
                            "-outform","DER","-out",str(out/"course-id.cms"),str(cert)],
                           input=course_id.encode("ascii"),check=True)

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
