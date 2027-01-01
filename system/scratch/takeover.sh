# usage: clud-tmp-on-scratch TMP OLD NEW USER
# Bind NEW over TMP. Existing scratch is renamed to OLD (instant, same disk)
# and each session's directory is linked back, so a resumed session still
# finds its files. Body of a writeShellApplication: set -euo pipefail is on.
tmp=$1 old=$2 new=$3 user=$4

if mountpoint -q "$tmp"; then
  exit 0
fi
if pgrep -u "$user" -x 'clud|claude|codex' >/dev/null; then
  echo "agents are running; leaving $tmp where it is until the next boot"
  exit 0
fi

group=$(id -gn "$user")
install -d -o "$user" -g "$group" -m 0755 "$new"

# OLD left by an earlier takeover is kept: only the first one has anything
# worth setting aside, later boots find TMP empty.
if [ -d "$tmp" ] && [ -n "$(ls -A "$tmp")" ] && [ ! -e "$old" ]; then
  mv -T "$tmp" "$old"
  # claude-<uid>/<project>/<session>: the unit clud's own sweep works in.
  for session in "$old"/claude-*/*/*/; do
    [ -d "$session" ] || continue
    session=${session%/}
    rel=${session#"$old"/}
    parent=$new/$(dirname "$rel")
    # As the user, so nothing root-owned is left for clud's sweep to trip on.
    setpriv --reuid "$user" --regid "$group" --init-groups mkdir -p -m 0700 "$parent"
    [ -e "$new/$rel" ] || setpriv --reuid "$user" --regid "$group" --init-groups ln -s "$session" "$new/$rel"
  done
fi

install -d -o "$user" -g "$group" -m 0755 "$tmp"
mount --bind "$new" "$tmp"
echo "$tmp is now on $(findmnt -no SOURCE -T "$tmp")"
