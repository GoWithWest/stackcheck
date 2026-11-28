# stackcheck: small, non-root image that reads the Docker socket (GET requests only).
FROM python:3.12-alpine AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.12-alpine
LABEL org.opencontainers.image.title="stackcheck" \
      org.opencontainers.image.source="https://github.com/GoWithWest/stackcheck" \
      org.opencontainers.image.licenses="LicenseRef-stackcheck-Source-Available-1.0"
COPY --from=build /install /usr/local
COPY LICENSE /usr/share/doc/stackcheck/LICENSE
RUN adduser -D -H -u 10001 stackcheck
USER 10001
WORKDIR /config
# Mount your files at /config and the socket read-only, for example:
#   docker run --rm -v /var/run/docker.sock:/var/run/docker.sock:ro \
#     --group-add "$(stat -c %g /var/run/docker.sock)" -v "$PWD":/config:ro stackcheck
ENTRYPOINT ["stackcheck"]
CMD ["--desired", "/config/desired-state.yml"]
