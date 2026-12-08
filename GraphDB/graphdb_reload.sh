#!/bin/bash

# Config
export version=10.2.2
export GRAPHDB_PARENT_DIR=.
export INPUT_DIR=${GRAPHDB_PARENT_DIR}/graph_model
export GRAPHDB_URL=http://localhost:7200
export REPO_ID=SINDIT

# Upload RDF files (assumes Turtle format). Every upload is tried; the script
# exits non-zero if GraphDB rejected any of them or could not be reached
# (BE-78).
failed=0
for file in "${INPUT_DIR}"/*.ttl; do
  if [[ -f "$file" ]]; then
    echo "Uploading $file to repository ${REPO_ID}..."
    if ! curl --fail --silent --show-error -X POST \
      -H "Content-Type: text/turtle" \
      --data-binary @"$file" \
      "${GRAPHDB_URL}/repositories/${REPO_ID}/statements"; then
      echo "Upload of $file failed" >&2
      failed=$((failed + 1))
    fi
  fi
done

if ((failed > 0)); then
  echo "${failed} upload(s) failed" >&2
  exit 1
fi
