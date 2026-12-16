"""Microsoft OneDrive OAuth and app-folder backup support."""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import secrets
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, urlopen
import webbrowser


AUTHORITY = "https://login.microsoftonline.com/common/oauth2/v2.0"
GRAPH_APP_FOLDER_URL = "https://graph.microsoft.com/v1.0/me/drive/special/approot"
GRAPH_URL = "https://graph.microsoft.com/v1.0"
SCOPES = "Files.ReadWrite.AppFolder offline_access"
KEYRING_SERVICE = "AzeriteShiftCalendar.OneDrive"
KEYRING_USERNAME = "refresh-token"


def _secure_keyring():
    try:
        import keyring
    except ModuleNotFoundError as error:
        if error.name != "keyring":
            raise
        raise RuntimeError("Instale dependențele cu «python -m pip install -r requirements.txt».") from error

    try:
        backend = keyring.get_keyring()
        if backend.priority <= 0:
            raise RuntimeError(
                "Nu este disponibil un keyring securizat. Activează GNOME Keyring sau Secret Service."
            )
    except keyring.errors.NoKeyringError as error:
        raise RuntimeError(
            "Nu este disponibil un keyring securizat. Activează GNOME Keyring sau Secret Service."
        ) from error
    return keyring


def get_refresh_token():
    keyring = _secure_keyring()
    try:
        return keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except keyring.errors.KeyringError as error:
        raise RuntimeError(f"Tokenul OneDrive nu a putut fi citit din keyring: {error}") from error


def store_refresh_token(refresh_token):
    keyring = _secure_keyring()
    try:
        keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, refresh_token)
    except keyring.errors.KeyringError as error:
        raise RuntimeError(f"Tokenul OneDrive nu a putut fi salvat în keyring: {error}") from error


def clear_refresh_token():
    keyring = _secure_keyring()
    try:
        if keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME) is not None:
            keyring.delete_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except keyring.errors.PasswordDeleteError:
        return
    except keyring.errors.KeyringError as error:
        raise RuntimeError(f"Tokenul OneDrive nu a putut fi șters din keyring: {error}") from error


def _post_token(data):
    request = Request(
        f"{AUTHORITY}/token",
        data=urlencode(data).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        try:
            details = json.loads(error.read().decode("utf-8"))
            message = (
                details.get("error_description", details.get("error", "cerere respinsă"))
                if isinstance(details, dict)
                else f"cerere respinsă (HTTP {error.code})"
            )
        except (UnicodeDecodeError, json.JSONDecodeError):
            message = f"cerere respinsă (HTTP {error.code})"
        raise RuntimeError(f"Autentificarea Microsoft a eșuat: {message}") from error
    except URLError as error:
        raise RuntimeError(f"Nu s-a putut contacta Microsoft: {error.reason}") from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("Microsoft a returnat un răspuns OAuth invalid.") from error

    if not isinstance(result, dict):
        raise RuntimeError("Microsoft a returnat un răspuns OAuth invalid.")
    if "error" in result:
        raise RuntimeError(
            f"Autentificarea Microsoft a eșuat: {result.get('error_description', result['error'])}"
        )
    return result


class _OAuthCallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        query = parse_qs(urlsplit(self.path).query)
        received_state = query.get("state", [""])[0]
        if urlsplit(self.path).path != "/" or not secrets.compare_digest(
            received_state, self.server.oauth_state
        ):
            self.server.oauth_result = {"error": "Răspuns OAuth invalid."}
        elif "error" in query:
            self.server.oauth_result = {
                "error": query.get("error_description", query["error"])[0]
            }
        else:
            self.server.oauth_result = {"code": query.get("code", [""])[0]}

        message = (
            "Autentificarea s-a încheiat. Poți închide această fereastră."
            if "code" in self.server.oauth_result and self.server.oauth_result["code"]
            else "Autentificarea nu a fost finalizată. Revino în aplicație."
        )
        body = message.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        return


def authorize(client_id):
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    challenge = challenge.decode("ascii").rstrip("=")
    state = secrets.token_urlsafe(32)

    with HTTPServer(("127.0.0.1", 0), _OAuthCallbackHandler) as server:
        server.timeout = 1
        server.oauth_state = state
        server.oauth_result = None
        redirect_uri = f"http://localhost:{server.server_port}"
        parameters = {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "response_mode": "query",
            "scope": SCOPES,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
        authorization_url = f"{AUTHORITY}/authorize?{urlencode(parameters)}"
        try:
            browser_opened = webbrowser.open(authorization_url)
        except webbrowser.Error as error:
            raise RuntimeError(f"Browserul nu a putut fi deschis: {error}") from error
        if not browser_opened:
            raise RuntimeError("Browserul nu a putut fi deschis pentru autentificarea OneDrive.")

        deadline = time.monotonic() + 180
        while server.oauth_result is None and time.monotonic() < deadline:
            server.handle_request()
        result = server.oauth_result

    if result is None:
        raise RuntimeError("Autentificarea OneDrive a expirat.")
    if "error" in result:
        raise RuntimeError(f"Autentificarea OneDrive nu a fost finalizată: {result['error']}")
    if not result.get("code"):
        raise RuntimeError("Microsoft nu a returnat codul de autorizare.")

    tokens = _post_token(
        {
            "client_id": client_id,
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "scope": SCOPES,
        }
    )
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        raise RuntimeError("Microsoft nu a returnat un token de reautentificare.")
    return refresh_token


def _graph_request(request):
    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        try:
            details = json.loads(error.read().decode("utf-8"))
            api_error = details.get("error", {}) if isinstance(details, dict) else {}
            message = (
                api_error.get("message", f"HTTP {error.code}")
                if isinstance(api_error, dict)
                else f"HTTP {error.code}"
            )
        except (UnicodeDecodeError, json.JSONDecodeError):
            message = f"HTTP {error.code}"
        raise RuntimeError(f"Solicitarea către OneDrive a eșuat: {message}") from error
    except URLError as error:
        raise RuntimeError(f"Nu s-a putut contacta OneDrive: {error.reason}") from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("OneDrive a returnat un răspuns API invalid.") from error

    if not isinstance(result, dict):
        raise RuntimeError("OneDrive a returnat un răspuns API invalid.")
    return result


def upload_backup(client_id, refresh_token, contents):
    tokens = _post_token(
        {
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": SCOPES,
        }
    )
    access_token = tokens.get("access_token")
    if not access_token:
        raise RuntimeError("Microsoft nu a returnat un token de acces.")

    folder_request = Request(
        GRAPH_APP_FOLDER_URL,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    app_folder = _graph_request(folder_request)
    folder_id = app_folder.get("id")
    if not isinstance(folder_id, str) or not folder_id:
        raise RuntimeError("OneDrive nu a returnat folderul dedicat aplicației.")

    upload_url = f"{GRAPH_URL}/me/drive/items/{quote(folder_id, safe='')}:/shift-calendar-backup.json:/content"
    upload_request = Request(
        upload_url,
        data=contents,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        method="PUT",
    )
    _graph_request(upload_request)

    return tokens.get("refresh_token", refresh_token)
