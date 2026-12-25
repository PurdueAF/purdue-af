# The broker of a CMS sandbox: XRootD, Python and the grid's certificate
# authorities. The code it runs is mounted into it.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS build
COPY --from=ghcr.io/prefix-dev/pixi:0.87.0 /usr/local/bin/pixi /usr/local/bin/pixi
WORKDIR /opt/broker
COPY docker/cms-sandbox-broker/pixi.toml docker/cms-sandbox-broker/pixi.lock ./
RUN pixi install --locked && rm -rf /root/.cache
# Grid programs look an authority up by the hash of its name, which the package lacks.
RUN .pixi/envs/default/bin/openssl rehash -compat .pixi/envs/default/etc/grid-security/certificates
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*
COPY docker/cms-sandbox-broker/small_segments.c ./
RUN gcc -O2 -Wall -Werror -shared -fPIC -o small_segments.so small_segments.c

FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
COPY --from=build /opt/broker/.pixi/envs/default /opt/broker/.pixi/envs/default
COPY --from=build /opt/broker/small_segments.so /opt/broker/small_segments.so
ENV LD_PRELOAD=/opt/broker/small_segments.so \
    X509_CERT_DIR=/opt/broker/.pixi/envs/default/etc/grid-security/certificates \
    PATH=/opt/broker/.pixi/envs/default/bin:/usr/bin:/bin \
    PYTHONPATH=/opt/broker/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 1000:1000
RUN xrdcp --version \
    && test -e "$(python -c 'import sys; print(sys.prefix)')/lib/libXrdPss-6.so" \
    && test -n "$(find "$X509_CERT_DIR" -name '*.0' -print -quit)" \
    && python -c "import pydantic, tornado; print('ok:', pydantic.VERSION, tornado.version)" \
    && python -c "import socket as s; assert s.socket().getsockopt(s.IPPROTO_TCP, s.TCP_MAXSEG) == 1398"
