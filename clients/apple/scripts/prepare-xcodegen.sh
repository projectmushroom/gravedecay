#!/bin/sh
# Use the same Universal 2 generator for Intel CI, Apple Silicon CI and releases.
set -eu
dest="${RUNNER_TEMP:?}/project-generator"
mkdir -p "$dest"
cd "$dest"
curl -fsSL --retry 3 -o xcodegen.zip https://github.com/yonaskolb/XcodeGen/releases/download/2.49.1/xcodegen.zip
echo '85a9fc411a8d0c1679093b9cd56f6cc4d6b360758eb8a0819cc730e10730f63b  xcodegen.zip' | shasum -a 256 -c -
unzip -qo xcodegen.zip
test -x xcodegen/bin/xcodegen
test -d xcodegen/share/xcodegen/SettingPresets
echo "$dest/xcodegen/bin" >> "${GITHUB_PATH:?}"
