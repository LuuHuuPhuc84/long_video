# -*- coding: utf-8 -*-
"""
.github/scripts/daily_upload_from_drive.py
==========================================
Tự động quét kho Google Drive Long Video (GDRIVE_FOLDER_ID) để tìm 1 tập đã render
nhưng chưa upload lên YouTube, kiểm tra chốt chặn 24h và chống trùng lặp,
sau đó upload lên YouTube và ghi file cờ `youtube_uploaded.json` vào thư mục Drive.
"""

import os
import re
import sys
import json
import argparse
import datetime
from pathlib import Path
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

sys.stdout.reconfigure(encoding="utf-8")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from upload_to_gdrive import get_drive_credentials, upload_json_to_folder
from upload_to_youtube import get_youtube_service, upload_video_to_youtube

TZ_VN = datetime.timezone(datetime.timedelta(hours=7))


def parse_iso_utc(dt_str):
    if not dt_str:
        return None
    s = str(dt_str).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def inspect_youtube_channel(youtube, window_hours=168):
    """
    Chỉ đếm các video Long (`#(nct_)ep*`) upload trong `window_hours` gần nhất (mặc định 168h = 1 tuần)
    để không bị xung đột bộ đếm với Shorts trên cùng kênh.
    """
    ch = youtube.channels().list(part="contentDetails", mine=True).execute()
    items = ch.get("items", [])
    if not items:
        return 0, {}, set(), 0

    uploads_pid = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    yt_ids = []
    page_token = None
    for _ in range(4):
        pl_res = youtube.playlistItems().list(
            part="snippet", playlistId=uploads_pid, maxResults=50, pageToken=page_token
        ).execute()
        for it in pl_res.get("items", []):
            vid_id = it.get("snippet", {}).get("resourceId", {}).get("videoId")
            if vid_id:
                yt_ids.append(vid_id)
        page_token = pl_res.get("nextPageToken")
        if not page_token:
            break

    if not yt_ids:
        return 0, {}, set(), 0

    vids_res = []
    for i in range(0, len(yt_ids), 50):
        chunk = yt_ids[i:i + 50]
        vids_res.extend(
            youtube.videos().list(part="snippet,status", id=",".join(chunk)).execute().get("items", [])
        )

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    today_vn = now_utc.astimezone(TZ_VN).date()
    cutoff_dt = now_utc - datetime.timedelta(hours=window_hours)

    uploads_in_window = 0
    existing_videos = {}
    occupied_dates_vn = set()
    max_ep_on_yt = 0

    for v in vids_res:
        yt_id = v["id"]
        snip = v.get("snippet", {})
        stat = v.get("status", {})
        pub_at_dt = parse_iso_utc(snip.get("publishedAt"))
        sched_dt = parse_iso_utc(stat.get("publishAt"))

        desc = snip.get("description", "") or ""
        tags = snip.get("tags", []) or []
        found_vid = None
        m = re.search(r"#?((?:nct_)?ep\d+)\b", desc, re.IGNORECASE)
        if m:
            found_vid = m.group(1).lower()
        else:
            for t in tags:
                if re.fullmatch(r"(?:nct_)?ep\d+", str(t).strip(), re.IGNORECASE):
                    found_vid = str(t).strip().lower()
                    break

        if found_vid:
            m_num = re.search(r"ep(\d+)$", found_vid, re.IGNORECASE)
            if m_num:
                ep_num = int(m_num.group(1))
                if ep_num > max_ep_on_yt:
                    max_ep_on_yt = ep_num

            if pub_at_dt and pub_at_dt >= cutoff_dt:
                uploads_in_window += 1

            if sched_dt:
                d_vn = sched_dt.astimezone(TZ_VN).date()
                if d_vn >= today_vn:
                    occupied_dates_vn.add(d_vn)
            elif pub_at_dt and stat.get("privacyStatus") == "public":
                d_vn = pub_at_dt.astimezone(TZ_VN).date()
                if d_vn >= today_vn:
                    occupied_dates_vn.add(d_vn)

            if found_vid not in existing_videos:
                existing_videos[found_vid] = {
                    "youtube_id": yt_id,
                    "youtube_url": f"https://www.youtube.com/watch?v={yt_id}",
                    "publish_at": stat.get("publishAt") or snip.get("publishedAt"),
                    "privacy_status": stat.get("privacyStatus"),
                }

    return uploads_in_window, existing_videos, occupied_dates_vn, max_ep_on_yt


def list_drive_episode_folders(drive_service, parent_folder_id):
    """Liệt kê tất cả thư mục con `(nct_)ep*` trong GDRIVE_FOLDER_ID, sắp xếp tăng dần theo số tập."""
    folders = []
    page_token = None
    while True:
        q = (
            f"'{parent_folder_id}' in parents "
            "and mimeType='application/vnd.google-apps.folder' "
            "and trashed=false"
        )
        res = drive_service.files().list(
            q=q,
            fields="nextPageToken, files(id, name)",
            pageSize=200,
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        for f in res.get("files", []):
            m = re.fullmatch(r"(?:nct_)?ep(\d+)", f["name"].strip(), re.IGNORECASE)
            if m:
                folders.append((int(m.group(1)), f["name"].strip().lower(), f["id"]))
        page_token = res.get("nextPageToken")
        if not page_token:
            break

    folders.sort(key=lambda x: x[0])
    return folders


def list_folder_files(drive_service, folder_id):
    q = f"'{folder_id}' in parents and trashed=false"
    res = drive_service.files().list(
        q=q,
        fields="files(id, name, mimeType)",
        pageSize=100,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    return {f["name"]: f["id"] for f in res.get("files", [])}


def download_drive_file(drive_service, file_id, dest_path):
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    request = drive_service.files().get_media(fileId=file_id, supportsAllDrives=True)
    with open(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request, chunksize=10 * 1024 * 1024)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def compute_next_schedule(existing_schedule_str, occupied_dates_vn, publish_hour="20:30"):
    now_vn = datetime.datetime.now(TZ_VN)
    hh, mm = [int(x) for x in publish_hour.split(":", 1)]

    if existing_schedule_str:
        try:
            dt_vn = datetime.datetime.strptime(str(existing_schedule_str).strip(), "%Y-%m-%d %H:%M").replace(tzinfo=TZ_VN)
            if dt_vn > now_vn + datetime.timedelta(minutes=15) and dt_vn.date() not in occupied_dates_vn:
                return dt_vn.strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass

    candidate_date = now_vn.date()
    while True:
        candidate_dt = datetime.datetime.combine(
            candidate_date, datetime.time(hh, mm), tzinfo=TZ_VN
        )
        if candidate_dt > now_vn + datetime.timedelta(minutes=20) and candidate_date not in occupied_dates_vn:
            return candidate_dt.strftime("%Y-%m-%d %H:%M")
        candidate_date += datetime.timedelta(days=1)


def load_upload_policy():
    policy_path = SCRIPT_DIR.parent / "upload_policy.json"
    policy = {"max_uploads_per_window": 1, "window_hours": 168, "publish_hour": "20:30"}
    if policy_path.exists():
        try:
            data = json.loads(policy_path.read_text(encoding="utf-8"))
            max_val = data.get("max_uploads_per_window", data.get("max_uploads_per_24h"))
            if isinstance(max_val, int):
                policy["max_uploads_per_window"] = max_val
            if isinstance(data.get("window_hours"), int):
                policy["window_hours"] = data["window_hours"]
            if data.get("publish_hour"):
                policy["publish_hour"] = str(data["publish_hour"]).strip()
        except Exception as e:
            print(f"⚠️ Không đọc được upload_policy.json ({e}), dùng mặc định.")
    return policy


def main():
    policy = load_upload_policy()
    env_max = (os.environ.get("MAX_UPLOADS_PER_24H") or "").strip()
    env_hour = (os.environ.get("PUBLISH_HOUR") or "").strip()

    parser = argparse.ArgumentParser(description="Daily upload 1 un-uploaded Long Video from Google Drive to YouTube.")
    parser.add_argument("--max-per-window", type=int, default=int(env_max) if env_max else policy["max_uploads_per_window"])
    parser.add_argument("--window-hours", type=int, default=policy["window_hours"])
    parser.add_argument("--video-id", default=(os.environ.get("TARGET_VIDEO_ID") or "").strip().lower())
    parser.add_argument("--publish-hour", default=env_hour or policy["publish_hour"])
    parser.add_argument("--dry-run", action="store_true", default=(os.environ.get("DRY_RUN", "false").lower() == "true"))
    parser.add_argument("--force", action="store_true", default=(os.environ.get("FORCE_UPLOAD", "false").lower() == "true"))
    args = parser.parse_args()

    gdrive_folder_id = (os.environ.get("GDRIVE_FOLDER_ID") or "").strip()
    if not gdrive_folder_id:
        print("❌ Thiếu GDRIVE_FOLDER_ID.")
        sys.exit(1)

    youtube = get_youtube_service()
    if not youtube:
        sys.exit(1)

    drive_creds = get_drive_credentials()
    if not drive_creds:
        print("❌ Không xác thực được Google Drive.")
        sys.exit(1)
    drive_service = build("drive", "v3", credentials=drive_creds)

    uploads_in_win, existing_yt, occupied_dates, max_ep_on_yt = inspect_youtube_channel(youtube, window_hours=args.window_hours)
    print(f"📊 Long Video trong {args.window_hours}h gần nhất: {uploads_in_win} upload (giới hạn: {args.max_per_window}/{args.window_hours}h).")
    if max_ep_on_yt > 0:
        print(f"📌 Tập Long lớn nhất hiện có trên YouTube: ep{max_ep_on_yt:02d} (chỉ upload tập có số > {max_ep_on_yt}).")

    if uploads_in_win >= args.max_per_window and not args.force:
        print(f"🛑 Đã đạt giới hạn {args.max_per_window} Long/{args.window_hours}h. Dừng an toàn.")
        return

    folders = list_drive_episode_folders(drive_service, gdrive_folder_id)
    print(f"📁 Tìm thấy {len(folders)} thư mục tập dài trên Google Drive.")

    selected = None
    backfilled = 0

    for ep_num, vid, folder_id in folders:
        if args.video_id and vid != args.video_id:
            continue
        if not args.video_id and ep_num <= max_ep_on_yt:
            continue

        files_map = list_folder_files(drive_service, folder_id)
        if "youtube_uploaded.json" in files_map:
            continue

        if vid in existing_yt:
            if not args.dry_run:
                marker = {
                    "video_id": vid,
                    "source": "youtube_sync_backfill",
                    **existing_yt[vid],
                }
                upload_json_to_folder(drive_service, marker, "youtube_uploaded.json", folder_id)
                backfilled += 1
            continue

        mp4_name = f"video_{vid}.mp4"
        if mp4_name in files_map and "info.json" in files_map:
            thumb_name = next((n for n in (f"thumbnail_{vid}.jpg", f"thumbnail_{vid}.png") if n in files_map), None)
            selected = (vid, folder_id, files_map, mp4_name, thumb_name)
            break

    if backfilled:
        print(f"🏷️ Đã ghi bổ sung cờ youtube_uploaded.json cho {backfilled} tập cũ đã có trên YouTube.")

    if not selected:
        print("✅ Không còn tập dài nào trên Google Drive cần upload lên YouTube.")
        return

    vid, folder_id, files_map, mp4_name, thumb_name = selected
    work_dir = Path("output") / vid
    work_dir.mkdir(parents=True, exist_ok=True)
    mp4_local = work_dir / mp4_name
    info_local = work_dir / "info.json"

    print(f"🎯 Chọn tập tiếp theo: {vid} (Drive folder: {folder_id})")
    download_drive_file(drive_service, files_map["info.json"], info_local)

    with open(info_local, "r", encoding="utf-8-sig") as f:
        info_data = json.load(f)

    next_sched = compute_next_schedule(info_data.get("schedule"), occupied_dates, args.publish_hour)
    info_data["schedule"] = next_sched
    with open(info_local, "w", encoding="utf-8") as f:
        json.dump(info_data, f, ensure_ascii=False, indent=2)

    print(f"📅 Lịch dự kiến phát sóng: {next_sched} (UTC+7)")
    if args.dry_run:
        print(f"🧪 [DRY-RUN] Sẽ upload {vid} từ Drive với lịch {next_sched}. Dừng tại đây.")
        return

    print(f"⬇️ Đang tải {mp4_name} từ Google Drive...")
    download_drive_file(drive_service, files_map[mp4_name], mp4_local)
    if thumb_name:
        print(f"⬇️ Đang tải {thumb_name} từ Google Drive...")
        download_drive_file(drive_service, files_map[thumb_name], work_dir / thumb_name)

    res = upload_video_to_youtube(str(mp4_local), vid)
    if isinstance(res, dict) and res.get("youtube_id"):
        marker = {
            "video_id": vid,
            "youtube_id": res["youtube_id"],
            "youtube_url": res["youtube_url"],
            "studio_url": res["studio_url"],
            "schedule": next_sched,
            "uploaded_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        upload_json_to_folder(drive_service, marker, "youtube_uploaded.json", folder_id)
        print(f"🏷️ Đã gắn cờ youtube_uploaded.json vào thư mục Drive của {vid}.")
    else:
        print(f"❌ Upload YouTube cho {vid} không thành công hoặc bị bỏ qua.")
        sys.exit(1)


if __name__ == "__main__":
    main()
