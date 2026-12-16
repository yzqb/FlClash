#!/usr/bin/env python3
"""Stable upstream snapshot -> arm64 APK -> verified draft -> public release."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

UPSTREAM = "concord-net/FlClash"
FORK = "yzqb/FlClash"
ANDROID = "{http://schemas.android.com/apk/res/android}"
IMPELLER = "io.flutter.embedding.android.EnableImpeller"
STABLE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def run(*args, cwd=None):
    result = subprocess.run([str(a) for a in args], cwd=cwd,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def api(path, missing=False):
    result = subprocess.run(["gh", "api", path], text=True, capture_output=True)
    if result.returncode:
        prefix = f"repos/{FORK}/releases/tags/"
        if "HTTP 404" in result.stderr and path.startswith(prefix):
            tag = path[len(prefix):]
            for page in range(1, 11):
                releases = api(f"repos/{FORK}/releases?per_page=100&page={page}")
                match = next((r for r in releases if r["tag_name"] == tag), None)
                if match:
                    return match
                if len(releases) < 100:
                    break
        if missing and "HTTP 404" in result.stderr:
            return None
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def patch_sources(repo):
    repo = Path(repo)
    path = repo / "lib/common/constant.dart"
    text = path.read_text(encoding="utf-8")
    repo_matches = list(re.finditer(r"^const repository = ['\"]([^'\"]+)['\"];$", text, re.M))
    if len(repo_matches) != 1:
        raise RuntimeError("Upstream changed the repository constant anchor in lib/common/constant.dart")
    current_repo = repo_matches[0][1]
    if current_repo != FORK and not re.fullmatch(r"[A-Za-z0-9_.-]+/FlClash", current_repo):
        raise RuntimeError(f"Unexpected upstream repository constant: {current_repo}")
    text = text[:repo_matches[0].start()] + f"const repository = '{FORK}';" + text[repo_matches[0].end():]
    edits = {path: text}
    path = repo / "android/app/src/main/AndroidManifest.xml"
    text = path.read_text(encoding="utf-8")
    app = ET.fromstring(text).find("application")
    if app is None:
        raise RuntimeError("Missing application element")
    entries = [e for e in app.findall("meta-data") if e.get(ANDROID + "name") == IMPELLER]
    if not entries:
        match = re.search(r"^[ \t]*<activity\b", text, re.M)
        if not match:
            raise RuntimeError("Missing activity insertion anchor")
        text = text[:match.start()] + (
            '        <meta-data android:name="' + IMPELLER + '" android:value="false" />\n'
        ) + text[match.start():]
    elif len(entries) != 1 or entries[0].get(ANDROID + "value") != "false":
        raise RuntimeError("Unexpected existing Impeller override; review upstream changes")
    edits[path] = text
    for path, contents in edits.items():
        path.write_text(contents, encoding="utf-8")
    check_sources(repo)


def require_in_lib(repo, needle, label):
    for path in (Path(repo) / "lib").rglob("*.dart"):
        if needle in path.read_text(encoding="utf-8"):
            return
    raise RuntimeError(f"Missing {label}")


def checksum_for(text, name):
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](?:\./)?(.+)", line.strip())
        if match and match[2] == name:
            return match[1].lower()
    return None


def check_sources(repo):
    repo = Path(repo)
    require_in_lib(repo, "const repository = 'yzqb/FlClash';", "fork update repository")
    require_in_lib(repo, "https://api.github.com/repos/$repository/releases/latest", "latest-release API URL")
    require_in_lib(repo, "https://github.com/$repository/releases/latest", "latest-release page URL")
    require_in_lib(repo, "/$repository/releases/download/", "release download URL")
    require_in_lib(repo, "Abi.androidArm64 => apk(ReleaseArch.arm64)", "Android arm64 update asset")
    require_in_lib(repo, "appEnv != 'stable'", "stable-channel guard")
    app = ET.parse(repo / "android/app/src/main/AndroidManifest.xml").getroot().find("application")
    if app is None:
        raise RuntimeError("Missing application element")
    entries = [e for e in app.findall("meta-data") if e.get(ANDROID + "name") == IMPELLER]
    if len(entries) != 1 or entries[0].get(ANDROID + "value") != "false":
        raise RuntimeError("Impeller must be disabled in the source manifest")


def release_notes(release):
    """Keep upstream changes; omit download badges and the OS download section."""
    body = release.get("body") or ""
    heading = re.search(r"(?im)^\s*(?:\*\*)?Download based on your OS:", body)
    if heading:
        body = body[:heading.start()]
    body = re.sub(
        r'(?ms)^<div\s+align=[\"\']?center[\"\']?>\s*'
        r'\[!\[Release Downloads\]\([^\n]+\)\]\([^\n]+\)\s*</div>\s*',
        '', body)
    body = re.sub(r'(?m)^\[!\[Release Downloads\]\([^\n]+\)\]\([^\n]+\)\s*$', '', body)
    return body.rstrip() + "\n"


def stable_release(tag):
    if tag:
        if not STABLE.fullmatch(tag):
            raise RuntimeError("upstream_tag must be vX.Y.Z")
        release = api(f"repos/{UPSTREAM}/releases/tags/{tag}")
    else:
        release = api(f"repos/{UPSTREAM}/releases/latest", missing=True)
        if not release or release["draft"] or release["prerelease"] or not STABLE.fullmatch(release["tag_name"]):
            candidates = []
            for page in range(1, 11):
                releases = api(f"repos/{UPSTREAM}/releases?per_page=100&page={page}")
                candidates.extend(r for r in releases if not r["draft"] and not r["prerelease"]
                                  and STABLE.fullmatch(r["tag_name"]))
                if len(releases) < 100:
                    break
            else:
                raise RuntimeError("Too many upstream releases; review pagination before selecting a baseline")
            if not candidates:
                raise RuntimeError("No stable vX.Y.Z release exists")
            release = max(candidates, key=lambda r: tuple(map(int, STABLE.fullmatch(r["tag_name"]).groups())))
    if release["draft"] or release["prerelease"] or not STABLE.fullmatch(release["tag_name"]):
        raise RuntimeError("The requested upstream release is not stable")
    return release


def toolchains(repo, sha):
    workflow = run("git", "show", f"{sha}:.github/workflows/build.yaml", cwd=repo)
    versions = {}
    for output, name in [("flutter", "FLUTTER_VERSION"), ("go", "GO_VERSION")]:
        found = re.search(
            rf"^[ \t]+{name}:[ \t]*['\"]?([0-9]+\.[0-9]+\.[0-9]+)['\"]?[ \t]*$",
            workflow, re.M)
        if not found:
            raise RuntimeError(f"Review upstream toolchain: {name}")
        versions[output] = found[1]
    libraries = run("git", "show", f"{sha}:android/gradle/libs.versions.toml", cwd=repo)
    for output, name, pattern in [("sdk", "compileSdk", r"\d+"),
                                  ("ndk", "ndkVersion", r"[0-9.]+")]:
        found = re.search(rf'^{name}[ \t]*=[ \t]*"({pattern})"[ \t]*$', libraries, re.M)
        if not found:
            raise RuntimeError(f"Review upstream Android toolchain: {name}")
        versions[output] = found[1]
    return versions


def rust_toolchains(source):
    skip_dirs = {".git", "target", "build", ".dart_tool", "test", "tests"}
    channels = set()
    found_files = 0
    for path in Path(source).rglob("rust-toolchain.toml"):
        if any(part in skip_dirs for part in path.parts):
            continue
        found_files += 1
        found = re.search(
            r'^channel[ \t]*=[ \t]*"([0-9]+\.[0-9]+\.[0-9]+)"[ \t]*$',
            path.read_text(encoding="utf-8"), re.M)
        if not found:
            raise RuntimeError(f"Upstream Rust must remain pinned: {path}")
        channels.add(found[1])
    if not found_files or not channels:
        raise RuntimeError("Missing rust-toolchain.toml in prepared source")
    return " ".join(sorted(channels, key=lambda v: tuple(map(int, v.split(".")))))


def context_path():
    return Path(os.environ["RUNNER_TEMP"]) / "flclash-release-context.json"


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a") as handle:
        for key, value in values.items():
            if "\n" in str(value) or "\r" in str(value):
                raise RuntimeError("Multiline workflow output")
            handle.write(f"{key}={value}\n")


def prepare():
    if os.environ.get("GITHUB_REPOSITORY") != FORK:
        raise RuntimeError("This workflow is only for yzqb/FlClash")
    control = Path.cwd()
    release = stable_release(os.environ.get("REQUESTED_TAG", "").strip())
    upstream_tag = release["tag_name"]
    fork_tag = upstream_tag.removeprefix("v")
    existing_release = api(f"repos/{FORK}/releases/tags/{fork_tag}", missing=True)
    if existing_release and not existing_release["draft"]:
        if existing_release["prerelease"]:
            raise RuntimeError("Existing fork release is incorrectly marked as a prerelease")
        if (existing_release["body"] or "") != release_notes(release):
            raise RuntimeError("Published body differs from the filtered upstream changelog")
        names = {a["name"] for a in existing_release["assets"]}
        version = fork_tag.removeprefix("v")
        if not {f"FlClash-dev-{version}-android-arm64.apk", f"FlClash-dev-{version}-SHA256SUMS"} <= names:
            raise RuntimeError("Published release is incomplete")
        print(f"Already published: {fork_tag}")
        output(skip="true")
        return
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        artifacts = api(f"repos/{FORK}/actions/artifacts?name=failed-{fork_tag}&per_page=100")
        if any(a["name"] == f"failed-{fork_tag}" and not a["expired"] for a in artifacts["artifacts"]):
            print(f"Scheduled retry suppressed for {fork_tag}; use workflow_dispatch to retry")
            output(skip="true")
            return
    save(Path(os.environ["RUNNER_TEMP"]) / "flclash-failure/build.json",
         dict(upstream_tag=upstream_tag, upstream_release_id=release["id"], fork_tag=fork_tag))
    output(tag=fork_tag)
    run("git", "fetch", "--no-tags", f"https://github.com/{UPSTREAM}.git",
        f"refs/tags/{upstream_tag}:refs/fork-upstream/{upstream_tag}", cwd=control)
    upstream_sha = run("git", "rev-parse", f"refs/fork-upstream/{upstream_tag}^{{commit}}", cwd=control)
    versions = toolchains(control, upstream_sha)
    source = Path(os.environ["RUNNER_TEMP"]) / "flclash-source"
    if source.exists():
        raise RuntimeError("Unexpected existing build worktree")
    remote_tag = api(f"repos/{FORK}/git/ref/tags/{fork_tag}", missing=True)
    branch = os.environ["RELEASE_BRANCH"]
    control_sha = run("git", "rev-parse", "HEAD", cwd=control)
    if remote_tag:
        run("git", "fetch", "--no-tags", "origin",
            f"refs/tags/{fork_tag}:refs/fork-build/{fork_tag}", cwd=control)
        custom_sha = run("git", "rev-parse", f"refs/fork-build/{fork_tag}^{{commit}}", cwd=control)
        run("git", "worktree", "add", "--detach", source, custom_sha, cwd=control)
        record = json.loads((source / ".fork/build.json").read_text())
        if record["upstream_sha"] != upstream_sha or record["upstream_release_id"] != release["id"]:
            raise RuntimeError("Existing custom tag belongs to a different upstream snapshot")
        version_code = record["version_code"]
    else:
        previous_file = control / ".fork/build.json"
        previous = json.loads(previous_file.read_text(encoding="utf-8")) if previous_file.exists() else {}
        published_file = control / ".fork/published.json"
        published = json.loads(published_file.read_text(encoding="utf-8")) if published_file.exists() else {}
        previous_tag = previous.get("upstream_tag")
        if previous_tag and tuple(map(int, STABLE.fullmatch(previous_tag).groups())) > tuple(map(int, STABLE.fullmatch(upstream_tag).groups())):
            raise RuntimeError("Refusing to downgrade the default branch to an older stable release")
        run("git", "worktree", "add", "--detach", source, upstream_sha, cwd=control)
        patch_sources(source)
        workflows = source / ".github/workflows"
        shutil.rmtree(workflows)
        workflows.mkdir()
        shutil.copy2(control / ".github/workflows/android-arm64.yml", workflows / "android-arm64.yml")
        maintenance = source / ".fork"
        if maintenance.exists():
            shutil.rmtree(maintenance)
        shutil.copytree(control / ".fork", maintenance)
        pubspec_path = source / "pubspec.yaml"
        pubspec = pubspec_path.read_text(encoding="utf-8")
        match = re.search(r"^version:[ \t]*(\d+\.\d+\.\d+)\+(\d+)[ \t]*$", pubspec, re.M)
        if not match or match[1] != upstream_tag[1:]:
            raise RuntimeError("Upstream pubspec version does not match its stable tag")
        previous_code = max(int(previous.get("version_code") or 0), int(published.get("version_code") or 0))
        clock_code = int(datetime.now(timezone.utc).strftime("%Y%m%d%H"))
        version_code = max(clock_code, int(match[2]), previous_code + 1)
        if version_code + 2000 > 2100000000:
            raise RuntimeError("Android versionCode exceeds its maximum")
        pubspec = pubspec[:match.start()] + f"version: {match[1]}+{version_code}" + pubspec[match.end():]
        pubspec_path.write_text(pubspec, encoding="utf-8")
        save(maintenance / "build.json", dict(upstream_tag=upstream_tag, upstream_sha=upstream_sha,
             upstream_release_id=release["id"], fork_tag=fork_tag, version_code=version_code))
        run("git", "add", "-A", cwd=source)
        tree = run("git", "write-tree", cwd=source)
        custom_sha = run("git", "commit-tree", tree, "-p", control_sha, "-m",
                         f"Build Android arm64 from {UPSTREAM}@{upstream_tag} ({upstream_sha})", cwd=source)
        run("git", "checkout", "--detach", custom_sha, cwd=source)
    check_sources(source)
    run("git", "-c", "url.https://github.com/.insteadOf=git@github.com:",
        "submodule", "update", "--init", "--recursive", cwd=source)
    versions["rust"] = rust_toolchains(source)
    context = dict(source=str(source), branch=branch, control_sha=control_sha,
                   custom_sha=custom_sha, fork_tag=fork_tag, upstream=release,
                   version_code=version_code)
    save(context_path(), context)
    output(skip="false", source=str(source), tag=fork_tag, upstream_tag=upstream_tag, **versions)
    print(f"Prepared {upstream_tag} as {fork_tag}; versionCode={version_code}")


def fetch_ca():
    context = json.loads(context_path().read_text(encoding="utf-8"))
    source = Path(context["source"])
    sha = json.loads((source / ".fork/build.json").read_text(encoding="utf-8"))["upstream_sha"]
    workflow = run("git", "show", f"{sha}:.github/workflows/build.yaml", cwd=source)
    bundle = re.search(
        r"^[ \t]+CA_BUNDLE:[ \t]*['\"]?(cacert-[0-9-]+\.pem)['\"]?[ \t]*$",
        workflow, re.M)
    digest = re.search(
        r"^[ \t]+CA_BUNDLE_SHA256:[ \t]*['\"]?([0-9a-f]{64})['\"]?[ \t]*$",
        workflow, re.M)
    if not bundle or not digest:
        raise RuntimeError("Review upstream CA bundle format")
    targets = set(re.findall(
        r"(?:^|[\s=\"'])([A-Za-z0-9_./-]+/ca-certificates\.crt)(?:$|[\s\"'])",
        workflow))
    if len(targets) != 1:
        raise RuntimeError(f"Review upstream CA bundle path: {sorted(targets)}")
    rel = Path(next(iter(targets)))
    if rel.is_absolute() or ".." in rel.parts:
        raise RuntimeError(f"Unsafe CA bundle destination path: {rel}")
    dest = source / rel
    if not dest.parent.is_dir():
        raise RuntimeError(f"CA bundle target directory missing: {dest.parent}")
    with urlopen(f"https://curl.se/ca/{bundle[1]}", timeout=60) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != digest[1]:
        raise RuntimeError("CA bundle checksum mismatch")
    dest.write_bytes(data)
    print(f"Fetched {bundle[1]} -> {rel}")


def sdk_package():
    version = os.environ["SDK_VERSION"]
    if not re.fullmatch(r"[0-9]+", version):
        raise RuntimeError("Unexpected compileSdk version")
    with urlopen("https://dl.google.com/android/repository/repository2-3.xml", timeout=60) as response:
        metadata = ET.fromstring(response.read())
    available = {node.get("path") for node in metadata if node.tag.endswith("remotePackage")}
    for name in (f"platforms;android-{version}", f"platforms;android-{version}.0"):
        if name in available:
            print(name)
            return
    raise RuntimeError(f"No official base Android SDK package for compileSdk {version}")


def android_tool(name):
    sdk = Path(os.environ.get("ANDROID_HOME") or os.environ["ANDROID_SDK_ROOT"])
    choices = list((sdk / "build-tools").glob(f"*/{name}"))
    if not choices:
        raise RuntimeError(f"Android SDK tool missing: {name}")
    return max(choices, key=lambda p: [int(x) for x in re.findall(r"\d+", p.parent.name)])


def verify():
    context = json.loads(context_path().read_text())
    source = Path(context["source"])
    check_sources(source)
    env_file = json.loads((source / "env.json").read_text())
    if env_file.get("APP_ENV") != "stable":
        raise RuntimeError(f"APP_ENV must be stable, got {env_file.get('APP_ENV')}")
    if "RELEASE_TAG" in env_file and env_file["RELEASE_TAG"].removeprefix("v") != context["fork_tag"].removeprefix("v"):
        raise RuntimeError(f"RELEASE_TAG mismatch: {env_file['RELEASE_TAG']} vs {context['fork_tag']}")
    dist = source / "dist"
    manifest = json.loads((dist / "manifest.json").read_text())
    entries = manifest.get("artifacts") or []
    if len(entries) != 1:
        raise RuntimeError(f"Expected exactly one release artifact, got {len(entries)}")
    entry = entries[0]
    version = context["fork_tag"].removeprefix("v")
    name = entry.get("name")
    if entry.get("os") != "android" or entry.get("arch") != "arm64":
        raise RuntimeError(f"Artifact must be android arm64, got {entry.get('os')} {entry.get('arch')}")
    if entry.get("version") != version or entry.get("channel") != "stable":
        raise RuntimeError(f"Artifact must be stable {version}, got {entry.get('channel')} {entry.get('version')}")
    if entry.get("commit") != context["custom_sha"]:
        raise RuntimeError("Artifact commit does not match the build")
    if not (isinstance(name, str) and name.endswith(".apk") and version in name
            and "android" in name and "arm64" in name):
        raise RuntimeError(f"Unexpected APK name: {name}")
    checksums = manifest.get("checksums")
    if not checksums:
        raise RuntimeError("manifest.json is missing checksums")
    apk = dist / name
    if not apk.is_file():
        raise RuntimeError(f"Missing APK {name}")
    found_apks = sorted(p.name for p in dist.glob("*.apk"))
    if found_apks != [name]:
        raise RuntimeError(f"Expected only {name} in dist, got {found_apks}")
    digest = hashlib.sha256(apk.read_bytes()).hexdigest()
    if digest != entry.get("sha256"):
        raise RuntimeError("APK sha256 does not match manifest.json")
    recorded = checksum_for((dist / checksums).read_text(), name)
    if recorded != digest:
        raise RuntimeError(f"Checksum file does not match the APK: {recorded}")
    with zipfile.ZipFile(apk) as archive:
        if archive.testzip() is not None:
            raise RuntimeError("APK zip is corrupted")
        abis = {n.split("/")[1] for n in archive.namelist() if n.startswith("lib/") and n.endswith(".so")}
        if abis != {"arm64-v8a"}:
            raise RuntimeError(f"APK must contain only arm64-v8a, got {sorted(abis)}")
    badging = run(android_tool("aapt"), "dump", "badging", apk)
    package = re.search(r"^package: name='([^']+)' versionCode='([^']+)' versionName='([^']+)'", badging, re.M)
    if not package or package[1] != "com.follow.clash":
        raise RuntimeError("APK package name must remain com.follow.clash")
    expected_version_code = int(context["version_code"]) + 2000
    if package[2] != str(expected_version_code):
        raise RuntimeError(f"ARM64 APK versionCode mismatch: expected {expected_version_code} "
                           f"(base {context['version_code']} + ABI offset 2000), got {package[2]}")
    if package[3] != context["upstream"]["tag_name"][1:]:
        raise RuntimeError(f"APK versionName must be {context['upstream']['tag_name'][1:]}, got {package[3]}")
    apkanalyzer = shutil.which("apkanalyzer")
    if not apkanalyzer:
        raise RuntimeError("apkanalyzer is missing from the Android command-line tools PATH")
    xml = run(apkanalyzer, "manifest", "print", apk)
    app = ET.fromstring(xml).find("application")
    if app is None:
        raise RuntimeError("APK manifest is missing the application element")
    items = [e for e in app.findall("meta-data") if e.get(ANDROID + "name") == IMPELLER]
    if len(items) != 1 or items[0].get(ANDROID + "value") != "false":
        raise RuntimeError("Impeller must be disabled in the APK")
    signature = run(android_tool("apksigner"), "verify", "--verbose", "--print-certs", apk)
    # Build-tools 37 labels the signer "V2 Signer: certificate" rather than "Signer #1 certificate".
    actual = re.findall(
        r"^(?:Signer #\d+ certificate|V[1-4](?:\.\d+)? Signer: certificate) SHA-256 digest: ([0-9a-fA-F]{64})$",
        signature, re.M)
    expected = os.environ["EXPECTED_CERT_SHA256"].lower()
    count = re.search(r"^Number of signers: (\d+)$", signature, re.M)
    if not count or int(count[1]) != 1:
        raise RuntimeError("APK must have exactly one verified signer")
    if not actual or any(item.lower() != expected for item in actual):
        raise RuntimeError(f"APK signer certificate mismatch: expected {expected}, parsed {actual}")
    assets = [str(apk), str(dist / checksums), str(dist / "manifest.json")]
    # Installed 0.9.4 builds still request the old FlClash-dev-* names.
    legacy_name = f"FlClash-dev-{version}-android-arm64.apk"
    legacy_checksums = f"FlClash-dev-{version}-SHA256SUMS"
    if name != legacy_name:
        shutil.copy2(apk, dist / legacy_name)
        (dist / legacy_checksums).write_text(f"{digest}  {legacy_name}\n")
        assets.extend([str(dist / legacy_name), str(dist / legacy_checksums)])
    elif checksums != legacy_checksums:
        (dist / legacy_checksums).write_text(f"{digest}  {legacy_name}\n")
        assets.append(str(dist / legacy_checksums))
    context["assets"] = assets
    context["verified"] = True
    save(context_path(), context)
    print("Verified ARM64 only, Impeller=false, stable UI, app identity, version, fixed signer, and update checksums")


def publish():
    context = json.loads(context_path().read_text())
    if not context.get("verified"):
        raise RuntimeError("The APK must pass verification before publication")
    source = Path(context["source"])
    tag = context["fork_tag"]
    upstream = api(f"repos/{UPSTREAM}/releases/tags/{context['upstream']['tag_name']}")
    if upstream["id"] != context["upstream"]["id"] or upstream["draft"] or upstream["prerelease"]:
        raise RuntimeError("Upstream release changed identity or stability during the build")
    existing = api(f"repos/{FORK}/releases/tags/{tag}", missing=True)
    if existing and not existing["draft"]:
        raise RuntimeError("Refusing to replace an already published release")
    # Non-force push: concurrent manual updates fail here, before any release is public.
    if run("git", "rev-parse", "HEAD", cwd=source) != context["custom_sha"]:
        raise RuntimeError("Build worktree HEAD changed")
    remote_branch = run("git", "ls-remote", "origin", f"refs/heads/{context['branch']}", cwd=source).split()[0]
    if remote_branch not in {context["control_sha"], context["custom_sha"]}:
        raise RuntimeError("Default branch changed during the build; retry from its new HEAD")
    run("git", "push", "origin", f"{context['custom_sha']}:refs/heads/{context['branch']}", cwd=source)
    remote_tag = api(f"repos/{FORK}/git/ref/tags/{tag}", missing=True)
    if remote_tag:
        if remote_tag["object"]["type"] != "commit" or remote_tag["object"]["sha"] != context["custom_sha"]:
            raise RuntimeError("Existing custom tag does not point to this source commit")
    else:
        run("git", "tag", tag, context["custom_sha"], cwd=source)
        run("git", "push", "origin", f"refs/tags/{tag}", cwd=source)
    notes = Path(os.environ["RUNNER_TEMP"]) / "upstream-release-body.md"
    notes.write_bytes(release_notes(upstream).encode("utf-8"))
    title = upstream["name"]
    if not isinstance(title, str) or not title:
        raise RuntimeError("Upstream release title is empty; review rather than invent a title")
    if existing:
        run("gh", "release", "edit", tag, "--repo", FORK, "--title", title,
            "--notes-file", notes, "--prerelease=false", "--draft=true")
        run("gh", "release", "upload", tag, *context["assets"], "--repo", FORK, "--clobber")
    else:
        run("gh", "release", "create", tag, *context["assets"], "--repo", FORK,
            "--target", context["custom_sha"], "--title", title,
            "--notes-file", notes, "--draft", "--prerelease=false")
    draft = api(f"repos/{FORK}/releases/tags/{tag}")
    assert draft["draft"] and not draft["prerelease"]
    assert (draft["body"] or "") == release_notes(upstream) and draft["name"] == title
    assert {a["name"] for a in draft["assets"]} == {Path(p).name for p in context["assets"]}
    with tempfile.TemporaryDirectory(prefix="verify-release-", dir=os.environ["RUNNER_TEMP"]) as directory:
        for filename in context["assets"]:
            path = Path(filename)
            run("gh", "release", "download", tag, "--repo", FORK,
                "--pattern", path.name, "--dir", directory)
            assert (Path(directory) / path.name).read_bytes() == path.read_bytes()
    fresh = api(f"repos/{UPSTREAM}/releases/tags/{upstream['tag_name']}")
    if fresh["body"] != upstream["body"] or fresh["name"] != upstream["name"]:
        raise RuntimeError("Upstream notes changed during draft verification; retry")
    run("gh", "release", "edit", tag, "--repo", FORK, "--draft=false", "--prerelease=false", "--latest")
    published = api(f"repos/{FORK}/releases/tags/{tag}")
    assert not published["draft"] and not published["prerelease"]
    assert (published["body"] or "") == release_notes(upstream) and published["name"] == title
    # The public release is authoritative deduplication state. This record is only written afterward.
    save(source / ".fork/published.json", dict(upstream_tag=upstream["tag_name"],
         upstream_release_id=upstream["id"], fork_tag=tag, custom_sha=context["custom_sha"],
         version_code=context["version_code"], release_url=published["html_url"]))
    run("git", "add", ".fork/published.json", cwd=source)
    run("git", "commit", "-m", f"Record published Android release {tag}", cwd=source)
    run("git", "push", "origin", f"HEAD:refs/heads/{context['branch']}", cwd=source)
    print(published["html_url"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "fetch-ca", "verify", "publish", "check-source", "sdk-package"])
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    args = parser.parse_args()
    if args.command == "check-source":
        check_sources(args.repo)
    else:
        {"prepare": prepare, "fetch-ca": fetch_ca, "verify": verify, "publish": publish, "sdk-package": sdk_package}[args.command]()
