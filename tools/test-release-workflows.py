#!/usr/bin/env python3
"""Contract test for the node release workflows.

Two workflows ship this fork's binaries: `release-linux.yml` for the Linux node
and `build.yaml` for the Windows installer. Both can only be tried out by
spending a runner, and a silent mistake there means no release at all, so the
parts that have to stay true are pinned here.

Deliberately no PyYAML: the runner image does not guarantee it, and everything
worth checking is visible in the plain text.

Run with:  python3 -I tools/test-release-workflows.py
"""

import pathlib
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"

failures = []


def check(name, condition, detail=""):
    if condition:
        print(f"ok   {name}")
    else:
        print(f"FAIL {name}{': ' + detail if detail else ''}")
        failures.append(name)


def block(text, start, end=None):
    a = text.find(start)
    if a < 0:
        return ""
    if end is None:
        return text[a:]
    b = text.find(end, a + len(start))
    return text[a:b] if b > 0 else text[a:]


def test_linux():
    path = WORKFLOWS / "release-linux.yml"
    if not path.exists():
        check("release-linux.yml exists", False)
        return
    text = path.read_text()
    on_block = block(text, "\non:", "\npermissions:")

    check("linux: triggers on a v* tag", "v*" in on_block)
    check("linux: triggers on the default branch", "fork-main" in on_block)
    check("linux: triggers manually", "workflow_dispatch:" in on_block)

    decide = block(text, "\n  decide:", "\n  build-linux:")
    check("linux: derives the version from CMakeLists", "CLIENT_VERSION_MAJOR" in decide)
    check("linux: has a build gate", "build=false" in decide,
          "an ordinary push must not pay for a depends build")
    check("linux: the gate also checks tags", "refs/tags/$tag" in decide,
          "v4.0.6 is already a tag on upstream's commit; a release-only check "
          "would publish fork binaries under a tag that points at other code")
    check("linux: keeps a pre-release tag manual", "INPUT_TAG" in decide,
          "the manual tag input has to win over the derived one")

    build = text[text.find("\n  build-linux:"):]
    check("linux: respects the gate", "needs.decide.outputs.build == 'true'" in build)
    check("linux: builds the static variant through depends", "depends/built" in build,
          "the app integration tests download the static asset")
    check("linux: packages elektrond and elektron-cli",
          "elektrond" in build and "elektron-cli" in build)
    check("linux: verifies the binary runs", "--version" in build)
    check("linux: writes checksums", "SHA256SUMS" in build)
    check("linux: attaches to a release", "gh release" in build)
    check("linux: stays a pre-release", "--prerelease" in build,
          "the app CI asset must not become the project's latest release")


def test_windows():
    path = WORKFLOWS / "build.yaml"
    if not path.exists():
        check("build.yaml exists", False)
        return
    text = path.read_text()
    on_block = block(text, "\non:", "\npermissions:")

    check("windows: triggers on a v* tag", "v*" in on_block)
    check("windows: triggers on the default branch", "fork-main" in on_block)
    check("windows: triggers manually", "workflow_dispatch:" in on_block)

    check("windows: has a build gate", "build=false" in text,
          "an ordinary push must not pay for a depends build")
    check("windows: the gate also checks tags", 'refs/tags/$TAG' in text,
          "v4.0.6 is already a tag on upstream's commit; a release-only check "
          "would publish fork binaries under a tag that points at other code")
    check("windows: the checkout fetches tags", "fetch-tags: true" in text,
          "the tag check needs the tag refs in the runner's clone")
    check("windows: builds through the mingw depends toolchain",
          "x86_64-w64-mingw32" in text)
    check("windows: writes an NSIS installer", "NSIS" in text)
    check("windows: writes a portable zip", "portable.zip" in text)
    check("windows: atttaches to a release", "action-gh-release" in text)
    check("windows: sets an explicit tag", "tag_name:" in text,
          "the automatic path has no tag ref to fall back to")

    # A manual dispatch skips the gate, so without a guard it publishes
    # unconditionally. That is how a throwaway test run would put half a
    # release on the project page.
    check("windows: a manual dispatch can be a dry run", "dry_run" in on_block,
          "workflow_dispatch has to offer a way not to publish")
    release_if = block(text, "- name: Create GitHub Release", "env:")
    check("windows: a dry run does not publish", "inputs.dry_run" in release_if,
          "a dispatch would otherwise publish without asking")
    check("windows: the dry run defaults to on", "default: true" in on_block,
          "the safe value has to be the default")

    # Both workflows attach to the same release. A shared checksum file name plus
    # `overwrite_files: true` means the last platform to finish deletes the other
    # platform's checksums, and the published file then covers half the release.
    linux = (WORKFLOWS / "release-linux.yml").read_text()
    check("windows: writes checksums", "SHA256SUMS-windows" in text,
          "the Windows assets need their own checksum file")
    check("windows: uploads its checksum file",
          "SHA256SUMS-windows.txt" in text.split("Create GitHub Release")[-1],
          "a checksum file that is not attached is not published")
    # Measured locally: 'sha256sum ./*.exe ./*.zip' aborts with
    # "No such file or directory" when the installer is missing, and
    # 'Rename installer' tolerates a missing installer on purpose. The failure
    # would land after the whole depends build.
    checksums = block(text, "- name: Write checksums", "- name: Upload installer")
    # Against the code only: the comment above mentions nullglob, which would
    # make the check pass even after the shopt line is gone.
    checksum_code = "\n".join(
        line for line in checksums.splitlines() if not line.lstrip().startswith("#")
    )
    check("windows: a missing installer does not abort the checksums",
          "shopt -s nullglob" in checksum_code,
          "sha256sum on a glob that matches nothing exits non-zero")
    check("windows: no assets at all is still an error",
          "exit 1" in checksum_code,
          "an empty checksum file would be published silently")

    check("windows: does not overwrite the Linux checksums",          "SHA256SUMS.txt" not in "\n".join(
              line for line in text.splitlines() if not line.lstrip().startswith("#")
          ).replace("SHA256SUMS-windows.txt", ""),
          "release-linux.yml owns SHA256SUMS.txt; a second file with that name "
          "replaces the Linux sums via overwrite_files")
    check("linux: keeps the shared checksum name", "SHA256SUMS.txt" in linux,
          "the apps fetch this file by name")

    # The gate has to run before the expensive steps, otherwise it saves nothing.
    order = [
        ("gate", text.find("Decide whether this version needs a build")),
        ("deps", text.find("Install build dependencies")),
        ("depends build", text.find("Build depends")),
        ("compile", text.find("cmake --build build")),
    ]
    positions = [pos for _, pos in order if pos >= 0]
    check("windows: the gate runs before the build", positions == sorted(positions),
          "a late gate still installs packages and builds depends")

    # Measured on run 49070578458: the gate said build=false, every build step
    # was skipped, but 'Install build dependencies' still ran apt-get. A step
    # without the guard costs minutes on every ordinary push.
    steps = yaml.safe_load(text)["jobs"]["build-windows"]["steps"]
    gate_guarded = {"Install build dependencies", "Cache depends",
                    "Build depends", "Configure (CMake)", "Build",
                    "Write checksums", "Upload installer"}
    unguarded = [
        s.get("name") for s in steps
        if s.get("name") in gate_guarded and "steps.gate.outputs.build" not in (s.get("if") or "")
    ]
    check("windows: every expensive step honours the gate", not unguarded,
          f"unguarded: {unguarded}")


def main():
    test_linux()
    test_windows()

    if failures:
        print(f"\n{len(failures)} check(s) failed")
        return 1
    print("\nthe release workflow contracts hold")
    return 0


if __name__ == "__main__":
    sys.exit(main())
