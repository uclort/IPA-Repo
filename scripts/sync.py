"""Sync upstream GitHub Releases IPA packages and generate AltStore/Feather/LCSign repo JSON."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import requests

from ipa_parser import parse_ipa
from translator import combine_with_translation, translate_to_zh_cn

ROOT_DIR = Path(__file__).resolve().parent.parent
SUBSCRIPTIONS_FILE = ROOT_DIR / "subscriptions.json"
METADATA_FILE = ROOT_DIR / "metadata.json"
APPS_JSON_FILE = ROOT_DIR / "apps.json"
INDEX_HTML_FILE = ROOT_DIR / "index.html"
ICONS_DIR = ROOT_DIR / "icons"

GITHUB_API = "https://api.github.com"
DEFAULT_MAX_VERSIONS = 10


def sanitize_version(tag: str, strip_regex: Optional[str] = None) -> str:
    """Drop a leading 'v'/'V' when followed by a digit, and optionally strip a tag suffix/pattern."""
    ver = re.sub(r"^[vV](?=\d)", "", tag.strip())
    if strip_regex:
        cleaned = re.sub(strip_regex, "", ver, flags=re.IGNORECASE).strip("-._ ")
        if cleaned:
            ver = cleaned
    return ver


def sanitize_ref(value: str) -> str:
    """Keep release tags and asset names safe for Git refs & GitHub asset uploads."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-.")
    return cleaned or "app"


def make_slug(sub: dict[str, Any]) -> str:
    """Produce a stable ASCII slug for release tags and IPA filenames."""
    repo_name = sub["repo"].split("/")[-1]
    preferred = sub.get("slug") or sub.get("name") or repo_name
    # If preferred contains non-ASCII (e.g. Chinese), fall back to upstream repo name
    if not preferred.isascii():
        preferred = repo_name
    return sanitize_ref(preferred)


def clean_release_notes(body: Optional[str], fallback: str = "") -> str:
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return text if text else fallback


class GitHubClient:
    def __init__(self, token: Optional[str]) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "uclort-ipa-repo-sync",
            }
        )
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def get_json(self, url: str, params: Optional[dict[str, Any]] = None) -> Any:
        resp = self.session.get(url, params=params, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def get_repo_info(self, repo: str) -> dict[str, Any]:
        return self.get_json(f"{GITHUB_API}/repos/{repo}")

    def find_recent_ipa_releases(
        self,
        repo: str,
        asset_pattern: str,
        include_prerelease: bool = True,
        limit: int = DEFAULT_MAX_VERSIONS,
        max_pages: int = 5,
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Scan releases newest-first and return up to `limit` releases containing a matching IPA asset.

        When include_prerelease is False, prefers non-prerelease releases with a matching IPA;
        if none exist, falls back to prereleases with a matching IPA.
        """
        regex = re.compile(asset_pattern, re.IGNORECASE)
        target_count = limit if limit and limit > 0 else 10
        matched_main: list[tuple[dict[str, Any], dict[str, Any]]] = []
        matched_pre: list[tuple[dict[str, Any], dict[str, Any]]] = []

        for page in range(1, max_pages + 1):
            releases = self.get_json(
                f"{GITHUB_API}/repos/{repo}/releases",
                params={"per_page": 30, "page": page},
            )
            if not releases:
                break

            for rel in releases:
                if rel.get("draft"):
                    continue
                assets = rel.get("assets") or []
                matched_asset = next(
                    (a for a in assets if regex.search(a.get("name", ""))),
                    None,
                )
                if not matched_asset:
                    continue

                if include_prerelease or not rel.get("prerelease"):
                    matched_main.append((rel, matched_asset))
                    if len(matched_main) >= target_count:
                        return matched_main
                elif len(matched_pre) < target_count:
                    matched_pre.append((rel, matched_asset))

            if len(releases) < 30:
                break

        return matched_main if matched_main else matched_pre

    def list_all_releases(self, repo: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self.get_json(
                f"{GITHUB_API}/repos/{repo}/releases",
                params={"per_page": 100, "page": page},
            )
            if not batch:
                break
            results.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return results

    def get_release_by_tag(self, repo: str, tag: str) -> Optional[dict[str, Any]]:
        resp = self.session.get(
            f"{GITHUB_API}/repos/{repo}/releases/tags/{quote(tag, safe='')}",
            timeout=30,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def create_release(
        self,
        repo: str,
        tag: str,
        name: str,
        body: str,
        prerelease: bool = False,
    ) -> dict[str, Any]:
        resp = self.session.post(
            f"{GITHUB_API}/repos/{repo}/releases",
            json={
                "tag_name": tag,
                "name": name,
                "body": body,
                "draft": False,
                "prerelease": prerelease,
            },
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()

    def upload_asset(self, release: dict[str, Any], file_path: Path, asset_name: str) -> dict[str, Any]:
        upload_url = release["upload_url"].split("{", 1)[0]
        with open(file_path, "rb") as fp:
            resp = self.session.post(
                upload_url,
                params={"name": asset_name},
                headers={"Content-Type": "application/octet-stream"},
                data=fp,
                timeout=300,
            )
        resp.raise_for_status()
        return resp.json()

    def download_file(self, url: str, dest: Path) -> None:
        with requests.get(url, stream=True, timeout=180) as r:
            r.raise_for_status()
            with open(dest, "wb") as f:
                for chunk in r.iter_content(chunk_size=1 << 20):
                    if chunk:
                        f.write(chunk)


def fetch_itunes_icon(bundle_id: str) -> Optional[bytes]:
    """Fallback: fetch 512px artwork from iTunes Search API if IPA has no root PNG icon."""
    try:
        resp = requests.get(
            "https://itunes.apple.com/lookup",
            params={"bundleId": bundle_id},
            timeout=15,
        )
        resp.raise_for_status()
        results = resp.json().get("results") or []
        if not results:
            return None
        art_url = results[0].get("artworkUrl512") or results[0].get("artworkUrl100")
        if not art_url:
            return None
        img = requests.get(art_url, timeout=20)
        img.raise_for_status()
        return img.content
    except Exception:
        return None


def load_json(path: Path, default: Any) -> Any:
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path: Path, data: Any) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)
        f.write("\n")


def ensure_version_translation(
    version_entry: dict[str, Any],
    auto_translate: bool = True,
    label: str = "",
) -> bool:
    """Translate or convert version release notes once and cache result in metadata."""
    if not auto_translate:
        return False
    if version_entry.get("translationChecked"):
        return False

    orig = (version_entry.get("localizedDescription") or "").strip()
    if not orig:
        version_entry["translatedDescription"] = ""
        version_entry["translationChecked"] = True
        return True

    mode, translated, engine = translate_to_zh_cn(orig)
    prefix = f"    [{label}] " if label else "    "
    if mode == "failed":
        print(f"{prefix}Translation temporarily unavailable, keeping original text for now.")
        return False

    version_entry["translatedDescription"] = translated or ""
    version_entry["translationMode"] = mode
    version_entry["translationEngine"] = engine
    version_entry["translationChecked"] = True
    if translated:
        print(f"{prefix}Translated release notes ({engine}/{mode} -> zh-CN, {len(translated)} chars).")
    else:
        print(f"{prefix}Release notes already contain Simplified Chinese or skipped.")
    return True


def process_subscription(
    gh: GitHubClient,
    target_repo: str,
    sub: dict[str, Any],
    metadata: dict[str, Any],
    dry_run: bool = False,
) -> bool:
    src_repo = sub["repo"]
    print(f"==> Checking subscription: {src_repo}")

    include_pre = bool(sub.get("include_prerelease", True))
    pattern = sub.get("asset_pattern") or r"\.ipa$"
    max_versions = sub.get("max_versions", DEFAULT_MAX_VERSIONS)
    sync_limit = max_versions if isinstance(max_versions, int) and max_versions > 0 else DEFAULT_MAX_VERSIONS

    recent_pairs = gh.find_recent_ipa_releases(
        src_repo,
        asset_pattern=pattern,
        include_prerelease=include_pre,
        limit=sync_limit,
    )
    if not recent_pairs:
        print(f"    No release containing asset matching /{pattern}/ found, skipped.")
        return False

    repo_key = src_repo.lower()
    existing_app = metadata.setdefault("apps", {}).get(repo_key, {})
    existing_tags = {v.get("sourceTag") for v in existing_app.get("versions", []) if v.get("sourceTag")}
    is_first_sync = len(existing_app.get("versions", [])) == 0

    # Determine which of the recent releases still need syncing
    missing_pairs = [
        (rel, asset)
        for rel, asset in recent_pairs
        if str(rel.get("tag_name") or "").strip() not in existing_tags
    ]

    newest_tag = str(recent_pairs[0][0].get("tag_name") or "").strip()
    if not missing_pairs and newest_tag == sub.get("last_tag"):
        print(f"    Already up to date ({newest_tag}, {len(existing_tags)} versions synced), skipped.")
        return False

    # Fetch upstream repo info once for default description/owner
    try:
        src_repo_info = gh.get_repo_info(src_repo)
    except Exception:
        src_repo_info = {}

    owner = src_repo.split("/")[0]
    upstream_desc = (src_repo_info.get("description") or "").strip()
    slug = make_slug(sub)

    changed = False
    # Sync oldest -> newest so GitHub Releases order stays chronological and newest icon wins
    for release, ipa_asset in reversed(missing_pairs):
        tag = str(release.get("tag_name") or "").strip()
        if not tag:
            continue

        version = sanitize_version(tag, strip_regex=sub.get("version_strip_regex"))
        is_prerelease = bool(release.get("prerelease", False))
        release_tag = sanitize_ref(f"{slug}_{version}")
        asset_name = f"{release_tag}.ipa"
        release_title_upstream = (release.get("name") or tag).strip()
        release_notes = clean_release_notes(
            release.get("body"),
            fallback=f"{release_title_upstream} ({src_repo}@{tag})",
        )
        auto_translate = bool(sub.get("auto_translate", True))
        tmp_trans_holder: dict[str, Any] = {"localizedDescription": release_notes}
        ensure_version_translation(tmp_trans_holder, auto_translate=auto_translate, label=tag)
        combined_notes = combine_with_translation(
            release_notes,
            tmp_trans_holder.get("translatedDescription"),
            mode=tmp_trans_holder.get("translationMode"),
            engine=tmp_trans_holder.get("translationEngine"),
        )
        release_date = (
            release.get("published_at")
            or release.get("created_at")
            or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        upstream_url = release.get("html_url") or f"https://github.com/{src_repo}/releases/tag/{tag}"

        with tempfile.TemporaryDirectory() as tmpdir:
            ipa_path = Path(tmpdir) / asset_name
            print(f"    [{tag}] Downloading {ipa_asset['name']} ({ipa_asset.get('size', 0)} bytes)...")
            gh.download_file(ipa_asset["browser_download_url"], ipa_path)

            ipa_info = parse_ipa(str(ipa_path))
            app_display_name = (sub.get("name") or "").strip() or ipa_info.display_name or slug
            print(
                f"    [{tag}] Parsed IPA: bundleId={ipa_info.bundle_id}, "
                f"displayName={ipa_info.display_name}, "
                f"shortVersion={ipa_info.short_version}, "
                f"build={ipa_info.build_version}, "
                f"minOS={ipa_info.min_os_version}, "
                f"icon={ipa_info.icon_source or 'not-found'}"
            )

            app_meta = metadata["apps"].setdefault(repo_key, {"repo": src_repo, "versions": []})
            existing_latest_date = max(
                (v.get("date", "") for v in app_meta.get("versions", [])),
                default="",
            )
            is_newest_version = not existing_latest_date or release_date >= existing_latest_date

            # Save icon locally (don't let older backfilled versions overwrite newer icon)
            ICONS_DIR.mkdir(parents=True, exist_ok=True)
            icon_file = ICONS_DIR / f"{ipa_info.bundle_id}.png"
            if is_newest_version or not icon_file.exists():
                icon_bytes = ipa_info.icon_bytes
                if icon_bytes is None and not icon_file.exists():
                    icon_bytes = fetch_itunes_icon(ipa_info.bundle_id)
                    if icon_bytes:
                        print(f"    [{tag}] Fetched fallback icon from iTunes API for {ipa_info.bundle_id}")
                if icon_bytes:
                    icon_file.write_bytes(icon_bytes)
                    print(f"    [{tag}] Saved icon -> icons/{icon_file.name} ({len(icon_bytes)} bytes)")

            if dry_run:
                print(f"    [dry-run] Would publish release {release_tag} ({app_display_name} {version})")
                continue

            # Publish release in target repo (reuse if already created)
            target_release_name = (
                f"{app_display_name} {version} [Pre-release]"
                if is_prerelease
                else f"{app_display_name} {version}"
            )
            target_release = gh.get_release_by_tag(target_repo, release_tag)
            if target_release is None:
                release_body = (
                    f"{combined_notes}\n\n"
                    f"---\n\n"
                    f"自动同步自 [{src_repo} ({tag})]({upstream_url})"
                )
                print(f"    [{tag}] Creating release '{release_tag}' ({target_release_name})...")
                target_release = gh.create_release(
                    target_repo,
                    tag=release_tag,
                    name=target_release_name,
                    body=release_body,
                    prerelease=is_prerelease,
                )

            existing_asset = next(
                (a for a in target_release.get("assets", []) if a.get("name") == asset_name),
                None,
            )
            if existing_asset is None:
                print(f"    [{tag}] Uploading asset '{asset_name}'...")
                uploaded = gh.upload_asset(target_release, ipa_path, asset_name)
            else:
                print(f"    [{tag}] Asset '{asset_name}' already exists on release '{release_tag}'.")
                uploaded = existing_asset

        download_url = uploaded["browser_download_url"]
        asset_size = int(uploaded.get("size") or ipa_asset.get("size") or 0)

        app_meta["repo"] = src_repo
        app_meta["defaultDeveloper"] = owner
        if upstream_desc:
            app_meta["defaultDescription"] = upstream_desc
        if is_newest_version or not app_meta.get("bundleIdentifier"):
            app_meta["bundleIdentifier"] = ipa_info.bundle_id
            app_meta["ipaDisplayName"] = ipa_info.display_name
            if icon_file.exists():
                app_meta["iconFile"] = f"icons/{icon_file.name}"

        version_entry = {
            "version": version,
            "buildVersion": ipa_info.build_version or version,
            "date": release_date,
            "localizedDescription": release_notes,
            "translatedDescription": tmp_trans_holder.get("translatedDescription", ""),
            "translationMode": tmp_trans_holder.get("translationMode", ""),
            "translationEngine": tmp_trans_holder.get("translationEngine", ""),
            "translationChecked": bool(tmp_trans_holder.get("translationChecked", False)),
            "downloadURL": download_url,
            "size": asset_size,
            "minOSVersion": ipa_info.min_os_version,
            "prerelease": is_prerelease,
            "releaseTag": release_tag,
            "sourceTag": tag,
            "sourceURL": upstream_url,
        }

        versions = [v for v in app_meta.get("versions", []) if v.get("releaseTag") != release_tag]
        versions.insert(0, version_entry)
        versions.sort(key=lambda x: x.get("date", ""), reverse=True)
        app_meta["versions"] = versions
        if is_first_sync or is_newest_version:
            synced_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            app_meta["lastUpdatedAt"] = max(
                release_date,
                synced_at,
                app_meta.get("lastUpdatedAt", ""),
            )
        changed = True
        print(f"    [{tag}] Done syncing {app_display_name} {version}")

    if newest_tag:
        sub["last_tag"] = newest_tag
    return changed


def build_apps_json(
    gh: Optional[GitHubClient],
    target_repo: str,
    config: dict[str, Any],
    metadata: dict[str, Any],
    prune_deleted_releases: bool = True,
) -> dict[str, Any]:
    """Generate AltStore v2 / Feather / LCSign compatible apps.json."""
    existing_release_tags: Optional[set[str]] = None
    if prune_deleted_releases and gh is not None:
        try:
            releases = gh.list_all_releases(target_repo)
            existing_release_tags = {
                str(r.get("tag_name"))
                for r in releases
                if any(a.get("name", "").endswith(".ipa") for a in r.get("assets", []))
            }
        except Exception as e:
            print(f"Warning: could not list target releases for pruning: {e}")

    source_cfg = config.get("source", {})
    default_branch = source_cfg.get("branch", "main")
    raw_base = f"https://raw.githubusercontent.com/{target_repo}/{default_branch}"
    icon_base = (source_cfg.get("iconBaseURL") or raw_base).rstrip("/")

    apps_with_sort_key: list[tuple[tuple[str, str], dict[str, Any]]] = []

    for sub in config.get("subscriptions", []):
        repo_key = sub["repo"].lower()
        app_meta = metadata.get("apps", {}).get(repo_key)
        if not app_meta:
            continue

        versions = list(app_meta.get("versions", []))
        if existing_release_tags is not None:
            versions = [
                v for v in versions if not v.get("releaseTag") or v["releaseTag"] in existing_release_tags
            ]
            app_meta["versions"] = versions

        if not versions:
            continue

        versions.sort(key=lambda x: x.get("date", ""), reverse=True)
        max_versions = sub.get("max_versions", DEFAULT_MAX_VERSIONS)
        if isinstance(max_versions, int) and max_versions > 0:
            display_versions = versions[:max_versions]
        else:
            display_versions = versions

        bundle_id = app_meta["bundleIdentifier"]
        owner = sub["repo"].split("/")[0]
        app_name = (
            (sub.get("name") or "").strip()
            or app_meta.get("ipaDisplayName")
            or sub["repo"].split("/")[-1]
        )
        developer = (sub.get("developer") or "").strip() or app_meta.get("defaultDeveloper") or owner
        subtitle = (sub.get("subtitle") or "").strip() or app_meta.get("defaultDescription") or f"Synced from {sub['repo']}"
        description = (sub.get("description") or "").strip() or app_meta.get("defaultDescription") or subtitle

        icon_url = (sub.get("icon_url") or "").strip()
        if not icon_url:
            icon_rel = app_meta.get("iconFile") or f"icons/{bundle_id}.png"
            if (ROOT_DIR / icon_rel).exists():
                icon_url = f"{icon_base}/{icon_rel}"
            else:
                icon_url = f"https://github.com/{owner}.png"

        auto_translate = bool(sub.get("auto_translate", source_cfg.get("auto_translate", True)))
        formatted_versions: list[dict[str, Any]] = []
        for v in display_versions:
            ensure_version_translation(
                v,
                auto_translate=auto_translate,
                label=f"{app_name} {v.get('version', '')}",
            )
            raw_ver = str(v["version"])
            display_ver = (
                f"{raw_ver} (Pre-release)"
                if v.get("prerelease") and "pre-release" not in raw_ver.lower()
                else raw_ver
            )
            desc_text = (
                combine_with_translation(
                    v.get("localizedDescription") or "",
                    v.get("translatedDescription"),
                    mode=v.get("translationMode"),
                    engine=v.get("translationEngine"),
                )
                if auto_translate
                else (v.get("localizedDescription") or "")
            )
            v_obj: dict[str, Any] = {
                "version": display_ver,
                "date": v["date"],
                "localizedDescription": desc_text,
                "downloadURL": v["downloadURL"],
                "size": int(v["size"]),
            }
            if v.get("buildVersion"):
                v_obj["buildVersion"] = str(v["buildVersion"])
            if v.get("minOSVersion"):
                v_obj["minOSVersion"] = str(v["minOSVersion"])
            formatted_versions.append(v_obj)

        latest = formatted_versions[0]
        top_description = latest["localizedDescription"] or description

        app_entry: dict[str, Any] = {
            "name": app_name,
            "realBundleID": bundle_id,
            "bundleIdentifier": bundle_id,
            "bundleID": bundle_id,
            "developerName": developer,
            "subtitle": subtitle,
            "localizedDescription": top_description,
            "icon": icon_url,
            "iconURL": icon_url,
            "version": latest["version"],
            "versionDate": latest["date"],
            "versionDescription": latest["localizedDescription"],
            "down": latest["downloadURL"],
            "downloadURL": latest["downloadURL"],
            "size": latest["size"],
            "versions": formatted_versions,
            "appPermissions": {
                "entitlements": [],
                "privacy": {},
            },
        }
        if latest.get("minOSVersion"):
            app_entry["minOSVersion"] = latest["minOSVersion"]
        if (sub.get("tint_color") or "").strip():
            app_entry["tintColor"] = sub["tint_color"].strip()
        if sub.get("category"):
            app_entry["category"] = sub["category"]

        sort_key = (
            str(app_meta.get("lastUpdatedAt") or latest["date"]),
            str(latest["date"]),
        )
        apps_with_sort_key.append((sort_key, app_entry))

    apps_with_sort_key.sort(key=lambda item: item[0], reverse=True)
    apps_output = [entry for _, entry in apps_with_sort_key]
    featured_apps: list[str] = []
    for entry in apps_output:
        bid = entry["bundleIdentifier"]
        if bid not in featured_apps:
            featured_apps.append(bid)

    repo_name = source_cfg.get("name", "IPA Repo")
    repo_icon = source_cfg.get("iconURL", "")
    repo_json: dict[str, Any] = {
        "name": repo_name,
        "identifier": source_cfg.get("identifier", f"com.{target_repo.replace('/', '.').lower()}"),
        "subtitle": source_cfg.get("subtitle", ""),
        "description": source_cfg.get("description", ""),
        "iconURL": repo_icon,
        "sourceicon": repo_icon,
        "website": source_cfg.get("website", f"https://github.com/{target_repo}"),
        "sourceURL": source_cfg.get("sourceURL", f"{raw_base}/apps.json"),
        "tintColor": source_cfg.get("tintColor", "#007AFF"),
        "META": {
            "repoName": repo_name,
            "repoIcon": repo_icon,
        },
        "featuredApps": featured_apps[:5],
        "apps": apps_output,
        "news": [],
    }
    return repo_json


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync upstream IPA releases and build repo JSON.")
    parser.add_argument("-t", "--token", help="GitHub token (defaults to GITHUB_TOKEN env var)")
    parser.add_argument(
        "-r",
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", "uclort/IPA-Repo"),
        help="Target GitHub repo (owner/name)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Parse upstream IPAs without creating releases")
    parser.add_argument("--rebuild-only", action="store_true", help="Only rebuild apps.json from metadata.json")
    args = parser.parse_args()

    token = args.token or os.environ.get("GITHUB_TOKEN")
    config = load_json(SUBSCRIPTIONS_FILE, {"source": {}, "subscriptions": []})
    metadata = load_json(METADATA_FILE, {"apps": {}})

    gh = GitHubClient(token)

    if not args.rebuild_only:
        for sub in config.get("subscriptions", []):
            try:
                process_subscription(gh, args.repo, sub, metadata, dry_run=args.dry_run)
            except Exception as e:
                print(f"    Error processing {sub.get('repo')}: {e}")

    if args.dry_run:
        print("Dry run finished; no JSON files modified.")
        return

    apps_json = build_apps_json(gh, args.repo, config, metadata, prune_deleted_releases=True)

    save_json(SUBSCRIPTIONS_FILE, config)
    save_json(METADATA_FILE, metadata)
    save_json(APPS_JSON_FILE, apps_json)
    shutil.copyfile(APPS_JSON_FILE, INDEX_HTML_FILE)
    print(f"Generated apps.json with {len(apps_json['apps'])} app(s).")


if __name__ == "__main__":
    main()
