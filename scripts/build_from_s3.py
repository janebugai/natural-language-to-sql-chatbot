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
DATABASE_NAME = "demo.duckdb"
MANIFEST_NAME = "synthetic-ecommerce-manifest.json"
SEED_NAMES = {
    f"raw_{table}.csv"
    for table in (
        "categories", "customers", "products", "orders",
        "order_items", "reviews", "shipments", "returns",
    )
}


def build(
    snapshot: str, profile: str | None, region: str, owner: str, *, verbose: bool = False
) -> None:
    """Download a snapshot, validate its seeds, and publish the dbt-built database.

    Args:
        snapshot: S3 URI of the prefix containing the manifest and seed CSVs.
        profile: AWS CLI profile, or None to use the default credential chain.
        region: AWS Region of the source bucket.
        owner: Expected AWS account ID of the source bucket owner.
        verbose: Whether to show dbt progress and individual test results.

    The existing database stays in place if a download, validation, or dbt
    build fails.
    """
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

    def download(path: Path) -> None:
        """Fetch the object named by path.name into the staging directory."""
        subprocess.run(
            [*aws, "--key", f"{prefix}/{path.name}", str(path)],
            check=True,
            stdout=subprocess.DEVNULL,  # AWS sends errors to stderr.
        )

    # Keep partial downloads and failed builds away from the serving database.
    # Staging beside the destination also lets os.replace publish it atomically.
    with TemporaryDirectory(prefix=".s3-build-", dir=ROOT) as temporary:
        directory = Path(temporary)
        manifest_path = directory / MANIFEST_NAME
        download(manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        snapshot_date = manifest["snapshot_date"]
        files = manifest["files"]

        # Only the expected dbt seeds may become local filenames.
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
            path = seeds / entry["filename"]
            download(path)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if path.stat().st_size != entry["bytes"] or digest != entry["sha256"]:
                raise ValueError(f"Snapshot checksum or size mismatch: {path.name}")

        # dbt resolves the database path in profiles.yml from its working directory.
        subprocess.run(
            [
                "dbt", "--no-use-colors", "--no-quiet" if verbose else "--quiet",
                "build", "--project-dir", str(project), "--profiles-dir", str(project),
            ],
            cwd=directory,
            check=True,
        )
        os.replace(directory / DATABASE_NAME, ROOT / DATABASE_NAME)
        print(f"Built {DATABASE_NAME} from snapshot {snapshot_date}. Verified {len(files)} seeds and passed dbt tests.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, help="S3 URI of the snapshot prefix.")
    parser.add_argument("--profile", help="AWS CLI profile to use for downloading the seeds.")
    parser.add_argument("--region", required=True, help="AWS Region of the bucket.")
    parser.add_argument("--bucket-owner", required=True, help="AWS account ID of the bucket owner.")
    parser.add_argument("--verbose", action="store_true", help="Show dbt build and test details.")
    args = parser.parse_args()
    try:
        build(args.snapshot, args.profile, args.region, args.bucket_owner, verbose=args.verbose)
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"{error.cmd[0]} failed with exit code {error.returncode}.\n")
    except (OSError, TypeError, ValueError, KeyError) as error:
        parser.exit(1, f"Build failed: {error}\n")
