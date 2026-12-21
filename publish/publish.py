#!/usr/bin/env python3
# publish/publish.py
"""Publishes a Maven layout into the repository's bucket.

    publish.py --bucket <bucket> <layout directory>
    publish.py --dry-run <layout directory>

The layout directory is what a build lays out for a Maven repository —
<group path>/<artifact>/<version>/<artifact>-<version>[-<classifier>].<ext>
— as Gradle's maven-publish writes it into a directory repository, or as a
release recipe writes it by hand. One version of each artifact per
publication.

What the bucket's policy holds (template.yaml) decides how this writes:

- every file is written once, with If-None-Match: *. A file that is there
  already is compared with the one being published: the same bytes are
  passed over, so a publication that failed half-way is simply run again;
  other bytes stop the publication — a published file is never replaced,
  a changed library is a new version;
- the version list of each artifact (maven-metadata.xml) is written last,
  after every file of every artifact: a build that finds a version in the
  list finds its files. It is merged with the copy read from the bucket and
  written only over that copy (If-Match on its ETag, or If-None-Match for
  the first version), so two publications never lose each other's version.
  A version list in the layout itself is not published: it lists what the
  build's directory held, not what the repository holds.

Every file but a signature and a checksum gets its MD5, SHA-1, SHA-256 and
SHA-512 checksums; one the layout carries already is checked, not replaced.
Within a version the descriptors (.module, then .pom) go last, so that a
build which sees the descriptor finds what it describes.

Before anything is written the bucket is asked to take a write without the
condition and to delete; both must be refused. A bucket that takes either
does not hold what this repository promises, and nothing is published.

Needs Python 3 and the AWS CLI, signed in with a role that may read and
write the layout's paths in the bucket.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

CHECKSUMS = ("md5", "sha1", "sha256", "sha512")
METADATA = "maven-metadata.xml"
# Descriptors last, in the order a build reads them: Gradle reads the POM,
# finds in it that a module file exists, and reads that.
DESCRIPTOR_ORDER = {".module": 1, ".pom": 2}
CONTENT_TYPES = {
    ".jar": "application/java-archive",
    ".pom": "application/xml",
    ".xml": "application/xml",
    ".module": "application/json",
    ".asc": "text/plain",
}
CHECK_KEY = ".publication-check"
ATTEMPTS = 20


class PublishError(Exception):
    pass


# -----------------------------------------------------------------------------
# The bucket.


class Refused(Exception):
    """The write's condition did not hold: the key is there (If-None-Match),
    or it changed since it was read (If-Match), or another write to it was
    going on at the same moment."""


class Denied(PublishError):
    """The bucket's policy, or the role, does not allow the request."""


@dataclass
class Stored:
    body: bytes
    etag: str


class Bucket:
    """The bucket, through the AWS CLI."""

    def __init__(self, name: str) -> None:
        self.name = name

    def get(self, key: str) -> Optional[Stored]:
        with tempfile.TemporaryDirectory() as work:
            target = Path(work) / "body"
            try:
                result = self._call(["get-object", "--key", key, str(target)], missing_is_none=True)
            except Denied:
                # S3 says 404 for a missing key only to a caller that may
                # list the bucket without a condition; a publishing role may
                # list its own paths only, and is told 403. Its listing says
                # whether the key is there.
                if self._listed(key):
                    raise
                return None
            if result is None:
                return None
            return Stored(target.read_bytes(), json.loads(result)["ETag"])

    def _listed(self, key: str) -> bool:
        result = self._call(["list-objects-v2", "--prefix", key, "--max-keys", "1"])
        contents = json.loads(result or "{}").get("Contents", [])
        return bool(contents) and contents[0].get("Key") == key

    def put(self, key: str, body: Path, *, if_none_match: bool = False, if_match: Optional[str] = None) -> None:
        arguments = ["put-object", "--key", key, "--body", str(body), "--content-type", content_type(key)]
        if if_none_match:
            arguments += ["--if-none-match", "*"]
        if if_match is not None:
            arguments += ["--if-match", if_match]
        self._call(arguments)

    def delete(self, key: str) -> None:
        self._call(["delete-object", "--key", key])

    def _call(self, arguments: list[str], *, missing_is_none: bool = False) -> Optional[str]:
        command = ["aws", "s3api", arguments[0], "--bucket", self.name, "--output", "json", *arguments[1:]]
        run = subprocess.run(command, capture_output=True, text=True)
        if run.returncode == 0:
            return run.stdout
        error = re.search(r"An error occurred \(([^)]+)\)", run.stderr)
        code = error.group(1) if error else ""
        if code in ("PreconditionFailed", "412", "ConditionalRequestConflict", "409"):
            raise Refused(code)
        if code in ("AccessDenied", "403"):
            raise Denied(run.stderr.strip())
        if missing_is_none and code in ("NoSuchKey", "404"):
            return None
        raise PublishError(f"aws s3api {' '.join(arguments[:3])}: {run.stderr.strip()}")


def content_type(key: str) -> str:
    name = key.rsplit("/", 1)[-1]
    for checksum in CHECKSUMS:
        if name.endswith("." + checksum):
            return "text/plain"
    return CONTENT_TYPES.get(os.path.splitext(name)[1], "application/octet-stream")


# -----------------------------------------------------------------------------
# The layout.


@dataclass
class Version:
    group_path: str
    artifact: str
    version: str
    # Key in the bucket -> file to write there.
    files: dict[str, Path]

    @property
    def artifact_path(self) -> str:
        return f"{self.group_path}/{self.artifact}"

    @property
    def group_id(self) -> str:
        return self.group_path.replace("/", ".")


def is_checksum(name: str) -> bool:
    return any(name.endswith("." + checksum) for checksum in CHECKSUMS)


def digest(algorithm: str, body: bytes) -> str:
    return hashlib.new(algorithm, body).hexdigest()


def read_layout(root: Path, sums: Path) -> list[Version]:
    """The versions in the layout, with the checksums each file lacks
    written into the directory sums."""
    versions: dict[tuple[str, str, str], Version] = {}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        relative = path.relative_to(root).as_posix()
        parts = relative.split("/")
        if parts[-1].startswith(METADATA):
            continue
        if len(parts) < 4:
            raise PublishError(f"{relative} is not <group>/<artifact>/<version>/<file>")
        group_path, artifact, version, name = "/".join(parts[:-3]), parts[-3], parts[-2], parts[-1]
        if not name.startswith(f"{artifact}-{version}"):
            raise PublishError(f"{relative} is not named {artifact}-{version}…: not a file of that version")
        if version.endswith("-SNAPSHOT"):
            raise PublishError(f"{relative}: a snapshot is never published here, only a version that stays")
        entry = versions.setdefault((group_path, artifact, version), Version(group_path, artifact, version, {}))
        entry.files[relative] = path

    by_artifact: dict[str, str] = {}
    for entry in versions.values():
        if entry.artifact_path in by_artifact:
            raise PublishError(
                f"{entry.artifact_path}: {by_artifact[entry.artifact_path]} and {entry.version} at once — "
                "one version of an artifact per publication"
            )
        by_artifact[entry.artifact_path] = entry.version
        add_checksums(entry, sums)
    if not versions:
        raise PublishError(f"{root} holds no file to publish")
    return list(versions.values())


def add_checksums(entry: Version, sums: Path) -> None:
    for key in [k for k in entry.files if not is_checksum(k)]:
        body = entry.files[key].read_bytes()
        for checksum in CHECKSUMS:
            if key.endswith(".asc"):
                continue
            expected = digest(checksum, body)
            given = entry.files.get(f"{key}.{checksum}")
            if given is not None:
                said = given.read_text(encoding="ascii").split()
                if not said or said[0].lower() != expected:
                    raise PublishError(f"{key}.{checksum} does not match {key}")
                continue
            target = sums / f"{key}.{checksum}"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(expected, encoding="ascii")
            entry.files[f"{key}.{checksum}"] = target
    for key in entry.files:
        if is_checksum(key) and key.rsplit(".", 1)[0] not in entry.files:
            raise PublishError(f"{key} is the checksum of a file the layout does not hold")


def upload_order(entry: Version) -> list[str]:
    def rank(key: str) -> tuple[int, str]:
        return (DESCRIPTOR_ORDER.get(os.path.splitext(key)[1], 0), key)

    return sorted(entry.files, key=rank)


# -----------------------------------------------------------------------------
# Publishing.


def check_policy(bucket: Bucket, entry: Version, work: Path) -> None:
    """The bucket refuses a write without the condition, and a deletion."""
    key = f"{entry.artifact_path}/{CHECK_KEY}"
    body = work / "check"
    body.write_bytes(b"")
    try:
        bucket.put(key, body)
    except Denied:
        pass
    else:
        raise PublishError(
            f"the bucket took a write to {key} without If-None-Match: its policy does not hold what the "
            "repository promises — a published file could be replaced. Nothing is published."
        )
    try:
        bucket.delete(key)
    except Denied:
        pass
    else:
        raise PublishError(f"the bucket took the deletion of {key}. Nothing is published.")
    print("the bucket refuses a write without its condition, and a deletion")


def put_once(bucket: Bucket, key: str, path: Path) -> None:
    for attempt in range(ATTEMPTS):
        try:
            bucket.put(key, path, if_none_match=True)
            print(f"published {key}")
            return
        except Refused:
            there = bucket.get(key)
            if there is None:
                # Another write to the key was going on and did not stay.
                time.sleep(min(2**attempt, 30) / 10)
                continue
            if there.body == path.read_bytes():
                print(f"already there, the same: {key}")
                return
            raise PublishError(
                f"{key} is published already, with other content. A published file is never replaced: "
                "a changed library is a new version."
            )
    raise PublishError(f"{key}: the bucket refused every write, and the file is not there")


def merged_metadata(stored: Optional[Stored], entry: Version, now: str) -> Optional[bytes]:
    """The version list with this version in it, or None when it is there."""
    versions: list[str] = []
    if stored is not None:
        try:
            document = ElementTree.fromstring(stored.body)
        except ElementTree.ParseError as error:
            raise PublishError(f"{entry.artifact_path}/{METADATA} in the bucket is not XML: {error}") from error
        group = document.findtext("groupId")
        artifact = document.findtext("artifactId")
        if (group, artifact) != (entry.group_id, entry.artifact):
            raise PublishError(f"{entry.artifact_path}/{METADATA} in the bucket is the list of {group}:{artifact}")
        versions = [v.text or "" for v in document.findall("versioning/versions/version")]
        if entry.version in versions:
            return None
    versions.append(entry.version)

    metadata = ElementTree.Element("metadata")
    ElementTree.SubElement(metadata, "groupId").text = entry.group_id
    ElementTree.SubElement(metadata, "artifactId").text = entry.artifact
    versioning = ElementTree.SubElement(metadata, "versioning")
    # As Maven and Gradle deploy: the version just published is the latest.
    ElementTree.SubElement(versioning, "latest").text = entry.version
    ElementTree.SubElement(versioning, "release").text = entry.version
    listed = ElementTree.SubElement(versioning, "versions")
    for version in versions:
        ElementTree.SubElement(listed, "version").text = version
    ElementTree.SubElement(versioning, "lastUpdated").text = now
    ElementTree.indent(metadata, space="  ")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ElementTree.tostring(metadata, encoding="utf-8") + b"\n"


def publish_metadata(bucket: Bucket, entry: Version, work: Path) -> None:
    """Merges the version into the artifact's list and brings the list's
    checksums in line with it, each write over the copy it read. A write
    refused because the copy changed starts over from a fresh read; the work
    is done when a read finds nothing to write."""
    key = f"{entry.artifact_path}/{METADATA}"
    body = work / "metadata"
    for attempt in range(ATTEMPTS):
        try:
            stored = bucket.get(key)
            merged = merged_metadata(stored, entry, datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"))
            if merged is not None:
                body.write_bytes(merged)
                if stored is None:
                    bucket.put(key, body, if_none_match=True)
                else:
                    bucket.put(key, body, if_match=stored.etag)
                print(f"listed {entry.version} in {key}")
                continue
            assert stored is not None
            written = False
            for checksum in CHECKSUMS:
                expected = digest(checksum, stored.body).encode("ascii")
                there = bucket.get(f"{key}.{checksum}")
                if there is not None and there.body.strip().lower() == expected:
                    continue
                body.write_bytes(expected)
                if there is None:
                    bucket.put(f"{key}.{checksum}", body, if_none_match=True)
                else:
                    bucket.put(f"{key}.{checksum}", body, if_match=there.etag)
                written = True
            if not written:
                print(f"{key} lists {entry.version}, its checksums match")
                return
        except Refused:
            print(f"{key} changed while it was written: read again")
            time.sleep(min(2**attempt, 30) / 10)
    raise PublishError(f"{key}: the list kept changing under every write")


def publish(bucket: Bucket, versions: list[Version], work: Path) -> None:
    check_policy(bucket, versions[0], work)
    for entry in versions:
        for key in upload_order(entry):
            put_once(bucket, key, entry.files[key])
    for entry in versions:
        publish_metadata(bucket, entry, work)


def main() -> int:
    parser = argparse.ArgumentParser(description="Publishes a Maven layout into the repository's bucket.")
    parser.add_argument("layout", type=Path, help="the directory the build laid the versions out in")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--bucket", help="the repository's bucket")
    target.add_argument("--dry-run", action="store_true", help="say what would be published; touch nothing")
    options = parser.parse_args()

    try:
        with tempfile.TemporaryDirectory() as work:
            versions = read_layout(options.layout, Path(work) / "sums")
            for entry in versions:
                print(f"{entry.group_id}:{entry.artifact}:{entry.version}")
                for key in upload_order(entry):
                    print(f"  {key}")
            if options.dry_run:
                return 0
            publish(Bucket(options.bucket), versions, Path(work))
    except PublishError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
