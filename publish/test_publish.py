# publish/test_publish.py
"""Checks of publish.py against a bucket that holds what the repository's
policy holds: a write must carry If-None-Match or, for a version list,
If-Match; nothing is deleted.

    python3 -m unittest discover -s publish
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import unittest
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Callable, Optional

import publish
from publish import Bucket, Denied, PublishError, Refused, Stored


class PolicyBucket:
    """A bucket in memory under the repository's policy."""

    def __init__(self, *, policy_holds: bool = True) -> None:
        self.objects: dict[str, bytes] = {}
        self.etags: dict[str, str] = {}
        self.writes: list[str] = []
        self.policy_holds = policy_holds
        # Called before a write lands: another publication at that moment.
        # It stays until it answers True.
        self.before_put: Optional[Callable[[str], bool]] = None

    def get(self, key: str) -> Optional[Stored]:
        if key not in self.objects:
            return None
        return Stored(self.objects[key], self.etags[key])

    def put(self, key: str, body: Path, *, if_none_match: bool = False, if_match: Optional[str] = None) -> None:
        if self.policy_holds:
            metadata = "/maven-metadata.xml" in key
            if not if_none_match and (not metadata or if_match is None):
                raise Denied(f"unconditional write to {key}")
        if self.before_put is not None and self.before_put(key):
            self.before_put = None
        if if_none_match and key in self.objects:
            raise Refused("PreconditionFailed")
        if if_match is not None and self.etags.get(key) != if_match:
            raise Refused("PreconditionFailed")
        self.store(key, body.read_bytes())

    def store(self, key: str, body: bytes) -> None:
        self.objects[key] = body
        self.etags[key] = '"' + hashlib.md5(body + key.encode()).hexdigest() + str(len(self.writes)) + '"'
        self.writes.append(key)

    def delete(self, key: str) -> None:
        if self.policy_holds:
            raise Denied(f"deletion of {key}")
        self.objects.pop(key, None)


def listed(bucket: PolicyBucket, artifact_path: str) -> list[str]:
    document = ElementTree.fromstring(bucket.objects[f"{artifact_path}/maven-metadata.xml"])
    return [v.text or "" for v in document.findall("versioning/versions/version")]


class PublishTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.layout = self.root / "layout"
        self.work = self.root / "work"
        self.work.mkdir()

    def tearDown(self) -> None:
        self.directory.cleanup()

    def lay_out(self, version: str, *, artifact: str = "library", jar: bytes = b"jar") -> None:
        base = self.layout / "dev/gabion" / artifact / version
        base.mkdir(parents=True, exist_ok=True)
        (base / f"{artifact}-{version}.jar").write_bytes(jar)
        (base / f"{artifact}-{version}.pom").write_bytes(b"<project/>")
        (base / f"{artifact}-{version}.module").write_bytes(b"{}")

    def run_publish(self, bucket: PolicyBucket) -> None:
        sums = self.work / f"sums-{len(bucket.writes)}"
        publish.publish(bucket, publish.read_layout(self.layout, sums), self.work)  # type: ignore[arg-type]

    def check_metadata_sums(self, bucket: PolicyBucket, artifact_path: str) -> None:
        body = bucket.objects[f"{artifact_path}/maven-metadata.xml"]
        for checksum in publish.CHECKSUMS:
            self.assertEqual(
                bucket.objects[f"{artifact_path}/maven-metadata.xml.{checksum}"].decode(),
                hashlib.new(checksum, body).hexdigest(),
            )

    def test_a_version_is_published_whole_and_listed_last(self) -> None:
        self.lay_out("1.0")
        bucket = PolicyBucket()
        self.run_publish(bucket)

        files = [k for k in bucket.writes if "maven-metadata" not in k]
        self.assertEqual(len(files), 3 * 5)
        for name in ("library-1.0.jar", "library-1.0.pom", "library-1.0.module"):
            key = f"dev/gabion/library/1.0/{name}"
            for checksum in publish.CHECKSUMS:
                self.assertEqual(
                    bucket.objects[f"{key}.{checksum}"].decode(),
                    hashlib.new(checksum, bucket.objects[key]).hexdigest(),
                )
        self.assertEqual(files[-2:], ["dev/gabion/library/1.0/library-1.0.module", "dev/gabion/library/1.0/library-1.0.pom"])
        first_list = bucket.writes.index("dev/gabion/library/maven-metadata.xml")
        self.assertTrue(all(k.startswith("dev/gabion/library/maven-metadata") for k in bucket.writes[first_list:]))
        self.assertEqual(listed(bucket, "dev/gabion/library"), ["1.0"])
        self.check_metadata_sums(bucket, "dev/gabion/library")

    def test_a_publication_run_again_writes_nothing(self) -> None:
        self.lay_out("1.0")
        bucket = PolicyBucket()
        self.run_publish(bucket)
        written = list(bucket.writes)
        self.run_publish(bucket)
        self.assertEqual(bucket.writes, written)

    def test_a_publication_that_stopped_half_way_is_finished_by_running_it_again(self) -> None:
        self.lay_out("1.0")
        bucket = PolicyBucket()
        jar = "dev/gabion/library/1.0/library-1.0.jar"
        bucket.store(jar, b"jar")
        self.run_publish(bucket)
        self.assertEqual(bucket.writes.count(jar), 1)
        self.assertEqual(listed(bucket, "dev/gabion/library"), ["1.0"])

    def test_a_published_file_is_never_replaced(self) -> None:
        self.lay_out("1.0")
        bucket = PolicyBucket()
        self.run_publish(bucket)
        self.lay_out("1.0", jar=b"another jar")
        with self.assertRaisesRegex(PublishError, "published already, with other content"):
            self.run_publish(bucket)
        self.assertEqual(bucket.objects["dev/gabion/library/1.0/library-1.0.jar"], b"jar")

    def test_a_new_version_joins_the_list(self) -> None:
        bucket = PolicyBucket()
        self.lay_out("1.0")
        self.run_publish(bucket)
        self.directory.cleanup()
        self.setUp()
        self.lay_out("1.1")
        self.run_publish(bucket)
        self.assertEqual(listed(bucket, "dev/gabion/library"), ["1.0", "1.1"])
        document = ElementTree.fromstring(bucket.objects["dev/gabion/library/maven-metadata.xml"])
        self.assertEqual(document.findtext("versioning/latest"), "1.1")
        self.assertEqual(document.findtext("versioning/release"), "1.1")
        self.check_metadata_sums(bucket, "dev/gabion/library")

    def test_two_publications_at_once_keep_both_versions(self) -> None:
        bucket = PolicyBucket()
        self.lay_out("1.0")
        self.run_publish(bucket)
        self.directory.cleanup()
        self.setUp()
        self.lay_out("1.2")

        def other_publication(key: str) -> bool:
            if key != "dev/gabion/library/maven-metadata.xml":
                return False
            stored = bucket.get(key)
            assert stored is not None
            bucket.store(key, stored.body.replace(b"</versions>", b"  <version>1.1</version>\n    </versions>"))
            return True

        bucket.before_put = other_publication
        self.run_publish(bucket)
        self.assertEqual(listed(bucket, "dev/gabion/library"), ["1.0", "1.1", "1.2"])
        self.check_metadata_sums(bucket, "dev/gabion/library")

    def test_stale_checksums_of_the_list_are_brought_in_line(self) -> None:
        bucket = PolicyBucket()
        self.lay_out("1.0")
        self.run_publish(bucket)
        bucket.store("dev/gabion/library/maven-metadata.xml.sha1", b"0" * 40)
        self.run_publish(bucket)
        self.check_metadata_sums(bucket, "dev/gabion/library")

    def test_nothing_is_published_into_a_bucket_whose_policy_does_not_hold(self) -> None:
        self.lay_out("1.0")
        bucket = PolicyBucket(policy_holds=False)
        with self.assertRaisesRegex(PublishError, "without If-None-Match"):
            self.run_publish(bucket)
        self.assertEqual(bucket.writes, ["dev/gabion/library/.publication-check"])

    def test_a_copy_keeps_its_signatures_and_checksums(self) -> None:
        base = self.layout / "dev/gabion/library/1.0"
        base.mkdir(parents=True)
        jar = base / "library-1.0.jar"
        jar.write_bytes(b"jar")
        (base / "library-1.0.jar.asc").write_bytes(b"signature")
        (base / "library-1.0.jar.sha1").write_bytes(hashlib.sha1(b"jar").hexdigest().encode() + b"  library-1.0.jar\n")
        (base / "library-1.0.pom").write_bytes(b"<project/>")
        bucket = PolicyBucket()
        self.run_publish(bucket)
        key = "dev/gabion/library/1.0/library-1.0.jar"
        self.assertEqual(bucket.objects[f"{key}.sha1"], (base / "library-1.0.jar.sha1").read_bytes())
        self.assertEqual(bucket.objects[f"{key}.asc"], b"signature")
        self.assertNotIn(f"{key}.asc.sha1", bucket.objects)

    def test_the_layout_is_judged_before_anything_is_written(self) -> None:
        cases: dict[str, Callable[[], None]] = {
            "does not match": lambda: (
                self.lay_out("1.0"),
                (self.layout / "dev/gabion/library/1.0/library-1.0.jar.sha1").write_text("0" * 40),
            ),
            "one version of an artifact": lambda: (self.lay_out("1.0"), self.lay_out("1.1")),
            "snapshot": lambda: self.lay_out("1.0-SNAPSHOT"),
            "not named": lambda: (
                self.lay_out("1.0"),
                (self.layout / "dev/gabion/library/1.0/other-1.0.jar").write_bytes(b""),
            ),
            "checksum of a file": lambda: (
                self.lay_out("1.0"),
                (self.layout / "dev/gabion/library/1.0/library-1.0-sources.jar.sha1").write_text("0" * 40),
            ),
        }
        for reason, make in cases.items():
            with self.subTest(reason):
                self.directory.cleanup()
                self.setUp()
                make()
                with self.assertRaisesRegex(PublishError, reason):
                    publish.read_layout(self.layout, self.work / "sums")

    def test_the_list_of_the_build_directory_is_not_published(self) -> None:
        self.lay_out("1.0")
        (self.layout / "dev/gabion/library/maven-metadata.xml").write_bytes(b"<metadata/>")
        (self.layout / "dev/gabion/library/maven-metadata.xml.sha1").write_bytes(b"0" * 40)
        bucket = PolicyBucket()
        self.run_publish(bucket)
        self.assertEqual(listed(bucket, "dev/gabion/library"), ["1.0"])


class AwsCliTest(unittest.TestCase):
    """What the AWS CLI's answers mean to Bucket."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.bin = Path(self.directory.name)
        self.path = os.environ["PATH"]
        os.environ["PATH"] = f"{self.bin}{os.pathsep}{self.path}"

    def tearDown(self) -> None:
        os.environ["PATH"] = self.path
        self.directory.cleanup()

    def aws_answers(self, status: int, stderr: str = "", stdout: str = "") -> None:
        aws = self.bin / "aws"
        aws.write_text(f"#!/bin/sh\nprintf '%s' '{stdout}'\nprintf '%s\\n' '{stderr}' >&2\nexit {status}\n")
        aws.chmod(aws.stat().st_mode | stat.S_IEXEC)

    def test_answers(self) -> None:
        body = self.bin / "body"
        body.write_bytes(b"")
        bucket = Bucket("bucket")
        self.aws_answers(254, "An error occurred (PreconditionFailed) when calling the PutObject operation: At least one of the pre-conditions you specified did not hold")
        with self.assertRaises(Refused):
            bucket.put("k", body, if_none_match=True)
        self.aws_answers(254, "An error occurred (ConditionalRequestConflict) when calling the PutObject operation: x")
        with self.assertRaises(Refused):
            bucket.put("k", body, if_none_match=True)
        self.aws_answers(254, "An error occurred (AccessDenied) when calling the PutObject operation: x")
        with self.assertRaises(Denied):
            bucket.put("k", body)
        self.aws_answers(254, "An error occurred (NoSuchKey) when calling the GetObject operation: x")
        self.assertIsNone(bucket.get("k"))
        self.aws_answers(254, "An error occurred (InternalError) when calling the GetObject operation: x")
        with self.assertRaisesRegex(PublishError, "InternalError"):
            bucket.get("k")
        aws = self.bin / "aws"
        aws.write_text('#!/bin/sh\nfor last; do :; done\nprintf stored > "$last"\necho \'{"ETag": "\\"e1\\""}\'\n')
        self.assertEqual(bucket.get("k"), Stored(b"stored", '"e1"'))
        # A role that may list only its own paths is told 403 for a missing
        # key; its listing tells missing from forbidden.
        aws.write_text(
            '#!/bin/sh\ncase "$2" in\n'
            '  get-object) echo "An error occurred (AccessDenied) when calling the GetObject operation: x" >&2; exit 254 ;;\n'
            '  list-objects-v2) echo "$LISTING" ;;\nesac\n'
        )
        os.environ["LISTING"] = '{"KeyCount": 0}'
        self.assertIsNone(bucket.get("dev/gabion/library/maven-metadata.xml"))
        os.environ["LISTING"] = '{"Contents": [{"Key": "dev/gabion/library/maven-metadata.xml.md5"}]}'
        self.assertIsNone(bucket.get("dev/gabion/library/maven-metadata.xml"))
        os.environ["LISTING"] = '{"Contents": [{"Key": "dev/gabion/library/maven-metadata.xml"}]}'
        with self.assertRaises(Denied):
            bucket.get("dev/gabion/library/maven-metadata.xml")
        del os.environ["LISTING"]
        self.assertEqual(publish.content_type("a/b-1.jar"), "application/java-archive")
        self.assertEqual(publish.content_type("a/b-1.pom.sha1"), "text/plain")


if __name__ == "__main__":
    unittest.main()
