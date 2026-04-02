#!/usr/bin/env python3
"""Analyze and clean duplicates in a Google Drive folder.

Workflow:
1) Locate target folder by ID or name.
2) Find duplicate files (same md5 checksum when available; fallback to same name+size).
3) Keep the newest file in each duplicate group, trash older files.
4) Ensure every kept file name contains the gym name; rename when missing.

By default this runs in dry-run mode. Pass --apply to make changes.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/drive"]


@dataclass
class DriveFile:
    id: str
    name: str
    modified_time: dt.datetime
    md5: Optional[str]
    size: Optional[int]
    mime_type: str


def parse_iso8601(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def build_service(service_account_json: str):
    creds = Credentials.from_service_account_file(service_account_json, scopes=SCOPES)
    return build("drive", "v3", credentials=creds)


def find_folder_id(service, folder_name: str) -> str:
    safe_name = folder_name.replace("'", "\\'")
    query = (
        "mimeType='application/vnd.google-apps.folder' "
        "and trashed=false "
        f"and name='{safe_name}'"
    )
    resp = service.files().list(q=query, fields="files(id,name)", pageSize=10).execute()
    files = resp.get("files", [])
    if not files:
        raise ValueError(f"No folder found with name: {folder_name}")
    if len(files) > 1:
        ids = ", ".join(f["id"] for f in files)
        raise ValueError(f"Multiple folders found named '{folder_name}'. Use --folder-id. IDs: {ids}")
    return files[0]["id"]


def iter_files(service, folder_id: str) -> Iterable[DriveFile]:
    query = f"'{folder_id}' in parents and trashed=false"
    page_token = None
    while True:
        resp = (
            service.files()
            .list(
                q=query,
                pageSize=1000,
                pageToken=page_token,
                fields="nextPageToken,files(id,name,mimeType,modifiedTime,md5Checksum,size)",
            )
            .execute()
        )
        for item in resp.get("files", []):
            if item.get("mimeType") == "application/vnd.google-apps.folder":
                yield from iter_files(service, item["id"])
                continue
            yield DriveFile(
                id=item["id"],
                name=item["name"],
                modified_time=parse_iso8601(item["modifiedTime"]),
                md5=item.get("md5Checksum"),
                size=int(item["size"]) if item.get("size") is not None else None,
                mime_type=item["mimeType"],
            )
        page_token = resp.get("nextPageToken")
        if not page_token:
            return


def duplicate_key(file: DriveFile) -> Tuple[str, str]:
    if file.md5:
        return ("md5", file.md5)
    return ("name_size", f"{file.name}::{file.size}")


def group_duplicates(files: List[DriveFile]) -> Dict[Tuple[str, str], List[DriveFile]]:
    grouped: Dict[Tuple[str, str], List[DriveFile]] = defaultdict(list)
    for f in files:
        grouped[duplicate_key(f)].append(f)
    return {k: v for k, v in grouped.items() if len(v) > 1}


def select_keep_and_delete(group: List[DriveFile]) -> Tuple[DriveFile, List[DriveFile]]:
    ordered = sorted(group, key=lambda f: f.modified_time, reverse=True)
    return ordered[0], ordered[1:]


def ensure_gym_name(name: str, gym_name: str) -> str:
    if gym_name.lower() in name.lower():
        return name
    return f"{gym_name} - {name}"


def rename_if_needed(service, file: DriveFile, gym_name: str, apply: bool) -> Optional[str]:
    new_name = ensure_gym_name(file.name, gym_name)
    if new_name == file.name:
        return None
    if apply:
        service.files().update(fileId=file.id, body={"name": new_name}).execute()
    return new_name


def trash_file(service, file: DriveFile, apply: bool) -> None:
    if apply:
        service.files().update(fileId=file.id, body={"trashed": True}).execute()


def main() -> int:
    parser = argparse.ArgumentParser(description="Deduplicate and rename files in a Google Drive folder.")
    parser.add_argument("--service-account", required=True, help="Path to service account JSON.")
    parser.add_argument("--folder-name", default="mma", help="Google Drive folder name.")
    parser.add_argument("--folder-id", help="Google Drive folder ID (preferred when duplicate names exist).")
    parser.add_argument("--gym-name", default="MMA", help="Gym name required in each file name.")
    parser.add_argument("--apply", action="store_true", help="Apply changes. Without this flag, dry-run only.")
    args = parser.parse_args()

    service = build_service(args.service_account)
    folder_id = args.folder_id or find_folder_id(service, args.folder_name)

    files = list(iter_files(service, folder_id))
    print(f"Scanned {len(files)} files in folder {folder_id}.")

    duplicates = group_duplicates(files)
    print(f"Found {len(duplicates)} duplicate groups.")

    kept_files: List[DriveFile] = []
    removed_count = 0

    for group_key, group_files in duplicates.items():
        keep, to_delete = select_keep_and_delete(group_files)
        kept_files.append(keep)
        print(f"\nDuplicate group {group_key}: keep '{keep.name}' ({keep.id})")
        for old in to_delete:
            print(f"  remove '{old.name}' ({old.id}) modified {old.modified_time.isoformat()}")
            trash_file(service, old, args.apply)
            removed_count += 1

    # include files not in duplicate groups
    duplicated_ids = {f.id for g in duplicates.values() for f in g}
    kept_files.extend([f for f in files if f.id not in duplicated_ids])

    renamed_count = 0
    for file in kept_files:
        new_name = rename_if_needed(service, file, args.gym_name, args.apply)
        if new_name:
            print(f"rename '{file.name}' -> '{new_name}'")
            renamed_count += 1

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"\n{mode} complete. Files trashed: {removed_count}. Files renamed: {renamed_count}.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
