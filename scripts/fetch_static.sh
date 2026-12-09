#!/usr/bin/env bash
# 프런트 라이브러리·폰트를 저장소에 내려받는다 (빌드 단계 없음, 자체 호스팅).
# 버전을 올릴 때만 다시 실행한다.
set -euo pipefail
cd "$(dirname "$0")/../src/app/static"

HTMX=2.0.8
ALPINE=3.15.3
SORTABLE=1.15.6
PRETENDARD=1.3.9
JBMONO=2.304

curl -fsSL "https://cdn.jsdelivr.net/npm/htmx.org@${HTMX}/dist/htmx.min.js" -o js/htmx.min.js
curl -fsSL "https://cdn.jsdelivr.net/npm/alpinejs@${ALPINE}/dist/cdn.min.js" -o js/alpine.min.js
curl -fsSL "https://cdn.jsdelivr.net/npm/sortablejs@${SORTABLE}/Sortable.min.js" -o js/sortable.min.js

tmp=$(mktemp -d)
curl -fsSL "https://github.com/orioncactus/pretendard/releases/download/v${PRETENDARD}/Pretendard-${PRETENDARD}.zip" -o "$tmp/p.zip"
rm -rf fonts/pretendard && mkdir -p fonts/pretendard
unzip -q "$tmp/p.zip" "web/variable/*" "LICENSE.txt" -d "$tmp" || unzip -q "$tmp/p.zip" "web/variable/*" -d "$tmp"
cp -r "$tmp"/web/variable/* fonts/pretendard/
[ -f "$tmp/LICENSE.txt" ] && cp "$tmp/LICENSE.txt" fonts/pretendard/OFL.txt
rm -rf "$tmp"

# 코드·숫자·전표 서체 (UI 폰트 및 색상표): 쓰는 굵기만
tmp=$(mktemp -d)
curl -fsSL "https://github.com/JetBrains/JetBrainsMono/releases/download/v${JBMONO}/JetBrainsMono-${JBMONO}.zip" -o "$tmp/j.zip"
rm -rf fonts/jetbrains-mono && mkdir -p fonts/jetbrains-mono
for w in Regular Medium SemiBold Bold; do
  unzip -q -j "$tmp/j.zip" "fonts/webfonts/JetBrainsMono-${w}.woff2" -d fonts/jetbrains-mono
done
unzip -q -j "$tmp/j.zip" "OFL.txt" -d fonts/jetbrains-mono
rm -rf "$tmp"
echo "done"
