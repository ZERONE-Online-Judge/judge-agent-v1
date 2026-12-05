"""Versioned synthetic fixtures, never a compatibility path in application code."""
from copy import deepcopy
from app.judge_catalog import assignment_profile, runtime_profile_id


def versioned(job):
    job = deepcopy(job)
    job.setdefault("submission", {"language": "cpp17"})
    language = job["submission"].setdefault("language", "cpp17")
    for key, value in assignment_profile(language).items():
        job.setdefault(key, value)
    for resource in job.get("package_files", []):
        if resource.get("role") == "checker":
            name = resource.get("original_filename", resource.get("storage_key", "checker.cpp"))
            selected = "python311" if name.endswith(".py") else "c11" if name.endswith(".c") else "cpp17"
            resource.setdefault("source_language", selected)
            resource.setdefault("runtime_profile_id", runtime_profile_id(selected))
    return job
