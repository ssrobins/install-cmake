#!/usr/bin/env python3

# pylint: disable=missing-module-docstring
# pylint: disable=missing-class-docstring
# pylint: disable=missing-function-docstring

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import zipfile
from bs4 import BeautifulSoup
from packaging import version
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
import requests


class TarExtractionError(Exception):
    """Specific error for unsafe tar archive contents."""


LATEST_JSON_URL = "https://cmake.org/files/LatestRelease/cmake-latest-files-v1.json"
DOWNLOAD_PAGE_URL = "https://cmake.org/download/"
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HTTP_TIMEOUT_SECONDS = 30
LOOKUP_BACKOFF_FACTOR = 2
ARCHIVE_BACKOFF_FACTOR = 10


def get_cmake_version(cmake_version_output):
    cmake_version = ""
    match = re.search(r"\d+\.\d+\.\d+(\-rc\d+)?", cmake_version_output)
    if match:
        cmake_version = match.group(0)
    return cmake_version


def make_retry_session(backoff_factor):
    """Return a requests session that retries transient connection and 5xx failures."""
    retry_strategy = Retry(
        total=3,
        backoff_factor=backoff_factor,
        status_forcelist=[500, 502, 503, 504],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    http = requests.Session()
    http.mount("https://", adapter)
    http.mount("http://", adapter)
    return http


def fetch_text(url, backoff_factor, headers=None):
    """Return the body of url as text. Raises requests.exceptions.RequestException on failure."""
    http = make_retry_session(backoff_factor)
    response = http.get(url, timeout=HTTP_TIMEOUT_SECONDS, headers=headers)
    response.raise_for_status()
    return response.text


def get_latest_version_from_json():
    """Return the latest stable CMake version from Kitware's JSON file, or "" on failure."""
    try:
        text = fetch_text(LATEST_JSON_URL, LOOKUP_BACKOFF_FACTOR)
        latest = json.loads(text)["version"]["string"]
    except (requests.exceptions.RequestException, ValueError, KeyError, TypeError):
        return ""
    if re.fullmatch(r"\d+\.\d+\.\d+", latest):
        return latest
    return ""


def get_cmake_platform():
    system = platform.system()
    machine = (platform.machine() or "").lower()
    if system == "Darwin":
        return "macos-universal", ".tar.gz", "CMake.app/Contents/bin"
    arch_map = {
        "x86_64": ("x86_64", "x86_64"),
        "amd64": ("x86_64", "x86_64"),
        "aarch64": ("aarch64", "arm64"),
        "arm64": ("aarch64", "arm64"),
    }
    if machine not in arch_map:
        raise RuntimeError(f"Unsupported architecture: {platform.machine()}")
    linux_arch, windows_arch = arch_map[machine]
    if system == "Linux":
        return f"linux-{linux_arch}", ".tar.gz", "bin"
    if system == "Windows":
        return f"windows-{windows_arch}", ".zip", "bin"
    raise RuntimeError(f"Unsupported platform: {system}")


class CMakeInstall:
    def __init__(self, cmake_version_raw, release_candidate):
        if release_candidate:
            self.release_candidate = True
        else:
            self.release_candidate = False
        if cmake_version_raw:
            cmake_version = get_cmake_version(cmake_version_raw)
            if cmake_version:
                self.version = cmake_version
            else:
                print(f"CMake version '{cmake_version_raw}' is not valid,", flush=True)
                print("it must be in the form of 3.24.3 or 3.25.0-rc4 for "
                    "release candidates.", flush=True)
                sys.exit(1)
        else:
            self.version = self.get_latest_cmake_version()

        self.cmake_url = "https://github.com/Kitware/CMake/releases"

        minimum_version = "3.20.0"
        # packaging.version doesn't accept the hyphen form for rc (e.g., 3.25.0-rc1),
        # so normalize to PEP 440 style just for the comparison.
        def _norm(v):
            return v.replace("-rc", "rc") if v else v
        if version.parse(_norm(self.version)) < version.parse(minimum_version):
            print(f"CMake version '{self.version}' is not supported, "
                f"the version must be {minimum_version} or higher.", flush=True)
            print("If you'd like to make a case for broader support, please post to:",
            flush=True)
            print("https://github.com/ssrobins/install-cmake/issues", flush=True)
            sys.exit(1)

        cmake_platform, cmake_archive_ext, cmake_binary_dir = get_cmake_platform()

        if cmake_platform == "windows-arm64":
            windows_arm_min = "3.24.0"
            if version.parse(_norm(self.version)) < version.parse(windows_arm_min):
                print(f"CMake version '{self.version}' is not available for Windows ARM64, "
                    f"the version must be {windows_arm_min} or higher.", flush=True)
                sys.exit(1)

        cmake_dir = f"cmake-{self.version}-{cmake_platform}"
        self.archive = f"{cmake_dir}{cmake_archive_ext}"
        self.url = f"{self.cmake_url}/download/v{self.version}/{self.archive}"
        self.script_path = os.path.dirname(os.path.realpath(__file__))
        self.path = os.path.join(self.script_path, cmake_dir, cmake_binary_dir)


    def suitable_release_found(self, release_string):
        release_found = False
        if ((self.release_candidate and "Release Candidate" in release_string) or
            ("Latest Release" in release_string)):
            release_found = True
        return release_found


    def get_latest_cmake_version(self):
        # The Kitware JSON file is the preferred source for the latest stable release.
        # Release candidates are not covered by it, so they still use the page scrape.
        if not self.release_candidate:
            json_version = get_latest_version_from_json()
            if json_version:
                return json_version
            print("Could not read the CMake latest release JSON, falling back to cmake.org.",
                flush=True)

        try:
            page = fetch_text(DOWNLOAD_PAGE_URL, LOOKUP_BACKOFF_FACTOR,
                headers={"User-Agent": USER_AGENT})
        except requests.exceptions.RequestException as error:
            print(f"Could not read {DOWNLOAD_PAGE_URL}", flush=True)
            print(error, flush=True)
            sys.exit(1)
        soup = BeautifulSoup(page, "html.parser")

        # Try to select the latest release candidate when requested
        if self.release_candidate:
            # Look for an <h2> that mentions "Release Candidate" and extract the version
            for h2 in soup.find_all("h2"):
                text = h2.get_text(strip=True)
                if "Release Candidate" in text:
                    match = re.search(r"(\d+\.\d+\.\d+(?:-rc\d+)?)", text)
                    if match:
                        return match.group(1)
            # Fallback: scan entire page for rc versions and pick the highest
            rc_versions = set(re.findall(r"\b(\d+\.\d+\.\d+-rc\d+)\b", page))
            if rc_versions:
                def rc_key(v):
                    m = re.match(r"(\d+)\.(\d+)\.(\d+)-rc(\d+)", v)
                    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0, 0)
                return sorted(rc_versions, key=rc_key, reverse=True)[0]
        # Fallback to the latest stable release
        latest_h2 = soup.find("h2", attrs={"id": "latest"})
        if latest_h2:
            match = re.search(r"(\d+\.\d+\.\d+)", latest_h2.get_text(strip=True))
            if match:
                return match.group(1)
        # As a last resort, return empty string which will cause a validation error upstream
        return ""


    def requested_cmake_is_different(self):
        cmake_version_output = subprocess.run(
            "cmake --version", shell=True, check=True, stdout=subprocess.PIPE)
        cmake_version_output = cmake_version_output.stdout.decode("utf-8")
        installed_cmake_version = get_cmake_version(cmake_version_output)
        if installed_cmake_version == self.version:
            print(f"Requested CMake {self.version} matches what's already installed", flush=True)
            return False
        print(f"Requested CMake is {self.version} while {installed_cmake_version} "
            "is currently installed", flush=True)
        return True


    def download(self):
        download_timeout_seconds = 10
        http = make_retry_session(ARCHIVE_BACKOFF_FACTOR)

        try:
            print(f"Downloading {self.url}", flush=True)
            request = http.get(self.url, timeout=download_timeout_seconds, stream=True)
            request.raise_for_status()
        except requests.exceptions.RequestException as error:
            print("Download failed", flush=True)
            print(f"Check {self.cmake_url} to make sure you have a valid version")
            print(error, flush=True)
            sys.exit(1)

        with open(self.archive, 'wb') as cmake_zip:
            cmake_zip.write(request.content)


    def extract(self):
        print(f"Extracting {self.archive} to {self.script_path}", flush=True)
        if "tar" in self.archive:
            try:
                with tarfile.open(f"{self.archive}", "r:gz") as cmake_tar:
                    base = os.path.abspath(self.script_path)

                    def _is_within(base_dir, target_path):
                        try:
                            return os.path.commonpath([base_dir, target_path]) == base_dir
                        except ValueError:
                            # Raised if paths are on different drives on Windows
                            return False

                    def _validate_member(member: tarfile.TarInfo):
                        name = member.name
                        # Disallow absolute paths and Windows drive-absolute paths
                        if os.path.isabs(name) or re.match(r"^[A-Za-z]:[\\/]", name):
                            raise TarExtractionError(f"Absolute path in tar member: {name}")

                        member_path = os.path.abspath(
                            os.path.join(base, name)
                        )
                        if not _is_within(base, member_path):
                            raise TarExtractionError(
                                f"Path traversal detected in tar member: {name}"
                            )

                        # Disallow links that escape base directory
                        # or use absolute or drive-relative targets
                        if member.issym() or member.islnk():
                            link_target = member.linkname or ""
                            # Reject absolute and drive-relative link targets
                            if (os.path.isabs(link_target)
                                    or re.match(r"^[A-Za-z]:", link_target)):
                                msg = (
                                    "Absolute or drive-relative link target not allowed: "
                                    + str(name) + " -> " + str(link_target)
                                )
                                raise TarExtractionError(msg)
                            # Resolve relative link target against the member's directory
                            link_target = os.path.abspath(
                                os.path.join(
                                    os.path.dirname(member_path),
                                    link_target
                                )
                            )
                            if not _is_within(base, link_target):
                                msg = (
                                    "Link target escapes extraction directory: "
                                    + str(name)
                                    + " -> "
                                    + str(member.linkname)
                                )
                                raise TarExtractionError(msg)

                    members = cmake_tar.getmembers()
                    for m in members:
                        _validate_member(m)
                    cmake_tar.extractall(path=base, members=members)
            except TarExtractionError as e:
                print(f"Security error extracting tar archive: {e}", flush=True)
                print("The archive contains unsafe paths or links.", flush=True)
                sys.exit(1)
        elif "zip" in self.archive:
            with zipfile.ZipFile(f"{self.archive}", 'r') as cmake_zip:
                cmake_zip.extractall(path=self.script_path)
        else:
            print(f"Unsupported archive: {self.archive}", flush=True)
            sys.exit(1)
        subprocess.run(os.path.join(self.path, "cmake --version"), shell=True, check=True)

        try:
            if os.path.exists(self.archive):
                os.remove(self.archive)
        except OSError:
            pass


    def set_path(self):
        if "GITHUB_PATH" in os.environ:
            print(f"Write CMake path, {self.path}, to {os.environ['GITHUB_PATH']}", flush=True)
            with open(os.environ["GITHUB_PATH"], "a", encoding="utf-8") as envfile:
                envfile.write(self.path)


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--version",
        help="CMake version in the form of 3.24.3 or 3.25.0-rc4 for "
            "release candidates", required=False
    )
    parser.add_argument("--rc",
        action="store_true",
        required=False,
        help="Consider a release candidate when selecting the latest version"
    )
    parser.add_argument("--test",
        action="store_true",
        required=False,
        help="Run unit tests"
    )

    cmake_args = parser.parse_args()

    if cmake_args.test:
        subprocess.run(os.path.join(os.path.dirname(__file__),
            "install_cmake_tests.py"), shell=True, check=True)

    cmake_install = CMakeInstall(cmake_args.version, cmake_args.rc)
    if cmake_install.requested_cmake_is_different():
        cmake_install.download()
        cmake_install.extract()
        cmake_install.set_path()
    else:
        print("Skipping install", flush=True)

if __name__ == "__main__":
    main()
