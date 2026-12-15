# syntax=docker/dockerfile:1
# Railway deploys only clean, reviewed source exports. PostgreSQL stays on a Unix socket.
FROM ubuntu:24.04 AS runtime
ENV LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONNOUSERSITE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH=/opt/erp/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RUN set -eu; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update; \
    apt-get install -y --no-install-recommends postgresql-common ca-certificates python3-venv util-linux tini; \
    printf '\ncreate_main_cluster = false\n' >> /etc/postgresql-common/createcluster.conf; \
    apt-get install -y --no-install-recommends postgresql-16 postgresql-client-16; \
    rm -rf /var/lib/apt/lists/*; \
    test ! -e /var/lib/postgresql/16/main; \
    groupadd --gid 18016 erp; \
    useradd --uid 18016 --gid 18016 --no-create-home --home-dir /data/Office --shell /usr/sbin/nologin erp; \
    python3 -m venv /opt/erp
COPY requirements-release.txt /srv/erp/requirements-release.txt
WORKDIR /srv/erp
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements-release.txt \
    && python -m pip check

FROM runtime
COPY app ./app
COPY scripts ./scripts
COPY alembic ./alembic
COPY docs/normative_evidence/2026_12_07_completion/psp_catalog/normative_policy_manifest.json \
    ./docs/normative_evidence/2026_12_07_completion/psp_catalog/
# The migration tool uses its runtime DSN. Leave the sample URL out of the image.
RUN --mount=type=bind,source=alembic.ini,target=/tmp/erp.ini \
    sed '/^sqlalchemy.url[[:space:]]*=/d' /tmp/erp.ini > alembic.ini \
    && test -f scripts/cloud_server.py && test -f scripts/team_otp.sql \
    && /bin/sh -n scripts/cloud_start.sh
ENV ERP_RELEASE_PROFILE=pilot
ENTRYPOINT ["/bin/sh", "/srv/erp/scripts/cloud_start.sh"]
