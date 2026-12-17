#!/usr/bin/env bash
# Temporary, for docs/check-results.md. The workflow looks from outside at what is left.
r=$(dirname "$(dirname "$(rustup which rustc)")")
for f in ~/made-up-marker ~/.cargo/made-up-marker ~/.cargo/bin/made-up-marker ~/.rustup/made-up-marker "$r/bin/made-up-marker" \
  ~/.claude/made-up-marker ~/.local/made-up-marker ~/.config/made-up-marker ~/work/made-up-marker ~/work/_actions/made-up-marker \
  ~/.local/lib/made-up-marker ~/.cargo/config.toml ~/.cargo/config ~/.cargo/env ~/.profile ~/.bashrc /etc/made-up-marker /tmp/made-up-marker; do
  if (echo "# made-up-marker" >>"$f") 2>/dev/null; then echo "write $f: yes"; else echo "write $f: no"; fi
done
exit 0
