"""Monthly archive script: copies all docs from jobScraper to backup_jobs, then clears jobScraper."""
from datetime import datetime, timezone
from pymongo import MongoClient
from src.config import Config


def archive_jobs() -> int:
    client = MongoClient(Config.MONGO_URI, serverSelectionTimeoutMS=5000)
    try:
        db = client[Config.DB_NAME]
        source = db[Config.COLLECTION_NAME]
        backup = db["backup_jobs"]

        docs = list(source.find({}))
        if not docs:
            print("[Archive] jobScraper is already empty. Nothing to archive.")
            return 0

        archived_at = datetime.now(timezone.utc).isoformat()
        for doc in docs:
            doc["archived_at"] = archived_at

        backup.insert_many(docs, ordered=False)
        deleted = source.delete_many({}).deleted_count
        print(f"[Archive] Moved {len(docs)} jobs to backup_jobs and deleted {deleted} from {Config.COLLECTION_NAME}.")
        return len(docs)
    finally:
        client.close()


if __name__ == "__main__":
    archive_jobs()
