#!/usr/bin/env python3
"""
Copy a Sononym-proposed sample library into physical folders, with optional safer
non-WAV to WAV conversion.

This script consumes sononym_proposed_manifest.csv and writes files into
proposed_active_relpath folders. It never deletes or modifies source files.

Key safety defaults:
- dry run unless --execute is passed
- source files are never deleted or modified
- no symlinks or hardlinks
- converted non-WAV files default to 24-bit PCM WAV, not 16-bit
- channel count and sample rate are preserved unless you explicitly override them
- source metadata is mapped into the destination where ffmpeg supports it
- optional ffprobe validation logs source and destination technical metadata

Examples:
  Dry run:
    python organize_sononym_samples_v2.py --manifest sononym_proposed_manifest.csv \
      --source-root "D:\\Samples_ORIGINAL_ARCHIVE" --dest-root "D:\\Samples_ACTIVE"

  Copy only, leaving non-WAV files as their original type:
    python organize_sononym_samples_v2.py --manifest sononym_proposed_manifest.csv \
      --source-root "D:\\Samples_ORIGINAL_ARCHIVE" --dest-root "D:\\Samples_ACTIVE" --execute

  Convert non-WAV files to 24-bit WAV:
    python organize_sononym_samples_v2.py --manifest sononym_proposed_manifest.csv \
      --source-root "D:\\Samples_ORIGINAL_ARCHIVE" --dest-root "D:\\Samples_ACTIVE" \
      --convert-to-wav --execute
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

AUDIO_EXTS = {".wav", ".aif", ".aiff", ".flac", ".mp3", ".ogg", ".m4a", ".aac", ".wma"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Copy samples into proposed library folders from Sononym manifest.")
    parser.add_argument("--manifest", required=True, help="Path to sononym_proposed_manifest.csv")
    parser.add_argument("--source-root", required=True, help="Root folder containing the original sample files")
    parser.add_argument("--dest-root", required=True, help="Destination root for the active organized library")
    parser.add_argument("--execute", action="store_true", help="Actually copy/convert files. Without this, only dry-runs.")
    parser.add_argument("--convert-to-wav", action="store_true", help="Convert non-WAV files to WAV using ffmpeg instead of copying them with original extension.")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="Path to ffmpeg executable. Default: ffmpeg on PATH.")
    parser.add_argument("--ffprobe", default="ffprobe", help="Path to ffprobe executable. Default: ffprobe on PATH.")
    parser.add_argument("--wav-codec", default="pcm_s24le", choices=["pcm_s16le", "pcm_s24le", "pcm_f32le"], help="Codec used when --convert-to-wav is set. Default: pcm_s24le.")
    parser.add_argument("--sample-rate", type=int, default=0, help="Optional output sample rate override, e.g. 44100 or 48000. Default preserves source rate.")
    parser.add_argument("--channels", type=int, default=0, help="Optional output channel count override, e.g. 1 or 2. Default preserves source channel count.")
    parser.add_argument("--skip-hide-recommended", action="store_true", help="Skip rows where hide_recommendation_from_metadata is non-empty.")
    parser.add_argument("--only-folders-starting", default="", help="Optional prefix filter, e.g. 01_Drums_OneShots/Kicks")
    parser.add_argument("--max-files", type=int, default=0, help="Optional limit for testing, e.g. --max-files 50")
    parser.add_argument("--on-existing", choices=["skip", "overwrite", "unique"], default="skip", help="What to do if destination exists. Default: skip.")
    parser.add_argument("--no-validate", action="store_true", help="Do not run ffprobe validation for copied/converted files.")
    parser.add_argument("--log", default="organize_sononym_samples_log.csv", help="Output log CSV path")
    return parser.parse_args()


def normalize_relpath(p: str) -> Path:
    p = (p or "").replace("\\", "/").strip()
    while p.startswith("/"):
        p = p[1:]
    if len(p) >= 3 and p[1] == ":" and p[2] == "/":
        p = p[3:]
    parts = [part for part in p.split("/") if part not in ("", ".", "..")]
    return Path(*parts) if parts else Path()


def row_source_path(row: Dict[str, str], source_root: Path) -> Tuple[Optional[Path], str]:
    candidates = []
    path_abs = (row.get("path_abs") or row.get("orig_path_abs") or "").strip()
    if path_abs:
        p = Path(path_abs)
        if p.exists():
            candidates.append(p)
    path_rel = (row.get("path_rel") or row.get("orig_path_rel") or "").strip()
    if path_rel:
        candidates.append(source_root / normalize_relpath(path_rel))
    folder = (row.get("folder") or row.get("orig_folder") or "").strip()
    basename = (row.get("basename") or row.get("orig_basename") or "").strip()
    if folder and basename:
        candidates.append(source_root / normalize_relpath(folder) / basename)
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
    stem, suffix, parent = dest.stem, dest.suffix, dest.parent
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
    dest = dest_root / normalize_relpath(rel)
    src_ext = src.suffix.lower()
    if src_ext != ".wav" and not convert_to_wav:
        dest = dest.with_suffix(src.suffix)
    elif convert_to_wav and src_ext != ".wav":
        dest = dest.with_suffix(".wav")
    return dest


def ffprobe_info(ffprobe: str, path: Path) -> Dict[str, str]:
    cmd = [
        ffprobe, "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,codec_type,sample_rate,channels,channel_layout,sample_fmt,bits_per_sample,duration:format=duration,format_name,format_long_name,bit_rate",
        "-of", "json", str(path)
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        return {"probe_error": proc.stderr[-500:].replace("\n", " ")}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"probe_error": "ffprobe returned invalid JSON"}
    stream = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}
    out = {
        "codec_name": str(stream.get("codec_name", "")),
        "sample_rate": str(stream.get("sample_rate", "")),
        "channels": str(stream.get("channels", "")),
        "channel_layout": str(stream.get("channel_layout", "")),
        "sample_fmt": str(stream.get("sample_fmt", "")),
        "bits_per_sample": str(stream.get("bits_per_sample", "")),
        "stream_duration": str(stream.get("duration", "")),
        "format_duration": str(fmt.get("duration", "")),
        "format_name": str(fmt.get("format_name", "")),
        "bit_rate": str(fmt.get("bit_rate", "")),
    }
    return out


def compare_probe(src_info: Dict[str, str], dest_info: Dict[str, str], converted: bool) -> str:
    if "probe_error" in src_info or "probe_error" in dest_info:
        return "probe_warning"
    warnings = []
    if src_info.get("sample_rate") and dest_info.get("sample_rate") and src_info.get("sample_rate") != dest_info.get("sample_rate"):
        warnings.append("sample_rate_changed")
    if src_info.get("channels") and dest_info.get("channels") and src_info.get("channels") != dest_info.get("channels"):
        warnings.append("channels_changed")
    if converted and dest_info.get("codec_name") not in {"pcm_s16le", "pcm_s24le", "pcm_f32le"}:
        warnings.append("dest_not_expected_pcm_wav")
    return ";".join(warnings) if warnings else "ok"


def run_ffmpeg(args: argparse.Namespace, src: Path, dest: Path) -> Tuple[str, str, str]:
    cmd = [args.ffmpeg, "-y", "-i", str(src), "-map_metadata", "0", "-c:a", args.wav_codec]
    if args.sample_rate:
        cmd += ["-ar", str(args.sample_rate)]
    if args.channels:
        cmd += ["-ac", str(args.channels)]
    cmd += [str(dest)]
    if not args.execute:
        return "dry_run_convert", " ".join(cmd), ""
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        return "error", proc.stderr[-1000:], ""
    shutil.copystat(src, dest, follow_symlinks=True)
    return "converted", "", " ".join(cmd)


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

    counts = {"rows_seen": 0, "planned": 0, "copied": 0, "converted": 0, "skipped": 0, "missing": 0, "errors": 0, "validation_warnings": 0}

    with manifest.open("r", newline="", encoding="utf-8-sig") as f_in, log_path.open("w", newline="", encoding="utf-8") as f_log:
        reader = csv.DictReader(f_in)
        log_fields = [
            "id", "status", "action", "source_path", "dest_path", "proposed_folder", "proposed_filename",
            "conversion_required", "hide_recommendation_from_metadata", "source_codec", "dest_codec",
            "source_sample_rate", "dest_sample_rate", "source_channels", "dest_channels",
            "source_bits_per_sample", "dest_bits_per_sample", "source_sample_fmt", "dest_sample_fmt",
            "validation", "message"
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
                    "validation": "not_run", "message": "Skipped because manifest recommended hiding after spot-check."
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
                    "validation": "not_run", "message": src_msg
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
                        "validation": "not_run", "message": "Destination already exists."
                    })
                    continue
                if args.on_existing == "unique":
                    dest = unique_path(dest)

            counts["planned"] += 1
            cmd_or_msg = ""
            try:
                if action == "convert":
                    status, msg, cmd_or_msg = run_ffmpeg(args, src, dest)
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

            src_info: Dict[str, str] = {}
            dest_info: Dict[str, str] = {}
            validation = "not_run"
            if args.execute and not args.no_validate and status in ("copied", "converted"):
                src_info = ffprobe_info(args.ffprobe, src)
                dest_info = ffprobe_info(args.ffprobe, dest)
                validation = compare_probe(src_info, dest_info, converted=(action == "convert"))
                if validation not in ("ok", "not_run"):
                    counts["validation_warnings"] += 1
            elif not args.execute:
                validation = "dry_run"

            writer.writerow({
                "id": row.get("id", ""), "status": status, "action": action,
                "source_path": str(src), "dest_path": str(dest), "proposed_folder": folder,
                "proposed_filename": row.get("proposed_filename", ""),
                "conversion_required": row.get("conversion_required", ""),
                "hide_recommendation_from_metadata": row.get("hide_recommendation_from_metadata", ""),
                "source_codec": src_info.get("codec_name", ""), "dest_codec": dest_info.get("codec_name", ""),
                "source_sample_rate": src_info.get("sample_rate", ""), "dest_sample_rate": dest_info.get("sample_rate", ""),
                "source_channels": src_info.get("channels", ""), "dest_channels": dest_info.get("channels", ""),
                "source_bits_per_sample": src_info.get("bits_per_sample", ""), "dest_bits_per_sample": dest_info.get("bits_per_sample", ""),
                "source_sample_fmt": src_info.get("sample_fmt", ""), "dest_sample_fmt": dest_info.get("sample_fmt", ""),
                "validation": validation,
                "message": msg or cmd_or_msg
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
