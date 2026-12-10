import os
import pickle
import requests
import json
import time
import threading
import re
import io
import piexif
from PIL import Image
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

# 1. Configuration Settings (environment variables; see README)
PARENT_FOLDER_ID = os.environ.get("D2P_PARENT_FOLDER_ID", "")   # Drive folder whose subfolders become albums
VIDEO_ONLY_FOLDER_ID = os.environ.get("D2P_VIDEO_FOLDER_ID", "")  # optional: videos go straight to the timeline

# API Scopes required for both Drive read-only and Photos append-only access
SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/photoslibrary.appendonly"
]

STATE_DIR = os.environ.get(
    "D2P_STATE_DIR",
    os.path.join(os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")), "drive2photos"))
PAUSE_FLAG = os.path.join(STATE_DIR, "paused")                # touch this file to pause a running sync
STATUS_FILE = os.path.join(STATE_DIR, "status.json")          # live progress, for a status bar widget
SYNCED_CACHE_FILE = os.path.join(STATE_DIR, "synced.json")    # Drive file IDs already uploaded

# --- High-Performance Session & Connection Pooling ---
session = requests.Session()

# Configure urllib3 retries for general connection errors
retry_strategy = Retry(
    total=5,
    backoff_factor=1,
    status_forcelist=[500, 502, 503, 504],
    raise_on_status=False
)

# Pool size of 24 to support 16 concurrent threads comfortably
adapter = HTTPAdapter(pool_connections=24, pool_maxsize=24, max_retries=retry_strategy)
session.mount("https://", adapter)
session.mount("http://", adapter)

# --- Synced Cache State ---
synced_ids = set()
cache_lock = threading.Lock()

def load_synced_cache():
    """Loads the set of Google Drive file IDs that have already been synced."""
    global synced_ids
    if os.path.exists(SYNCED_CACHE_FILE):
        try:
            with open(SYNCED_CACHE_FILE, "r") as f:
                synced_ids = set(json.load(f))
            print(f"Loaded {len(synced_ids)} synced items from cache.")
        except Exception as e:
            print(f"Error loading synced cache: {e}")
            synced_ids = set()

def save_synced_cache():
    """Saves the set of successfully synced Google Drive file IDs to disk."""
    try:
        os.makedirs(os.path.dirname(SYNCED_CACHE_FILE), exist_ok=True)
        with open(SYNCED_CACHE_FILE, "w") as f:
            json.dump(list(synced_ids), f)
    except Exception as e:
        print(f"Error saving synced cache: {e}")

# --- Rolling Window Speed Tracker ---
speed_history = []
speed_lock = threading.Lock()

def record_upload_and_get_speed(file_size):
    """Calculates the real-time upload speed using a 5-second rolling window."""
    with speed_lock:
        current_time = time.time()
        if file_size > 0:
            speed_history.append((current_time, file_size))
        
        # Keep only the last 5 seconds of history
        cutoff = current_time - 5.0
        while speed_history and speed_history[0][0] < cutoff:
            speed_history.pop(0)
            
        if len(speed_history) < 2:
            return 0.0
            
        total_bytes = sum(b for t, b in speed_history)
        time_span = current_time - speed_history[0][0]
        
        if time_span > 0.1:
            return (total_bytes / (1024 * 1024)) / time_span
        return 0.0

# --- Metadata Injection Helpers (fixes 2026/old photo date issue) ---
def parse_date_from_filename(filename):
    """Extracts date taken from common camera/social media filename patterns."""
    # Pattern 1: 8 digits starting with 19 or 20 (e.g. IMG-20191123-WA0001, 20220225_183017)
    match = re.search(r'(?<!\d)(19\d{6}|20\d{6})(?!\d)', filename)
    if match:
        date_str = match.group(1)
        try:
            return datetime.strptime(date_str, "%Y%m%d")
        except ValueError:
            pass
            
    # Pattern 2: 2019-11-23 or 2019_11_23 style separators
    match = re.search(r'(?<!\d)(19\d{2}|20\d{2})[-_](0[1-9]|1[0-2])[-_](0[1-9]|[12]\d|3[01])(?!\d)', filename)
    if match:
        try:
            return datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            pass
            
    # Pattern 3: Unix millisecond timestamp (e.g. FB_IMG_1707316776500.jpg)
    match = re.search(r'(?<!\d)(1[0-9]{12})(?!\d)', filename)
    if match:
        try:
            return datetime.fromtimestamp(int(match.group(1)) / 1000)
        except Exception:
            pass
            
    # Pattern 4: Unix timestamp in seconds (10 digits starting with 1)
    match = re.search(r'(?<!\d)(1[0-9]{9})(?!\d)', filename)
    if match:
        try:
            return datetime.fromtimestamp(int(match.group(1)))
        except Exception:
            pass
            
    return None

def get_best_date(file_name, created_time_str):
    """Determines the best capture date based on filename or Drive createdTime."""
    parsed_date = parse_date_from_filename(file_name)
    if parsed_date:
        return parsed_date
        
    # Fallback to Google Drive createdTime metadata
    if created_time_str:
        try:
            dt = datetime.strptime(created_time_str.split('.')[0].replace('Z', ''), "%Y-%m-%dT%H:%M:%S")
            return dt
        except Exception:
            pass
    return None

def inject_exif_date_if_missing(file_bytes, file_name, created_time_str):
    """Injects DateTimeOriginal EXIF tag into JPEGs and PNGs if missing so Google Photos dates them correctly."""
    try:
        # Skip EXIF injection for videos, GIFs, WebPs, and other formats that don't support EXIF headers
        non_exif_formats = ('.mp4', '.mov', '.mkv', '.webm', '.avi', '.3gp', '.m4v', '.gif', '.webp')
        if file_name.lower().endswith(non_exif_formats):
            return file_bytes

        dt = get_best_date(file_name, created_time_str)
        if not dt:
            return file_bytes
            
        exif_date_str = dt.strftime("%Y:%m:%d %H:%M:%S")
        is_png = file_name.lower().endswith('.png') or 'png' in file_name.lower()
        
        if is_png:
            img = Image.open(io.BytesIO(file_bytes))
            # If DateTimeOriginal tag (36867) already exists in getexif(), skip
            if img.getexif() and 36867 in img.getexif():
                return file_bytes
                
            exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
            exif_dict["Exif"][piexif.ExifIFD.DateTimeOriginal] = exif_date_str.encode('utf-8')
            exif_dict["Exif"][piexif.ExifIFD.DateTimeDigitized] = exif_date_str.encode('utf-8')
            exif_dict["0th"][piexif.ImageIFD.DateTime] = exif_date_str.encode('utf-8')
            exif_bytes = piexif.dump(exif_dict)
            
            output = io.BytesIO()
            img.save(output, format="PNG", exif=exif_bytes)
            return output.getvalue()
        else:
            # JPEG EXIF injection - merge with existing tags to preserve orientation, model, etc.
            try:
                exif_dict = piexif.load(file_bytes)
            except Exception:
                exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
                
            if "Exif" not in exif_dict:
                exif_dict["Exif"] = {}
            if "0th" not in exif_dict:
                exif_dict["0th"] = {}
                
            # If DateTimeOriginal already exists, do nothing
            if piexif.ExifIFD.DateTimeOriginal in exif_dict["Exif"]:
                return file_bytes
                
            exif_dict["Exif"][piexif.ExifIFD.DateTimeOriginal] = exif_date_str.encode('utf-8')
            exif_dict["Exif"][piexif.ExifIFD.DateTimeDigitized] = exif_date_str.encode('utf-8')
            exif_dict["0th"][piexif.ImageIFD.DateTime] = exif_date_str.encode('utf-8')
            
            exif_bytes = piexif.dump(exif_dict)
            output = io.BytesIO()
            piexif.insert(exif_bytes, file_bytes, output)
            return output.getvalue()
            
    except Exception as e:
        print(f"EXIF injection error for {file_name}: {e}")
        return file_bytes

def write_status(status, current_file="", uploaded=0, total=0, speed="N/A"):
    """Writes the current sync status to a JSON file for Waybar integration."""
    try:
        os.makedirs(os.path.dirname(STATUS_FILE), exist_ok=True)
        pct = (uploaded / total * 100) if total > 0 else 0.0
        with open(STATUS_FILE, "w") as f:
            json.dump({
                "status": status,
                "current_file": current_file,
                "uploaded": uploaded,
                "total": total,
                "percentage": pct,
                "speed": speed
            }, f)
    except Exception:
        pass

def get_services():
    """Authenticates the user and returns the Drive and Photos API credentials."""
    creds = None
    if os.path.exists("token.pickle"):
        with open("token.pickle", "rb") as token:
            creds = pickle.load(token)
            
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
            # Force the consent screen to show scope checkboxes even if previously authorized
            creds = flow.run_local_server(port=0, prompt='consent')
        with open("token.pickle", "wb") as token:
            pickle.dump(creds, token)

    # Build the standard Drive service
    drive_service = build("drive", "v3", credentials=creds)
    # Return credentials as well for raw requests needed by the Photos API
    return drive_service, creds

def get_drive_folder_name(drive_service, folder_id):
    """Retrieves the clean name of a Drive folder to use as the album title."""
    folder = drive_service.files().get(fileId=folder_id, fields="name").execute()
    return folder.get("name")

def get_subfolders(drive_service, parent_folder_id):
    """Retrieves a list of child folders within a parent Drive folder."""
    query = f"'{parent_folder_id}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    results = drive_service.files().list(
        q=query,
        fields="files(id, name)",
        pageSize=1000
    ).execute()
    return results.get("files", [])

def list_media_in_folder(drive_service, folder_id):
    """Lists all images and videos within a specific Drive folder, retrieving createdTime."""
    query = f"'{folder_id}' in parents and (mimeType contains 'image/' or mimeType contains 'video/')"
    results = drive_service.files().list(
        q=query, 
        fields="files(id, name, mimeType, createdTime)", 
        pageSize=1000
    ).execute()
    return results.get("files", [])

token_lock = threading.Lock()

def get_valid_token(creds):
    """Ensures the OAuth credentials are valid and refreshes them if expired (thread-safe)."""
    with token_lock:
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                    # Save the refreshed credentials back to pickle file
                    with open("token.pickle", "wb") as token_file:
                        pickle.dump(creds, token_file)
                except Exception as e:
                    print(f"Error refreshing OAuth token: {e}")
        return creds.token

def create_photos_album(creds, album_name):
    """Creates a new album in Google Photos and returns its unique ID."""
    try:
        token = get_valid_token(creds)
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }
        payload = {"album": {"title": album_name}}
        response = session.post("https://photoslibrary.googleapis.com/v1/albums", headers=headers, json=payload)
        res_json = response.json()
        album_id = res_json.get("id")
        print(f"create_photos_album: Created album '{album_name}' with ID: {album_id} (status: {response.status_code})")
        return album_id
    except Exception as e:
        print(f"Error creating album '{album_name}': {e}")
        return None

def upload_file_to_photos(creds, file_id, file_name, mime_type, created_time):
    """Downloads file from Drive, injects EXIF metadata if missing, and uploads to Photos."""
    try:
        token = get_valid_token(creds)
        # 1. Download byte stream from Drive using raw requests
        download_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
        download_headers = {"Authorization": f"Bearer {token}"}
        download_response = session.get(download_url, headers=download_headers, timeout=120)
        
        if download_response.status_code != 200:
            print(f"Failed to download {file_name} from Drive: {download_response.text}")
            return None, 0
            
        file_bytes = download_response.content
        
        # 2. Inject capture date EXIF metadata if missing (JPEG and PNG)
        file_bytes = inject_exif_date_if_missing(file_bytes, file_name, created_time)
        file_size = len(file_bytes)
    except Exception as e:
        print(f"Exception downloading {file_name}: {e}")
        return None, 0

    # 3. Upload byte stream to Google Photos
    upload_url = "https://photoslibrary.googleapis.com/v1/uploads"
    upload_headers = {
        "Authorization": f"Bearer {token}",
        "Content-type": "application/octet-stream",
        "X-Goog-Upload-Content-Type": mime_type,
        "X-Goog-Upload-Protocol": "raw"
    }
    
    # Calculate a dynamic timeout based on file size (minimum 0.5 MB/s transfer rate), minimum 300s
    dynamic_timeout = max(300, int(file_size / (0.5 * 1024 * 1024)))
    
    max_retries = 5
    backoff = 3
    
    for attempt in range(max_retries):
        try:
            upload_response = session.post(upload_url, headers=upload_headers, data=file_bytes, timeout=dynamic_timeout)
            
            if upload_response.status_code == 200:
                return upload_response.text, file_size
                
            is_rate_limited = (
                upload_response.status_code in [429, 403, 503] or
                "quota" in upload_response.text.lower() or
                "rate limit" in upload_response.text.lower()
            )
            
            if is_rate_limited:
                wait_time = backoff * (2 ** attempt)
                print(f"Rate limit / quota hit uploading {file_name} (status {upload_response.status_code}). Waiting {wait_time}s before retry...")
                time.sleep(wait_time)
                continue
            else:
                print(f"Failed to upload {file_name} to Photos (status {upload_response.status_code}): {upload_response.text}")
                return None, 0
        except Exception as e:
            wait_time = backoff * (2 ** attempt)
            print(f"Exception uploading {file_name} on attempt {attempt}: {e}. Waiting {wait_time}s...")
            time.sleep(wait_time)
            
    print(f"Failed to upload {file_name} after {max_retries} attempts.")
    return None, 0

def batch_register_media(creds, upload_tokens, album_id=None):
    """Registers uploaded tokens in the Photos library, optionally assigning them to an album."""
    token = get_valid_token(creds)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    
    # Structure the elements for the batch creation endpoint
    new_media_items = [{"simpleMediaItem": {"uploadToken": token}} for token in upload_tokens]
    
    # Chunk the items into groups of 50 to honor the strict Photos API limit
    chunk_size = 50
    for i in range(0, len(new_media_items), chunk_size):
        chunk = new_media_items[i:i + chunk_size]
        
        payload = {"newMediaItems": chunk}
        if album_id:
            payload["albumId"] = album_id
            
        response = session.post(
            "https://photoslibrary.googleapis.com/v1/mediaItems:batchCreate", 
            headers=headers, 
            json=payload
        )
        if response.status_code != 200:
            print(f"Error registering batch: {response.text}")

def upload_folder_media_parallel(creds, media_files, album_name, album_id, items_processed_ref, total_items, bytes_uploaded_ref, max_workers=4):
    """Uploads media files in parallel, registers them incrementally, and updates the local sync cache."""
    # List of (file_id, upload_token) tuples
    batch_items = []
    
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {}
        for file in media_files:
            if os.path.exists(PAUSE_FLAG):
                print("Sync paused. Exiting thread submissions.")
                break
            future = executor.submit(
                upload_file_to_photos, 
                creds, 
                file['id'], 
                file['name'], 
                file['mimeType'],
                file.get('createdTime', '')
            )
            futures[future] = file
            
        for future in as_completed(futures):
            file = futures[future]
            if os.path.exists(PAUSE_FLAG):
                print("Sync paused. Terminating folder uploads.")
                break
                
            try:
                token, file_size = future.result()
                if token:
                    batch_items.append((file['id'], token))
                    bytes_uploaded_ref[0] += file_size
                    # Record the upload and calculate rolling speed
                    rolling_speed = record_upload_and_get_speed(file_size)
                else:
                    rolling_speed = record_upload_and_get_speed(0)
            except Exception as e:
                print(f"Error uploading {file['name']}: {e}")
                rolling_speed = record_upload_and_get_speed(0)
                
            items_processed_ref[0] += 1
            
            speed_str = f"{rolling_speed:.1f} MB/s" if rolling_speed > 0 else "N/A"
                
            print(f"[{items_processed_ref[0]}/{total_items}] Uploaded {file['name']} ({speed_str})")
            write_status(
                "syncing", 
                current_file=file['name'], 
                uploaded=items_processed_ref[0], 
                total=total_items, 
                speed=speed_str
            )
            
            # --- Incremental Batch Registration (Every 50 uploads) ---
            if len(batch_items) >= 50:
                chunk = batch_items[:50]
                batch_items = batch_items[50:]
                
                chunk_tokens = [item[1] for item in chunk]
                chunk_ids = [item[0] for item in chunk]
                
                print(f"Incremental Registration: Adding 50 items to album '{album_name}'...")
                batch_register_media(creds, chunk_tokens, album_id)
                
                # Mark as synced in local cache
                with cache_lock:
                    synced_ids.update(chunk_ids)
                    save_synced_cache()
            
    # Return any remaining un-registered tokens and ids
    return batch_items

def retry_api_call(func, *args, max_retries=5, **kwargs):
    """Helper to retry Google API calls with exponential backoff on failure."""
    backoff = 2
    for attempt in range(max_retries):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            if attempt == max_retries - 1:
                raise e
            wait_time = backoff * (2 ** attempt)
            print(f"API call failed: {e}. Retrying in {wait_time}s...")
            time.sleep(wait_time)

# --- Main Execution Flow ---
def main():
    if not PARENT_FOLDER_ID:
        raise SystemExit("Set D2P_PARENT_FOLDER_ID to the ID of the Drive folder to sync (see README).")
    if os.path.exists(PAUSE_FLAG):
        print("Sync is paused. Exiting.")
        return

    drive_service, creds = get_services()
    
    write_status("starting")
    load_synced_cache()
    
    # Step 1: Scan and collect all media tasks to count total items
    total_items = 0
    
    # 1. Loose files in Parent Folder
    loose_files = []
    parent_album_name = "Drive Sync"  # Default fallback name
    try:
        parent_album_name = retry_api_call(get_drive_folder_name, drive_service, PARENT_FOLDER_ID)
        print(f"Scanning loose files in parent folder '{parent_album_name}'...")
        all_loose = retry_api_call(list_media_in_folder, drive_service, PARENT_FOLDER_ID)
        # Filter out already synced files
        loose_files = [f for f in all_loose if f['id'] not in synced_ids]
        total_items += len(loose_files)
    except Exception as e:
        print(f"Fatal error scanning parent folder: {e}")
        write_status("failed", total=total_items)
        raise e
        
    # 2. Subfolders under Parent Folder
    subfolder_tasks = []
    try:
        print("Scanning subfolders...")
        subfolders = retry_api_call(get_subfolders, drive_service, PARENT_FOLDER_ID)
        for folder in subfolders:
            if os.path.exists(PAUSE_FLAG):
                print("Sync paused. Exiting.")
                write_status("paused", total=total_items)
                return
            print(f"Scanning subfolder '{folder['name']}'...")
            media_files = retry_api_call(list_media_in_folder, drive_service, folder['id'])
            # Filter out already synced files
            media_files = [f for f in media_files if f['id'] not in synced_ids]
            if media_files:
                subfolder_tasks.append((folder['name'], folder['id'], media_files))
                total_items += len(media_files)
    except Exception as e:
        print(f"Fatal error scanning subfolders: {e}")
        write_status("failed", total=total_items)
        raise e
        
    # 3. Video-only files
    video_files = []
    if VIDEO_ONLY_FOLDER_ID:
        try:
            print("Scanning video-only folder...")
            all_videos = retry_api_call(list_media_in_folder, drive_service, VIDEO_ONLY_FOLDER_ID)
            # Filter out already synced files
            video_files = [f for f in all_videos if f['id'] not in synced_ids]
            total_items += len(video_files)
        except Exception as e:
            print(f"Fatal error scanning video folder: {e}")
            write_status("failed", total=total_items)
            raise e
            
    if total_items == 0:
        print("No new media items found to sync.")
        write_status("synced", total=0)
        return
        
    print(f"Found {total_items} new items to sync across all folders.")
    
    items_processed_ref = [0]
    bytes_uploaded_ref = [0]
    
    write_status("syncing", uploaded=0, total=total_items, speed="0.0 MB/s")
    
    # Part 1: Process Loose Files in Parent Folder
    if loose_files:
        album_id = create_photos_album(creds, parent_album_name)
        print(f"\nUploading loose files to parent album '{parent_album_name}' in parallel...")
        batch_items = upload_folder_media_parallel(
            creds, loose_files, parent_album_name, album_id, 
            items_processed_ref, total_items, bytes_uploaded_ref
        )
        if batch_items:
            chunk_tokens = [item[1] for item in batch_items]
            chunk_ids = [item[0] for item in batch_items]
            print(f"Registering final {len(chunk_tokens)} loose items into album '{parent_album_name}'...")
            batch_register_media(creds, chunk_tokens, album_id)
            with cache_lock:
                synced_ids.update(chunk_ids)
                save_synced_cache()
            
    # Part 2: Process Subfolders
    for name, folder_id, media_files in subfolder_tasks:
        if os.path.exists(PAUSE_FLAG):
            print("Sync paused. Exiting.")
            write_status("paused", uploaded=items_processed_ref[0], total=total_items)
            return
            
        album_id = create_photos_album(creds, name)
        print(f"\nUploading files to album '{name}' in parallel...")
        batch_items = upload_folder_media_parallel(
            creds, media_files, name, album_id, 
            items_processed_ref, total_items, bytes_uploaded_ref
        )
        if batch_items:
            chunk_tokens = [item[1] for item in batch_items]
            chunk_ids = [item[0] for item in batch_items]
            print(f"Registering final {len(chunk_tokens)} items into album '{name}'...")
            batch_register_media(creds, chunk_tokens, album_id)
            with cache_lock:
                synced_ids.update(chunk_ids)
                save_synced_cache()
            
    # Part 3: Process Video-Only Folder
    if video_files:
        if os.path.exists(PAUSE_FLAG):
            print("Sync paused. Exiting.")
            write_status("paused", uploaded=items_processed_ref[0], total=total_items)
            return
            
        print(f"\nUploading videos directly to timeline in parallel...")
        batch_items = upload_folder_media_parallel(
            creds, video_files, "Timeline", None, 
            items_processed_ref, total_items, bytes_uploaded_ref,
            max_workers=2
        )
        if batch_items:
            chunk_tokens = [item[1] for item in batch_items]
            chunk_ids = [item[0] for item in batch_items]
            print(f"Registering final {len(chunk_tokens)} videos directly to timeline...")
            batch_register_media(creds, chunk_tokens, album_id=None)
            with cache_lock:
                synced_ids.update(chunk_ids)
                save_synced_cache()
            
    print("Sync completed successfully.")
    write_status("synced", uploaded=total_items, total=total_items)
    
    # Clean up status file
    try:
        if os.path.exists(STATUS_FILE):
            os.remove(STATUS_FILE)
    except Exception:
        pass

if __name__ == "__main__":
    main()