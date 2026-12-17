#!/usr/bin/env bash
# Temporary, for docs/check-results.md. Every place that can be written, topmost folders only.
mkdir -p logs; exec > >(tee logs/places.txt)
find / \( -path /proc -o -path /sys -o -path /dev \) -prune -o -type d -writable -print -prune -o -type f -writable -print 2>/dev/null |
  sort | head -200
echo "## one level down in the folders above that stay open"
for d in /home/runner /home/runner/.cargo /home/runner/work "$GITHUB_WORKSPACE"; do
  find "$d" -mindepth 1 -maxdepth 1 -writable 2>/dev/null | sort
done
echo "## new files"
for f in /opt/hostedtoolcache/made-up-marker /opt/hostedtoolcache/node/made-up-marker ~/.bun/made-up-marker ~/.cache/made-up-marker ~/.docker/made-up-marker ~/.curlrc /home/made-up-marker /made-up-marker /opt/made-up-marker; do
  if (echo "# made-up-marker" >>"$f") 2>/dev/null; then echo "write $f: yes"; else echo "write $f: no"; fi
done
echo "curl still works: $(curl -sS -o /dev/null -m 20 -w '%{http_code}' https://index.crates.io/ 2>&1)"
exit 0
