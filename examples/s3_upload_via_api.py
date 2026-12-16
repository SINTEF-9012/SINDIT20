"""Upload a file to an S3 object property through the SINDIT API.

Polls ``/kg/node`` for the property's presigned upload URL, uploads a small
test file to it (for example to MinIO), then polls again until the node shows
the download URL.

Usage:
    python examples/s3_upload_via_api.py --api http://localhost:9017 \
        --username <user> --node-uri <S3 object property URI>

Each option can also come from the environment: SINDIT_API, SINDIT_USERNAME,
SINDIT_NODE_URI. The password is never stored: set SINDIT_PASSWORD or type it
when asked.
"""

import argparse
import getpass
import json
import os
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
        token_data = response.json()
        print(f"✓ Got token: {token_data['access_token'][:20]}...")
        return token_data["access_token"]
    else:
        print(f"✗ Failed to get token: {response.status_code}")
        print(f"Response: {response.text}")
        return None


def poll_node_for_credentials(api, token, node_uri, max_attempts=10, poll_interval=2):
    """Poll the /kg/node API to get S3 credentials."""
    headers = {"Authorization": f"Bearer {token}"}

    for attempt in range(1, max_attempts + 1):
        print(
            f"\n[Attempt {attempt}/{max_attempts}] Polling /kg/node for credentials..."
        )

        try:
            response = requests.get(
                f"{api}/kg/node",
                params={"node_uri": node_uri, "depth": 1},
                headers=headers,
            )

            if response.status_code == 200:
                node_data = response.json()
                print(f"✓ Got node data")
                print(f"Node data: {json.dumps(node_data, indent=2)}")

                # Extract S3 upload credentials from propertyValue
                property_value = node_data.get("propertyValue")
                url_mode = node_data.get("urlMode")  # New field

                if url_mode:
                    print(f"✓ URL Mode: {url_mode}")

                if property_value:
                    # Check if it's a presigned POST (dict with 'url' and 'fields')
                    if isinstance(property_value, dict) and "url" in property_value:
                        print(f"✓ Found presigned POST URL")
                        return property_value
                    # Check if it's a presigned PUT URL (string)
                    elif isinstance(property_value, str) and property_value.startswith(
                        "http"
                    ):
                        mode = url_mode if url_mode else "unknown"
                        print(f"✓ Found presigned URL (mode: {mode})")
                        return {"url": property_value, "method": "PUT", "urlMode": mode}
                    else:
                        print(f"⚠ Property value exists but not in expected format")
                else:
                    print(f"⚠ No propertyValue found yet, waiting...")
            else:
                print(f"✗ Failed to get node: {response.status_code}")
                print(f"Response: {response.text}")

        except Exception as e:
            print(f"✗ Error polling node: {e}")

        if attempt < max_attempts:
            print(f"Waiting {poll_interval} seconds before next attempt...")
            time.sleep(poll_interval)

    print(f"\n✗ Failed to get credentials after {max_attempts} attempts")
    return None


def upload_with_presigned_post(credentials, file_content):
    """Upload file using presigned POST."""
    url = credentials["url"]
    fields = credentials.get("fields", {})

    print(f"\nUploading with presigned POST to: {url}")
    print(f"Fields: {json.dumps(fields, indent=2)}")

    # Prepare the multipart form data
    files = {"file": ("test_file.txt", file_content)}

    response = requests.post(url, data=fields, files=files)

    if response.status_code in [200, 204]:
        print(f"✓ Upload successful! Status: {response.status_code}")
        return True
    else:
        print(f"✗ Upload failed! Status: {response.status_code}")
        print(f"Response: {response.text}")
        return False


def upload_with_presigned_put(url, file_content):
    """Upload file using presigned PUT."""
    print(f"\nUploading with presigned PUT to: {url}")

    response = requests.put(url, data=file_content)

    if response.status_code in [200, 204]:
        print(f"✓ Upload successful! Status: {response.status_code}")
        return True
    else:
        print(f"✗ Upload failed! Status: {response.status_code}")
        print(f"Response: {response.text}")
        return False


def verify_upload(api, token, node_uri):
    """Poll the node again to verify the upload was detected."""
    print("\n" + "=" * 60)
    print("Verifying upload by polling node again...")
    print("=" * 60)

    headers = {"Authorization": f"Bearer {token}"}

    for attempt in range(1, 6):
        print(f"\n[Verification Attempt {attempt}/5]")

        try:
            response = requests.get(
                f"{api}/kg/node",
                params={"node_uri": node_uri, "depth": 1},
                headers=headers,
            )

            if response.status_code == 200:
                node_data = response.json()
                property_value = node_data.get("propertyValue")
                url_mode = node_data.get("urlMode")

                if url_mode == "download":
                    # urlMode explicitly indicates download
                    print(f"✓ Upload verified! URL mode is now 'download'")
                    print(f"Download URL: {property_value}")
                    return True
                elif (
                    isinstance(property_value, str)
                    and "AWSAccessKeyId" not in property_value
                ):
                    # Fallback: It's now a download URL (not an upload URL)
                    print(f"✓ Upload verified! Node now has download URL")
                    print(f"Download URL: {property_value}")
                    return True
                else:
                    print(
                        f"⚠ Still shows upload URL (mode: {url_mode}), "
                        f"file may not be detected yet..."
                    )
        except Exception as e:
            print(f"✗ Error verifying: {e}")

        if attempt < 5:
            time.sleep(3)

    print(f"\n⚠ Could not verify upload (but it may still have succeeded)")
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
        return

    # Step 2: Poll for S3 credentials
    credentials = poll_node_for_credentials(args.api, token, args.node_uri)
    if not credentials:
        print("\n✗ Cannot proceed without S3 credentials")
        return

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
        return

    # Step 4: Verify upload
    verify_upload(args.api, token, args.node_uri)

    print("\n" + "=" * 60)
    print("Test completed!")
    print("=" * 60)


if __name__ == "__main__":
    main()
