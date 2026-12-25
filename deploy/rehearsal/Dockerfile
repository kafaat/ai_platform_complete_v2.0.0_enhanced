# Phase 1 rehearsal on a private copy of the staging database. Not part of the product, not for main.
FROM postgis/postgis:15-3.4
COPY deploy/rehearsal/ /kit/
ENV KIT_DIR=/kit WORK_DIR=/work
ENTRYPOINT ["bash", "/kit/rehearse.sh"]
