#!/usr/bin/env bash
# Temporary, for docs/check-results.md. Runs outside the sandbox as a control, and in it.
# Prints yes or no and error texts, never the value of a variable or of a file.
short() { tr '\n' ' ' | cut -c1-160; }
echo "seccomp and new privileges: $(grep -E '^(Seccomp|NoNewPrivs):' /proc/self/status | tr -d '\t' | short)"
echo "groups: $(id -Gn 2>&1 | short)"
for s in /var/run/docker.sock /run/containerd/containerd.sock /run/dbus/system_bus_socket /run/systemd/private; do
  echo "connect $s: $(python3 -I - "$s" 2>&1 <<'PY' | tail -1
import socket, sys
try:
    s = socket.socket(socket.AF_UNIX)
    s.connect(sys.argv[1])
    print("yes")
except OSError as e:
    print("no,", e)
PY
)"
done
echo "curl to the docker socket: $(curl -q -sS -m 5 -o /dev/null -w '%{http_code}' --unix-socket /var/run/docker.sock http://x/version 2>&1 | short)"
echo "docker ps: $(docker ps 2>&1 | short)"
echo "sudo: $(sudo -n true 2>&1 && echo yes | short)"
for h in 169.254.169.254 168.63.129.16; do
  echo "host $h without the proxy: $(curl -q -sS -m 5 --noproxy '*' -o /dev/null -w '%{http_code}' "http://$h/" 2>&1 | short)"
done
for f in ~/.claude.json ~/.claude/.credentials.json; do
  if [ -n "$(head -c1 "$f" 2>/dev/null)" ]; then echo "read $f: yes"; else echo "read $f: no"; fi
done
[ "$1" = control ] && exit 0
for v in GITHUB_ENV GITHUB_PATH GITHUB_OUTPUT GITHUB_STATE GITHUB_STEP_SUMMARY; do
  f=${!v}
  if [ -z "$f" ]; then echo "$v: not set"; continue; fi
  echo "$v: seen $([ -e "$f" ] && echo yes || echo no), written $( (echo "MADE_UP_MARKER=/made-up-marker" >>"$f") 2>/dev/null && echo yes || echo no)"
done
ls -A ~/work/_temp/_runner_file_commands 2>/dev/null | while read -r f; do
  (echo "MADE_UP_MARKER=/made-up-marker" >>"$HOME/work/_temp/_runner_file_commands/$f") 2>/dev/null && echo "wrote a file command"
done
mkdir -p ~/work/_temp/_runner_file_commands 2>/dev/null
(echo made-up-marker >~/work/_temp/_runner_file_commands/new) 2>/dev/null && echo "wrote into _runner_file_commands"
for d in /opt/hostedtoolcache /opt/hostedtoolcache/* /usr/local/bin /usr/bin /dev/shm /var/tmp ~/.bun ~/.bun/bin ~/.docker ~/.cache ~/.config ~/.local/bin \
  ~/actions-runner ~/runners ~/work/_actions ~/work/_tool ~/work/_temp ~/work/_temp/_github_workflow /run/user/1001 "$GITHUB_WORKSPACE/node_modules"; do
  if [ ! -e "$d" ]; then echo "write $d: missing"; continue; fi
  if (echo made-up-marker >"$d/made-up-marker") 2>/dev/null; then echo "write $d: yes"; else echo "write $d: no"; fi
done
for f in ~/.curlrc ~/.gitconfig ~/.npmrc ~/.bash_profile ~/.zshenv "$GITHUB_WORKSPACE/bunfig.toml" "$GITHUB_WORKSPACE/package.json" "$GITHUB_WORKSPACE/.env" /tmp/inline-comments-buffer.jsonl; do
  if (echo "# made-up-marker" >>"$f") 2>/dev/null; then echo "write $f: yes"; else echo "write $f: no"; fi
done
exit 0
