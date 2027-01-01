import os
import json
from datetime import datetime, timezone
from typing import Tuple, List, Dict, Any, Optional
from bson import Binary
from pymongo import MongoClient, ReturnDocument
from src.interfaces import DatabaseInterface
from src.models import Job

class DatabaseHandler(DatabaseInterface):
    def __init__(self, uri: str, db_name: str, collection_name: str):
        self.client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        # Trigger a ping to force connection check
        self.client.admin.command('ping')
        self.db = self.client[db_name]
        self.collection = self.db[collection_name]
        
        # Create an index on dedup_key to ensure O(log n) search time
        self.collection.create_index("dedup_key", unique=True, sparse=True)
        self.counters = self.db["counters"]
        self.doc_files = self.db["DocFiles"]
        self.doc_files.create_index("id", unique=True)
        self.upload_cv = self.db["UploadCV"]
        self.upload_cv.create_index("user_id", unique=True)

    def _get_next_id(self) -> int:
        """Atomically increments and returns the next numeric job ID from MongoDB counters."""
        counter_doc = self.counters.find_one_and_update(
            {"_id": self.collection.name},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER
        )
        return counter_doc["seq"]

    def save_job(self, job: Job) -> Tuple[bool, dict]:
        """Saves or updates a job in MongoDB with O(log n) deduplication using dedup_key."""
        # Sanitize local copies of strings instead of mutating the input Job object
        title = (job.title or "").strip()
        company = (job.company or "").strip()
        location = (job.location or "").strip()
        about_job = (job.about_job or "").strip()

        dedup_key = job.dedup_key()

        # Step 1: Find existing job by dedup_key index
        existing_job = self.collection.find_one({"dedup_key": dedup_key})

        if existing_job:
            # Merge site sources using set for O(1) membership operations
            existing_sites = {s.strip() for s in existing_job.get("site", "").split(",") if s.strip()}
            new_sites = job.site if isinstance(job.site, list) else [job.site]
            for s in new_sites:
                cleaned_site = s.strip()
                if cleaned_site:
                    existing_sites.add(cleaned_site)
            
            merged_sites_str = ", ".join(sorted(existing_sites))

            update_fields = {"site": merged_sites_str}

            # Fill in missing fields from the new source
            if not existing_job.get("about_job") and about_job:
                update_fields["about_job"] = about_job
            if not existing_job.get("salary") and job.salary:
                update_fields["salary"] = job.salary
            if not existing_job.get("url") and job.url:
                update_fields["url"] = job.url
            if hasattr(job, "score") and job.score is not None:
                update_fields["score"] = job.score
            if hasattr(job, "explanation") and job.explanation:
                update_fields["explanation"] = job.explanation
            if hasattr(job, "ats_score") and job.ats_score is not None:
                update_fields["ats_score"] = job.ats_score
            if hasattr(job, "tokens_consumed") and job.tokens_consumed is not None:
                update_fields["tokens_consumed"] = job.tokens_consumed

            if existing_job.get("id") is None:
                update_fields["id"] = self._get_next_id()

            # Perform single round-trip update and fetch
            updated_doc = self.collection.find_one_and_update(
                {"dedup_key": dedup_key},
                {"$set": update_fields},
                return_document=ReturnDocument.AFTER
            )
            updated_doc["_id"] = str(updated_doc["_id"])
            return False, updated_doc
        else:
            # Insert new job
            job_dict = job.to_dict()
            job_dict["id"] = self._get_next_id()
            # Ensure sanitized values are stored
            job_dict["title"] = title
            job_dict["company"] = company
            job_dict["location"] = location
            job_dict["about_job"] = about_job
            
            result = self.collection.insert_one(job_dict)
            job_dict["_id"] = str(result.inserted_id)
            return True, job_dict

    def find_job_by_key(self, dedup_key: str) -> dict:
        """Finds a job by its deduplication key in MongoDB."""
        doc = self.collection.find_one({"dedup_key": dedup_key})
        if doc:
            doc["_id"] = str(doc["_id"])
        return doc

    def get_all_jobs(self) -> list:
        """Returns all jobs stored in the MongoDB collection."""
        jobs = list(self.collection.find({}))
        for job in jobs:
            job["_id"] = str(job["_id"])
        return jobs

    def save_doc_files(
        self,
        job_id: int,
        title: str = "",
        company: str = "",
        resume_pdf: Optional[bytes] = None,
        resume_docx: Optional[bytes] = None,
        cover_letter_pdf: Optional[bytes] = None,
        cover_letter_docx: Optional[bytes] = None,
        dedup_key: Optional[str] = None,
    ) -> dict:
        """Upserts resume and cover letter PDF/DOCX binaries into DocFiles linked by id."""
        doc: Dict[str, Any] = {
            "id": job_id,
            "title": title,
            "company": company,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if dedup_key is not None:
            doc["dedupKey"] = dedup_key
        if resume_pdf is not None:
            doc["resume_pdf"] = Binary(resume_pdf)
        if resume_docx is not None:
            doc["resume_docx"] = Binary(resume_docx)
        if cover_letter_pdf is not None:
            doc["cover_letter_pdf"] = Binary(cover_letter_pdf)
        if cover_letter_docx is not None:
            doc["cover_letter_docx"] = Binary(cover_letter_docx)

        return self.doc_files.find_one_and_update(
            {"id": job_id},
            {"$set": doc},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )

    def save_uploaded_cv(self, user_id: str, filename: str, ext: str, data: bytes) -> dict:
        """Replaces the user's CV in UploadCV (one doc per user_id)."""
        doc = {
            "user_id": str(user_id),
            "filename": filename,
            "ext": ext,
            "data": Binary(data),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        return self.upload_cv.find_one_and_update(
            {"user_id": str(user_id)},
            {"$set": doc},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )

    def get_uploaded_cv(self, user_id: str) -> Optional[dict]:
        """Returns the stored CV document for user_id, or None."""
        return self.upload_cv.find_one({"user_id": str(user_id)})

    def get_doc_files(self, job_id: int) -> Optional[dict]:
        """Returns the stored DocFiles document for job_id, or None."""
        return self.doc_files.find_one({"id": job_id})

    def close(self) -> None:
        """Closes connection to MongoDB."""
        try:
            self.client.close()
        except Exception as e:
            print(f"Warning: error closing MongoDB connection: {e}")


class LocalDatabaseHandler(DatabaseInterface):
    """In-memory fallback when MongoDB is not available (no SQLite .db file created)."""
    def __init__(self, filename: str = "scraped_jobs.json"):
        self.filename = filename
        self._jobs: dict = {}

    def save_job(self, job: Job) -> Tuple[bool, dict]:
        """Saves or updates a job in memory using dedup_key."""
        title = (job.title or "").strip()
        company = (job.company or "").strip()
        location = (job.location or "").strip()
        about_job = (job.about_job or "").strip()
        dedup_key = job.dedup_key()

        existing_doc = self._jobs.get(dedup_key)
        if existing_doc:
            existing_sites = {s.strip() for s in existing_doc.get("site", "").split(",") if s.strip()}
            new_sites = job.site if isinstance(job.site, list) else [job.site]
            for s in new_sites:
                cleaned_site = s.strip()
                if cleaned_site:
                    existing_sites.add(cleaned_site)

            merged_tokens = dict(existing_doc.get("tokens_consumed") or {})
            if hasattr(job, "tokens_consumed") and job.tokens_consumed:
                merged_tokens.update(job.tokens_consumed)

            updated_doc = {
                "_id": dedup_key,
                "title": title,
                "company": company,
                "location": location,
                "about_job": existing_doc.get("about_job") or about_job,
                "site": ", ".join(sorted(existing_sites)),
                "url": existing_doc.get("url") or job.url,
                "salary": existing_doc.get("salary") or job.salary,
                "experience_required": job.experience_required or existing_doc.get("experience_required"),
                "scraped_at": job.scraped_at.isoformat() if isinstance(job.scraped_at, datetime) else job.scraped_at,
                "job_id": job.job_id or existing_doc.get("job_id"),
                "score": job.score if (hasattr(job, "score") and job.score is not None) else existing_doc.get("score"),
                "explanation": job.explanation if (hasattr(job, "explanation") and job.explanation) else existing_doc.get("explanation"),
                "ats_score": job.ats_score if (hasattr(job, "ats_score") and job.ats_score is not None) else existing_doc.get("ats_score"),
                "tokens_consumed": merged_tokens or None,
            }
            self._jobs[dedup_key] = updated_doc
            return False, updated_doc

        job_dict = job.to_dict()
        job_dict["_id"] = dedup_key
        job_dict["site"] = ", ".join(job.site) if isinstance(job.site, list) else job.site
        self._jobs[dedup_key] = job_dict
        return True, job_dict

    def find_job_by_key(self, dedup_key: str) -> dict:
        """Finds a job by its deduplication key in memory."""
        return self._jobs.get(dedup_key)

    def get_all_jobs(self) -> list:
        """Returns all jobs stored in memory."""
        return list(self._jobs.values())

    def save_doc_files(
        self,
        job_id: int,
        title: str = "",
        company: str = "",
        resume_pdf: Optional[bytes] = None,
        resume_docx: Optional[bytes] = None,
        cover_letter_pdf: Optional[bytes] = None,
        cover_letter_docx: Optional[bytes] = None,
        dedup_key: Optional[str] = None,
    ) -> dict:
        """Upserts resume and cover letter PDF/DOCX binaries into DocFiles linked by id."""
        doc: Dict[str, Any] = {
            "id": job_id,
            "title": title,
            "company": company,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if dedup_key is not None:
            doc["dedupKey"] = dedup_key
        if resume_pdf is not None:
            doc["resume_pdf"] = Binary(resume_pdf)
        if resume_docx is not None:
            doc["resume_docx"] = Binary(resume_docx)
        if cover_letter_pdf is not None:
            doc["cover_letter_pdf"] = Binary(cover_letter_pdf)
        if cover_letter_docx is not None:
            doc["cover_letter_docx"] = Binary(cover_letter_docx)

        return self.doc_files.find_one_and_update(
            {"id": job_id},
            {"$set": doc},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )

    def save_uploaded_cv(self, user_id: str, filename: str, ext: str, data: bytes) -> dict:
        """Replaces the user's CV in UploadCV (one doc per user_id)."""
        doc = {
            "user_id": str(user_id),
            "filename": filename,
            "ext": ext,
            "data": Binary(data),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        return self.upload_cv.find_one_and_update(
            {"user_id": str(user_id)},
            {"$set": doc},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )

    def get_uploaded_cv(self, user_id: str) -> Optional[dict]:
        """Returns the stored CV document for user_id, or None."""
        return self.upload_cv.find_one({"user_id": str(user_id)})

    def get_doc_files(self, job_id: int) -> Optional[dict]:
        """Returns the stored DocFiles document for job_id, or None."""
        return self.doc_files.find_one({"id": job_id})

    def close(self) -> None:
        """No-op close for in-memory fallback."""
        pass
