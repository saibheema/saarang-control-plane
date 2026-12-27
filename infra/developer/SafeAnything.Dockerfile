# syntax=docker/dockerfile:1
# The upstream release ships native Linux binaries for these two architectures.
FROM python:3.12-slim AS scanner-arm64
ADD --checksum=sha256:8833d77ec1aed1bc8d5b5fa7d3823b2616fb4515f93a8adf5b7b2302b4dcd2cc https://github.com/erkamyaman/safe-anything/releases/download/v1.2.1/safe-anything-v1.2.1-aarch64-unknown-linux-gnu.tar.gz /scanner.tgz

FROM python:3.12-slim AS scanner-amd64
ADD --checksum=sha256:06ab9950c8e3d6441f31d01a0f4fa19c7652b4f46f90c12108bf47acfdacbe50 https://github.com/erkamyaman/safe-anything/releases/download/v1.2.1/safe-anything-v1.2.1-x86_64-unknown-linux-gnu.tar.gz /scanner.tgz

FROM scanner-${TARGETARCH} AS release
RUN tar -xzf /scanner.tgz --strip-components=1 -C /tmp

FROM python:3.12-slim
COPY --from=release /tmp/safe-anything /usr/local/bin/safe-anything
COPY --from=release /tmp/LICENSE /usr/share/doc/safe-anything/LICENSE
USER 65534:65534
ENTRYPOINT ["safe-anything"]
