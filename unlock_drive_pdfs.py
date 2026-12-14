import json
import os
import tempfile
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
from pypdf import PdfReader, PdfWriter

SCOPES = ["https://www.googleapis.com/auth/drive"]
TOKEN_URI = "https://oauth2.googleapis.com/token"
LOCKED_SUBFOLDER_NAME = "Locked"
DEFAULT_FOLDERS_FILE = Path("folders.json")


def get_drive_service():
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("GOOGLE_REFRESH_TOKEN", "").strip()

    if not (client_id and client_secret and refresh_token):
        raise RuntimeError(
            "Missing GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, or GOOGLE_REFRESH_TOKEN."
        )

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=TOKEN_URI,
        client_id=client_id,
        client_secret=client_secret,
        scopes=SCOPES,
    )
    creds.refresh(Request())
    return build("drive", "v3", credentials=creds)


def escape_q(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def sanitize_stem(name: str) -> str:
    stem = Path(name).stem
    return stem.replace("/", "_").replace("\\", "_")


def load_watched_folders() -> list[dict[str, str]]:
    """
    Loads watched folders from:
      1) DRIVE_FOLDERS_JSON env var (JSON list of {"name": "...", "id": "..."})
      2) folders.json in repo root (JSON list of {"name": "...", "id": "..."})
      3) DRIVE_FOLDER_ID env var fallback (single unnamed folder)
    """
    raw_json = os.environ.get("DRIVE_FOLDERS_JSON", "").strip()
    entries = None

    if raw_json:
        entries = json.loads(raw_json)
    elif DEFAULT_FOLDERS_FILE.exists():
        entries = json.loads(DEFAULT_FOLDERS_FILE.read_text(encoding="utf-8"))

    folders: list[dict[str, str]] = []
    if isinstance(entries, list):
        for idx, item in enumerate(entries, start=1):
            if not isinstance(item, dict):
                continue
            folder_id = str(item.get("id", "")).strip()
            if not folder_id or folder_id.startswith("PASTE_"):
                continue
            name = str(item.get("name") or f"Folder {idx}").strip()
            folders.append({"name": name, "id": folder_id})

    if not folders:
        single_id = os.environ.get("DRIVE_FOLDER_ID", "").strip()
        if single_id:
            folders.append({"name": "Default Folder", "id": single_id})

    if not folders:
        raise ValueError(
            "No valid folders configured. Add entries to folders.json or set DRIVE_FOLDERS_JSON / DRIVE_FOLDER_ID."
        )

    return folders


def find_or_create_locked_folder(service, parent_id: str) -> str:
    query = (
        f"'{escape_q(parent_id)}' in parents and "
        f"name = '{escape_q(LOCKED_SUBFOLDER_NAME)}' and "
        "mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    res = service.files().list(q=query, fields="files(id, name)", pageSize=10).execute()
    files = res.get("files", [])
    if files:
        return files[0]["id"]

    created = (
        service.files()
        .create(
            body={
                "name": LOCKED_SUBFOLDER_NAME,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
            },
            fields="id",
        )
        .execute()
    )
    return created["id"]


def file_exists_in_folder(service, folder_id: str, name: str) -> bool:
    query = (
        f"'{escape_q(folder_id)}' in parents and "
        f"name = '{escape_q(name)}' and trashed = false"
    )
    res = service.files().list(q=query, fields="files(id)", pageSize=1).execute()
    return len(res.get("files", [])) > 0


def list_candidate_pdfs(service, folder_id: str) -> list[dict]:
    query = (
        f"'{escape_q(folder_id)}' in parents and "
        "mimeType = 'application/pdf' and trashed = false"
    )
    items = []
    page_token = None
    while True:
        res = (
            service.files()
            .list(
                q=query,
                fields="nextPageToken, files(id, name)",
                pageSize=100,
                pageToken=page_token,
            )
            .execute()
        )
        for f in res.get("files", []):
            if f["name"].lower().endswith("_unlocked.pdf"):
                continue
            items.append(f)
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return items


def download_pdf(service, file_id: str, dest_path: Path) -> None:
    request = service.files().get_media(fileId=file_id)
    with open(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def try_unlock_pdf(src_path: Path, out_path: Path, password: str) -> str:
    """
    Returns:
      'unlocked'    -> encrypted and decrypted with password
      'unencrypted' -> not encrypted; left untouched
      'failed'      -> encrypted but password failed; left untouched
    """
    reader = PdfReader(str(src_path))
    if not reader.is_encrypted:
        return "unencrypted"

    if reader.decrypt(password) == 0:
        return "failed"

    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)

    with open(out_path, "wb") as out_fh:
        writer.write(out_fh)
    return "unlocked"


def upload_unlocked_pdf(service, folder_id: str, local_path: Path, target_name: str) -> None:
    media = MediaFileUpload(str(local_path), mimetype="application/pdf", resumable=False)
    service.files().create(
        body={"name": target_name, "parents": [folder_id]},
        media_body=media,
        fields="id",
    ).execute()


def move_file_to_folder(service, file_id: str, old_parent_id: str, new_parent_id: str) -> None:
    service.files().update(
        fileId=file_id,
        addParents=new_parent_id,
        removeParents=old_parent_id,
        fields="id, parents",
    ).execute()


def process_folder(service, folder_name: str, folder_id: str, pdf_password: str, tmp: Path) -> None:
    print(f"--- Processing folder: {folder_name} ---")
    locked_folder_id = find_or_create_locked_folder(service, folder_id)
    candidates = list_candidate_pdfs(service, folder_id)

    for item in candidates:
        file_id = item["id"]
        name = item["name"]
        unlocked_name = f"{sanitize_stem(name)}_unlocked.pdf"

        if file_exists_in_folder(service, folder_id, unlocked_name):
            print(f"[{folder_name}] SKIP (_unlocked.pdf already exists): {name}")
            continue

        src_file = tmp / "input.pdf"
        out_file = tmp / "unlocked.pdf"
        download_pdf(service, file_id, src_file)

        status = try_unlock_pdf(src_file, out_file, pdf_password)
        if status == "unlocked":
            upload_unlocked_pdf(service, folder_id, out_file, unlocked_name)
            move_file_to_folder(service, file_id, folder_id, locked_folder_id)
            print(f"[{folder_name}] UNLOCKED: {name} -> {unlocked_name} (original moved to Locked/)")
        elif status == "unencrypted":
            print(f"[{folder_name}] SKIP (not encrypted): {name}")
        else:
            print(f"[{folder_name}] FAILED (password did not match): {name}")


def main() -> None:
    pdf_password = os.environ["PDF_PASSWORD"]
    folders = load_watched_folders()
    service = get_drive_service()

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        for folder in folders:
            process_folder(
                service=service,
                folder_name=folder["name"],
                folder_id=folder["id"],
                pdf_password=pdf_password,
                tmp=tmp,
            )


if __name__ == "__main__":
    main()
