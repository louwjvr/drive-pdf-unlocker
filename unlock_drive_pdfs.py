import io
import json
import os
from pypdf import PdfReader, PdfWriter
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

SOURCE_FOLDER_ID = "16nAdCOo-XF66rVkcFCeTnejJxEZmALGa"
ARCHIVE_FOLDER_ID = "1Wr7vq4IVCUGf5YUVEXtzfIP4UCTyrDDa"
# Optional: if updating a single pre-existing file owned/shared with the SA, set its Drive file ID
UNLOCKED_FILE_ID = os.environ.get("UNLOCKED_FILE_ID", "").strip()

PDF_PASSWORD = os.environ.get("PDF_PASSWORD", "")
SERVICE_ACCOUNT_JSON = os.environ["GDRIVE_SA_JSON"]

SCOPES = ["https://www.googleapis.com/auth/drive"]
service_account_info = json.loads(SERVICE_ACCOUNT_JSON)
creds = service_account.Credentials.from_service_account_info(
    service_account_info,
    scopes=SCOPES,
)
drive_service = build("drive", "v3", credentials=creds)

query = f"'{SOURCE_FOLDER_ID}' in parents and mimeType = 'application/pdf' and trashed = false"
results = drive_service.files().list(
    q=query,
    fields="files(id, name, parents)",
    pageSize=1000,
).execute()
pdf_files = results.get("files", [])

print(f"Found {len(pdf_files)} PDF(s) in source folder.")

for f in pdf_files:
    file_id = f["id"]
    file_name = f["name"]

    request = drive_service.files().get_media(fileId=file_id)
    fh = io.BytesIO()
    downloader = MediaIoBaseDownload(fh, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    fh.seek(0)

    reader = PdfReader(fh)
    if not reader.is_encrypted:
        print(f"[SKIP] Already unlocked: {file_name}")
        continue

    if reader.decrypt(PDF_PASSWORD) == 0:
        print(f"[ERROR] Failed to decrypt: {file_name}")
        continue

    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)

    unlocked_stream = io.BytesIO()
    writer.write(unlocked_stream)
    unlocked_stream.seek(0)

    media = MediaIoBaseUpload(unlocked_stream, mimetype="application/pdf", resumable=True)

    # Option B: Update an existing file in place instead of creating a new file
    # (avoids "Service Accounts do not have storage quota" on personal Drive).
    # If UNLOCKED_FILE_ID is not set, look for an existing unlocked copy with the same name
    # in SOURCE_FOLDER_ID that is not the locked source file itself.
    target_update_id = UNLOCKED_FILE_ID
    if not target_update_id:
        existing_query = (
            f"'{SOURCE_FOLDER_ID}' in parents and name = '{file_name}' "
            f"and mimeType = 'application/pdf' and trashed = false"
        )
        existing_res = drive_service.files().list(
            q=existing_query,
            fields="files(id, name)",
            pageSize=10,
        ).execute()
        for candidate in existing_res.get("files", []):
            if candidate["id"] != file_id:
                target_update_id = candidate["id"]
                break

    if target_update_id:
        drive_service.files().update(
            fileId=target_update_id,
            media_body=media,
            fields="id, name",
        ).execute()
        print(f"[UNLOCKED] Updated existing file ({target_update_id}) for: {file_name}")
    else:
        print(
            f"[WARN] No pre-existing target file ID found for {file_name}. "
            "On a personal Google Drive, a service account cannot create new files without a Shared Drive "
            "or OAuth user credentials. Share a placeholder PDF with the service account (Editor) and set "
            "UNLOCKED_FILE_ID, or use OAuth user credentials."
        )
        continue

    previous_parents = ",".join(f.get("parents", []))
    drive_service.files().update(
        fileId=file_id,
        addParents=ARCHIVE_FOLDER_ID,
        removeParents=previous_parents,
        fields="id, parents",
    ).execute()

    print(f"[ARCHIVED] Moved original locked PDF to archive folder: {file_name}")
