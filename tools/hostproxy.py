"""Build one dedicated Nginx virtual host. Never read or print the proxy secret."""

import argparse
import json
from pathlib import Path

from pilot.hosted import LISTEN, domain


def render(host, tls):
    host = domain(host)
    landing = "return 301 https://" + host + "$request_uri;" if tls else "return 404;"
    http = f"""# ShipPilot managed vhost
server {{
    listen 80;
    server_name {host};
    if ($host != {host}) {{ return 421; }}
    access_log off;
    location ^~ /.well-known/acme-challenge/ {{ root /var/lib/shippilot-acme; try_files $uri =404; }}
    location / {{ {landing} }}
}}
"""
    if not tls:
        return http
    return (
        http
        + f"""
limit_req_zone $binary_remote_addr zone=ship_login:1m rate=8r/m;
limit_req_zone $binary_remote_addr zone=ship_http:4m rate=30r/s;
server {{
    listen 443 ssl;
    server_name {host};
    if ($host != {host}) {{ return 421; }}
    ssl_certificate /etc/letsencrypt/live/{host}/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/{host}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_session_tickets off;
    access_log off;
    error_log /var/log/nginx/shippilot-error.log crit;
    client_max_body_size 12m;
    client_body_timeout 30s;
    limit_req_status 429;
    proxy_http_version 1.1;
    proxy_set_header Host {host};
    proxy_set_header Connection "";
    proxy_set_header X-Ship-IP $remote_addr;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For "";
    proxy_set_header Forwarded "";
    include /etc/shippilot/upstream.inc;
    proxy_connect_timeout 4s;
    proxy_read_timeout 150s;
    proxy_send_timeout 90s;
    proxy_redirect off;
    proxy_cache off;
    location = /readyz {{
        allow 127.0.0.1;
        deny all;
        proxy_pass http://127.0.0.1:{LISTEN};
    }}
    location = /identity/login {{
        limit_req zone=ship_login burst=12 nodelay;
        proxy_pass http://127.0.0.1:{LISTEN};
    }}
    location / {{
        limit_req zone=ship_http burst=90 nodelay;
        proxy_pass http://127.0.0.1:{LISTEN};
    }}
}}
"""
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["challenge", "https"])
    args = p.parse_args()
    print(render(json.loads(Path("/etc/shippilot/site.json").read_bytes())["domain"], args.mode == "https"))
