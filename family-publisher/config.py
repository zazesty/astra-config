"""Configuration constants for the Family History Upload-to-AI-Publish pipeline."""

import os
from pathlib import Path

CLANS = {
    "rohsenow": "rohsenow-clan",
    "julian": "julian-clan",
}

VAULT_ROOT = Path(os.environ.get("FAMILY_VAULT_ROOT", "/mnt/HC_Volume_107938454/family-archive"))

MAX_BATCH_BYTES = 50 * 1024 * 1024
MAX_REQUEST_BYTES = 52 * 1024 * 1024  # 50 MiB + multipart framing overhead
MAX_SINGLE_FILE_BYTES = 25 * 1024 * 1024
MAX_BATCH_FILES = 20
MAX_ZIP_FILES = 50
MAX_ZIP_UNPACK_BYTES = 100 * 1024 * 1024
DAILY_JOB_CAP = int(os.environ.get("FAMILY_DAILY_JOB_CAP", "50"))
TIMESTAMP_SKEW_SECONDS = 300

ALLOWED_EXTS = {"jpg", "jpeg", "png", "webp", "heic", "pdf", "txt", "docx", "zip"}
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}

VERTEX_PROJECT = os.environ.get("ARCHIVE_VERTEX_PROJECT", "gen-lang-client-0789043233")
VERTEX_MODEL = os.environ.get("ARCHIVE_VERTEX_MODEL", "gemini-helium")
VERTEX_ENDPOINT_TEMPLATE = (
    "https://aiplatform.googleapis.com/v1/projects/{project}/"
    "locations/global/publishers/google/models/{model}:generateContent"
)
ADC_PATH = Path(
    os.environ.get(
        "GOOGLE_APPLICATION_CREDENTIALS",
        "/root/.config/gcloud/application_default_credentials.json",
    )
)

NODE_BIN = "/root/.nvm/versions/node/v22.22.3/bin"
SUBPROCESS_PATH = f"{NODE_BIN}:/usr/local/bin:/usr/bin:/bin"

WEBHOOK_HOST = os.environ.get("FAMILY_WEBHOOK_HOST", "127.0.0.1")
WEBHOOK_PORT = int(os.environ.get("FAMILY_WEBHOOK_PORT", "8778"))
