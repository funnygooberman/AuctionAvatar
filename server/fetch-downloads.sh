#!/usr/bin/env bash
# Copies the files from the latest GitHub release into ./downloads, which the website serves.
# Uses GITHUB_REPO and (for private repos) GITHUB_TOKEN from .env.
set -euo pipefail
cd "$(dirname "$0")"

if [ -f .env ]; then
  set -a; . ./.env; set +a
fi
: "${GITHUB_REPO:?Set GITHUB_REPO=owner/repo in .env}"

auth=()
if [ -n "${GITHUB_TOKEN:-}" ]; then
  auth=(-H "Authorization: Bearer ${GITHUB_TOKEN}")
fi

release_json=$(curl -fsSL "${auth[@]}" -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/${GITHUB_REPO}/releases/latest")

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

tag=$(printf '%s' "$release_json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])')
printf '%s' "$release_json" | python3 -c '
import json, sys
for a in json.load(sys.stdin)["assets"]:
    print(a["url"], a["name"])
' | while read -r url name; do
  echo "Downloading ${name}"
  curl -fsSL "${auth[@]}" -H "Accept: application/octet-stream" -o "${tmp}/${name}" "$url"
done

mkdir -p downloads
# Swap in the new files only after every download succeeded.
find downloads -maxdepth 1 -type f -delete
mv "$tmp"/* downloads/
printf '%s\n' "$tag" > downloads/version.txt
echo "Website now offers ${tag}:"
ls -lh downloads
