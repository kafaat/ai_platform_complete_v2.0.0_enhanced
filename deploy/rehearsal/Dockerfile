# Phase 1 rehearsal on a private copy of the staging database. Not part of the product, not for main.
FROM postgis/postgis:15-3.4@sha256:3f4a5d48e0be9580ed70ed618cd039ce57bbb2dd113053d3836e28513f1f87cd
COPY deploy/rehearsal/ /kit/
COPY migrations/ /repo/migrations/
ENTRYPOINT ["bash", "/kit/rehearse.sh"]
