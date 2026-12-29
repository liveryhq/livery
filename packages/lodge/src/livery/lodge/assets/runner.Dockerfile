# Multi-arch lodge container runner image serving both Gitea Actions
# (gitea-runner) and GitLab CI (gitlab-runner). Native host architecture by
# default; emulation is opt-in per runner via `--runners=container:linux-x64`
# or `--runners=container:linux-arm64`.
FROM node:24-trixie@sha256:be40f6a87b9b22215ddb20da0a2320a5c6d583fe3ee3b0024d9fa4f05b40c8fd
ARG TARGETARCH
ARG GITEA_RUNNER_VERSION=4.0.0
ARG GITLAB_RUNNER_VERSION=19.1.1
ARG DOCKER_VERSION=29.8.1
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/* \
    && case "${TARGETARCH}" in \
         amd64) static=x86_64 ;; \
         arm64) static=aarch64 ;; \
         *) echo "no runner build for ${TARGETARCH}" >&2; exit 1 ;; \
       esac \
    && curl -fsSL "https://gitea.com/gitea/runner/releases/download/v${GITEA_RUNNER_VERSION}/gitea-runner-${GITEA_RUNNER_VERSION}-linux-${TARGETARCH}" \
         -o /usr/local/bin/gitea-runner \
    && curl -fsSL "https://gitlab-runner-downloads.s3.amazonaws.com/v${GITLAB_RUNNER_VERSION}/binaries/gitlab-runner-linux-${TARGETARCH}" \
         -o /usr/local/bin/gitlab-runner \
    && curl -fsSL "https://download.docker.com/linux/static/stable/${static}/docker-${DOCKER_VERSION}.tgz" \
         | tar -xz -C /usr/local/bin --strip-components=1 docker/docker \
    && chmod +x /usr/local/bin/gitea-runner /usr/local/bin/gitlab-runner /usr/local/bin/docker \
    && mkdir -p /builds /data
COPY act_run.sh /usr/local/bin/run.sh
RUN chmod +x /usr/local/bin/run.sh
ENTRYPOINT ["/usr/bin/tini", "--", "run.sh"]
