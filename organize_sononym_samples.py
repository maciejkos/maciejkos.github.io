#!/usr/bin/env python3
"""
Copy a Sononym-proposed sample library into physical folders.

This script consumes sononym_proposed_manifest.csv, reads original audio files from
one source root, and copies them into destination folders using proposed_active_relpath.

Safe defaults:
- dry run unless --execute is passed
- never deletes source files
- never creates symlinks or hardlinks
- does not rename compressed/non-WAV files to .wav unless --convert-to-wav is passed
- writes a detailed log CSV

Example dry run:
  python organize_sononym_samples.py \
    --manifest sononym_proposed_manifest.csv \
    --source-root "D:\\Samples_ORIGINAL_ARCHIVE" \
    --dest-root "D:\\Samples_ACTIVE"

Example real copy, leaving non-WAV files as their original type:
  python organize_sononym_samples.py \
    --manifest sononym_proposed_manifest.csv \
    --source-root "D:\\Samples_ORIGINAL_ARCHIVE" \
    --dest-root "D:\\Samples_ACTIVE" \
    --execute

Example real copy, converting non-WAV files to WAV with ffmpeg:
  python organize_sononym_samples.py \
    --manifest sononym_proposed_manifest.csv \
    --source-root "D:\\Samples_ORIGINAL_ARCHIVE" \
    --dest-root "D:\\Samples_ACTIVE" \
    --convert-to-wav \
    --execute
"""

from __future__ import annotations

import argparse
import csv
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple

AUDIO_EXTS = {".wav", ".aif", ".aiff", ".flac", ".mp3", ".ogg", ".m4a", ".aac", ".wma"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Copy samples into proposed library folders from Sononym manifest.")
    parser.add_argument("--manifest", required=True, help="Path to sononym_proposed_manifest.csv")
    parser.add_argument("--source-root", required=True, help="Root folder containing the original sample files")
    parser.add_argument("--dest-root", required=True, help="Destination root for the active organized library")
    parser.add_argument("--execute", action="store_true", help="Actually copy/convert files. Without this, only dry-runs.")
    parser.add_argument("--convert-to-wav", action="store_true", help="Convert non-WAV files to WAV using ffmpeg instead of copying them with original extension.")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="Path to ffmpeg executable. Default: ffmpeg on PATH.")
    parser.add_argument("--wav-codec", default="pcm_s16le", choices=["pcm_s16le", "pcm_s24le", "pcm_f32le"], help="Codec used when --convert-to-wav is set. Default: pcm_s16le.")
    parser.add_argument("--skip-hide-recommended", action="store_true", help="Skip rows where hide_recommendation_from_metadata is non-empty.")
    parser.add_argument("--only-folders-starting", default="", help="Optional prefix filter, e.g. 01_Drums_OneShots/Kicks")
    parser.add_argument("--max-files", type=int, default=0, help="Optional limit for testing, e.g. --max-files 50")
    parser.add_argument("--on-existing", choices=["skip", "overwrite", "unique"], default="skip", help="What to do if destination exists. Default: skip.")
    parser.add_argument("--log", default="organize_sononym_samples_log.csv", help="Output log CSV path")
    return parser.parse_args()


def normalize_relpath(p: str) -> Path:
    """Convert manifest paths into a safe relative Path.

    The manifest is expected to contain relative paths, but this strips leading
    slashes or drive anchors defensively so --source-root remains authoritative.
    """
    p = (p or "").replace("\\", "/").strip()
    while p.startswith("/"):
        p = p[1:]
    # Remove Windows drive prefix if accidentally present, such as C:/Samples/foo.wav
    if len(p) >= 3 and p[1] == ":" and p[2] == "/":
        p = p[3:]
    parts = [part for part in p.split("/") if part not in ("", ".")]
    return Path(*parts) if parts else Path()


def row_source_path(row: Dict[str, str], source_root: Path) -> Tuple[Optional[Path], str]:
    """Find the source file for a manifest row."""
    candidates = []

    # Prefer a currently valid absolute path if it exists on this machine.
    path_abs = (row.get("path_abs") or row.get("orig_path_abs") or "").strip()
    if path_abs:
        p = Path(path_abs)
        if p.exists():
            candidates.append(p)

    # Main portable path: source-root + path_rel.
    path_rel = (row.get("path_rel") or row.get("orig_path_rel") or "").strip()
    if path_rel:
        candidates.append(source_root / normalize_relpath(path_rel))

    # Fallback: source-root + folder + basename.
    folder = (row.get("folder") or row.get("orig_folder") or "").strip()
    basename = (row.get("basename") or row.get("orig_basename") or "").strip()
    if folder and basename:
        candidates.append(source_root / normalize_relpath(folder) / basename)

    # Last fallback: recursive filename search is intentionally not done here.
    # It is slow and dangerous when libraries contain many duplicate basenames.
    seen = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if cand.exists() and cand.is_file():
            return cand, "found"
    return None, "missing: " + " | ".join(str(c) for c in candidates[:4])


def unique_path(dest: Path) -> Path:
    if not dest.exists():
        return dest
    stem = dest.stem
    suffix = dest.suffix
    parent = dest.parent
    for i in range(2, 10000):
        cand = parent / f"{stem}__dup{i:04d}{suffix}"
        if not cand.exists():
            return cand
    raise RuntimeError(f"Could not find unique destination for {dest}")


def row_dest_path(row: Dict[str, str], dest_root: Path, src: Path, convert_to_wav: bool) -> Path:
    rel = row.get("proposed_active_relpath", "").strip()
    if not rel:
        folder = row.get("proposed_folder", "90_Review/Missing_Proposed_Path")
        filename = row.get("proposed_filename", src.name)
        rel = f"{folder}/{filename}"
    rel_path = normalize_relpath(rel)
    dest = dest_root / rel_path

    src_ext = src.suffix.lower()
    if src_ext != ".wav" and not convert_to_wav:
        # Do not make an MP3/AIF/FLAC masquerade as WAV. Keep the proposed basename,
        # but preserve the real original extension.
        dest = dest.with_suffix(src.suffix)
    elif convert_to_wav:
        dest = dest.with_suffix(".wav")
    return dest


def run_ffmpeg(ffmpeg: str, src: Path, dest: Path, codec: str, execute: bool) -> Tuple[str, str]:
    cmd = [ffmpeg, "-y", "-i", str(src), "-map_metadata", "0", "-c:a", codec, str(dest)]
    if not execute:
        return "dry_run_convert", " ".join(cmd)
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        return "error", proc.stderr[-1000:]
    return "converted", ""


def copy_file(src: Path, dest: Path, execute: bool) -> Tuple[str, str]:
    if not execute:
        return "dry_run_copy", ""
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    return "copied", ""


def main() -> int:
    args = parse_args()
    manifest = Path(args.manifest)
    source_root = Path(args.source_root)
    dest_root = Path(args.dest_root)
    log_path = Path(args.log)

    if not manifest.exists():
        print(f"Manifest not found: {manifest}", file=sys.stderr)
        return 2
    if not source_root.exists():
        print(f"Source root not found: {source_root}", file=sys.stderr)
        return 2
    if dest_root.resolve() == source_root.resolve():
        print("Destination root must not be the same as source root.", file=sys.stderr)
        return 2

    counts = {"rows_seen": 0, "planned": 0, "copied": 0, "converted": 0, "skipped": 0, "missing": 0, "errors": 0}

    with manifest.open("r", newline="", encoding="utf-8-sig") as f_in, log_path.open("w", newline="", encoding="utf-8") as f_log:
        reader = csv.DictReader(f_in)
        log_fields = [
            "id", "status", "action", "source_path", "dest_path", "proposed_folder", "proposed_filename",
            "conversion_required", "hide_recommendation_from_metadata", "message"
        ]
        writer = csv.DictWriter(f_log, fieldnames=log_fields)
        writer.writeheader()

        for row in reader:
            counts["rows_seen"] += 1

            folder = row.get("proposed_folder", "")
            if args.only_folders_starting and not folder.startswith(args.only_folders_starting):
                continue
            if args.skip_hide_recommended and (row.get("hide_recommendation_from_metadata") or "").strip():
                counts["skipped"] += 1
                writer.writerow({
                    "id": row.get("id", ""), "status": "skipped", "action": "skip_hide_recommended",
                    "source_path": "", "dest_path": "", "proposed_folder": folder,
                    "proposed_filename": row.get("proposed_filename", ""),
                    "conversion_required": row.get("conversion_required", ""),
                    "hide_recommendation_from_metadata": row.get("hide_recommendation_from_metadata", ""),
                    "message": "Skipped because manifest recommended hiding after spot-check."
                })
                continue
            if args.max_files and counts["planned"] >= args.max_files:
                break

            src, src_msg = row_source_path(row, source_root)
            if src is None:
                counts["missing"] += 1
                writer.writerow({
                    "id": row.get("id", ""), "status": "missing", "action": "none",
                    "source_path": "", "dest_path": "", "proposed_folder": folder,
                    "proposed_filename": row.get("proposed_filename", ""),
                    "conversion_required": row.get("conversion_required", ""),
                    "hide_recommendation_from_metadata": row.get("hide_recommendation_from_metadata", ""),
                    "message": src_msg
                })
                continue

            dest = row_dest_path(row, dest_root, src, args.convert_to_wav)
            action = "convert" if (args.convert_to_wav and src.suffix.lower() != ".wav") else "copy"

            if dest.exists():
                if args.on_existing == "skip":
                    counts["skipped"] += 1
                    writer.writerow({
                        "id": row.get("id", ""), "status": "skipped", "action": "existing_skip",
                        "source_path": str(src), "dest_path": str(dest), "proposed_folder": folder,
                        "proposed_filename": row.get("proposed_filename", ""),
                        "conversion_required": row.get("conversion_required", ""),
                        "hide_recommendation_from_metadata": row.get("hide_recommendation_from_metadata", ""),
                        "message": "Destination already exists."
                    })
                    continue
                if args.on_existing == "unique":
                    dest = unique_path(dest)
                # overwrite means keep dest as-is

            counts["planned"] += 1
            try:
                if action == "convert":
                    status, msg = run_ffmpeg(args.ffmpeg, src, dest, args.wav_codec, args.execute)
                else:
                    status, msg = copy_file(src, dest, args.execute)
                if status in ("copied", "dry_run_copy"):
                    counts["copied"] += 1
                elif status in ("converted", "dry_run_convert"):
                    counts["converted"] += 1
                elif status == "error":
                    counts["errors"] += 1
            except Exception as e:
                status, msg = "error", repr(e)
                counts["errors"] += 1

            writer.writerow({
                "id": row.get("id", ""), "status": status, "action": action,
                "source_path": str(src), "dest_path": str(dest), "proposed_folder": folder,
                "proposed_filename": row.get("proposed_filename", ""),
                "conversion_required": row.get("conversion_required", ""),
                "hide_recommendation_from_metadata": row.get("hide_recommendation_from_metadata", ""),
                "message": msg
            })

    mode = "EXECUTE" if args.execute else "DRY RUN"
    print(f"Mode: {mode}")
    for k, v in counts.items():
        print(f"{k}: {v}")
    print(f"Log: {log_path}")
    if not args.execute:
        print("No files were copied or converted. Re-run with --execute after inspecting the log.")
    return 0 if counts["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
