import argparse
import fnmatch
import hashlib
import logging
import os
import time
import urllib.parse
from threading import Lock

import requests
from pathvalidate import sanitize_filename


logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s][%(funcName)20s()][%(levelname)-8s]: %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger("GoFile")


# ---- NEW: dynamic token generation constants ----
# The hash is: sha256(f"{UA}::{LANG}::{accountToken}::{window}::{salt}")
# - UA and LANG MUST match the headers sent with every request, or the server rejects it.
# - window = unix_time // 14400  (rotates every 4 hours)
# - salt lives in gofile.io's wt.obf.js; override via env var if it rotates.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
LANGUAGE = "en-US"
WEBSITE_TOKEN_SALT = os.environ.get("GOFILE_WT_SALT", "9844d94d963d30")

BASE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": LANGUAGE,
}


class File:
    def __init__(self, link: str, dest: str):
        self.link = link
        self.dest = dest

    def __str__(self):
        return f"{self.dest} ({self.link})"


class Downloader:
    def __init__(self, token):
        self.token = token

    def get_download_link(self, file: File):
        # The API 'link' field is already a direct download URL.
        return file.link


class GoFileMeta(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        if cls not in cls._instances:
            cls._instances[cls] = super().__call__(*args, **kwargs)
        return cls._instances[cls]


class GoFile(metaclass=GoFileMeta):
    def __init__(self) -> None:
        self.token = ""
        self.wt = ""
        self.lock = Lock()

    def update_token(self) -> None:
        if self.token == "":
            r = requests.post(
                "https://api.gofile.io/accounts",
                headers=BASE_HEADERS,
                timeout=30,
            )
            data = r.json()
            if data["status"] == "ok":
                self.token = data["data"]["token"]
                logger.info(f"updated token: {self.token}")
            else:
                raise Exception(f"cannot get token: {data}")

    # ---- REPLACED: no more scraping global.js ----
    def update_wt(self) -> None:
        if self.wt == "":
            if not self.token:
                raise Exception("call update_token() before update_wt()")
            window = int(time.time()) // 14400
            raw = f"{USER_AGENT}::{LANGUAGE}::{self.token}::{window}::{WEBSITE_TOKEN_SALT}"
            self.wt = hashlib.sha256(raw.encode()).hexdigest()
            logger.info(f"computed wt: {self.wt}")

    def execute(self, dir: str, content_id: str = None, url: str = None,
                password: str = None, excludes: list[str] = None) -> None:
        files = self.get_files(dir, content_id, url, password, excludes)
        downloader = Downloader(token=self.token)
        for file in files:
            link = downloader.get_download_link(file)
            logger.info(f"Direct link for {file.dest}: {link}")

    def get_files(self, dir: str, content_id: str = None, url: str = None,
                  password: str = None, excludes: list[str] = None) -> list:
        if excludes is None:
            excludes = []
        files = list()
        if content_id is not None:
            self.update_token()
            self.update_wt()

            hash_password = hashlib.sha256(password.encode()).hexdigest() if password else ""

            headers = {
                **BASE_HEADERS,
                "Authorization": "Bearer " + self.token,
                "X-Website-Token": self.wt,          # send as header too
            }
            endpoint = (
                f"https://api.gofile.io/contents/{content_id}"
                f"?wt={self.wt}&cache=true&password={hash_password}"
            )
            data = requests.get(endpoint, headers=headers, timeout=30).json()

            if data["status"] != "ok":
                logger.error(f"api error: {data}")
                return files

            if data["data"].get("passwordStatus", "passwordOk") != "passwordOk":
                logger.error(f"invalid password: {data['data'].get('passwordStatus')}")
                return files

            if data["data"]["type"] == "folder":
                dirname = data["data"]["name"]
                dir = os.path.join(dir, sanitize_filename(dirname))
                for cid, child in data["data"]["children"].items():
                    if child["type"] == "folder":
                        # recurse with fresh wt if window rolled over
                        self.wt = ""
                        files.extend(self.get_files(
                            dir=dir, content_id=cid,
                            password=password, excludes=excludes,
                        ))
                    else:
                        filename = child["name"]
                        if not any(fnmatch.fnmatch(filename, p) for p in excludes):
                            files.append(File(
                                link=urllib.parse.unquote(child["link"]),
                                dest=urllib.parse.unquote(
                                    os.path.join(dir, sanitize_filename(filename))
                                ),
                            ))
            else:
                filename = data["data"]["name"]
                if not any(fnmatch.fnmatch(filename, p) for p in excludes):
                    files.append(File(
                        link=urllib.parse.unquote(data["data"]["link"]),
                        dest=urllib.parse.unquote(
                            os.path.join(dir, sanitize_filename(filename))
                        ),
                    ))
        elif url is not None:
            if url.startswith("https://gofile.io/d/"):
                files = self.get_files(
                    dir=dir, content_id=url.split("/")[-1],
                    password=password, excludes=excludes,
                )
            else:
                logger.error(f"invalid url: {url}")
        else:
            logger.error("invalid parameters")
        return files


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("-d", type=str, dest="dir", help="output directory")
    parser.add_argument("-p", type=str, dest="password", help="password")
    parser.add_argument("-e", action="append", dest="excludes", help="excluded files")
    args = parser.parse_args()
    out_dir = args.dir if args.dir is not None else "./output"
    GoFile().execute(
        dir=out_dir, url=args.url,
        password=args.password, excludes=args.excludes,
    )
