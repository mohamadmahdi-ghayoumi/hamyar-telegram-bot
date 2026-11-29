"""Set the profile of the expected Telegram bot without printing its token."""

import argparse
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def read_token(env_path):
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        if line.startswith("TELEGRAM_BOT_TOKEN="):
            return line.partition("=")[2].strip().strip('"\'')
    raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")


def call(base, method, fields=None, file_path=None):
    fields = fields or {}
    if file_path is None:
        body = urllib.parse.urlencode(fields).encode("utf-8")
        content_type = "application/x-www-form-urlencoded"
    else:
        boundary = "profile-" + secrets.token_hex(16)
        chunks = []
        for key, value in fields.items():
            chunks.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, key, value)).encode("utf-8"))
        chunks.append(("--%s\r\nContent-Disposition: form-data; name=\"profile_image\"; filename=\"hadi_profile.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n" % boundary).encode("utf-8"))
        chunks.append(file_path.read_bytes())
        chunks.append(("\r\n--%s--\r\n" % boundary).encode("ascii"))
        body = b"".join(chunks)
        content_type = "multipart/form-data; boundary=" + boundary
    request = urllib.request.Request(base + method, data=body, headers={"Content-Type": content_type})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        try:
            detail = json.load(error)
            raise RuntimeError("Telegram API: " + str(detail.get("description", "HTTP error")))
        except ValueError:
            raise RuntimeError("Telegram API HTTP error: " + str(error.code))
    except urllib.error.URLError:
        raise RuntimeError("Could not connect to Telegram API")
    if not result.get("ok"):
        raise RuntimeError("Telegram API: " + str(result.get("description", "unknown error")))
    return result["result"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--photo", type=Path, required=True)
    parser.add_argument("--expected-username", default="haamyaar_bot")
    args = parser.parse_args()
    token = read_token(args.env)
    base = "https://api.telegram.org/bot" + token + "/"
    bot = call(base, "getMe")
    username = bot.get("username", "")
    print("Bot:", "@" + username)
    if username.lower() != args.expected_username.lower():
        raise RuntimeError("Bot username does not match the expected bot; no changes made")
    if args.photo.suffix.lower() not in (".jpg", ".jpeg"):
        raise RuntimeError("Telegram requires a JPEG profile photo")
    for language_code in ("", "fa", "en"):
        call(base, "setMyName", {"name": "هادی", "language_code": language_code})
        print("Name set:", language_code or "default")
    photo = json.dumps({"type": "static", "photo": "attach://profile_image"})
    call(base, "setMyProfilePhoto", {"photo": photo}, args.photo)
    print("Profile photo set")
    for language_code in ("", "fa", "en"):
        name = call(base, "getMyName", {"language_code": language_code})
        print("Verified name:", language_code or "default", name.get("name"))


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        raise SystemExit(str(error))
