"""Run manually with MinIO and FastAPI running. Leaves two screenshots in the bucket."""
import struct
from urllib.parse import unquote, urlsplit

import httpx

from app.config import Settings
from app.services.storage_service import StorageService


def main():
    settings = Settings()
    storage = StorageService(settings)
    names = []
    with httpx.Client(timeout=180) as client:
        health = client.get("http://localhost:8000/health")
        assert health.status_code == 200, "Backend/storage health failed"
        for _ in range(2):
            response = client.post("http://localhost:8000/api/screenshots", json={"url": "https://example.com"})
            assert response.status_code == 201, response.text
            result = response.json()
            preview = client.get(result["preview_url"])
            download = client.get(result["download_url"])
            assert preview.status_code == download.status_code == 200
            assert preview.content == download.content
            assert preview.content[:8] == b"\x89PNG\r\n\x1a\n"
            assert struct.unpack(">II", preview.content[16:24]) == (1440, 900)
            assert "attachment" in download.headers["content-disposition"]
            object_name = unquote(urlsplit(result["preview_url"]).path).split("/", 2)[2]
            assert storage.client.stat_object(settings.minio_bucket, object_name).size == len(preview.content)
            unsigned = result["preview_url"].split("?", 1)[0]
            assert client.get(unsigned).status_code == 403, "Bucket must be private"
            names.append(object_name)
        assert names[0] != names[1]
        for url in ["http://127.0.0.1", "http://169.254.169.254", "file:///test", "invalid"]:
            response = client.post("http://localhost:8000/api/screenshots", json={"url": url})
            assert response.status_code == 400, response.text
    print("PASS: two unique stored PNGs, 1440 x 900, preview, attachment download, private bucket, URL rejection.")


if __name__ == "__main__":
    main()
