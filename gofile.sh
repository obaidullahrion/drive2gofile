#!/bin/bash

if [[ "$#" == '0' ]]; then
    echo 'ERROR: No Drive URL specified!' && exit 1
fi

DRIVE_URL="$1"
OUTPUT_DIR="./temp_downloads"
TOKEN="token.pickle"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

mkdir -p "$OUTPUT_DIR"

DOWNLOADED_FILE=$(python3 "$SCRIPT_DIR/download.py" "$DRIVE_URL" --output-dir "$OUTPUT_DIR" --token "$TOKEN" 2>&1 | tee /dev/stderr | grep "Saved to :" | sed 's/.*Saved to : //' | sed 's/ (.*//')

if [[ -z "$DOWNLOADED_FILE" ]] || [[ ! -f "$DOWNLOADED_FILE" ]]; then
    DOWNLOADED_FILE=$(find "$OUTPUT_DIR" -type f | head -1)
fi

if [[ -z "$DOWNLOADED_FILE" ]] || [[ ! -f "$DOWNLOADED_FILE" ]]; then
    echo "ERROR: Download failed or file not found." >&2
    exit 1
fi

SERVER=$(curl -s https://api.gofile.io/servers | jq -r '.data.servers[0].name')

if [[ -z "$SERVER" ]]; then
    echo "ERROR: Could not get GoFile server!" >&2
    exit 1
fi

echo "Uploading to GoFile server: $SERVER" >&2

RESPONSE=$(curl -# -F "file=@$DOWNLOADED_FILE" "https://${SERVER}.gofile.io/uploadFile" 2>/dev/stderr)
LINK=$(echo "$RESPONSE" | jq -r '.data.downloadPage')

if [[ -n "$LINK" ]] && [[ "$LINK" != "null" ]]; then
    rm -f "$DOWNLOADED_FILE"
    rmdir "$OUTPUT_DIR" 2>/dev/null
    echo ""
    echo "$LINK"
else
    echo "ERROR: Upload failed." >&2
    exit 1
fi