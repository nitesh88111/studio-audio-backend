import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
import uuid

from flask import Flask, Response, jsonify, request
from flask_cors import CORS

app = Flask(__name__)

# Security: allow only your live site (+ localhost for testing)
ALLOWED_ORIGINS = [
    "https://niteshstudio.pages.dev",
    "http://localhost:5173",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
]
CORS(
    app,
    resources={r"/*": {"origins": ALLOWED_ORIGINS}},
    supports_credentials=False,
)

RAPIDAPI_KEY = os.environ.get("RAPIDAPI_KEY", "").strip()
RAPIDAPI_HOST = "youtube-mp310.p.rapidapi.com"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

COOKIE_PATH = "/etc/secrets/cookies.txt"
if not os.path.exists(COOKIE_PATH):
    COOKIE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")

# Limits & Security
MAX_ROOMS = 50
MAX_MEMBERS_PER_ROOM = 5
MEMBER_TIMEOUT_SECONDS = 45
ROOM_IDLE_TTL_SECONDS = 6 * 60 * 60
MAX_WRONG_PASSWORD_TRIES = 5
LOCKOUT_SECONDS = 60

RATE_LIMITS = {
    "extract": (10, 60),  # 10 requests per 60s per IP
    "search": (20, 60),   # 20 requests per 60s per IP
}

_lock = threading.Lock()
rooms = {}
_rate_buckets = {}
_failed_pw = {}  # (ip, room_code) -> {"count": int, "until": float}


def _client_ip():
    fwd = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    return fwd or request.remote_addr or "unknown"


def _check_rate_limit(bucket_name):
    limit, window = RATE_LIMITS[bucket_name]
    now = time.time()
    key = (bucket_name, _client_ip())
    with _lock:
        timestamps = [t for t in _rate_buckets.get(key, []) if now - t < window]
        if len(timestamps) >= limit:
            _rate_buckets[key] = timestamps
            return False
        timestamps.append(now)
        _rate_buckets[key] = timestamps
        return True


def _check_lockout(room_code):
    now = time.time()
    key = (_client_ip(), room_code)
    with _lock:
        info = _failed_pw.get(key)
        if not info:
            return 0
        if info["until"] > now:
            return int(info["until"] - now) + 1
        return 0


def _record_wrong_pw(room_code):
    now = time.time()
    key = (_client_ip(), room_code)
    with _lock:
        info = _failed_pw.get(key, {"count": 0, "until": 0})
        if info["until"] <= now and info["count"] >= MAX_WRONG_PASSWORD_TRIES:
            info = {"count": 0, "until": 0}
        info["count"] += 1
        if info["count"] >= MAX_WRONG_PASSWORD_TRIES:
            info["until"] = now + LOCKOUT_SECONDS
        _failed_pw[key] = info


def _clear_wrong_pw(room_code):
    key = (_client_ip(), room_code)
    with _lock:
        _failed_pw.pop(key, None)


def _prune_rooms_locked():
    now = time.time()
    dead_codes = []
    for code, room in rooms.items():
        # Remove inactive non-host members
        active_members = []
        seen_ids = set()
        for m in room.get("members", []):
            mid = m.get("memberId") or m.get("id")
            if not mid or mid in seen_ids:
                continue
            is_host = bool(m.get("isHost"))
            last_seen = m.get("lastSeen", now)
            if is_host or (now - last_seen <= MEMBER_TIMEOUT_SECONDS):
                seen_ids.add(mid)
                active_members.append(m)
        room["members"] = active_members

        if now - room.get("updatedAt", now) > ROOM_IDLE_TTL_SECONDS:
            dead_codes.append(code)

    for code in dead_codes:
        rooms.pop(code, None)


def _serialize_room(room):
    public_members = [
        {
            "id": m["id"],
            "memberId": m["id"],
            "nickname": m.get("nickname", "Guest"),
            "isHost": bool(m.get("isHost")),
        }
        for m in room.get("members", [])
    ]
    return {
        "code": room["code"],
        "name": room["name"],
        "tracks": room.get("tracks", []),
        "currentIndex": room.get("currentIndex", 0),
        "isPlaying": bool(room.get("isPlaying", False)),
        "currentTime": float(room.get("currentTime", 0.0)),
        "duration": float(room.get("duration", 0.0)),
        "repeatMode": room.get("repeatMode", "none"),
        "members": public_members,
        "maxMembers": MAX_MEMBERS_PER_ROOM,
        "commandSeq": room.get("commandSeq", 0),
        "controlMode": room.get("controlMode", "approval"),
        "approvalRequired": room.get("controlMode", "approval") == "approval",
        "pendingRequests": room.get("pendingRequests", []),
    }


def _extract_youtube_id(url):
    if not url:
        return None
    patterns = [
        r"(?:youtube\.com/watch\?.*?v=)([A-Za-z0-9_-]{11})",
        r"(?:youtu\.be/)([A-Za-z0-9_-]{11})",
        r"(?:youtube\.com/shorts/)([A-Za-z0-9_-]{11})",
        r"(?:youtube\.com/embed/)([A-Za-z0-9_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


def _is_youtube_url(url):
    return _extract_youtube_id(url) is not None or "youtube.com" in url.lower() or "youtu.be" in url.lower()


def _format_duration(seconds):
    if seconds is None:
        return ""
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if total < 0:
        return ""
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def _http_get_json_with_retry(url, headers=None, retries=3, timeout=45):
    last_error = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:300]
            last_error = f"HTTP {e.code}: {body}"
            if e.code in (500, 502, 503, 504) and attempt < retries:
                time.sleep(1.2 * attempt)
                continue
            raise RuntimeError(last_error)
        except Exception as e:
            last_error = str(e)
            if attempt < retries:
                time.sleep(1.2 * attempt)
                continue
            raise RuntimeError(last_error)
    raise RuntimeError(last_error or "Unknown HTTP error")


def _http_download_bytes_with_retry(url, headers=None, retries=3, timeout=90):
    last_error = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                content_type = resp.headers.get("Content-Type", "audio/mpeg")
                return data, content_type
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:300]
            last_error = f"Audio download step HTTP {e.code}: {body}"
            if e.code in (500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * attempt)
                continue
            raise RuntimeError(last_error)
        except Exception as e:
            last_error = f"Audio download failed: {e}"
            if attempt < retries:
                time.sleep(1.5 * attempt)
                continue
            raise RuntimeError(last_error)
    raise RuntimeError(last_error or "Audio download failed")


@app.route("/", methods=["GET"])
def health():
    return jsonify({
        "service": "Studio.2.O Audio Backend",
        "status": "ok",
        "cookies_loaded": os.path.exists(COOKIE_PATH),
        "rapidapi_configured": bool(RAPIDAPI_KEY),
    })


@app.route("/youtube/search", methods=["GET"])
def youtube_search():
    if not _check_rate_limit("search"):
        return jsonify({"error": "Too many searches. Please wait a moment."}), 429

    query = (request.args.get("q") or "").strip()
    if not query:
        return jsonify({"results": [], "items": []})
    if len(query) > 120:
        query = query[:120]

    try:
        cmd = [
            "yt-dlp",
            "--flat-playlist",
            "--dump-json",
            "--no-warnings",
            "--socket-timeout", "15",
            f"ytsearch8:{query}",
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=25,
        )
        if proc.returncode != 0 and not proc.stdout.strip():
            err = (proc.stderr or "Search failed").strip()[:250]
            return jsonify({"error": f"YouTube search unavailable: {err}"}), 502

        results = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            vid = item.get("id")
            if not vid:
                continue
            title = item.get("title") or "Untitled Video"
            channel = item.get("channel") or item.get("uploader") or "YouTube"
            duration = item.get("duration")
            thumb = ""
            thumbs = item.get("thumbnails")
            if isinstance(thumbs, list) and thumbs:
                thumb = thumbs[-1].get("url") or ""
            if not thumb:
                thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            results.append({
                "id": vid,
                "videoId": vid,
                "title": title,
                "channel": channel,
                "author": channel,
                "thumbnail": thumb,
                "duration": duration if isinstance(duration, (int, float)) else 0,
                "durationText": _format_duration(duration),
                "url": f"https://www.youtube.com/watch?v={vid}",
            })

        return jsonify({
            "query": query,
            "results": results,
            "items": results,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "YouTube search timed out. Please try again."}), 504
    except Exception as e:
        return jsonify({"error": f"YouTube search error: {e}"}), 500


@app.route("/extract-audio", methods=["POST"])
def extract_audio():
    if not _check_rate_limit("extract"):
        return jsonify({"error": "Rate limit reached. Please wait a minute before importing again."}), 429

    data = request.get_json(silent=True) or {}
    raw_url = (data.get("url") or "").strip()
    if not raw_url:
        return jsonify({"error": "Missing URL"}), 400

    # YouTube links go through RapidAPI first (no cookies needed)
    if _is_youtube_url(raw_url):
        if not RAPIDAPI_KEY:
            return jsonify({"error": "RAPIDAPI_KEY is not configured on backend."}), 500

        vid = _extract_youtube_id(raw_url)
        normalized_url = f"https://youtu.be/{vid}" if vid else raw_url
        api_url = (
            f"https://{RAPIDAPI_HOST}/download/mp3"
            f"?url={urllib.parse.quote(normalized_url, safe='')}"
        )
        headers = {
            "X-RapidAPI-Key": RAPIDAPI_KEY,
            "X-RapidAPI-Host": RAPIDAPI_HOST,
            "User-Agent": BROWSER_UA,
        }

        try:
            _, meta = _http_get_json_with_retry(api_url, headers=headers, retries=3, timeout=60)
            download_url = meta.get("downloadUrl") or meta.get("download_url") or meta.get("url")
            if not download_url:
                return jsonify({
                    "error": f"RapidAPI did not return a download link: {str(meta)[:240]}"
                }), 502

            audio_bytes, content_type = _http_download_bytes_with_retry(
                download_url,
                headers={"User-Agent": BROWSER_UA},
                retries=3,
                timeout=90,
            )
            title = meta.get("title") or (f"youtube_{vid}" if vid else "imported_audio")
            safe_title = re.sub(r'[^A-Za-z0-9 _.-]+', "", str(title)).strip()[:80] or "audio"
            return Response(
                audio_bytes,
                status=200,
                mimetype=content_type if "audio" in content_type else "audio/mpeg",
                headers={
                    "Content-Disposition": f'attachment; filename="{safe_title}.mp3"',
                    "Access-Control-Expose-Headers": "Content-Disposition",
                },
            )
        except Exception as e:
            return jsonify({"error": str(e)}), 502

    # Fallback for non-YouTube URLs via yt-dlp
    tmpdir = tempfile.mkdtemp(prefix="studio_audio_")
    try:
        out_tmpl = os.path.join(tmpdir, "%(title).80s.%(ext)s")
        cmd = [
            "yt-dlp",
            "-x",
            "--audio-format", "mp3",
            "--no-playlist",
            "--socket-timeout", "20",
            "-o", out_tmpl,
            raw_url,
        ]
        if os.path.exists(COOKIE_PATH):
            cmd.extend(["--cookies", COOKIE_PATH])

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "Failed to extract audio").strip()[:300]
            return jsonify({"error": err}), 502

        files = glob.glob(os.path.join(tmpdir, "*"))
        if not files:
            return jsonify({"error": "No audio file produced."}), 502

        filepath = files[0]
        with open(filepath, "rb") as f:
            audio_bytes = f.read()

        filename = os.path.basename(filepath)
        return Response(
            audio_bytes,
            status=200,
            mimetype="audio/mpeg",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Audio extraction timed out."}), 504
    except Exception as e:
        return jsonify({"error": f"Extraction failed: {e}"}), 500
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.route("/room/create", methods=["POST"])
def room_create():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "Studio Room").strip()[:50]
    password = str(data.get("password") or "").strip()
    if len(password) != 4 or not password.isdigit():
        return jsonify({"error": "Password must be exactly 4 digits."}), 400

    host_id = (data.get("hostId") or data.get("memberId") or f"host_{uuid.uuid4().hex[:8]}").strip()
    host_name = (data.get("nickname") or data.get("hostName") or "Host").strip()[:30] or "Host"
    control_mode = data.get("controlMode", "approval")
    if control_mode not in ("approval", "direct"):
        control_mode = "approval"

    now = time.time()
    with _lock:
        _prune_rooms_locked()
        if len(rooms) >= MAX_ROOMS:
            return jsonify({"error": "Maximum active rooms reached. Try again shortly."}), 503

        code = uuid.uuid4().hex[:6].upper()
        while code in rooms:
            code = uuid.uuid4().hex[:6].upper()

        room = {
            "code": code,
            "name": name,
            "password": password,
            "hostId": host_id,
            "tracks": data.get("tracks") or [],
            "currentIndex": int(data.get("currentIndex") or 0),
            "isPlaying": bool(data.get("isPlaying", False)),
            "currentTime": float(data.get("currentTime") or 0.0),
            "duration": float(data.get("duration") or 0.0),
            "repeatMode": data.get("repeatMode") or "none",
            "controlMode": control_mode,
            "members": [
                {
                    "id": host_id,
                    "memberId": host_id,
                    "nickname": host_name,
                    "isHost": True,
                    "lastSeen": now,
                }
            ],
            "pendingRequests": [],
            "commandSeq": 0,
            "updatedAt": now,
        }
        rooms[code] = room
        payload = _serialize_room(room)

    return jsonify({**payload, "memberId": host_id, "hostId": host_id}), 201


@app.route("/room/list", methods=["GET"])
def room_list():
    with _lock:
        _prune_rooms_locked()
        items = [
            {
                "code": r["code"],
                "name": r["name"],
                "memberCount": len(r.get("members", [])),
                "maxMembers": MAX_MEMBERS_PER_ROOM,
                "controlMode": r.get("controlMode", "approval"),
                "approvalRequired": r.get("controlMode", "approval") == "approval",
                "isPlaying": bool(r.get("isPlaying", False)),
            }
            for r in rooms.values()
        ]
    return jsonify({"rooms": items})


@app.route("/room/join", methods=["POST"])
def room_join():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    password = str(data.get("password") or "").strip()
    nickname = (data.get("nickname") or "Guest").strip()[:30] or "Guest"
    member_id = (data.get("memberId") or f"mem_{uuid.uuid4().hex[:8]}").strip()

    if not code:
        return jsonify({"error": "Room code is required."}), 400

    wait = _check_lockout(code)
    if wait > 0:
        return jsonify({"error": f"Too many wrong attempts. Try again in {wait}s."}), 429

    now = time.time()
    with _lock:
        _prune_rooms_locked()
        room = rooms.get(code)
        if not room:
            return jsonify({"error": "Room not found."}), 404
        if room["password"] != password:
            _record_wrong_pw(code)
            return jsonify({"error": "Wrong password."}), 403

        existing = next((m for m in room["members"] if m["id"] == member_id), None)
        if existing:
            existing["lastSeen"] = now
            existing["nickname"] = nickname
        else:
            if len(room["members"]) >= MAX_MEMBERS_PER_ROOM:
                return jsonify({"error": "Room is full (max 5 members)."}), 403
            room["members"].append({
                "id": member_id,
                "memberId": member_id,
                "nickname": nickname,
                "isHost": member_id == room["hostId"],
                "lastSeen": now,
            })
        room["updatedAt"] = now
        payload = _serialize_room(room)

    _clear_wrong_pw(code)
    return jsonify({**payload, "memberId": member_id})


@app.route("/room/leave", methods=["POST"])
def room_leave():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    member_id = (data.get("memberId") or "").strip()

    with _lock:
        room = rooms.get(code)
        if not room:
            return jsonify({"ok": True})
        room["members"] = [
            m for m in room.get("members", [])
            if m["id"] != member_id or m.get("isHost")
        ]
        room["updatedAt"] = time.time()
    return jsonify({"ok": True})


@app.route("/room/state", methods=["GET"])
def room_state():
    code = (request.args.get("code") or "").strip().upper()
    member_id = (request.args.get("memberId") or "").strip()

    now = time.time()
    with _lock:
        _prune_rooms_locked()
        room = rooms.get(code)
        if not room:
            return jsonify({"error": "Room not found."}), 404
        if member_id:
            for m in room.get("members", []):
                if m["id"] == member_id:
                    m["lastSeen"] = now
                    break
        payload = _serialize_room(room)
    return jsonify(payload)


def _apply_action(room, action, value=None):
    tracks = room.get("tracks", [])
    if action == "play":
        room["isPlaying"] = True
    elif action == "pause":
        room["isPlaying"] = False
    elif action == "next" and tracks:
        room["currentIndex"] = (room["currentIndex"] + 1) % len(tracks)
        room["currentTime"] = 0.0
    elif action == "prev" and tracks:
        room["currentIndex"] = (room["currentIndex"] - 1) % len(tracks)
        room["currentTime"] = 0.0
    elif action == "select" and tracks:
        try:
            idx = int(value)
            if 0 <= idx < len(tracks):
                room["currentIndex"] = idx
                room["currentTime"] = 0.0
        except (TypeError, ValueError):
            pass
    elif action == "repeat":
        if value in ("none", "all", "one", "off"):
            room["repeatMode"] = "none" if value == "off" else value
    elif action == "tracks" and isinstance(value, list):
        room["tracks"] = value
        if room["currentIndex"] >= len(value):
            room["currentIndex"] = 0
    elif action == "mode":
        if value in ("approval", "direct"):
            room["controlMode"] = value
    elif action == "progress" and isinstance(value, dict):
        if "currentTime" in value:
            room["currentTime"] = max(0.0, float(value.get("currentTime") or 0.0))
        if "duration" in value:
            room["duration"] = max(0.0, float(value.get("duration") or 0.0))
        return
    room["commandSeq"] = room.get("commandSeq", 0) + 1
    room["updatedAt"] = time.time()


@app.route("/room/command", methods=["POST"])
def room_command():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    action = (data.get("action") or data.get("type") or "").strip()
    value = data.get("value")
    if value is None and "index" in data:
        value = data.get("index")
    if action == "progress" and value is None:
        value = {
            "currentTime": data.get("currentTime", 0),
            "duration": data.get("duration", 0),
        }

    with _lock:
        room = rooms.get(code)
        if not room:
            return jsonify({"error": "Room not found."}), 404
        _apply_action(room, action, value)
        payload = _serialize_room(room)
    return jsonify(payload)


@app.route("/room/request", methods=["POST"])
def room_request():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    action = (data.get("action") or data.get("type") or "").strip()
    value = data.get("value")
    member_id = (data.get("memberId") or "").strip()
    nickname = (data.get("nickname") or "Guest").strip()[:30] or "Guest"

    with _lock:
        room = rooms.get(code)
        if not room:
            return jsonify({"error": "Room not found."}), 404

        # Play/Pause and Direct mode execute immediately
        if action in ("play", "pause") or room.get("controlMode") == "direct":
            _apply_action(room, action, value)
            return jsonify({**_serialize_room(room), "status": "executed"})

        req_item = {
            "id": uuid.uuid4().hex[:8],
            "memberId": member_id,
            "nickname": nickname,
            "action": action,
            "value": value,
            "createdAt": time.time(),
        }
        room.setdefault("pendingRequests", []).append(req_item)
        room["updatedAt"] = time.time()
        return jsonify({**_serialize_room(room), "status": "pending", "request": req_item})


@app.route("/room/approve", methods=["POST"])
def room_approve():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    req_id = (data.get("requestId") or data.get("id") or "").strip()
    approved = bool(data.get("approved", True))

    with _lock:
        room = rooms.get(code)
        if not room:
            return jsonify({"error": "Room not found."}), 404
        pending = room.get("pendingRequests", [])
        target = next((r for r in pending if r["id"] == req_id), None)
        room["pendingRequests"] = [r for r in pending if r["id"] != req_id]
        if target and approved:
            _apply_action(room, target["action"], target.get("value"))
        room["updatedAt"] = time.time()
        payload = _serialize_room(room)
    return jsonify(payload)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
