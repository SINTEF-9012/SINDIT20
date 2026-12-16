#!/bin/bash
set -e

# Create /app/data directory if it doesn't exist, for its owner only
# (it holds the vault and password hashes)
mkdir -p -m 700 /app/data

# Nothing is copied into /app/data: the image seeds no accounts, workspaces or
# vault entries (the development files in environment_and_configuration are not
# part of the image). The backend creates empty files on first start; add the
# first account to /app/data/user.json as docs/operations.md describes.

# Execute the main command
exec "$@"
