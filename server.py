import ipaddress
import json
import posixpath
import re
import socket
import threading
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parent

AUDIO_TYPES = {
    ".wav", ".mp3", ".ogg", ".oga",
    ".flac", ".aiff", ".aif", ".m4a",
    ".opus", ".mid", ".midi"
}

# Used when a link doesn't end in an audio extension but the server says what it is
MIME_TO_EXT = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/vnd.wave": ".wav",
    "audio/ogg": ".ogg",
    "application/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/aiff": ".aiff",
    "audio/x-aiff": ".aiff",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/m4a": ".m4a",
    "audio/opus": ".opus",
    "audio/midi": ".mid",
    "audio/x-midi": ".mid",
    "audio/mid": ".mid",
}

MAX_UPLOAD_SIZE = 100 * 1024 * 1024
IMPORT_TIMEOUT = 20

# Only the library page itself may send import/rename requests
ALLOWED_ORIGINS = {"http://localhost:8000", "http://127.0.0.1:8000"}


class ImportFailed(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def check_public_url(url):
    """Only allow http(s) links that point at the public internet."""
    parts = urlsplit(url)

    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ImportFailed(400, "Link must start with http:// or https://")

    port = parts.port or (443 if parts.scheme == "https" else 80)

    try:
        infos = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ImportFailed(502, "Could not find that website")

    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%")[0])

        if not address.is_global:
            raise ImportFailed(403, "Links to local or private addresses are blocked")


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def clean_filename(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    return name.strip().strip(".")


def unique_destination(name):
    destination = ROOT / name

    if not destination.exists():
        return destination

    stem = Path(name).stem
    suffix = Path(name).suffix
    counter = 2

    while True:
        destination = ROOT / f"{stem} ({counter}){suffix}"

        if not destination.exists():
            return destination

        counter += 1


def import_from_link(url):
    """Download the audio at `url` into the library. Returns the saved file name."""
    check_public_url(url)

    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (AudioLibrary)"}
    )
    opener = urllib.request.build_opener(SafeRedirectHandler)

    try:
        response = opener.open(request, timeout=IMPORT_TIMEOUT)
    except ImportFailed:
        raise
    except urllib.error.HTTPError as error:
        raise ImportFailed(502, f"The website returned an error ({error.code})")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        raise ImportFailed(502, "Could not reach that link")

    with response:
        content_type = response.headers.get_content_type()

        if content_type.startswith("text/") or content_type in (
            "application/json", "application/xml", "application/xhtml+xml"
        ):
            raise ImportFailed(415, "That link is a web page, not an audio file")

        # Prefer the server's suggested name, then the last part of the link
        name = response.headers.get_filename() or ""

        if not name:
            name = unquote(posixpath.basename(urlsplit(response.geturl()).path))

        name = clean_filename(name)
        extension = Path(name).suffix.lower()

        if extension not in AUDIO_TYPES:
            extension = MIME_TO_EXT.get(content_type)

            if not extension:
                raise ImportFailed(415, "No audio found at that link")

            name = (name or "imported-audio") + extension

        declared = response.headers.get("Content-Length")

        if declared and declared.isdigit() and int(declared) > MAX_UPLOAD_SIZE:
            raise ImportFailed(413, "File must be smaller than 100 MB")

        destination = unique_destination(name)
        partial = destination.with_name(destination.name + ".part")
        total = 0

        try:
            with partial.open("wb") as output:
                while True:
                    chunk = response.read(64 * 1024)

                    if not chunk:
                        break

                    total += len(chunk)

                    if total > MAX_UPLOAD_SIZE:
                        raise ImportFailed(413, "File must be smaller than 100 MB")

                    output.write(chunk)

            if total == 0:
                raise ImportFailed(415, "That link returned an empty file")

            partial.rename(destination)

        except ImportFailed:
            partial.unlink(missing_ok=True)
            raise
        except (OSError, TimeoutError):
            partial.unlink(missing_ok=True)
            raise ImportFailed(500, "Download failed")

    return destination.name


def find_library_file(relative_text):
    """Return the audio file inside the library for a relative path, or None."""
    relative = Path(relative_text)
    path = (ROOT / relative).resolve()

    if (
        relative.is_absolute()
        or ".." in relative.parts
        or path == ROOT
        or ROOT not in path.parents
        or not path.is_file()
        or path.suffix.lower() not in AUDIO_TYPES
    ):
        return None

    return path


def apply_original_extension(typed_name, original_suffix):
    """Keep the typed name, but always end up with the original extension."""
    typed_suffix = Path(typed_name).suffix.lower()

    if typed_name.lower() in AUDIO_TYPES:
        # Only an extension was typed, no actual name
        return ""

    if typed_suffix in AUDIO_TYPES:
        # Wrong (or matching) audio extension typed: swap it for the original
        stem = typed_name[:-len(typed_suffix)]
    else:
        # No extension typed (or the dot is just part of the name)
        stem = typed_name

    stem = stem.rstrip(". ")

    if not stem:
        return ""

    return stem + original_suffix


class AudioHandler(SimpleHTTPRequestHandler):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        super().end_headers()

    def send_error(self, code, message=None, explain=None):
        # Plain-text errors so messages read cleanly in the page's alerts
        message = message or self.responses.get(code, ("Error",))[0]
        body = message.encode("utf-8")

        self.send_response(code, message.encode("ascii", "replace").decode("ascii"))
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()

        if self.command != "HEAD" and code >= 200 and code not in (204, 304):
            self.wfile.write(body)

    def do_GET(self):
        if urlsplit(self.path).path == "/api/files":
            files = []

            for file in ROOT.rglob("*"):
                if not file.is_file():
                    continue

                if file.suffix.lower() not in AUDIO_TYPES:
                    continue

                relative = file.relative_to(ROOT).as_posix()
                info = file.stat()

                files.append({
                    "name": file.name,
                    "path": relative,
                    "type": file.suffix.lower(),
                    "size": info.st_size,
                    "modified": info.st_mtime
                })

            files.sort(key=lambda x: x["path"].lower())

            data = json.dumps(files).encode("utf-8")

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        super().do_GET()

    def do_POST(self):
        route = urlsplit(self.path)

        if route.path not in ("/api/import", "/api/rename", "/api/delete"):
            self.send_error(404)
            return

        origin = self.headers.get("Origin")

        if origin and origin not in ALLOWED_ORIGINS:
            self.send_error(403, "Requests from other websites are not allowed")
            return

        if route.path == "/api/import":
            self.handle_import()
            return

        if route.path == "/api/delete":
            self.handle_delete()
            return

        self.handle_rename()

    def read_json(self):
        length = int(self.headers.get("Content-Length", 0))

        if length <= 0 or length > 4096:
            return None

        return json.loads(self.rfile.read(length))

    def handle_import(self):
        try:
            data = self.read_json()

            if data is None:
                self.send_error(400, "Invalid request size")
                return

            url = data["url"]

            if not isinstance(url, str) or not url.strip():
                raise TypeError("url")

            url = url.strip()

        except (KeyError, ValueError, TypeError):
            self.send_error(400, "Invalid request")
            return

        try:
            name = import_from_link(url)
        except ImportFailed as error:
            self.send_error(error.code, error.message)
            return

        body = json.dumps({"name": name}).encode("utf-8")

        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_rename(self):
        try:
            data = self.read_json()

            if data is None:
                self.send_error(400, "Invalid request size")
                return

            old_path = find_library_file(data["old"])
            new_name = data["new"]

            if (
                not isinstance(new_name, str)
                or not new_name.strip()
                or new_name in {".", ".."}
                or "/" in new_name
                or "\\" in new_name
            ):
                self.send_error(400, "Invalid filename")
                return

            if old_path is None:
                self.send_error(400, "Invalid source file")
                return

            # Wrong or missing extension -> fall back to the original one
            final_name = apply_original_extension(new_name, old_path.suffix)

            if not final_name:
                self.send_error(400, "Invalid filename")
                return

            new_path = old_path.with_name(final_name)

            if new_path.exists() and not new_path.samefile(old_path):
                self.send_error(409, "A file with that name already exists")
                return

            if new_path != old_path:
                old_path.rename(new_path)

            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        except (KeyError, ValueError, TypeError):
            self.send_error(400, "Invalid request")
        except OSError:
            self.send_error(500, "Could not rename file")

    def handle_delete(self):
        try:
            data = self.read_json()

            if data is None:
                self.send_error(400, "Invalid request size")
                return

            path = find_library_file(data["path"])

            if path is None:
                self.send_error(400, "Invalid file")
                return

            path.unlink()

            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        except (KeyError, ValueError, TypeError):
            self.send_error(400, "Invalid request")
        except OSError:
            self.send_error(500, "Could not delete file")

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()


def open_library():
    """Open the library in the default browser: a new tab in the existing
    window, or a new window if the browser isn't open."""
    try:
        opened = webbrowser.open("http://localhost:8000")
    except Exception:
        opened = False

    if not opened:
        print("Could not open a browser automatically. Open the link above yourself.")


if __name__ == "__main__":
    try:
        server = ThreadingHTTPServer(
            ("127.0.0.1", 8000),
            AudioHandler
        )
    except OSError:
        print("Port 8000 is already in use. The server may already be running.")
        open_library()
        raise SystemExit(1)

    print("=" * 40)
    print("       AUDIO SERVER RUNNING")
    print("=" * 40)
    print("Library: http://localhost:8000")
    print("Press CTRL+C to stop.")

    # Open in a thread so a slow browser launch never delays the server
    threading.Thread(target=open_library, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nAudio server stopped.")
        server.server_close()
