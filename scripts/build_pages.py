#!/usr/bin/env python3
"""Repack upstream YouTube webOS Cobalt AdFree IPKs with official YouTube icons
and build a webOS Homebrew Channel-compatible GitHub Pages site.

Uses only the Python 3 standard library.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request


AR_MAGIC = b"!<arch>\n"
AR_HEADER_SIZE = 60
EXPECTED_AR_MEMBERS = ("debian-binary", "control.tar.gz", "data.tar.gz")
EXPECTED_UID = 0
EXPECTED_GID = 5000
EXPECTED_DIR_MODE = 0o775

ICON_KEYS = (
    ("icon", "icon.png"),
    ("mediumLargeIcon", "mediumLargeIcon.png"),
    ("largeIcon", "largeIcon.png"),
    ("extraLargeIcon", "extraLargeIcon.png"),
)
TV_IPK_RE = re.compile(r"^youtube\.leanback\.v4_\d+\.\d+\.\d+_arm\.ipk$")


def parse_decimal(field: bytes, label: str) -> int:
    try:
        return int(field.decode("ascii").strip())
    except ValueError as err:
        raise ValueError(f"Invalid {label} field: {field!r}") from err


def read_ar_members(contents: bytes) -> list[tuple[str, bytes, bytes]]:
    if not contents.startswith(AR_MAGIC):
        raise ValueError("Missing ar archive magic")

    offset = len(AR_MAGIC)
    members: list[tuple[str, bytes, bytes]] = []
    while offset < len(contents):
        header = contents[offset : offset + AR_HEADER_SIZE]
        if len(header) != AR_HEADER_SIZE or header[58:60] != b"`\n":
            raise ValueError(f"Invalid ar header at byte {offset}")
        raw_name = header[0:16].decode("ascii").rstrip()
        if raw_name.endswith("/"):
            raise ValueError(f"GNU ar member name is not webOS-compatible: {raw_name}")
        mtime = parse_decimal(header[16:28], f"{raw_name} mtime")
        if mtime <= 0:
            raise ValueError(f"IPK member {raw_name} has invalid epoch timestamp: {mtime}")
        size = parse_decimal(header[48:58], f"{raw_name} size")
        data_start = offset + AR_HEADER_SIZE
        data_end = data_start + size
        if data_end > len(contents):
            raise ValueError(f"IPK member {raw_name} extends beyond archive")
        members.append((raw_name, header, contents[data_start:data_end]))
        offset = data_end + (size % 2)

    order = tuple(name for name, _, _ in members)
    if order != EXPECTED_AR_MEMBERS:
        raise ValueError(
            f"Unexpected IPK members: {list(order)}; expected {list(EXPECTED_AR_MEMBERS)}"
        )
    return members


def write_ar_with_replaced_member(
    members: list[tuple[str, bytes, bytes]], member_name: str, replacement: bytes
) -> bytes:
    out = bytearray(AR_MAGIC)
    found = False
    for name, orig_header, data in members:
        header = bytearray(orig_header)
        if name == member_name:
            data = replacement
            size_field = f"{len(data):<10}".encode("ascii")
            if len(size_field) != 10:
                raise ValueError(f"Member {name} too large for ar header")
            header[48:58] = size_field
            found = True
        out.extend(header)
        out.extend(data)
        if len(data) % 2:
            out.extend(b"\n")
    if not found:
        raise ValueError(f"Missing ar member: {member_name}")
    return bytes(out)


def _norm_tar_path(name: str) -> str:
    return name.lstrip("./")


def repack_ipk(src_ipk: Path, dst_ipk: Path, assets_dir: Path) -> None:
    """Replace app icons and iconColor inside an upstream webOS IPK."""
    icon_bytes = {
        filename: (assets_dir / filename).read_bytes()
        for _, filename in ICON_KEYS
    }
    play_icon_path = assets_dir / "playIcon.png"
    play_icon_bytes = play_icon_path.read_bytes() if play_icon_path.is_file() else None

    raw_ipk = src_ipk.read_bytes()
    members = read_ar_members(raw_ipk)
    data_tar_gz = next(data for name, _, data in members if name == "data.tar.gz")

    in_tar_bytes = gzip.decompress(data_tar_gz)
    out_tar_buf = io.BytesIO()

    # First pass: locate appinfo.json and determine the app directory prefix.
    app_dir_prefix: str | None = None
    appinfo_member_name: str | None = None
    appinfo_mtime: int = int(datetime.now(timezone.utc).timestamp())
    with tarfile.open(fileobj=io.BytesIO(in_tar_bytes), mode="r:") as src_tar:
        for m in src_tar.getmembers():
            norm = _norm_tar_path(m.name)
            if re.fullmatch(r"usr/palm/applications/[^/]+/appinfo\.json", norm):
                appinfo_member_name = m.name
                app_dir_prefix = m.name[: -len("appinfo.json")]
                appinfo_mtime = int(m.mtime) if m.mtime > 0 else appinfo_mtime
                break

    if app_dir_prefix is None or appinfo_member_name is None:
        raise ValueError(f"Could not find usr/palm/applications/*/appinfo.json in {src_ipk}")

    written_icons: set[str] = set()
    replaced_targets: dict[str, bytes] = {
        app_dir_prefix + filename: payload for filename, payload in icon_bytes.items()
    }
    if play_icon_bytes is not None:
        replaced_targets[app_dir_prefix + "playIcon.png"] = play_icon_bytes

    with tarfile.open(fileobj=io.BytesIO(in_tar_bytes), mode="r:") as src_tar:
        with tarfile.open(fileobj=out_tar_buf, mode="w:", format=tarfile.USTAR_FORMAT) as dst_tar:
            for m in src_tar.getmembers():
                info = tarfile.TarInfo(name=m.name)
                info.type = m.type
                info.mode = EXPECTED_DIR_MODE if m.isdir() else m.mode
                info.uid = EXPECTED_UID
                info.gid = EXPECTED_GID
                info.uname = ""
                info.gname = ""
                info.mtime = m.mtime
                info.linkname = m.linkname
                info.devmajor = m.devmajor
                info.devminor = m.devminor

                if m.name == appinfo_member_name:
                    orig_json = src_tar.extractfile(m).read().decode("utf-8")
                    appinfo = json.loads(orig_json)
                    appinfo["iconColor"] = "#ffffff"
                    for key, filename in ICON_KEYS:
                        appinfo[key] = filename
                    if "playIcon" in appinfo and play_icon_bytes is not None:
                        appinfo["playIcon"] = "playIcon.png"
                    patched_json = (json.dumps(appinfo, indent=2) + "\n").encode("utf-8")
                    info.size = len(patched_json)
                    dst_tar.addfile(info, io.BytesIO(patched_json))
                elif m.name in replaced_targets:
                    payload = replaced_targets[m.name]
                    info.size = len(payload)
                    info.mode = 0o644
                    dst_tar.addfile(info, io.BytesIO(payload))
                    written_icons.add(m.name)
                elif m.isfile():
                    payload_stream = src_tar.extractfile(m)
                    info.size = m.size
                    dst_tar.addfile(info, payload_stream)
                else:
                    info.size = 0
                    dst_tar.addfile(info)

            # Append any of the 4 official launcher icons that weren't present in the source IPK.
            for _, filename in ICON_KEYS:
                target_name = app_dir_prefix + filename
                if target_name in written_icons:
                    continue
                payload = icon_bytes[filename]
                info = tarfile.TarInfo(name=target_name)
                info.type = tarfile.REGTYPE
                info.mode = 0o644
                info.uid = EXPECTED_UID
                info.gid = EXPECTED_GID
                info.uname = ""
                info.gname = ""
                info.mtime = appinfo_mtime
                info.size = len(payload)
                dst_tar.addfile(info, io.BytesIO(payload))

    new_data_tar_gz = gzip.compress(out_tar_buf.getvalue(), compresslevel=9, mtime=0)
    repacked = write_ar_with_replaced_member(members, "data.tar.gz", new_data_tar_gz)

    dst_ipk.parent.mkdir(parents=True, exist_ok=True)
    dst_ipk.write_bytes(repacked)
    verify_ipk(dst_ipk)


def verify_ipk(ipk_path: Path) -> None:
    """Verify webOS IPK container format, ownership, and patched icon metadata."""
    members = read_ar_members(ipk_path.read_bytes())
    by_name = {name: data for name, _, data in members}
    if by_name["debian-binary"] != b"2.0\n":
        raise ValueError("debian-binary does not equal 2.0\\n")

    with tarfile.open(fileobj=io.BytesIO(by_name["control.tar.gz"]), mode="r:gz") as tf:
        tf.getmembers()

    found_appinfo: dict | None = None
    found_files: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(by_name["data.tar.gz"]), mode="r:gz") as tf:
        for m in tf.getmembers():
            if m.uid != EXPECTED_UID or m.gid != EXPECTED_GID:
                raise ValueError(f"Bad ownership on {m.name}: {m.uid}:{m.gid}")
            if m.isdir() and m.mode != EXPECTED_DIR_MODE:
                raise ValueError(f"Bad dir mode on {m.name}: {m.mode:04o}")
            norm = _norm_tar_path(m.name)
            found_files.add(norm)
            if re.fullmatch(r"usr/palm/applications/[^/]+/appinfo\.json", norm):
                found_appinfo = json.loads(tf.extractfile(m).read().decode("utf-8"))

    if found_appinfo is None:
        raise ValueError("Missing appinfo.json in repacked IPK")
    if found_appinfo.get("iconColor") != "#ffffff":
        raise ValueError(f"Unexpected iconColor: {found_appinfo.get('iconColor')!r}")
    app_id = found_appinfo["id"]
    for key, filename in ICON_KEYS:
        if found_appinfo.get(key) != filename:
            raise ValueError(f"Unexpected {key}: {found_appinfo.get(key)!r}")
        expected_path = f"usr/palm/applications/{app_id}/{filename}"
        if expected_path not in found_files:
            raise ValueError(f"Missing icon file in data.tar.gz: {expected_path}")


def http_get_bytes(url: str, token: str | None = None) -> bytes:
    headers = {"User-Agent": "youtube-webos-official-icon-bot"}
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
        headers["Accept"] = "application/vnd.github+json"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def http_get_json(url: str, token: str | None = None):
    return json.loads(http_get_bytes(url, token=token).decode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def assets_fingerprint(assets_dir: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(assets_dir.glob("*.png")):
        h.update(p.name.encode("utf-8"))
        h.update(p.read_bytes())
    return h.hexdigest()


def pick_release(releases: list[dict], prerelease: bool) -> tuple[dict, dict] | None:
    for rel in releases:
        if rel.get("draft"):
            continue
        if bool(rel.get("prerelease")) != prerelease:
            continue
        matching = [
            a for a in rel.get("assets", [])
            if TV_IPK_RE.fullmatch(a.get("name", ""))
        ]
        if matching:
            return rel, matching[0]
    return None


def render_index_html(pages_url: str, packages: list[dict], updated_at: str) -> str:
    repo_url = f"{pages_url}/repo.json"
    rows = []
    for pkg in packages:
        m = pkg["manifest"]
        rows.append(
            f"""      <tr>
        <td><strong>{html.escape(pkg['title'])}</strong><br><code>{html.escape(pkg['id'])}</code></td>
        <td><code>{html.escape(m['version'])}</code></td>
        <td><a href="{html.escape(m['ipkUrl'])}">Download IPK</a> ({m['ipkSize'] / (1024 * 1024):.1f} MB)</td>
        <td><code>{html.escape(m['ipkHash']['sha256'][:16])}…</code></td>
      </tr>"""
        )
    rows_html = "\n".join(rows)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>YouTube webOS Cobalt AdFree (Official Icon)</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 820px; margin: 2.5rem auto; padding: 0 1rem; line-height: 1.5; color: #1f2328; }}
    .header {{ display: flex; align-items: center; gap: 1rem; margin-bottom: 1.5rem; }}
    .header img {{ width: 64px; height: 64px; border-radius: 12px; border: 1px solid #d0d7de; background: #fff; }}
    .box {{ background: #f6f8fa; border: 1px solid #d0d7de; border-radius: 8px; padding: 1rem; margin: 1rem 0; }}
    code {{ background: #eff1f3; padding: 0.15rem 0.35rem; border-radius: 4px; font-size: 0.9em; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 1rem; }}
    th, td {{ text-align: left; padding: 0.65rem; border-bottom: 1px solid #d0d7de; }}
    .meta {{ color: #656d76; font-size: 0.85rem; margin-top: 2rem; }}
  </style>
</head>
<body>
  <div class="header">
    <img src="assets/largeIcon.png" alt="YouTube">
    <div>
      <h1 style="margin:0;">YouTube webOS Cobalt AdFree</h1>
      <div style="color:#656d76;">Automated repack of upstream releases with the official LG webOS YouTube icon</div>
    </div>
  </div>

  <div class="box">
    <strong>webOS Homebrew Channel Repository URL:</strong><br>
    <code>{html.escape(repo_url)}</code>
  </div>

  <table>
    <thead>
      <tr>
        <th>Package</th>
        <th>Version</th>
        <th>Download</th>
        <th>SHA-256</th>
      </tr>
    </thead>
    <tbody>
{rows_html}
    </tbody>
  </table>

  <p class="meta">
    Upstream: <a href="https://github.com/RF1705/youtube-webos-cobalt-adfree">RF1705/youtube-webos-cobalt-adfree</a> ·
    Last updated: {html.escape(updated_at)}
  </p>
</body>
</html>
"""


def write_github_output(values: dict[str, str]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as f:
        for k, v in values.items():
            f.write(f"{k}={v}\n")


def cmd_repack(args: argparse.Namespace) -> None:
    repack_ipk(args.input, args.output, args.assets)
    print(f"Repacked and verified: {args.output} ({args.output.stat().st_size} bytes)")


def cmd_build_site(args: argparse.Namespace) -> None:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    pages_url = args.pages_url.rstrip("/")
    upstream_api = f"https://api.github.com/repos/{args.upstream}/releases?per_page=30"

    releases = http_get_json(upstream_api, token=token)
    stable_pick = pick_release(releases, prerelease=False)
    beta_pick = pick_release(releases, prerelease=True)

    if not stable_pick and not beta_pick:
        raise RuntimeError(f"No matching TV IPK releases found in {args.upstream}")

    stable_tag = stable_pick[0]["tag_name"] if stable_pick else None
    beta_tag = beta_pick[0]["tag_name"] if beta_pick else None
    fp = assets_fingerprint(args.assets)

    prev_state: dict = {}
    if not args.force:
        try:
            prev_state = http_get_json(f"{pages_url}/state.json")
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError):
            prev_state = {}

    if (
        not args.force
        and prev_state.get("stable_tag") == stable_tag
        and prev_state.get("beta_tag") == beta_tag
        and prev_state.get("assets_sha256") == fp
    ):
        print(f"Already up to date (stable={stable_tag}, beta={beta_tag}). Skipping deploy.")
        write_github_output({"changed": "false", "stable_tag": stable_tag or "", "beta_tag": beta_tag or ""})
        return

    site_dir: Path = args.out
    if site_dir.exists():
        shutil.rmtree(site_dir)
    (site_dir / "ipks").mkdir(parents=True, exist_ok=True)
    (site_dir / "assets").mkdir(parents=True, exist_ok=True)

    for p in args.assets.glob("*.png"):
        shutil.copy2(p, site_dir / "assets" / p.name)

    icon_uri = f"{pages_url}/assets/largeIcon.png"
    packages: list[dict] = []

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        specs = [
            ("stable", stable_pick, "youtube.leanback.v4", "YouTube Cobalt AdFree",
             "YouTube TV with ad blocking and SponsorBlock support (official YouTube icon)."),
            ("beta", beta_pick, "youtube.leanback.v4.beta", "YouTube Cobalt AdFree (Beta)",
             "Beta build of YouTube TV with ad blocking and SponsorBlock support (official YouTube icon)."),
        ]
        for channel, pick, pkg_id, title, desc in specs:
            if not pick:
                continue
            rel, asset = pick
            tag = rel["tag_name"]
            version = tag.lstrip("v")
            asset_name = asset["name"]
            download_url = asset["browser_download_url"]
            print(f"[{channel}] Downloading {tag} ({asset_name})...")
            src_ipk = tmp_dir / f"{channel}_{asset_name}"
            src_ipk.write_bytes(http_get_bytes(download_url))

            # Use distinct filenames if stable and beta ever share a numeric version
            out_name = f"{channel}-{asset_name}" if channel == "beta" else asset_name
            dst_ipk = site_dir / "ipks" / out_name
            print(f"[{channel}] Repacking {out_name} with official YouTube icons...")
            repack_ipk(src_ipk, dst_ipk, args.assets)

            digest = sha256_file(dst_ipk)
            size = dst_ipk.stat().st_size
            ipk_url = f"{pages_url}/ipks/{out_name}"

            manifest = {
                "id": pkg_id,
                "version": version,
                "type": "native",
                "title": title,
                "iconUri": icon_uri,
                "sourceUrl": f"https://github.com/{args.upstream}",
                "rootRequired": False,
                "ipkUrl": ipk_url,
                "ipkHash": {"sha256": digest},
                "ipkSize": size,
            }
            packages.append({
                "id": pkg_id,
                "title": title,
                "shortDescription": desc,
                "iconUri": icon_uri,
                "manifest": manifest,
            })
            (site_dir / f"{pkg_id}.manifest.json").write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )

    updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (site_dir / "repo.json").write_text(
        json.dumps({"packages": packages}, indent=2) + "\n", encoding="utf-8"
    )
    (site_dir / "state.json").write_text(
        json.dumps(
            {
                "upstream": args.upstream,
                "stable_tag": stable_tag,
                "beta_tag": beta_tag,
                "assets_sha256": fp,
                "updated_at": updated_at,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (site_dir / "index.html").write_text(
        render_index_html(pages_url, packages, updated_at), encoding="utf-8"
    )
    (site_dir / ".nojekyll").write_text("", encoding="utf-8")

    print(f"Built GitHub Pages site in {site_dir} (stable={stable_tag}, beta={beta_tag})")
    write_github_output({"changed": "true", "stable_tag": stable_tag or "", "beta_tag": beta_tag or ""})


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_repack = sub.add_parser("repack", help="Repack a single local IPK")
    p_repack.add_argument("--input", type=Path, required=True)
    p_repack.add_argument("--output", type=Path, required=True)
    p_repack.add_argument("--assets", type=Path, default=Path("assets"))
    p_repack.set_defaults(func=cmd_repack)

    p_site = sub.add_parser("build-site", help="Build Homebrew Channel GitHub Pages site")
    p_site.add_argument("--upstream", default="RF1705/youtube-webos-cobalt-adfree")
    p_site.add_argument("--pages-url", required=True)
    p_site.add_argument("--assets", type=Path, default=Path("assets"))
    p_site.add_argument("--out", type=Path, default=Path("_site"))
    p_site.add_argument("--force", action="store_true")
    p_site.set_defaults(func=cmd_build_site)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
