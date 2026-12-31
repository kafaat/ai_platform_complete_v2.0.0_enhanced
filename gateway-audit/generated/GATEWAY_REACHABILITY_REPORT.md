# Gateway Reachability and Security Boundary

**Static evidence only — no live gateway verification.**

| Metric | Value |
|---|---:|
| Configurations | 4 |
| Upstreams | 53 |
| Proxied locations | 89 |
| Gateway-authenticated locations | 20 |
| Authenticated + trusted tenant injection | 11 |
| Hard configuration errors | 0 |
| Review findings | 12 |

## Per configuration

### `nginx/nginx.v9.conf`

- Upstreams: 21
- Proxied locations: 53
- Review findings: 7
- Upstream hosts absent from compose inventory: none

### `nginx/nginx.unified.conf`

- Upstreams: 14
- Proxied locations: 16
- Review findings: 2
- Upstream hosts absent from compose inventory: actuator-service, auth-service, edge-inference, erp-bridge, fastbee, frontend, local-ai-rag, market-mcp, sentinel-hub-mcp, supervisor-agent, video-processor, weather-mcp, wofost-mcp, zlmediakit

### `nginx/nginx.light.conf`

- Upstreams: 7
- Proxied locations: 8
- Review findings: 1
- Upstream hosts absent from compose inventory: sahool-actuator, sahool-supervisor

### `nginx/nginx.fixed.conf`

- Upstreams: 11
- Proxied locations: 12
- Review findings: 2
- Upstream hosts absent from compose inventory: none

## Boundary

Static Nginx and Compose evidence only. Service-level authentication and live route behavior require runtime probes.

Content SHA-256: `61822d617b7af992b0c8311227df3171c5c80db3d17ae7e42bb7a980c0280290`
