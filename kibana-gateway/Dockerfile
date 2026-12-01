FROM nginx:1.27.3-alpine

COPY kibana-gateway/nginx.conf /etc/nginx/nginx.conf.template
COPY kibana-gateway/stamp-coach-version.sh /usr/local/bin/stamp-coach-version.sh
COPY kibana-gateway/runtime.json /usr/share/nginx/html/incident-coach/runtime.json
COPY kibana-gateway/kibana-prefetch.json /usr/share/nginx/html/incident-coach/kibana-prefetch.json
COPY kibana-coach /usr/share/nginx/html/incident-coach/assets
COPY telemetry/favicon.svg telemetry/favicon.png telemetry/favicon.ico telemetry/apple-touch-icon.png /usr/share/nginx/html/incident-coach/assets/
# nginx.conf names the coach's files by a version made from their content (see the script).
RUN chmod +x /usr/local/bin/stamp-coach-version.sh && stamp-coach-version.sh && ! grep -q __COACH_VERSION__ /etc/nginx/nginx.conf
