"""Rebuild the pinned Android 16 runtime archive from a local SDK image."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import mmap
import os
import struct
import tarfile
import tempfile
import zipfile
from pathlib import Path

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
    xp2p_runtime_bootstrap as runtime,
)

SDK_URL = (
    "https://dl.google.com/android/repository/sys-img/android/arm64-v8a-36_r02.zip"
)
SDK_SIZE = 810_736_863
SDK_SHA256 = "c6194eb8ace128b174ea86b5fbc0c78204147123b3b5ce6d0e3d615a06ad31d1"
SDK_VENDOR_SHA1 = "62ad6714df790f89c8a8ad32552ffe20bb16fe87"
SYSTEM_OFFSET = 3_145_728
SYSTEM_LENGTH = 940_404_736
SOURCE_PATHS = {
    "bin/linker64": "bin/linker64",
    "lib/bionic/libc.so": "lib64/bionic/libc.so",
    "lib/bionic/libm.so": "lib64/bionic/libm.so",
    "lib/bionic/libdl.so": "lib64/bionic/libdl.so",
    "lib/ld-android.so": "system/lib64/ld-android.so",
    "lib/libc++.so": "system/lib64/libc++.so",
    "lib/liblog.so": "system/lib64/liblog.so",
    "lib/libz.so": "system/lib64/libz.so",
}


def _read_runtime_files(sdk: zipfile.ZipFile, scratch: Path) -> dict[str, bytes]:
    """Read the fixed extent and the nested runtime APEX without extracting the ZIP."""
    with (
        tempfile.TemporaryFile(dir=scratch) as partition,
        sdk.open("arm64-v8a/system.img") as system_image,
    ):
        system_image.seek(SYSTEM_OFFSET)
        remaining = SYSTEM_LENGTH
        while remaining:
            block = system_image.read(min(remaining, 1024 * 1024))
            if not block:
                raise ValueError("The Android system partition is truncated.")
            partition.write(block)
            remaining -= len(block)
        partition.flush()

        with mmap.mmap(partition.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
            system = runtime._ExtFilesystem(mapped)
            apex_bytes = system.read_file("system/apex/com.android.runtime.apex")
            with zipfile.ZipFile(io.BytesIO(apex_bytes)) as apex:
                payload = runtime._ExtFilesystem(apex.read("apex_payload.img"))
            return {
                name: (system if source.startswith("system/") else payload).read_file(
                    source
                )
                for name, source in SOURCE_PATHS.items()
            }


def _load_alignments(data: bytes) -> list[int]:
    """Read the ELF64 PT_LOAD alignments recorded in the archive provenance."""
    program_offset = struct.unpack_from("<Q", data, 32)[0]
    entry_size, count = struct.unpack_from("<HH", data, 54)
    offsets = range(program_offset, program_offset + count * entry_size, entry_size)
    return [
        struct.unpack_from("<Q", data, offset + 48)[0]
        for offset in offsets
        if struct.unpack_from("<I", data, offset)[0] == 1
    ]


def _bundle_bytes(files: dict[str, bytes], notice: bytes) -> bytes:
    provenance_files = []
    members = []
    for name, source in SOURCE_PATHS.items():
        data = files[name]
        _, expected, mode = runtime.LARGE_PAGE_AOSP_RUNTIME_FILES[name]
        digest = hashlib.sha256(data).hexdigest()
        if digest != expected:
            raise ValueError(f"{name} does not match the pinned runtime file.")
        provenance_files.append(
            {
                "path": name,
                "bytes": len(data),
                "sha256": digest,
                "source": source,
                "load_alignments": _load_alignments(data),
            }
        )
        members.append((name, data, mode))

    provenance = {
        "source": SDK_URL,
        "package": "system-images;android-36;default;arm64-v8a",
        "revision": 2,
        "archive_sha256": SDK_SHA256,
        "archive_vendor_sha1": SDK_VENDOR_SHA1,
        "files": provenance_files,
    }
    # Preserve the CRLF provenance bytes used by the published archive.
    manifest = (json.dumps(provenance, indent=2) + "\n").replace("\n", "\r\n").encode()
    members.append(("NOTICE.txt", notice, 0o644))
    members.append(("provenance.json", manifest, 0o644))
    output = io.BytesIO()
    with (
        gzip.GzipFile(
            fileobj=output, mode="wb", mtime=0, filename="", compresslevel=9
        ) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for name, data, mode in sorted(members):
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            entry.mode = mode
            archive.addfile(entry, io.BytesIO(data))
    return output.getvalue()


def rebuild(sdk_zip: Path, output: Path) -> None:
    """Verify the SDK and rebuild the exact release archive."""
    if output.exists():
        raise FileExistsError(f"Output already exists: {output}")
    with sdk_zip.open("rb") as source:
        if (
            sdk_zip.stat().st_size != SDK_SIZE
            or hashlib.file_digest(source, "sha256").hexdigest() != SDK_SHA256
        ):
            raise ValueError("The SDK ZIP must match the pinned Android 16 r02 image.")
        source.seek(0)
        with zipfile.ZipFile(source) as sdk:
            files = _read_runtime_files(sdk, output.parent)
            bundle = _bundle_bytes(files, sdk.read("arm64-v8a/NOTICE.txt"))

    digest = hashlib.sha256(bundle).hexdigest()
    if digest != runtime.LARGE_PAGE_AOSP_BUNDLE_SHA256:
        raise ValueError(f"Rebuilt archive SHA-256 differs from the release: {digest}")
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        staged = Path(scratch) / "runtime.tar.gz"
        staged.write_bytes(bundle)
        os.link(staged, output)


def main() -> None:
    """Run the local archive builder."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sdk_zip", type=Path, help="Local Android 16 r02 SDK image ZIP")
    parser.add_argument("output", type=Path, help="New archive path")
    args = parser.parse_args()
    try:
        rebuild(args.sdk_zip, args.output)
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        parser.error(str(error))
    print(f"{runtime.LARGE_PAGE_AOSP_BUNDLE_SHA256}  {args.output}")


if __name__ == "__main__":
    main()
