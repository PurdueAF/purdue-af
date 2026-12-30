# A CMS sandbox: the analysis software, the agent (OpenCode) and gVisor, in
# which both run. The code that starts them is mounted into it.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS software
COPY --from=ghcr.io/prefix-dev/pixi:0.87.0 /usr/local/bin/pixi /usr/local/bin/pixi
WORKDIR /opt/sandbox
COPY docker/cms-sandbox/pixi.toml docker/cms-sandbox/pixi.lock ./
# The GPU builds need CUDA, which a build machine does not have.
RUN export CONDA_OVERRIDE_CUDA=12.9 \
    && pixi install --locked \
    && pixi shell-hook --locked --shell bash > activate.sh \
    && rm -rf /root/.cache
ADD --checksum=sha256:b5bd0807826324586e85176de56cecbcd19ef8504fa406f063336c91921c191e \
    https://storage.googleapis.com/gvisor/releases/release/20261214/x86_64/gvisor.tar.bz2 /tmp/gvisor.tar.bz2
RUN .pixi/envs/default/bin/python -m tarfile -e /tmp/gvisor.tar.bz2 /opt/gvisor \
    && rm /opt/gvisor/containerd-shim-runsc-v1

FROM node:24-trixie-slim@sha256:fc3d17e5f2086c620cceb5410af6a7b1e44e6e3079865fbd991101784c896fe6 AS agent
WORKDIR /agent
COPY docker/cms-sandbox/package.json docker/cms-sandbox/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
WORKDIR /web
COPY docker/cms-sandbox/web/package.json docker/cms-sandbox/web/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund

FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
COPY --from=software /opt/sandbox/.pixi/envs/default /opt/sandbox/.pixi/envs/default
COPY --from=software /opt/sandbox/activate.sh /opt/sandbox/activate.sh
# The baseline build needs no AVX2.
COPY --from=agent /agent/node_modules/opencode-linux-x64-baseline/bin/opencode /opt/harness/bin/opencode
COPY --from=software /opt/gvisor /opt/gvisor
COPY --from=agent /web/node_modules /opt/web/node_modules
# The headless Chromium that this Playwright starts, with the Debian libraries it needs.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/web/browsers
RUN apt-get update \
    && bash -c '. /opt/sandbox/activate.sh && playwright install --with-deps --only-shell chromium' \
    && rm -rf /var/lib/apt/lists/* /root/.cache
COPY docker/cms-sandbox/web/check.py /tmp/check.py
RUN mkdir -p /workspace /scratch /cvmfs /opt/start
USER 1000:1000
RUN HOME=/tmp/home /opt/harness/bin/opencode --version \
    && /opt/gvisor/runsc --version \
    && bash -c '. /opt/sandbox/activate.sh && root-config --version && git --version && python -c "import ROOT, awkward, coffea, correctionlib, uproot, xgboost"' \
    && bash -c '. /opt/sandbox/activate.sh && python -c "import blackjax, catboost, cupy, flax, keras, lightgbm, lightning, numpyro, onnxruntime, optax, optuna, pyro, shap, torch_geometric, torchmetrics, transformers; import jax, torch; print(jax.__version__, torch.__version__, torch._C._cuda_getArchFlags())"' \
    && bash -c '. /opt/sandbox/activate.sh && python /tmp/check.py' \
    && rm -rf /tmp/home
