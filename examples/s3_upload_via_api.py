"""Upload a file to an S3 object property through the SINDIT API.

Polls ``/kg/node`` until the property offers an upload (``urlMode`` "upload"),
uploads a small test file to its presigned URL (for example to MinIO), then
polls again until the node shows a download URL (``urlMode`` "download").
Presigned URLs, their form fields, tokens and response bodies are never printed:
anyone holding a presigned URL can use it until it expires.

Usage:
    python examples/s3_upload_via_api.py --api http://localhost:9017 \
        --username <user> --node-uri <S3 object property URI>

Each option can also come from the environment: SINDIT_API, SINDIT_USERNAME,
SINDIT_NODE_URI. The password is never stored: set SINDIT_PASSWORD or type it
when asked.
"""

import argparse
import getpass
import os
import sys
import time

import requests

# Test file to upload
TEST_FILE_PATH = "test_file.txt"
TEST_FILE_CONTENT = b"This is a test file uploaded via API credentials"


def get_auth_token(api, username):
    """Get authentication token from the API."""
    print("Getting authentication token...")
    password = os.environ.get("SINDIT_PASSWORD")
    response = requests.post(
        f"{api}/token",
        data={
            "username": username,
            "password": password
            or getpass.getpass(f"SINDIT password for {username}: "),
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    if response.status_code == 200:
        print("✓ Got a token")
        return response.json()["access_token"]
    print(f"✗ Failed to get a token: HTTP {response.status_code}")
    return None


def _get_node(api, token, node_uri):
    """The node, or None (status or error type printed)."""
    try:
        response = requests.get(
            f"{api}/kg/node",
            params={"node_uri": node_uri, "depth": 1},
            headers={"Authorization": f"Bearer {token}"},
        )
    except requests.RequestException as e:
        print(f"✗ Error reading the node: {type(e).__name__}")
        return None
    if response.status_code != 200:
        print(f"✗ Failed to read the node: HTTP {response.status_code}")
        return None
    return response.json()


def poll_node_for_credentials(api, token, node_uri, max_attempts=10, poll_interval=2):
    """Poll the node until it offers an upload; returns the upload target
    ({"url", "fields"} for a presigned POST, {"url", "method": "PUT"} for a
    presigned PUT), or None."""
    for attempt in range(1, max_attempts + 1):
        print(f"\n[Attempt {attempt}/{max_attempts}] Reading the node...")
        node = _get_node(api, token, node_uri)
        if node is not None:
            url_mode = node.get("urlMode")
            value = node.get("propertyValue")
            print(f"URL mode: {url_mode}")
            if url_mode == "download":
                print("✗ The object already exists (download mode): nothing to upload")
                return None
            if url_mode == "upload":
                if isinstance(value, dict) and "url" in value:
                    print("✓ Found a presigned POST")
                    return value
                if isinstance(value, str) and value.startswith("http"):
                    print("✓ Found a presigned PUT URL")
                    return {"url": value, "method": "PUT"}
                print("⚠ Upload mode, but no presigned URL in the expected form")
            else:
                print("⚠ No upload URL yet, waiting...")

        if attempt < max_attempts:
            print(f"Waiting {poll_interval} seconds before next attempt...")
            time.sleep(poll_interval)

    print(f"\n✗ No upload URL after {max_attempts} attempts")
    return None


def _uploaded(send):
    """Send the upload; its exception texts can hold the presigned URL, so only
    the type is printed."""
    try:
        response = send()
    except requests.RequestException as e:
        print(f"✗ Upload failed: {type(e).__name__}")
        return False
    if response.status_code in (200, 204):
        print(f"✓ Upload successful: HTTP {response.status_code}")
        return True
    print(f"✗ Upload failed: HTTP {response.status_code}")
    return False


def upload_with_presigned_post(credentials, file_content):
    """Upload file using presigned POST."""
    print("\nUploading with the presigned POST...")
    files = {"file": ("test_file.txt", file_content)}
    return _uploaded(
        lambda: requests.post(
            credentials["url"], data=credentials.get("fields", {}), files=files
        )
    )


def upload_with_presigned_put(url, file_content):
    """Upload file using presigned PUT."""
    print("\nUploading with the presigned PUT URL...")
    return _uploaded(lambda: requests.put(url, data=file_content))


def verify_upload(api, token, node_uri, attempts=5, poll_interval=3):
    """Poll the node until it shows a download URL (urlMode "download")."""
    print("\n" + "=" * 60)
    print("Verifying upload by polling node again...")
    print("=" * 60)

    for attempt in range(1, attempts + 1):
        print(f"\n[Verification Attempt {attempt}/{attempts}]")
        node = _get_node(api, token, node_uri)
        if node is not None:
            url_mode = node.get("urlMode")
            if url_mode == "download":
                print("✓ Upload verified: the node now has a download URL")
                return True
            print(f"⚠ URL mode is still {url_mode}: the file may not be detected yet")
        if attempt < attempts:
            time.sleep(poll_interval)

    print("\n✗ Could not verify the upload (it may still have succeeded)")
    return False


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--api",
        default=os.environ.get("SINDIT_API", "http://localhost:9017"),
        help="the SINDIT API's URL (default: SINDIT_API or http://localhost:9017)",
    )
    parser.add_argument(
        "--username",
        default=os.environ.get("SINDIT_USERNAME"),
        help="the SINDIT user (default: SINDIT_USERNAME)",
    )
    parser.add_argument(
        "--node-uri",
        default=os.environ.get("SINDIT_NODE_URI"),
        help="the S3 object property's URI (default: SINDIT_NODE_URI)",
    )
    args = parser.parse_args(argv)
    if not args.username or not args.node_uri:
        parser.error("give --username and --node-uri (or set the variables)")
    args.api = args.api.rstrip("/")
    return args


def main(argv=None):
    args = parse_args(argv)
    print("=" * 60)
    print("S3 Upload Test via API")
    print("=" * 60)

    # Step 1: Get authentication token
    token = get_auth_token(args.api, args.username)
    if not token:
        print("\n✗ Cannot proceed without authentication token")
        return 1

    # Step 2: Poll for S3 credentials
    credentials = poll_node_for_credentials(args.api, token, args.node_uri)
    if not credentials:
        print("\n✗ Cannot proceed without an upload URL")
        return 1

    # Step 3: Upload file
    print("\n" + "=" * 60)
    print("Uploading file...")
    print("=" * 60)

    if "fields" in credentials:
        # Presigned POST
        success = upload_with_presigned_post(credentials, TEST_FILE_CONTENT)
    else:
        # Presigned PUT
        success = upload_with_presigned_put(credentials["url"], TEST_FILE_CONTENT)

    if not success:
        print("\n✗ Upload failed")
        return 1

    # Step 4: Verify upload
    verified = verify_upload(args.api, token, args.node_uri)

    print("\n" + "=" * 60)
    print("Test completed!" if verified else "Test not verified")
    print("=" * 60)
    return 0 if verified else 1


if __name__ == "__main__":
    sys.exit(main())
