#!/usr/bin/env bash
# CI provisioning for strict isolation (ADR 0002) on Ubuntu runners: install bubblewrap and
# libseccomp, and grant user namespaces to /usr/bin/bwrap only. Ubuntu sets
# kernel.apparmor_restrict_unprivileged_userns=1; the restriction is not disabled host-wide.
set -euo pipefail
# Retries keep a mirror hiccup from failing the required core and isolation-preflight checks.
sudo apt-get update -q -o Acquire::Retries=3
sudo apt-get install -y -q -o Acquire::Retries=3 bubblewrap libseccomp2 tesseract-ocr tesseract-ocr-deu tesseract-ocr-eng tesseract-ocr-osd
printf '%s\n' 'abi <abi/4.0>,' 'include <tunables/global>' \
  'profile bwrap /usr/bin/bwrap flags=(unconfined) {' '  userns,' '}' \
  | sudo tee /etc/apparmor.d/bwrap-userns >/dev/null
sudo apparmor_parser -r /etc/apparmor.d/bwrap-userns
