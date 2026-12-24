# Gateway Reachability and Security Boundary

**Static evidence only — no live gateway verification.**

| Metric | Value |
|---|---:|
| Configurations | 4 |
| Upstreams | 52 |
| Proxied locations | 86 |
| Gateway-authenticated locations | 20 |
| Authenticated + trusted tenant injection | 11 |
| Hard configuration errors | 0 |
| Review findings | 12 |

## Per configuration

### `nginx/nginx.v9.conf`

- Upstreams: 20
- Proxied locations: 50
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

Content SHA-256: `8d11469b268ed03bc729fab36e40067c95a5601e837201c9a8e50a5df11280a7`
