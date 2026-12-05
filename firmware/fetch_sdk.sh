#!/usr/bin/env bash
# Fetch the FreeInk SDK (MIT) at the commit this firmware was written against.
set -euo pipefail
cd "$(dirname "$0")"
SDK_URL=https://github.com/Free-Ink/freeink-sdk.git
SDK_REV=fe8d01fd4ceaa18fa60f9eed5d2577f25d7103d8
if [ ! -d freeink-sdk/.git ]; then
  git clone --filter=blob:none "$SDK_URL" freeink-sdk
fi
git -C freeink-sdk fetch --quiet origin
git -C freeink-sdk checkout --quiet "$SDK_REV"
echo "freeink-sdk at $(git -C freeink-sdk rev-parse --short HEAD)"
