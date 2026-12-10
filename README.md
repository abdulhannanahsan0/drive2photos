<div align="center">

# drive2photos

**Copy a Google Drive photo archive into Google Photos with albums and correct capture dates, using parallel uploads that resume where they stopped.**

![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Google APIs](https://img.shields.io/badge/Google-Drive%20%2B%20Photos%20Library%20API-4285F4?logo=google&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-blue)

</div>

---

Google Photos has no "import from Drive". Downloading tens of gigabytes and re-uploading them by hand loses the folder structure, and every photo that has no EXIF date ends up dated *today*. This tool streams files Drive → Photos directly and fixes both problems.

## Features

- **Folder → album mapping.** Each subfolder becomes an album, loose files go into an album named after the parent folder, and an optional video-only folder goes straight to the timeline.
- **Fixes dates before upload.** When a JPEG or PNG has no `DateTimeOriginal`, the date is recovered from the filename (`IMG-20191123-WA0001`, `2019-11-23_…`, millisecond or second Unix timestamps such as `FB_IMG_1707316776500`) or from Drive's `createdTime`, and written into EXIF. Existing tags such as orientation and camera model are kept.
- **Parallel and resilient.** A pooled HTTP session, 4 upload workers (2 for video), exponential back-off on HTTP 429/403/503 and quota errors, and timeouts that scale with file size.
- **Resumable.** Uploaded Drive IDs are saved to a local cache every 50 items, which is the Photos `batchCreate` limit. Interrupt it at any time and rerun it to continue.
- **Pause and status.** Touching a pause file stops the sync cleanly. Live progress (file, count, %, rolling 5-second MB/s) is written to a JSON file, so a status-bar widget such as Waybar can show it.

## How it works

```mermaid
flowchart LR
    D[(Google Drive<br/>folder tree)] -->|list media| S[Scanner<br/>skip already-synced IDs]
    S --> P[Thread pool<br/>download → fix EXIF → upload bytes]
    P -->|upload tokens| B[batchCreate<br/>50 per call, into album]
    B --> G[(Google Photos)]
    B --> C[synced.json cache]
    P --> J[status.json]
```

## Setup

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project, enable the **Google Drive API** and the **Photos Library API**, and create an **OAuth client ID (Desktop app)**. Download it as `credentials.json` into this folder.
2. Install the dependencies and run it:

```bash
pip install -r requirements.txt
export D2P_PARENT_FOLDER_ID="<id from the Drive folder URL>"
export D2P_VIDEO_FOLDER_ID="<optional>"
python3 drive2photos.py          # opens a browser once for consent, then saves token.pickle
```

| Variable | Default | Purpose |
|---|---|---|
| `D2P_PARENT_FOLDER_ID` | required | Root Drive folder; subfolders become albums |
| `D2P_VIDEO_FOLDER_ID` | none | Folder whose videos go to the timeline with no album |
| `D2P_STATE_DIR` | `~/.local/state/drive2photos` | `synced.json`, `status.json`, and the `paused` flag |

Pause a running sync with `touch ~/.local/state/drive2photos/paused`, and resume by deleting the file and running the script again.

> Scopes requested: `drive.readonly` and `photoslibrary.appendonly`. The tool can't modify or delete anything in either service.

## License

MIT. See [LICENSE](LICENSE).
