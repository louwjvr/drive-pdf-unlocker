import io
import os
from pypdf import PdfReader, PdfWriter
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

SOURCE_FOLDER_ID = "16nAdCOo-XF66rVkcFCeTnejJxEZmALGa"
ARCHIVE_FOLDER_ID = "1Wr7vq4IVCUGf5YUVEXtzfIP4UCTyrDDa"

PDF_PASSWORD = os.environ.get("PDF_PASSWORD", "")
GOOGLE_CLIENT_ID = os.environ["GOOGLE_CLIENT_ID"]
GOOGLE_CLIENT_SECRET = os.environ["GOOGLE_CLIENT_SECRET"]
GOOGLE_REFRESH_TOKEN = os.environ["GOOGLE_REFRESH_TOKEN"]

SCOPES = ["https://www.googleapis.com/auth/drive"]
TOKEN_URI = "https://oauth2.googleapis.com/token"

creds = Credentials(
    token=None,
    refresh_token=GOOGLE_REFRESH_TOKEN,
    token_uri=TOKEN_URI,
    client_id=GOOGLE_CLIENT_ID,
    client_secret=GOOGLE_CLIENT_SECRET,
    scopes=SCOPES,
)
creds.refresh(Request())

drive_service = build("drive", "v3", credentials=creds)

query = f"'{SOURCE_FOLDER_ID}' in parents and mimeType = 'application/pdf' and trashed = false"
results = (
    drive_service.files()
    .list(
        q=query,
        fields="files(id, name, parents)",
        pageSize=1000,
    )
    .execute()
)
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
    drive_service.files().create(
        body={"name": file_name, "parents": [SOURCE_FOLDER_ID]},
        media_body=media,
        fields="id, name",
    ).execute()

    previous_parents = ",".join(f.get("parents", []))
    drive_service.files().update(
        fileId=file_id,
        addParents=ARCHIVE_FOLDER_ID,
        removeParents=previous_parents,
        fields="id, parents",
    ).execute()

    print(f"[UNLOCKED] Saved unlocked copy and archived original: {file_name}")
