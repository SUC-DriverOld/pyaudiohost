#!/bin/sh
# Run inside an isolated Xvfb display. Only Weston and the input injector use X11.
set -eu
editor=$1
session=$(mktemp -d)
export XDG_RUNTIME_DIR=$session WAYLAND_DISPLAY=pyaudiohost-input
WAYLAND_DEBUG=server weston --backend=x11 --width=640 --height=480 --renderer=pixman \
    --shell=kiosk-shell.so --socket="$WAYLAND_DISPLAY" --idle-time=0 \
    --log="$session/weston.log" 2>"$session/wire.log" &
compositor=$!
runner=
cleanup() {
    if [ -n "$runner" ]; then kill "$runner" 2>/dev/null || true; fi
    kill "$compositor" 2>/dev/null || true
    wait "$compositor" 2>/dev/null || true
    rm -rf "$session"
}
trap cleanup EXIT
for i in $(seq 1 100); do
    [ -S "$session/$WAYLAND_DISPLAY" ] && break
    sleep 0.1
done
env -u DISPLAY timeout 30 "$editor" --input >"$session/editor.log" 2>&1 &
runner=$!
for i in $(seq 1 100); do
    grep -q 'waiting for editor input' "$session/editor.log" && break
    kill -0 "$runner" 2>/dev/null || break
    sleep 0.1
done
if ! grep -q 'waiting for editor input' "$session/editor.log"; then
    cat "$session/editor.log" "$session/weston.log" >&2
    exit 1
fi
output=$(sed -nE 's/.*x11 output .*window id ([0-9]+).*/\1/p' "$session/weston.log" | head -1)
xdotool windowfocus --sync "$output"
xdotool mousemove --window "$output" 14 14
xdotool click 1 key a
wait "$runner" || { cat "$session/editor.log" >&2; exit 1; }
runner=
# Inspect the physical compositor connection. A nested roundtrip alone cannot prove
# the delegate forwarded the null buffer and subsequent remap to Weston.
awk '
    /wl_surface[@#][0-9]+\.attach\(/ {
        id = $0
        sub(/^.*wl_surface[@#]/, "", id)
        sub(/[^0-9].*$/, "", id)
        if ($0 ~ /attach\((nil|null|\(nil\))/) hidden[id] = mapped[id]
        else if ($0 ~ /attach\(wl_buffer/) {
            if (hidden[id]) remapped = 1
            mapped[id] = 1
        }
    }
    END { exit !remapped }
' "$session/wire.log" || { echo "Weston did not receive surface unmap and remap" >&2; exit 1; }
