# CMS sandbox images

A sandbox is a closed pod in which an AI agent runs one CMS analysis task, and
a broker is the only address it can reach. `docker/cms-sandbox` and
[`docker/cms-sandbox-broker`](../cms-sandbox-broker) hold the software of
others that the two pods run; the code that starts and guards them is mounted
from the service's own repository. No secret and nothing written here is in
either image.

| File | What it is |
| --- | --- |
| `pixi.toml`, `pixi.lock` | the environment, with the machine-learning libraries in their CUDA 12 builds; a release enters a week after it appears |
| `package.json`, `package-lock.json` | OpenCode, the agent |
| `web/` | d3, three.js and esbuild for pages that an agent makes, and a check that such a page runs |
| `Dockerfile` | adds gVisor, pinned by checksum, and the headless Chromium of Playwright |

After a change to a `pixi.toml`, run `pixi lock` beside it and commit the lock.
A task names the images by digest.
