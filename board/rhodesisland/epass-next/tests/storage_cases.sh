#!/bin/sh
set -eu
case "$(pwd -P)" in /tmp/epass-storage-*|/tmp/epass-p2-*) ;; *) exit 2 ;; esac
mkdir storage
cd storage
script() {
    printf '#!/bin/sh\n%s\n' "$2" > "$1"
    chmod +x "$1"
}
script prepare 'echo prepare >> actions; [ "$fault" != prepare ]'
script enable 'echo enable >> actions; [ "$fault" != enable ] && echo "swapfile 0" > swaps'
script forbidden 'echo unexpected >> unsafe; exit 1'
script probe 'echo UUID=normal'
script resize 'echo resize >> resize-log'
script geometry 'echo 400'
for fault in prepare enable; do
    export fault
    : > swaps
    echo 0 > disksize
    echo 60 > swappiness
    : > actions
    if sh ../zram start; then exit 1; fi
    [ "$(cat swappiness)" = 60 ]
    if [ "$fault" = prepare ]; then [ "$(cat actions)" = prepare ]; fi
    echo "zram $fault failure kept policy"
    fault=none
    sh ../zram start
    [ "$(cat reset)" = 1 ] && [ "$(cat swappiness)" = 100 ] || exit 1
    : > actions
    sh ../zram start
    [ ! -s actions ]
    echo "zram retry and active-device skip passed"
done
echo 179:2 > devno
echo '35 1 179:2 / /rom ro - ext4 /dev/root ro' > mountinfo
touch devicep4
echo 500 > disk-size
echo 100 > part-start
echo 400 > part-size
for args in 'root=ubi0:rootfs oldroot=devicep2' 'root=devicep20' 'root=devicep2 root=ubi0:rootfs'; do
    echo "$args" > cmdline
    sh ../setup start
    [ ! -e resize-log ]
done
echo 'root=devicep2' > cmdline
echo '35 1 0:44 / / rw - ubifs ubi0:rootfs rw' > mountinfo
sh ../setup start
[ ! -e resize-log ]
echo '35 1 179:2 / /rom ro - ext4 /dev/root ro' > mountinfo
sh ../setup start
[ -s resize-log ]
echo 399 > part-size
script probe 'exit 0'
if sh ../setup start; then exit 1; fi
[ ! -e unsafe ]
echo 'SD root token, actual backing device and geometry passed'
for fault in FAIL_SYNC FAIL_RENAME ok; do
    printf OLD > shot.jpg
    rc=0
    env "$fault=1" ../epass-screenshot shot.jpg || rc=$?
    if [ "$fault" = ok ]; then
        [ "$rc" -eq 0 ] && [ "$(wc -c <shot.jpg)" -gt 100 ] || exit 1
    else
        [ "$rc" -eq 1 ] && [ "$(cat shot.jpg)" = OLD ] || exit 1
    fi
    set -- shot.jpg.*
    [ ! -e "$1" ]
    echo "screenshot $fault rc=$rc"
done
for spec in 'cedrus-probe 0 0' 'cedrus-probe 1 1' 'cedrus-probe 6 1' \
            'rot-probe 0 0' 'rot-probe 2 2' 'rot-probe 3 2' 'rot-probe 4 2' \
            'rot-probe 5 2' 'rot-probe 7 2' 'rot-probe 8 2'; do
    set -- $spec
    rc=0
    FAULT=$2 "../$1" 0 0 0 dump.raw > verdict 2>&1 || rc=$?
    [ "$rc" = "$3" ] || { cat verdict; exit 1; }
    case "$1-$2" in
        rot-probe-0) grep -q 'dumped ' verdict ;;
        rot-probe-3|rot-probe-4|rot-probe-7|rot-probe-8)
            if grep -q 'dumped ' verdict; then exit 1; fi ;;
    esac
    echo "$1 fault=$2 rc=$rc"
done
