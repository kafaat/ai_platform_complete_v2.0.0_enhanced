# Optional. Include on the dedicated TLS management server ONLY.
# Define xiaozhi_backend for the separate, single-process gateway on 8011.
# Do not include on the ordinary voice or browser-facing server.
location = /api/v1/realtime/xiaozhi/leases {
    if ($scheme != https) { return 403; }
    if ($http_origin != "") { return 403; }
    if ($request_method != POST) { return 405; }
    if ($args != "") { return 400; }
    access_log off;
    client_max_body_size 4k;
    proxy_pass http://xiaozhi_backend;
    proxy_pass_request_headers off;
    proxy_set_header Content-Type application/json;
    proxy_set_header Authorization $http_authorization;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_cache off;
    proxy_buffering off;
    proxy_next_upstream off;
    proxy_read_timeout 15s;
}

location ~ "^/api/v1/realtime/xiaozhi/leases/[0-9a-f]{32}$" {
    if ($scheme != https) { return 403; }
    if ($http_origin != "") { return 403; }
    if ($request_method != DELETE) { return 405; }
    if ($args != "") { return 400; }
    access_log off;
    client_max_body_size 4k;
    proxy_pass http://xiaozhi_backend;
    proxy_pass_request_headers off;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header Authorization $http_authorization;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_cache off;
    proxy_buffering off;
    proxy_next_upstream off;
    proxy_read_timeout 15s;
}
