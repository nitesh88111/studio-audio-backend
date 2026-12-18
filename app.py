import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from io import BytesIO

from flask import Flask, jsonify, request, send_file
from flask_cors import CORS

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

COOKIES_SECRET_PATH = "/etc/secrets/cookies.txt"
RAPIDAPI_HOST = "youtube-mp310.p.rapidapi.com"
MAX_AUDIO_BYTES = 50 * 1024 * 1024
ROOM_TTL_SECONDS = 6 * 3600
MEMBER_TIMEOUT_SECONDS = 15

ROOMS_LOCK = threading.Lock()
ROOMS = {}


def prune_members(room):
    now = time.time()
    active = {
        mid: meta for mid, meta in room["memberSessions"].items()
        if now - meta["lastSeen"] <= MEMBER_TIMEOUT_SECONDS
    }
    room["memberSessions"] = active
    room["members"] = 1 + len(active)


def cleanup_old_rooms():
    now = time.time()
    expired = [
        code for code, r in ROOMS.items()
        if now - r.get("updatedAt", now) > ROOM_TTL_SECONDS
    ]
    for code in expired:
        ROOMS.pop(code, None)


def serialize_room(room):
    prune_members(room)
    return {
        "code": room["code"],
        "name": room["name"],
        "tracks": room["tracks"],
        "currentIndex": room["currentIndex"],
        "isPlaying": room["isPlaying"],
        "currentTime": room.get("currentTime", 0),
        "duration": room.get("duration", 0),
        "repeatMode": room["repeatMode"],
        "members": room["members"],
        "maxMembers": room["maxMembers"],
        "commandSeq": room["commandSeq"],
        "controlMode": room["controlMode"],
        "approvalRequired": room["controlMode"] == "approval",
        "pendingRequests": room["pendingRequests"],
    }


def apply_room_action(
    room,
    action,
    index=None,
    tracks=None,
    repeat_mode=None,
    control_mode=None,
    current_time=None,
    duration=None,
):
    total = len(room["tracks"])
    if action == "play":
        if index is not None and total > 0:
            room["currentIndex"] = max(0, min(int(index), total - 1))
        room["isPlaying"] = True
    elif action == "pause":
        room["isPlaying"] = False
    elif action == "next":
        if total > 0:
            room["currentIndex"] = (room["currentIndex"] + 1) % total
            room["currentTime"] = 0
        room["isPlaying"] = True
    elif action == "prev":
        if total > 0:
            room["currentIndex"] = (room["currentIndex"] - 1) % total
            room["currentTime"] = 0
        room["isPlaying"] = True
    elif action == "select":
        if index is not None and total > 0:
            room["currentIndex"] = max(0, min(int(index), total - 1))
            room["currentTime"] = 0
        room["isPlaying"] = True
    elif action == "repeat":
        if repeat_mode in ("off", "one", "all"):
            room["repeatMode"] = repeat_mode
    elif action == "tracks":
        if isinstance(tracks, list):
            room["tracks"] = tracks
            if len(tracks) == 0:
                room["currentIndex"] = 0
                room["isPlaying"] = False
                room["currentTime"] = 0
                room["duration"] = 0
            elif room["currentIndex"] >= len(tracks):
                room["currentIndex"] = 0
    elif action == "mode":
        if control_mode in ("approval", "direct"):
            room["controlMode"] = control_mode
    elif action == "progress":
        if current_time is not None:
            room["currentTime"] = max(0.0, float(current_time))
        if duration is not None:
            room["duration"] = max(0.0, float(duration))
        room["updatedAt"] = time.time()
        return

    if current_time is not None:
        room["currentTime"] = max(0.0, float(current_time))
    if duration is not None:
        room["duration"] = max(0.0, float(duration))
    if control_mode in ("approval", "direct"):
        room["controlMode"] = control_mode

    room["commandSeq"] += 1
    room["updatedAt"] = time.time()


@app.route("/", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "service": "Studio.2.O Audio Backend",
        "rapidapi_configured": bool(os.environ.get("RAPIDAPI_KEY", "").strip()),
        "cookies_loaded": os.path.exists(COOKIES_SECRET_PATH),
    })


@app.route("/room/create", methods=["POST"])
def room_create():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip() or "Event Group"
    password = str(data.get("password", "")).strip()
    tracks = data.get("tracks") or []
    if not isinstance(tracks, list):
        tracks = []

    if not re.fullmatch(r"\d{4}", password):
        return jsonify({"error": "Password must be exactly 4 digits."}), 400

    mode = data.get("controlMode")
    if mode not in ("approval", "direct"):
        mode = "approval" if data.get("approvalRequired", True) else "direct"

    with ROOMS_LOCK:
        cleanup_old_rooms()
        code = uuid.uuid4().hex[:6].upper()
        while code in ROOMS:
            code = uuid.uuid4().hex[:6].upper()

        room = {
            "code": code,
            "name": name[:60],
            "password": password,
            "tracks": tracks,
            "currentIndex": 0,
            "isPlaying": False,
            "currentTime": 0.0,
            "duration": 0.0,
            "repeatMode": "off",
            "memberSessions": {},
            "members": 1,
            "maxMembers": 5,
            "commandSeq": 1,
            "controlMode": mode,
            "pendingRequests": [],
            "updatedAt": time.time(),
        }
        ROOMS[code] = room
        return jsonify({"room": serialize_room(room)})


@app.route("/room/list", methods=["GET"])
def room_list():
    with ROOMS_LOCK:
        cleanup_old_rooms()
        rooms = []
        for r in sorted(ROOMS.values(), key=lambda x: x["updatedAt"], reverse=True):
            prune_members(r)
            rooms.append({
                "code": r["code"],
                "name": r["name"],
                "members": r["members"],
                "maxMembers": r["maxMembers"],
            })
        return jsonify({"rooms": rooms})


@app.route("/room/join", methods=["POST"])
def room_join():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip().upper()
    password = str(data.get("password", "")).strip()
    nickname = str(data.get("nickname") or "Member").strip()[:24] or "Member"
    member_id = str(data.get("memberId") or uuid.uuid4().hex[:10]).strip()[:40]

    with ROOMS_LOCK:
        cleanup_old_rooms()
        room = ROOMS.get(code)
        if not room:
            return jsonify({"error": "Group not found or has ended."}), 404
        if room["password"] != password:
            return jsonify({"error": "Incorrect 4-digit password."}), 403

        prune_members(room)
        if member_id not in room["memberSessions"] and room["members"] >= room["maxMembers"]:
            return jsonify({"error": f"Group is full (max {room['maxMembers']} members)."}), 403

        room["memberSessions"][member_id] = {
            "nickname": nickname,
            "lastSeen": time.time(),
        }
        room["updatedAt"] = time.time()
        payload = serialize_room(room)
        payload["memberId"] = member_id
        return jsonify({"room": payload, "memberId": member_id})


@app.route("/room/leave", methods=["POST"])
def room_leave():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip().upper()
    member_id = str(data.get("memberId") or "").strip()

    with ROOMS_LOCK:
        room = ROOMS.get(code)
        if not room:
            return jsonify({"ok": True})
        if member_id and member_id in room["memberSessions"]:
            room["memberSessions"].pop(member_id, None)
        room["updatedAt"] = time.time()
        return jsonify({"room": serialize_room(room)})


@app.route("/room/state", methods=["GET"])
def room_state():
    code = str(request.args.get("code", "")).strip().upper()
    member_id = str(request.args.get("memberId", "")).strip()

    with ROOMS_LOCK:
        room = ROOMS.get(code)
        if not room:
            return jsonify({"error": "Group not found."}), 404

        if member_id:
            if member_id in room["memberSessions"]:
                room["memberSessions"][member_id]["lastSeen"] = time.time()
            else:
                prune_members(room)
                if room["members"] < room["maxMembers"]:
                    room["memberSessions"][member_id] = {
                        "nickname": "Member",
                        "lastSeen": time.time(),
                    }

        return jsonify({"room": serialize_room(room)})


@app.route("/room/command", methods=["POST"])
def room_command():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip().upper()
    action = str(data.get("action", "")).strip()
    member_id = str(data.get("memberId") or "").strip()

    with ROOMS_LOCK:
        room = ROOMS.get(code)
        if not room:
            return jsonify({"error": "Group not found."}), 404

        if member_id and member_id in room["memberSessions"]:
            room["memberSessions"][member_id]["lastSeen"] = time.time()

        mode = data.get("controlMode")
        if mode not in ("approval", "direct") and isinstance(data.get("approvalRequired"), bool):
            mode = "approval" if data["approvalRequired"] else "direct"

        apply_room_action(
            room,
            action=action,
            index=data.get("index"),
            tracks=data.get("tracks"),
            repeat_mode=data.get("repeatMode"),
            control_mode=mode,
            current_time=data.get("currentTime"),
            duration=data.get("duration"),
        )
        return jsonify({"room": serialize_room(room)})


@app.route("/room/request", methods=["POST"])
def room_request():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip().upper()
    action = str(data.get("action", "select")).strip()

    with ROOMS_LOCK:
        room = ROOMS.get(code)
        if not room:
            return jsonify({"error": "Group not found."}), 404

        if action in ("play", "pause"):
            apply_room_action(room, action=action, index=data.get("index"))
            return jsonify({"room": serialize_room(room)})

        req_item = {
            "id": uuid.uuid4().hex[:10],
            "action": action,
            "index": data.get("index"),
            "trackName": data.get("trackName"),
            "repeatMode": data.get("repeatMode"),
            "requestedBy": str(data.get("requestedBy") or "Member").strip()[:24] or "Member",
            "createdAt": int(time.time() * 1000),
        }
        room["pendingRequests"].append(req_item)
        room["pendingRequests"] = room["pendingRequests"][-20:]
        room["updatedAt"] = time.time()
        return jsonify({"room": serialize_room(room)})


@app.route("/room/approve", methods=["POST"])
def room_approve():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip().upper()
    request_id = str(data.get("requestId", "")).strip()
    approved = bool(data.get("approved", False))

    with ROOMS_LOCK:
        room = ROOMS.get(code)
        if not room:
            return jsonify({"error": "Group not found."}), 404

        matched = None
        remaining = []
        for item in room["pendingRequests"]:
            if item["id"] == request_id and matched is None:
                matched = item
            else:
                remaining.append(item)
        room["pendingRequests"] = remaining

        if approved:
            act = (matched or {}).get("action") or data.get("action") or "select"
            idx = (matched or {}).get("index")
            if idx is None:
                idx = data.get("index")
            rep = (matched or {}).get("repeatMode") or data.get("repeatMode")
            apply_room_action(room, action=act, index=idx, repeat_mode=rep)
        else:
            room["updatedAt"] = time.time()

        return jsonify({"room": serialize_room(room)})


def normalize_url(raw_url):
    url = raw_url.strip()
    m = re.match(r"https?://(?:www\.|m\.)?youtube\.com/shorts/([A-Za-z0-9_-]+)", url)
    if m:
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    m2 = re.match(r"https?://(?:www\.)?youtu\.be/([A-Za-z0-9_-]+)", url)
    if m2:
        return f"https://www.youtube.com/watch?v={m2.group(1)}"
    return url


def is_youtube_url(url):
    return bool(re.search(r"(?:youtube\.com|youtu\.be)/", url, re.IGNORECASE))


def extract_via_rapidapi(youtube_url):
    api_key = os.environ.get("RAPIDAPI_KEY", "").strip()
    if not api_key:
        return None, "RAPIDAPI_KEY not configured"

    browser_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
    encoded = urllib.parse.urlencode({"url": youtube_url})
    api_url = f"https://{RAPIDAPI_HOST}/download/mp3?{encoded}"

    last_err = "Unknown RapidAPI error"
    for attempt in range(3):
        if attempt > 0:
            time.sleep(1.5)

        req = urllib.request.Request(
            api_url,
            headers={
                "x-rapidapi-key": api_key,
                "x-rapidapi-host": RAPIDAPI_HOST,
                "Accept": "application/json",
                "User-Agent": browser_ua,
            },
            method="GET",
        )

        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:250]
            last_err = f"RapidAPI API step HTTP {exc.code}: {body}"
            if exc.code in (500, 502, 503, 504):
                continue
            return None, last_err
        except Exception as exc:
            last_err = f"RapidAPI API error: {exc}"
            continue

        dl_url = (
            data.get("downloadUrl")
            or data.get("download_url")
            or data.get("link")
            or data.get("url")
            or data.get("dlink")
            or (data.get("data", {}) if isinstance(data.get("data"), dict) else {}).get("downloadUrl")
        )
        if not dl_url or not str(dl_url).startswith("http"):
            last_err = f"No download link in response: {data}"
            continue

        dl_req = urllib.request.Request(
            str(dl_url),
            headers={
                "User-Agent": browser_ua,
                "Accept": "*/*",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(dl_req, timeout=45) as audio_resp:
                audio_bytes = audio_resp.read(MAX_AUDIO_BYTES + 1)
                if len(audio_bytes) > MAX_AUDIO_BYTES:
                    return None, "Audio file exceeds 50 MB limit."
                content_type = audio_resp.headers.get("Content-Type", "audio/mpeg").split(";")[0].strip()
                if not content_type.startswith("audio/"):
                    content_type = "audio/mpeg"
                return (audio_bytes, content_type), None
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:250]
            last_err = f"Audio download step HTTP {exc.code}: {body}"
            if exc.code in (500, 502, 503, 504):
                continue
            return None, last_err
        except Exception as exc:
            last_err = f"Audio download error: {exc}"
            continue

    return None, last_err


@app.route("/extract-audio", methods=["POST"])
def extract_audio():
    data = request.get_json(silent=True) or {}
    raw_url = str(data.get("url", "")).strip()
    if not raw_url:
        return jsonify({"error": "Missing URL"}), 400

    url = normalize_url(raw_url)

    if is_youtube_url(url):
        try:
            result, rapid_err = extract_via_rapidapi(url)
            if result is not None:
                audio_bytes, mimetype = result
                ext = ".mp3" if "mpeg" in mimetype else ".m4a"
                return send_file(
                    BytesIO(audio_bytes),
                    mimetype=mimetype,
                    as_attachment=False,
                    download_name=f"audio{ext}",
                )
            return jsonify({"error": f"{rapid_err}"}), 400
        except Exception as exc:
            return jsonify({"error": f"RapidAPI error: {exc}"}), 400

    tmpdir = tempfile.mkdtemp(prefix="studio_audio_")
    try:
        out_template = os.path.join(tmpdir, "track.%(ext)s")
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--concurrent-fragments", "4",
            "--max-filesize", "50M",
            "-f", "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best",
            "-o", out_template,
        ]

        if os.path.exists(COOKIES_SECRET_PATH):
            cookie_copy = os.path.join(tmpdir, "cookies.txt")
            shutil.copyfile(COOKIES_SECRET_PATH, cookie_copy)
            cmd.extend(["--cookies", cookie_copy])

        cmd.append(url)

        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=80,
        )

        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "Extraction failed").strip()
            last_line = err_msg.splitlines()[-1] if err_msg else "Extraction failed"
            return jsonify({"error": last_line}), 400

        files = [
            f for f in glob.glob(os.path.join(tmpdir, "track.*"))
            if not f.endswith(".part")
        ]
        if not files:
            return jsonify({"error": "No audio file produced."}), 500

        filepath = files[0]
        if os.path.getsize(filepath) > MAX_AUDIO_BYTES:
            return jsonify({"error": "Audio file exceeds 50 MB limit."}), 413

        ext = os.path.splitext(filepath)[1].lower()
        mime_map = {
            ".m4a": "audio/mp4",
            ".mp4": "audio/mp4",
            ".mp3": "audio/mpeg",
            ".webm": "audio/webm",
            ".ogg": "audio/ogg",
            ".opus": "audio/ogg",
            ".wav": "audio/wav",
        }
        mimetype = mime_map.get(ext, "audio/mpeg")

        with open(filepath, "rb") as f:
            audio_bytes = f.read()

        return send_file(
            BytesIO(audio_bytes),
            mimetype=mimetype,
            as_attachment=False,
            download_name=f"audio{ext or '.m4a'}",
        )
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Download timed out on server."}), 504
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
