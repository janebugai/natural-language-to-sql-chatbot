"""Build the local chatbot database from a verified S3 seed snapshot."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent
MANIFEST_NAME = "synthetic-ecommerce-manifest.json"
SEED_NAMES = {
    f"raw_{table}.csv"
    for table in (
        "categories", "customers", "products", "orders",
        "order_items", "reviews", "shipments", "returns",
    )
}


def build(snapshot: str, profile: str | None, region: str, owner: str) -> None:
    source = urlsplit(snapshot)
    prefix = source.path.strip("/")
    if source.scheme != "s3" or not source.netloc or not prefix or source.query or source.fragment:
        raise ValueError("Expected an S3 snapshot URI with a bucket and prefix.")

    aws = [
        "aws", "s3api", "get-object", "--bucket", source.netloc,
        "--expected-bucket-owner", owner, "--region", region, "--no-cli-pager",
    ]
    if profile:
        aws.extend(["--profile", profile])

    # Build on the same filesystem so the final replacement is atomic.
    with TemporaryDirectory(prefix=".s3-build-", dir=ROOT) as temporary:
        directory = Path(temporary)
        manifest_path = directory / MANIFEST_NAME
        subprocess.run(
            [*aws, "--key", f"{prefix}/{MANIFEST_NAME}", str(manifest_path)],
            check=True, stdout=subprocess.DEVNULL,
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        files = manifest["files"]
        if (
            manifest["dataset"] != "synthetic-ecommerce"
            or len(files) != len(SEED_NAMES)
            or {entry["filename"] for entry in files} != SEED_NAMES
        ):
            raise ValueError("Snapshot manifest must describe the eight e-commerce seeds.")

        project = directory / "dbt"
        project.mkdir()
        for filename in ("dbt_project.yml", "profiles.yml"):
            shutil.copy2(ROOT / "dbt" / filename, project / filename)
        shutil.copytree(ROOT / "dbt" / "models", project / "models")
        seeds = project / "seeds"
        seeds.mkdir()
        for entry in files:
            name = entry["filename"]
            path = seeds / name
            subprocess.run(
                [*aws, "--key", f"{prefix}/{name}", str(path)],
                check=True, stdout=subprocess.DEVNULL,
            )
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if path.stat().st_size != entry["bytes"] or digest != entry["sha256"]:
                raise ValueError(f"Snapshot checksum or size mismatch: {name}")

        subprocess.run(
            ["dbt", "build", "--project-dir", str(project), "--profiles-dir", str(project)],
            cwd=directory, check=True,
        )
        os.replace(directory / "demo.duckdb", ROOT / "demo.duckdb")
        print(f"Built demo.duckdb from {snapshot} ({manifest['snapshot_date']}).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, help="S3 URI of the snapshot prefix.")
    parser.add_argument("--profile", help="AWS CLI profile to use for downloading the seeds.")
    parser.add_argument("--region", required=True, help="AWS Region of the bucket.")
    parser.add_argument("--bucket-owner", required=True, help="AWS account ID of the bucket owner.")
    args = parser.parse_args()
    build(args.snapshot, args.profile, args.region, args.bucket_owner)
