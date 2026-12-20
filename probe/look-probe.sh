#!/usr/bin/env bash
# look-probe.sh <branch apk> <base apk> <test apk> <out folder>
#
# On a running emulator: the instrumented tests of the look's libraries, the
# app started in each look with what each start loaded, the process ending
# with the window when another look is saved, a start without the window,
# and starts of the base commit and the branch by turns.
set -uo pipefail
branch="$1"
base="$2"
tests="$3"
out="$4"
pkg=com.flectar.mail
mkdir -p "$out"
failed=0

note() { echo "== $*" | tee -a "$out/probe.log"; }
check() {
  local what="$1"
  shift
  if "$@"; then note "PASS: $what"; else note "FAIL: $what"; failed=1; fi
}
pid() { adb shell pidof "$pkg" | tr -d '\r'; }
maps() { adb shell run-as "$pkg" cat "/proc/$(pid)/maps" 2>/dev/null | tr -d '\r'; }
# How many mappings of a library the app's process has.
loaded() { maps | grep -c "/$1\$" || true; }
launch() {
  adb shell am start -W -a android.intent.action.MAIN -c android.intent.category.LAUNCHER \
    -n "$pkg/.IconOrange" | tr -d '\r' | tee -a "$out/launch.log"
}
gone() {
  for _ in $(seq 1 40); do
    [[ -z "$(pid)" ]] && return 0
    sleep 0.5
  done
  return 1
}
save_look() {
  printf '{"look":"%s"}\n' "$1" > "$out/look.json"
  adb shell run-as "$pkg" mkdir -p files/data
  # One string, so the device's shell leaves the redirection to run-as's.
  adb exec-in "run-as $pkg sh -c 'cat > files/data/look.json'" < "$out/look.json"
  local saved
  saved="$(adb shell run-as "$pkg" cat files/data/look.json | tr -d '\r')"
  note "saved look: $saved"
  if [[ "$saved" != "$(cat "$out/look.json")" ]]; then
    note "FAIL: the look could not be saved"
    failed=1
  fi
}
shot() { adb exec-out screencap -p > "$out/$1.png"; }
state() {
  note "$1: own=$(loaded libflectar_mail_android.so) material=$(loaded libflectar_mail_android_look.so) entry=$(loaded libflectar_mail_entry.so) pid=$(pid)"
}
# Back until the window is closed, which takes a press for each screen.
close_window() {
  for _ in 1 2 3; do
    adb shell input keyevent KEYCODE_BACK
    sleep 4
    if ! adb shell dumpsys activity activities | grep -q "ActivityRecord.* $pkg/"; then
      return 0
    fi
  done
  return 1
}

adb shell getprop ro.build.version.sdk | tr -d '\r' | sed 's/^/== API /' | tee -a "$out/probe.log"
adb shell getprop ro.product.cpu.abilist | tr -d '\r' | sed 's/^/== ABIs /' | tee -a "$out/probe.log"

note "instrumented tests"
adb install -r "$branch" >> "$out/probe.log" 2>&1
adb install -r "$tests" >> "$out/probe.log" 2>&1
adb shell am instrument -w \
  -e class com.flectar.mail.LookLibrariesTest,com.flectar.mail.NativeCallbacksTest,com.flectar.mail.LauncherIconsTest \
  com.flectar.mail.test/androidx.test.runner.AndroidJUnitRunner 2>&1 | tr -d '\r' | tee "$out/instrument.log"
check "the instrumented tests pass" grep -q '^OK (' "$out/instrument.log"
adb uninstall com.flectar.mail.test >> "$out/probe.log" 2>&1
adb uninstall "$pkg" >> "$out/probe.log" 2>&1

note "the app in its own look"
adb install -r "$branch" >> "$out/probe.log" 2>&1
adb logcat -c
launch
sleep 12
state "first start"
check "own look: its library is loaded" test "$(loaded libflectar_mail_android.so)" -gt 0
check "own look: the Material library is not loaded" test "$(loaded libflectar_mail_android_look.so)" -eq 0
check "the entry library is loaded" test "$(loaded libflectar_mail_entry.so)" -gt 0
shot 1-own

note "another look saved: Home keeps the process, closing the window ends it"
save_look material
before="$(pid)"
adb shell input keyevent KEYCODE_HOME
sleep 6
check "Home keeps the process" test "$(pid)" = "$before"
launch
sleep 4
check "the look is the same after Home" test "$(loaded libflectar_mail_android_look.so)" -eq 0
close_window
check "the process ends with the window when another look is saved" gone

note "the app in the Material look"
launch
sleep 12
state "start with Material saved"
check "Material look: its library is loaded" test "$(loaded libflectar_mail_android_look.so)" -gt 0
check "Material look: the own library is not loaded" test "$(loaded libflectar_mail_android.so)" -eq 0
check "the entry library is loaded" test "$(loaded libflectar_mail_entry.so)" -gt 0
shot 2-material

note "back to the own look"
save_look flectar
close_window
check "the process ends with the window when the own look is saved again" gone
launch
sleep 12
state "start with the own look saved"
check "own look again: its library is loaded" test "$(loaded libflectar_mail_android.so)" -gt 0
check "own look again: the Material library is not loaded" test "$(loaded libflectar_mail_android_look.so)" -eq 0
shot 3-own-again

note "nothing waits: the process outlives its window"
before="$(pid)"
close_window
sleep 8
check "the process stays when the saved look is the one it runs" test "$(pid)" = "$before"

note "a start without the window runs the saved look"
save_look material
adb shell am kill "$pkg"
gone || adb shell am force-stop "$pkg"
adb root | tee -a "$out/probe.log"
sleep 5
adb wait-for-device
if [[ "$(adb shell id -u | tr -d '\r')" == 0 ]]; then
  adb shell am broadcast --include-stopped-packages -n "$pkg/.ReminderReceiver" | tr -d '\r' | tee -a "$out/probe.log"
  sleep 8
  state "after a reminder alarm"
  check "without the window: the Material library is loaded" test "$(loaded libflectar_mail_android_look.so)" -gt 0
  check "without the window: the own library is not loaded" test "$(loaded libflectar_mail_android.so)" -eq 0
  launch
  sleep 12
  state "window opened in that process"
  check "the window opens in the look of its process" test "$(loaded libflectar_mail_android.so)" -eq 0
  shot 4-material-after-background
else
  note "SKIP: no root on this image, so no broadcast to the receiver"
fi
save_look flectar
adb shell am force-stop "$pkg"

adb logcat -d > "$out/logcat-scenario.txt"
check "no crash or missing native method" \
  bash -c "! grep -E 'FATAL EXCEPTION|Fatal signal|UnsatisfiedLinkError|has loaded neither' '$out/logcat-scenario.txt'"

note "starts by turns: the base commit, the branch in its own look, the branch in Material"
printf 'round\tside\ttotal_ms\twait_ms\tpss_kb\trss_kb\n' > "$out/starts.tsv"
start_once() {
  local side="$1" apk="$2" look="$3" round="$4" result total wait_time memory
  adb install -r "$apk" > /dev/null 2>&1
  save_look "$look" > /dev/null
  adb shell am force-stop "$pkg"
  sleep 2
  result="$(launch)"
  total="$(sed -n 's/^TotalTime: //p' <<<"$result")"
  wait_time="$(sed -n 's/^WaitTime: //p' <<<"$result")"
  sleep 10
  # Newer systems sum up as "TOTAL PSS: n ... TOTAL RSS: n", older ones as
  # "TOTAL: n".
  memory="$(adb shell dumpsys meminfo "$pkg" | tr -d '\r' | awk '
    /TOTAL PSS:/ { print $3 "\t" $6; found = 1 }
    !found && $1 == "TOTAL:" { print $2 "\t"; found = 1 }')"
  printf '%s\t%s\t%s\t%s\t%s\n' "$round" "$side" "$total" "$wait_time" "$memory" | tee -a "$out/starts.tsv"
  adb shell am force-stop "$pkg"
}
# One start of each first, which nothing counts: the first after an install
# compiles and creates what later ones find.
start_once warm-base "$base" flectar 0
start_once warm-own "$branch" flectar 0
start_once warm-material "$branch" material 0
for round in $(seq 1 "${ROUNDS:-10}"); do
  case $((round % 3)) in
    0) order="base own material" ;;
    1) order="own material base" ;;
    2) order="material base own" ;;
  esac
  for side in $order; do
    case "$side" in
      base) start_once base "$base" flectar "$round" ;;
      own) start_once own "$branch" flectar "$round" ;;
      material) start_once material "$branch" material "$round" ;;
    esac
  done
done
adb logcat -d > "$out/logcat-all.txt"
python3 "$(dirname "$0")/starts-summary.py" "$out/starts.tsv" | tee "$out/starts-summary.txt"

note "done, failed=$failed"
exit "$failed"
