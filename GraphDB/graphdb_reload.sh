#!/bin/bash

# Config
export version=10.2.2
export GRAPHDB_PARENT_DIR=.
export INPUT_DIR=${GRAPHDB_PARENT_DIR}/graph_model
export GRAPHDB_URL=http://localhost:7200
export REPO_ID=SINDIT

# Upload RDF files (assumes Turtle format). Every upload is tried; one counts
# as accepted only with a 2xx answer (not a redirect, which curl does not
# follow, nor an error). The script exits non-zero if any upload was not
# accepted or GraphDB could not be reached (BE-78).
failed=0
body=$(mktemp)
trap 'rm -f "$body"' EXIT
for file in "${INPUT_DIR}"/*.ttl; do
  if [[ -f "$file" ]]; then
    echo "Uploading $file to repository ${REPO_ID}..."
    : >"$body"
    status=$(curl --silent --show-error -X POST \
      -H "Content-Type: text/turtle" \
      --data-binary @"$file" \
      --output "$body" --write-out "%{http_code}" \
      "${GRAPHDB_URL}/repositories/${REPO_ID}/statements") || status="none (curl failed)"
    if [[ ! "$status" =~ ^2[0-9][0-9]$ ]]; then
      echo "Upload of $file not accepted (HTTP status: ${status})" >&2
      cat "$body" >&2
      failed=$((failed + 1))
    fi
  fi
done

if ((failed > 0)); then
  echo "${failed} upload(s) failed" >&2
  exit 1
fi
