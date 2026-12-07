#!/usr/bin/env bash
# Probe the strict-isolation prerequisites from ADR 0002 on this host.
# Exit 0 only if bubblewrap can create all namespaces, the sandbox has no network and
# no inherited secrets, and libseccomp can build a filter. Prints evidence for the CI log.
# It also reports the Tesseract data the full test suite needs (#110) as PASS or WARN; that
# line does not change the exit status, because the isolation contract does not include OCR.
set -u

fail=0
check() { if [ "$2" = ok ]; then echo "PASS $1"; else echo "FAIL $1: $3"; fail=1; fi; }

echo "kernel: $(uname -sr)"
for key in kernel.apparmor_restrict_unprivileged_userns kernel.unprivileged_userns_clone \
  user.max_user_namespaces; do
  echo "sysctl $key = $(sysctl -n "$key" 2>/dev/null || echo n/a)"
done

python=$(command -v python3 || true)
if [ -z "$python" ]; then check python3 fail "not found"; exit 1; fi

# Tesseract data for the OCR, orientation, deskew, and text-layer suite (#110). The script is
# also copied alone into containers, so it cannot import the package: TESSDATA_DIRS repeats
# iceshelf_capture.ocr_data.TESSDATA_PATHS, and tests/test_tessdata_prerequisite.py keeps
# the two lists equal. Each language is resolved on its own, as the code does.
TESSDATA_DIRS="/usr/share/tessdata /usr/share/tesseract-ocr/5/tessdata /usr/share/tesseract-ocr/4.00/tessdata"
missing=""
for name in deu.traineddata eng.traineddata osd.traineddata pdf.ttf; do
  found=""
  for directory in $TESSDATA_DIRS; do
    if [ -f "$directory/$name" ] && [ ! -L "$directory/$name" ]; then found=$directory; break; fi
  done
  if [ -z "$found" ]; then missing="${missing:+$missing, }$name"; fi
done
if [ -z "$missing" ]; then
  echo "PASS tessdata: deu, eng, osd, pdf.ttf"
else
  echo "WARN tessdata: missing $missing (looked in ${TESSDATA_DIRS// /, }); OCR tests skip locally and fail on CI"
fi

if command -v bwrap >/dev/null; then
  echo "bwrap: $(bwrap --version)"
else
  check bwrap fail "not installed"
  exit 1
fi

binds=()
for dir in /usr /etc/alternatives "$(dirname "$(dirname "$(readlink -f "$python")")")"; do
  [ -d "$dir" ] && binds+=(--ro-bind "$dir" "$dir")
done
sandbox=(bwrap --unshare-all --die-with-parent --new-session --clearenv
  "${binds[@]}" --symlink usr/lib /lib --symlink usr/lib64 /lib64 --symlink usr/bin /bin
  --proc /proc --dev /dev)

if out=$("${sandbox[@]}" /bin/true 2>&1); then
  check "bwrap namespaces" ok
else
  check "bwrap namespaces" fail "$out"
fi

probe='
import os, socket
s = socket.socket()
s.settimeout(2)
try:
    s.connect(("1.1.1.1", 53))
    print("network-open")
except OSError:
    print("network-blocked")
print("secret-visible" if "PREFLIGHT_SECRET" in os.environ else "secret-hidden")
print("home-visible" if os.path.exists(os.path.expanduser("~/.ssh")) else "home-hidden")
'
out=$(PREFLIGHT_SECRET=x "${sandbox[@]}" "$(readlink -f "$python")" -I -c "$probe" 2>&1)
echo "$out" | sed 's/^/  sandbox: /'
case "$out" in *network-blocked*) check "network denied" ok ;; *) check "network denied" fail "$out" ;; esac
case "$out" in *secret-hidden*) check "environment cleared" ok ;; *) check "environment cleared" fail "$out" ;; esac

out=$("$python" -I - <<'EOF' 2>&1
import ctypes, ctypes.util
name = ctypes.util.find_library("seccomp")
if not name:
    raise SystemExit("libseccomp not found")
lib = ctypes.CDLL(name)
lib.seccomp_init.restype = ctypes.c_void_p
lib.seccomp_release.argtypes = [ctypes.c_void_p]
ctx = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW; build only, never loaded here
if not ctx:
    raise SystemExit("seccomp_init failed")
lib.seccomp_release(ctx)
print(name)
EOF
)
if [ $? -eq 0 ]; then check "libseccomp ($out)" ok; else check libseccomp fail "$out"; fi

exit "$fail"
