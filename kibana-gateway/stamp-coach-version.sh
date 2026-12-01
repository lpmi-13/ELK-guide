#!/bin/sh
# Version the coach's files by their content. Kibana pages load them from
# /incident-coach/assets/v-<version>/ (nginx.conf), which browsers keep for a year without asking the
# gateway again, so any change to a coach file must give a new version. The image runs this at build.
# After copying a changed file into a running gateway (docker cp), run it again with --reload:
#   docker exec <gateway container> stamp-coach-version.sh --reload
set -eu
assets=/usr/share/nginx/html/incident-coach/assets
version=$(cd "$assets" && find . -type f | sort | xargs sha256sum | sha256sum | cut -c1-12)
sed "s/__COACH_VERSION__/$version/g" /etc/nginx/nginx.conf.template > /etc/nginx/nginx.conf
# The launcher reads the folder from runtime.json to fetch the coach's files ahead of the first Kibana page.
runtime=/usr/share/nginx/html/incident-coach/runtime.json
sed -i -E 's#,"assets":"[^"]*"##; s#\}$#,"assets":"/incident-coach/assets/v-'"$version"'/"}#' "$runtime"
if [ "${1:-}" = "--reload" ]; then nginx -s reload; fi
echo "coach files version $version"
