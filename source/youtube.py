"""YouTube Data API client for a Windows desktop account."""
import base64
import ctypes
import hashlib
import http.client
import json
import re
import secrets
import time
import webbrowser
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

API = "www.googleapis.com"
TOKEN = "oauth2.googleapis.com"
SCOPES = tuple("https://www.googleapis.com/auth/" + name for name in ("youtube.upload", "youtube.readonly"))
CHUNK = 8 * 1024 * 1024
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")


class AuthorizationExpired(ValueError):
    pass


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def dpapi(data, encrypt):
    source = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    incoming = Blob(len(data), source)
    outgoing = Blob()
    crypto = ctypes.windll.crypt32
    function = crypto.CryptProtectData if encrypt else crypto.CryptUnprotectData
    function.restype = wintypes.BOOL
    function.argtypes = (ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob))
    if not function(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing)):
        raise ValueError("Windows не смогла открыть хранилище аккаунта. Подключите YouTube снова.")
    try:
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = (ctypes.c_void_p,)
        free.restype = ctypes.c_void_p
        free(outgoing.data)


def save_account(path, account):
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_suffix(".tmp")
    staging.write_bytes(dpapi(json.dumps(account, ensure_ascii=False).encode("utf-8"), True))
    staging.replace(path)


def load_account(path):
    if not path.is_file():
        return None
    return json.loads(dpapi(path.read_bytes(), False))


def request(host, path, method="GET", payload=None, headers=None):
    connection = http.client.HTTPSConnection(host, timeout=30)
    try:
        connection.request(method, path, body=payload, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict((key.lower(), value) for key, value in response.getheaders()), response.read(2**20)
    finally:
        connection.close()


def json_response(code, raw, action):
    try:
        body = json.loads(raw)
    except (ValueError, TypeError):
        body = {}
    if 200 <= code < 300 and isinstance(body, dict):
        return body
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        reasons = error.get("errors", [])
        reason = reasons[0].get("reason") if reasons and isinstance(reasons[0], dict) else None
        error = reason
    suffix = f" · {error}" if isinstance(error, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", error) else ""
    raise ValueError(f"YouTube · {action} · HTTP {code}{suffix}.")


def token_request(client, **parameters):
    body = urlencode({**client, **parameters}).encode("ascii")
    code, _, raw = request(TOKEN, "/token", "POST", body,
                           {"Content-Type": "application/x-www-form-urlencoded"})
    try:
        token = json_response(code, raw, "авторизация")
    except ValueError as error:
        if parameters.get("grant_type") == "refresh_token" and str(error).endswith(" · invalid_grant."):
            raise AuthorizationExpired(
                "Вход в YouTube API истёк. Нажмите «API…» в «Публикациях» и подключите канал заново."
            ) from error
        raise
    if not token.get("access_token"):
        raise ValueError("Google не вернул токен YouTube.")
    return token


def desktop_config(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        record = data["installed"]
        client_id = record["client_id"]
        if not isinstance(client_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.apps\.googleusercontent\.com", client_id):
            raise ValueError
        return {"client_id": client_id, **({"client_secret": record["client_secret"]}
                                          if record.get("client_secret") else {})}
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Выберите OAuth JSON для приложения типа Desktop app из Google Cloud.") from exc


def authorize(client, opened=webbrowser.open, wait_seconds=180):
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    answer = {}

    class Callback(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def log_message(self, *_):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            fields = parse_qs(url.query)
            supplied = fields.get("state", [""])[0]
            if url.path != "/oauth" or not secrets.compare_digest(supplied.encode("utf-8"), state.encode("ascii")):
                self.send_error(400)
                return
            answer.update(code=fields.get("code", [""])[0])
            message = "Ответ Google получен. Вернитесь в «Кадр»."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(message.encode("utf-8"))

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect = f"http://127.0.0.1:{server.server_port}/oauth"
        args = urlencode(dict(client_id=client["client_id"], redirect_uri=redirect, response_type="code",
                              scope=" ".join(SCOPES), state=state, code_challenge=challenge,
                              code_challenge_method="S256", access_type="offline", prompt="consent select_account"))
        if not opened("https://accounts.google.com/o/oauth2/v2/auth?" + args):
            raise ValueError("Не удалось открыть браузер для входа в YouTube.")
        deadline = time.monotonic() + wait_seconds
        server.timeout = .3
        while not answer and time.monotonic() < deadline:
            server.handle_request()
    if not answer.get("code"):
        raise ValueError("Вход отменён или время ожидания истекло.")
    token = token_request(client, code=answer["code"], code_verifier=verifier,
                          redirect_uri=redirect, grant_type="authorization_code")
    if not token.get("refresh_token") or not set(SCOPES) <= set(token.get("scope", "").split()):
        raise ValueError("Разрешите чтение канала и отправку видео при входе в Google.")
    headers = {"Authorization": "Bearer " + token["access_token"]}
    code, _, raw = request(API, "/youtube/v3/channels?part=snippet&mine=true&maxResults=2", headers=headers)
    channels = json_response(code, raw, "поиск канала").get("items", [])
    if len(channels) != 1:
        raise ValueError("В Google выберите аккаунт с одним доступным каналом YouTube.")
    return dict(client=client, refresh_token=token["refresh_token"], channel_id=channels[0]["id"],
                channel_name=channels[0]["snippet"]["title"])


def revoke(account):
    data = urlencode({"token": account["refresh_token"]}).encode("ascii")
    code, _, raw = request(TOKEN, "/revoke", "POST", data,
                           {"Content-Type": "application/x-www-form-urlencoded"})
    json_response(code, raw, "отключение доступа")


def resumable_target(value):
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port
            or not host.endswith(".googleapis.com") or not parsed.path.startswith("/upload/")):
        raise ValueError("YouTube вернул неожиданный адрес загрузки.")
    return host, parsed.path + ("?" + parsed.query if parsed.query else "")


def response_offset(headers, total):
    value = headers.get("range", "")
    if not value:
        return 0
    match = re.fullmatch(r"bytes=0-(\d+)", value)
    if not match or int(match[1]) >= total:
        raise ValueError("YouTube вернул неверную позицию загрузки.")
    return int(match[1]) + 1


UPLOAD_TYPES = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}


def upload(account, entry, progress=lambda _: None):
    path = Path(entry["path"])
    mime = UPLOAD_TYPES.get(path.suffix.lower())
    if not mime or not path.is_file() or not path.stat().st_size:
        raise ValueError("Выберите существующий файл MP4, MOV или WebM.")
    if entry["channel_id"] != account["channel_id"]:
        raise ValueError("Задание относится к другому каналу.")
    size = path.stat().st_size
    if (size, path.stat().st_mtime_ns) != (entry["size"], entry["mtime"]):
        raise ValueError("Файл изменился после добавления. Проверьте его и добавьте в очередь заново.")
    access = token_request(account["client"], refresh_token=account["refresh_token"], grant_type="refresh_token")
    auth = {"Authorization": "Bearer " + access["access_token"]}
    snippet = dict(title=entry["title"], description=entry["description"], categoryId="22")
    status = dict(privacyStatus=entry["privacy"], selfDeclaredMadeForKids=entry["kids"],
                  containsSyntheticMedia=entry["synthetic"])
    body = dict(snippet=snippet, status=status,
                paidProductPlacementDetails={"hasPaidProductPlacement": entry["paid"]})
    query = urlencode(dict(uploadType="resumable", part="snippet,status,paidProductPlacementDetails",
                           notifySubscribers="false"))
    headers = {**auth, "Content-Type": "application/json; charset=UTF-8",
               "X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)}
    code, response, raw = request(API, "/upload/youtube/v3/videos?" + query, "POST",
                                  json.dumps(body, ensure_ascii=False).encode("utf-8"), headers)
    json_response(code, raw, "открытие загрузки")
    host, url = resumable_target(response.get("location", ""))
    offset, failures, probe = 0, 0, False
    with path.open("rb") as stream:
        while failures < 5:
            if probe or offset == size:
                payload = b""
                range_header = f"bytes */{size}"
            else:
                stream.seek(offset)
                payload = stream.read(CHUNK)
                if not payload:
                    raise ValueError("Файл изменился во время отправки.")
                range_header = f"bytes {offset}-{offset + len(payload) - 1}/{size}"
            packet = {**auth, "Content-Type": mime, "Content-Range": range_header}
            try:
                code, response, raw = request(host, url, "PUT", payload, packet)
            except (OSError, http.client.HTTPException):
                code = 503
            if code in (200, 201):
                video_id = json_response(code, raw, "загрузка").get("id")
                if isinstance(video_id, str) and VIDEO_ID.fullmatch(video_id):
                    return video_id
                break
            if code == 308:
                confirmed = response_offset(response, size)
                failures = 0 if confirmed > offset else failures + 1
                offset, probe = confirmed, False
                progress(offset / size)
            elif code == 401:
                try:
                    access = token_request(account["client"], refresh_token=account["refresh_token"],
                                           grant_type="refresh_token")
                except AuthorizationExpired as error:
                    raise ValueError(f"{error} Перед новой отправкой проверьте, появился ли ролик в Studio.") from error
                auth["Authorization"] = "Bearer " + access["access_token"]
                failures += 1
                probe = True
            elif code in (429, 500, 502, 503, 504):
                failures += 1
                probe = True
                time.sleep(min(2**failures, 16))
            else:
                json_response(code, raw, "отправка видео")
                break
    raise ValueError("YouTube не подтвердил результат. Проверьте Studio перед повторной отправкой.")


def video_status(account, video_id):
    if not VIDEO_ID.fullmatch(video_id):
        raise ValueError("Некорректный идентификатор видео.")
    token = token_request(account["client"], refresh_token=account["refresh_token"], grant_type="refresh_token")
    query = urlencode(dict(part="status", id=video_id))
    code, _, raw = request(API, "/youtube/v3/videos?" + query,
                           headers={"Authorization": "Bearer " + token["access_token"]})
    items = json_response(code, raw, "проверка ролика").get("items", [])
    return items[0]["status"] if items else {}
