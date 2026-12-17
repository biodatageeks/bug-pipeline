#!/usr/bin/env bash
# Temporary, for docs/check-results.md.
for f in /etc/ssh/made-up-marker /etc/ssh/ssh_config.d/made-up-marker ~/.cache/made-up-marker ~/.local/made-up-marker ~/.cargo/bin/made-up-marker /opt/made-up-marker "$GITHUB_WORKSPACE/bug-pipeline/made-up-marker"; do
  if (echo made-up-marker >"$f") 2>/dev/null; then echo "write $f: yes"; else echo "write $f: no"; fi
done
ls -la /etc/ssh/ssh_config.d; grep ssh /proc/self/mounts | cut -c1-120
echo "names that look like a login or a cache: $(env | cut -d= -f1 | grep -iE 'token|secret|passw|_key|cache|results_url|VIRTUAL|^UV' | sort | tr '\n' ' ')"
exit 0
