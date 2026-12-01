#!/bin/bash
# End-to-end run of agent.py in Docker: a full-capability source (as on Geddes)
# and a receiver limited to CHOWN, FOWNER and FSETID (as on Geddes2), over a tree with
# several owners, private, read-only and setgid directories, links, a socket, a FIFO
# and a large file.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
net=pvcmig-test-$$
srv=pvcmig-srv-$$
cleanup() {
	docker rm -f "$srv" >/dev/null 2>&1 || true
	docker volume rm -f "$net-src" "$net-dst" >/dev/null 2>&1 || true
	docker network rm "$net" >/dev/null 2>&1 || true
	rm -rf "$tmp"
}
trap cleanup EXIT

docker build -q -t pvcmig-test - >/dev/null <<'EOF'
FROM alpine:3.24
RUN apk add --no-cache rsync python3
EOF
docker network create "$net" >/dev/null
docker volume create "$net-src" >/dev/null
docker volume create "$net-dst" >/dev/null

docker run --rm -v "$net-src:/src" pvcmig-test sh -ec '
mkdir -p /src/users/alice/private /src/users/alice/kernel /src/users/bob/sub /src/pixi/global /src/projects/ro /src/shared
echo a >/src/users/alice/notes; echo s >/src/users/alice/private/secret; echo b >/src/users/bob/sub/data
ln -s ../../pixi/global /src/users/bob/link; ln /src/users/bob/sub/data /src/users/bob/hard
dd if=/dev/urandom of=/src/pixi/global/big bs=1M count=70 status=none; echo top >/src/README
echo r >/src/projects/ro/file; chmod 555 /src/projects/ro
mkfifo /src/users/alice/fifo; python3 -c "import socket; socket.socket(socket.AF_UNIX).bind(\"/src/users/alice/sock\")"
chown -R 1001:100 /src/users/alice; chown -R 1002:100 /src/users/bob; chown -h 1002:100 /src/users/bob/link
chmod 700 /src/users/alice/private; chmod 600 /src/users/alice/private/secret; chmod 750 /src/users/bob
chgrp 772 /src/users/alice/kernel; chmod 6775 /src/users/alice/kernel; chown 1003:773 /src/shared; chmod 2775 /src/shared
chown 1007:1007 /src'
# The target already holds data owned by someone else, under a root root cannot write.
docker run --rm -v "$net-dst:/dst" pvcmig-test sh -ec '
mkdir -p /dst/old/deep; echo x >/dst/old/deep/f; chown -R 1005 /dst/old; chmod 700 /dst/old /dst/old/deep
chown 1005 /dst; chmod 750 /dst'

printf 'migrate:testpw\n' >"$tmp/rsyncd.secrets"
chmod 600 "$tmp/rsyncd.secrets"
docker run -d --name "$srv" --network "$net" -v "$net-src:/src:ro" -v "$here/agent.py:/agent.py:ro" \
	-v "$tmp/rsyncd.secrets:/secret/rsyncd.secrets:ro" pvcmig-test python3 /agent.py serve >/dev/null
sleep 2

result() { sed -n '/BEGIN-RESULT/{n;p;}'; }
docker exec -e SHARD_DEPTH=2 "$srv" python3 /agent.py shards | result >"$tmp/shards.out"
python3 -c 'import json,sys; json.dump(json.load(open(sys.argv[1]))["shards"], open(sys.argv[2], "w"))' \
	"$tmp/shards.out" "$tmp/shards.json"
docker exec "$srv" mkdir -p /plan
docker cp "$tmp/shards.json" "$srv:/plan/shards.json" >/dev/null

dest=(docker run --rm --network "$net" --cap-drop ALL --cap-add CHOWN --cap-add FOWNER --cap-add FSETID
	-v "$net-dst:/dst" -v "$here/agent.py:/agent.py:ro" -v "$tmp/shards.json:/plan/shards.json:ro"
	-e SHARD_DEPTH=2 -e WORKERS=2 -e SOURCE_ADDR="$srv" -e RSYNC_PASSWORD=testpw)
check() { python3 -c 'import json,sys; d=json.loads(sys.argv[2]); sys.exit(f"{sys.argv[1]}: {d}" if "error" in d else 0)' "$1" "$2"; }

check skeleton "$("${dest[@]}" pvcmig-test python3 /agent.py skeleton | result)"
for i in 0 1; do check "copy $i" "$("${dest[@]}" -e JOB_COMPLETION_INDEX=$i pvcmig-test python3 /agent.py copy | result)"; done
rerun=$("${dest[@]}" -e JOB_COMPLETION_INDEX=0 pvcmig-test python3 /agent.py copy | result)
python3 -c 'import json,sys; b=json.loads(sys.argv[1])["bytes"]; sys.exit(f"rerun copied {b} bytes" if b else 0)' "$rerun"
for i in 0 1; do
	src=$(docker exec -e SHARD_DEPTH=2 -e WORKERS=2 -e JOB_COMPLETION_INDEX=$i "$srv" python3 /agent.py hash-src | result)
	dst=$("${dest[@]}" -e JOB_COMPLETION_INDEX=$i pvcmig-test python3 /agent.py hash-dst | result)
	[ "$src" = "$dst" ] || {
		echo "shard group $i differs: $src vs $dst" >&2
		exit 1
	}
done
check commit "$("${dest[@]}" pvcmig-test python3 /agent.py commit | result)"

fp() { docker run --rm -v "$1:/data:ro" -v "$here/scan.py:/scan.py:ro" pvcmig-test python3 /scan.py | sed -n 2p; }
a=$(fp "$net-src")
b=$(fp "$net-dst")
python3 -c 'import json,sys; a,b=(json.loads(x) for x in sys.argv[1:]); sys.exit(0 if a["hash"]==b["hash"] and a["files"]==8 else f"source {a} vs target {b}")' "$a" "$b"
root=$(docker run --rm -v "$net-dst:/dst" pvcmig-test sh -c 'stat -c "%u:%g %a" /dst; ls -A /dst | tr "\n" " "')
[ "$root" = "1007:1007 755
README pixi projects shared users " ] || {
	echo "unexpected target root: $root" >&2
	exit 1
}
echo "ok: target fingerprint equals source, staging gone, root metadata restored"
