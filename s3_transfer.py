"""Transfer explicit report file lists without mirroring an S3 prefix."""

from contextlib import closing
import mimetypes
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from urllib.parse import urlsplit

from boto3.s3.transfer import TransferConfig
from botocore.exceptions import (
    ClientError, FlexibleChecksumError, IncompleteReadError, ReadTimeoutError, ResponseStreamingError,
)

from s3_tree import relative_key


HTML_HEADERS = {"ContentType": "text/html; charset=utf-8", "CacheControl": "no-cache"}


def upload_headers(path: Path) -> dict:
    if path.suffix == ".html":
        return HTML_HEADERS
    content_type, encoding = mimetypes.guess_type(path.name)
    headers = {"ContentType": content_type or "application/octet-stream"}
    if encoding:
        headers["ContentEncoding"] = encoding
    return headers


class ReportTransfers:
    def __init__(self, client, bucket, credentials):
        self.client = client
        self.bucket = bucket
        self.credentials = credentials
        self.config = TransferConfig(use_threads=False)

    def upload(self, path, key, headers=None):
        self.client.upload_file(str(path), self.bucket, key, Config=self.config,
                                ExtraArgs=upload_headers(path) if headers is None else headers)

    def download_backup(self, key, path, previous=None):
        """Pin rollback bytes and headers to the listing or the first GET of a navigation page."""
        path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, self.config.num_download_attempts + 1):
            condition = {"IfMatch": previous["ETag"]} if previous is not None else {}
            try:
                response = self.client.get_object(Bucket=self.bucket, Key=key, **condition)
            except ClientError as error:
                if previous is None and error.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
                    return None
                raise
            # Botocore retries requests, but a stream can fail after the response starts.
            try:
                with closing(response["Body"]) as body, path.open("wb") as target:
                    if previous is None:
                        previous = {"ETag": response["ETag"], "Size": response["ContentLength"]}
                    if response["ETag"] != previous["ETag"]:
                        raise RuntimeError(f"S3 object changed before backup: {key}")
                    shutil.copyfileobj(body, target, self.config.io_chunksize)
                    if target.tell() != previous["Size"]:
                        raise IncompleteReadError(actual_bytes=target.tell(), expected_bytes=previous["Size"])
                return response
            except (IncompleteReadError, ReadTimeoutError, ResponseStreamingError,
                    FlexibleChecksumError, ConnectionError, TimeoutError):
                if attempt == self.config.num_download_attempts:
                    raise

    def copy_files(self, root: Path, prefix: str, keys, *, upload: bool):
        keys = sorted(keys)
        commands = []
        for key in keys:
            path = root / relative_key(key)
            if not upload:
                path.parent.mkdir(parents=True, exist_ok=True)
            if len(keys) == 1:
                if upload:
                    self.upload(path, prefix + key)
                else:
                    self.client.download_file(self.bucket, prefix + key, str(path), Config=self.config)
                return

            uri = f"s3://{self.bucket}/{prefix}{key}"
            args = ["cp", "--raw"]
            if upload:
                headers = upload_headers(path)
                args.extend(["--content-type", headers["ContentType"]])
                if "ContentEncoding" in headers:
                    args.extend(["--content-encoding", headers["ContentEncoding"]])
                if "CacheControl" in headers:
                    args.extend(["--cache-control", headers["CacheControl"]])
                args.extend([str(path), uri])
            else:
                args.extend([uri, str(path)])
            # s5cmd run parses one shell-quoted command per line, even inside quotes.
            line = shlex.join(args)
            if "\n" in line or "\r" in line:
                raise ValueError("s5cmd paths cannot contain line breaks")
            commands.append(line)
        if commands:
            self._run(commands)

    def _run(self, commands):
        meta = self.client.meta
        style = (meta.config.s3 or {}).get("addressing_style", "auto")
        if style == "auto":
            host = urlsplit(meta.endpoint_url).hostname
            style = "virtual" if host.endswith((".amazonaws.com", ".amazonaws.com.cn")) else "path"
        env = dict(os.environ, S3_ENDPOINT_URL=meta.endpoint_url, AWS_REGION=meta.region_name,
                   S3_ADDRESSING_STYLE=style)
        # Reuse the SDK identity, including role credentials, refreshed for each batch.
        if self.credentials is not None:
            creds = self.credentials.get_frozen_credentials()
            for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
                env.pop(name, None)
            env["AWS_ACCESS_KEY_ID"] = creds.access_key
            env["AWS_SECRET_ACCESS_KEY"] = creds.secret_key
            if creds.token:
                env["AWS_SESSION_TOKEN"] = creds.token
        subprocess.run(["s5cmd", "--log", "error", "run"], check=True, env=env,
                       input="\n".join(commands) + "\n", encoding="utf-8")
