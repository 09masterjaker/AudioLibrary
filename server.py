import ipaddress
import json
import os
import posixpath
import re
import socket
import tempfile
import threading
import urllib.error
import urllib.request
import webbrowser
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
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
MAX_ZIP_SIZE = 500 * 1024 * 1024
MAX_ZIP_AUDIO_TOTAL = 2 * 1024 * 1024 * 1024

# Folders the library never lists, and junk files that don't block deleting a folder
HIDDEN_FOLDER_NAMES = {"__pycache__"}
JUNK_FILES = {".ds_store", "thumbs.db", "desktop.ini"}

# Where the server listens. "0.0.0.0" also makes it reachable from outside
# Linux, such as http://penguin.linux.test:8001 on a Chromebook. Use
# "127.0.0.1" instead to allow only programs on this same computer.
HOST = "0.0.0.0"
PORT = 8001

# Host names the library answers to. Requests addressed to any other name are
# refused, which stops other websites from reaching the library through
# "DNS rebinding". Plain IP addresses are always allowed.
ALLOWED_HOSTS = {"localhost", "penguin.linux.test"}


def host_allowed(hostname):
    """True for the names above and for numeric IP addresses."""
    if hostname in ALLOWED_HOSTS:
        return True

    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        return False


def request_host_allowed(host_header):
    if not host_header:
        return True

    try:
        return host_allowed(urlsplit("//" + host_header).hostname or "")
    except ValueError:
        return False


def origin_allowed(origin):
    """Only the library page itself may send import/rename/delete requests."""
    try:
        parts = urlsplit(origin)
        return (
            parts.scheme == "http"
            and host_allowed(parts.hostname or "")
            and (parts.port or 80) == PORT
        )
    except ValueError:
        return False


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


def unique_destination(name, directory=ROOT):
    destination = directory / name

    if not destination.exists():
        return destination

    stem = Path(name).stem
    suffix = Path(name).suffix
    counter = 2

    while True:
        destination = directory / f"{stem} ({counter}){suffix}"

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

        destination = store_audio(ROOT, name, response)

    return destination.name


class BodyReader:
    """Reads exactly `length` bytes of a request body, in chunks."""

    def __init__(self, stream, length):
        self.stream = stream
        self.remaining = length

    def read(self, size=-1):
        if self.remaining <= 0:
            return b""

        if size < 0 or size > self.remaining:
            size = self.remaining

        chunk = self.stream.read(size)

        if not chunk:
            raise OSError("Incomplete upload")

        self.remaining -= len(chunk)
        return chunk


def store_audio(directory, name, source, limit=MAX_UPLOAD_SIZE):
    """Stream `source` into `directory` under `name` (renamed if taken)."""
    destination = unique_destination(name, directory)
    partial = destination.with_name(destination.name + ".part")
    total = 0

    try:
        with partial.open("wb") as output:
            while True:
                chunk = source.read(64 * 1024)

                if not chunk:
                    break

                total += len(chunk)

                if total > limit:
                    raise ImportFailed(413, "File must be smaller than 100 MB")

                output.write(chunk)

        if total == 0:
            raise ImportFailed(415, "That file is empty")

        partial.rename(destination)

    except ImportFailed:
        partial.unlink(missing_ok=True)
        raise
    except (OSError, TimeoutError):
        partial.unlink(missing_ok=True)
        raise ImportFailed(500, "Could not save the file")

    return destination


def make_unique_folder(raw_name):
    """Create a new subfolder in the library named after the import."""
    name = clean_filename(raw_name) or "Imported audio"
    folder = ROOT / name
    counter = 2

    while folder.exists():
        folder = ROOT / f"{name} ({counter})"
        counter += 1

    folder.mkdir()
    return folder


def import_zip(archive_file, zip_name):
    """Save every audio file in the zip into a new subfolder named after it.
    Non-audio files are ignored and inner folders are flattened.
    Returns (folder name, number imported, number skipped)."""
    try:
        archive = zipfile.ZipFile(archive_file)
    except zipfile.BadZipFile:
        raise ImportFailed(400, "That file isn't a valid .zip")

    with archive:
        entries = []

        for info in archive.infolist():
            if info.is_dir():
                continue

            entry_name = posixpath.basename(info.filename.replace("\\", "/"))

            if not entry_name or entry_name.startswith("._"):
                continue

            if Path(entry_name).suffix.lower() not in AUDIO_TYPES:
                continue

            entries.append((info, clean_filename(entry_name)))

        if not entries:
            raise ImportFailed(415, "No audio files found in that .zip")

        if sum(info.file_size for info, _ in entries) > MAX_ZIP_AUDIO_TOTAL:
            raise ImportFailed(413, "That .zip contains too much audio")

        folder = make_unique_folder(Path(zip_name).stem)
        imported = 0
        skipped = 0

        for info, name in entries:
            if Path(name).suffix.lower() not in AUDIO_TYPES:
                skipped += 1
                continue

            try:
                with archive.open(info) as member:
                    store_audio(folder, name, member)

                imported += 1

            except Exception:
                # Unreadable, encrypted, empty or too large: skip this one
                skipped += 1

        if imported == 0:
            try:
                folder.rmdir()
            except OSError:
                pass

            raise ImportFailed(415, "No audio files could be read from that .zip")

    return folder.name, imported, skipped


def is_hidden_folder_name(name):
    return name.startswith(".") or name in HIDDEN_FOLDER_NAMES


def list_folders():
    """Every folder inside the library, as relative paths like 'Pack/Drums'."""
    folders = []

    for current, dirs, _ in os.walk(ROOT):
        dirs[:] = [
            name for name in dirs
            if not is_hidden_folder_name(name)
            and not (Path(current) / name).is_symlink()
        ]

        for name in dirs:
            folders.append((Path(current) / name).relative_to(ROOT).as_posix())

    folders.sort(key=str.lower)
    return folders


def list_audio_files():
    """Every audio file in the library, with size and modified time."""
    files = []

    for file in ROOT.rglob("*"):
        if not file.is_file():
            continue

        if file.suffix.lower() not in AUDIO_TYPES:
            continue

        if any(
            is_hidden_folder_name(part)
            for part in file.relative_to(ROOT).parts[:-1]
        ):
            continue

        info = file.stat()

        files.append({
            "name": file.name,
            "path": file.relative_to(ROOT).as_posix(),
            "type": file.suffix.lower(),
            "size": info.st_size,
            "modified": info.st_mtime
        })

    files.sort(key=lambda x: x["path"].lower())
    return files


def find_library_folder(relative_text, allow_root=False):
    """Return a folder inside the library for a relative path, or None."""
    if not isinstance(relative_text, str):
        return None

    if relative_text == "":
        return ROOT if allow_root else None

    relative = Path(relative_text)
    path = (ROOT / relative).resolve()

    if (
        relative.is_absolute()
        or ".." in relative.parts
        or any(is_hidden_folder_name(part) for part in relative.parts)
        or path == ROOT
        or ROOT not in path.parents
        or not path.is_dir()
    ):
        return None

    return path


def valid_folder_name(name):
    return (
        isinstance(name, str)
        and name != ""
        and clean_filename(name) == name
        and not is_hidden_folder_name(name)
    )


def delete_folder_tree(folder):
    """Delete a folder with all its audio. Refuses (and deletes nothing) if
    anything other than audio, partial downloads or system junk is inside."""
    audio_files = []
    folders = []

    for current, dirs, files in os.walk(folder, followlinks=False):
        current_path = Path(current)

        for name in dirs:
            if (current_path / name).is_symlink():
                raise ImportFailed(
                    409, f'Folder contains a shortcut ("{name}"), so it was not deleted'
                )

        folders.append(current_path)

        for name in files:
            path = current_path / name
            lowered = name.lower()

            if path.is_symlink():
                raise ImportFailed(
                    409, f'Folder contains a shortcut ("{name}"), so it was not deleted'
                )

            if (
                path.suffix.lower() in AUDIO_TYPES
                or lowered in JUNK_FILES
                or lowered.startswith("._")
                or lowered.endswith(".part")
            ):
                audio_files.append(path)
            else:
                raise ImportFailed(
                    409,
                    f'Folder contains a non-audio file ("{name}"), so it was not deleted'
                )

    for path in audio_files:
        path.unlink()

    # Deepest folders first, so each one is empty by the time it's removed
    for path in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        path.rmdir()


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

    def parse_request(self):
        if not super().parse_request():
            return False

        if not request_host_allowed(self.headers.get("Host")):
            self.send_error(403, "Unknown host name")
            return False

        return True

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
        route = urlsplit(self.path).path

        # One request returns everything the page needs to start
        if route == "/api/library":
            self.send_json(200, {
                "files": list_audio_files(),
                "folders": list_folders()
            })
            return

        if route == "/api/files":
            self.send_json(200, list_audio_files())
            return

        if route == "/api/folders":
            self.send_json(200, list_folders())
            return

        super().do_GET()

    def do_POST(self):
        route = urlsplit(self.path)

        if route.path not in (
            "/api/import", "/api/rename", "/api/delete",
            "/api/import-zip", "/api/folder-create", "/api/folder-upload",
            "/api/folder-make", "/api/folder-rename", "/api/folder-delete"
        ):
            self.send_error(404)
            return

        origin = self.headers.get("Origin")

        if origin and not origin_allowed(origin):
            self.send_error(403, "Requests from other websites are not allowed")
            return

        if route.path == "/api/import":
            self.handle_import()
            return

        if route.path == "/api/delete":
            self.handle_delete()
            return

        if route.path == "/api/import-zip":
            self.handle_import_zip(parse_qs(route.query))
            return

        if route.path == "/api/folder-create":
            self.handle_folder_create()
            return

        if route.path == "/api/folder-upload":
            self.handle_folder_upload(parse_qs(route.query))
            return

        if route.path == "/api/folder-make":
            self.handle_folder_make()
            return

        if route.path == "/api/folder-rename":
            self.handle_folder_rename()
            return

        if route.path == "/api/folder-delete":
            self.handle_folder_delete()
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

    def send_json(self, code, payload):
        body = json.dumps(payload).encode("utf-8")

        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body_reader(self, limit):
        """Reader for the raw request body, after checking its declared size."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            raise ImportFailed(400, "Invalid request size")

        if length <= 0:
            raise ImportFailed(400, "Nothing was uploaded")

        if length > limit:
            raise ImportFailed(
                413, f"Upload is too large (limit {limit // (1024 * 1024)} MB)"
            )

        return BodyReader(self.rfile, length)

    def handle_import_zip(self, query):
        zip_name = Path(query.get("name", [""])[0]).name

        if not zip_name:
            self.send_error(400, "Missing zip name")
            return

        try:
            reader = self.body_reader(MAX_ZIP_SIZE)

            # Spool to disk so a big zip never has to fit in memory
            with tempfile.TemporaryFile(dir=ROOT) as temp:
                while True:
                    chunk = reader.read(64 * 1024)

                    if not chunk:
                        break

                    temp.write(chunk)

                folder, imported, skipped = import_zip(temp, zip_name)

        except ImportFailed as error:
            self.send_error(error.code, error.message)
            return
        except OSError:
            self.send_error(500, "Could not import the zip")
            return

        self.send_json(201, {
            "folder": folder,
            "imported": imported,
            "skipped": skipped
        })

    def handle_folder_create(self):
        try:
            data = self.read_json()

            if data is None:
                self.send_error(400, "Invalid request size")
                return

            name = data["name"]

            if not isinstance(name, str):
                raise TypeError("name")

        except (KeyError, ValueError, TypeError):
            self.send_error(400, "Invalid request")
            return

        try:
            folder = make_unique_folder(name)
        except OSError:
            self.send_error(500, "Could not create the folder")
            return

        self.send_json(201, {"folder": folder.name})

    def handle_folder_upload(self, query):
        folder_name = query.get("folder", [""])[0]
        filename = clean_filename(Path(query.get("name", [""])[0]).name)

        folder = ROOT / folder_name

        if (
            not folder_name
            or folder_name in {".", ".."}
            or Path(folder_name).name != folder_name
            or not folder.is_dir()
        ):
            self.send_error(400, "Invalid folder")
            return

        if (
            not filename
            or filename.startswith("._")
            or Path(filename).suffix.lower() not in AUDIO_TYPES
        ):
            self.send_error(400, "Unsupported audio format")
            return

        try:
            reader = self.body_reader(MAX_UPLOAD_SIZE)
            saved = store_audio(folder, filename, reader)
        except ImportFailed as error:
            self.send_error(error.code, error.message)
            return

        self.send_json(201, {"name": saved.name})

    def handle_folder_make(self):
        try:
            data = self.read_json()

            if data is None:
                self.send_error(400, "Invalid request size")
                return

            parent = find_library_folder(data["parent"], allow_root=True)
            name = data["name"]

        except (KeyError, ValueError, TypeError):
            self.send_error(400, "Invalid request")
            return

        if parent is None:
            self.send_error(400, "Invalid parent folder")
            return

        if not valid_folder_name(name):
            self.send_error(400, "Invalid folder name")
            return

        try:
            (parent / name).mkdir()
        except FileExistsError:
            self.send_error(409, "A folder with that name already exists")
            return
        except OSError:
            self.send_error(500, "Could not create the folder")
            return

        self.send_json(201, {"path": (parent / name).relative_to(ROOT).as_posix()})

    def handle_folder_rename(self):
        try:
            data = self.read_json()

            if data is None:
                self.send_error(400, "Invalid request size")
                return

            folder = find_library_folder(data["path"])
            name = data["name"]

        except (KeyError, ValueError, TypeError):
            self.send_error(400, "Invalid request")
            return

        if folder is None:
            self.send_error(400, "Invalid folder")
            return

        if not valid_folder_name(name):
            self.send_error(400, "Invalid folder name")
            return

        new_path = folder.with_name(name)

        try:
            if new_path.exists() and not new_path.samefile(folder):
                self.send_error(409, "A folder with that name already exists")
                return

            if new_path != folder:
                folder.rename(new_path)

        except OSError:
            self.send_error(500, "Could not rename the folder")
            return

        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def handle_folder_delete(self):
        try:
            data = self.read_json()

            if data is None:
                self.send_error(400, "Invalid request size")
                return

            folder = find_library_folder(data["path"])

        except (KeyError, ValueError, TypeError):
            self.send_error(400, "Invalid request")
            return

        if folder is None:
            self.send_error(400, "Invalid folder")
            return

        try:
            delete_folder_tree(folder)
        except ImportFailed as error:
            self.send_error(error.code, error.message)
            return
        except OSError:
            self.send_error(500, "Could not delete the folder")
            return

        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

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


# The private network a Chromebook's Linux container lives on
CHROMEBOOK_NETWORK = ipaddress.ip_network("100.115.92.0/24")


def chromebook_address():
    """This Linux container's own address (like 100.115.92.26) when running
    on a Chromebook, otherwise None."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            # Picks the outgoing network address; nothing is actually sent
            probe.connect(("203.0.113.1", 9))
            address = probe.getsockname()[0]
    except OSError:
        return None

    if ipaddress.ip_address(address) in CHROMEBOOK_NETWORK:
        return address

    return None


def library_url():
    """The address that works in the browser: the container's own address on
    a Chromebook (localhost often doesn't reach Linux there), else localhost."""
    address = chromebook_address()

    if address:
        return f"http://{address}:{PORT}"

    return f"http://localhost:{PORT}"


def open_library():
    """Open the library in the default browser: a new tab in the existing
    window, or a new window if the browser isn't open."""
    try:
        opened = webbrowser.open(library_url())
    except Exception:
        opened = False

    if not opened:
        print("Could not open a browser automatically. Open the link above yourself.")


class LibraryServer(ThreadingHTTPServer):
    # Allow a burst of connections to queue up instead of being refused
    request_queue_size = 128


if __name__ == "__main__":
    try:
        server = LibraryServer(
            (HOST, PORT),
            AudioHandler
        )
    except OSError:
        print(f"Port {PORT} is already in use. The server may already be running.")
        open_library()
        raise SystemExit(1)

    print("=" * 40)
    print("       AUDIO SERVER RUNNING")
    print("=" * 40)
    print(f"Library: http://localhost:{PORT}")

    address = chromebook_address()

    if address:
        print(f"On this Chromebook, use: http://{address}:{PORT}")

    if HOST != "127.0.0.1":
        print("Listening on all addresses: anything that can reach this "
              "computer's network can use the library.")

    print("Press CTRL+C to stop.")

    # Open in a thread so a slow browser launch never delays the server
    threading.Thread(target=open_library, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nAudio server stopped.")
        server.server_close()
