FROM debian:bookworm-slim

ARG RDIFFWEB_VERSION=7.2.2

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gettext-base \
        openssh-client \
        openssh-server \
        python3 \
        python3-venv \
        rdiff-backup \
        util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/ssh/ssh_host_*

RUN python3 -m venv /opt/rdiffweb \
    && /opt/rdiffweb/bin/pip install --no-cache-dir "rdiffweb==${RDIFFWEB_VERSION}"

ENV PATH="/opt/rdiffweb/bin:${PATH}"

RUN groupadd -r disasterman \
    && useradd -r -g disasterman -m -d /home/disasterman -s /usr/sbin/nologin disasterman \
    && mkdir -p /run/sshd /root/.ssh /home/disasterman/.ssh /etc/ssh/host_keys /etc/rdiffweb /backups /var/lock/disasterman \
    && chmod 700 /root/.ssh /home/disasterman/.ssh /etc/ssh/host_keys \
    && chown -R disasterman:disasterman /home/disasterman/.ssh /etc/rdiffweb /backups /var/lock/disasterman

COPY server/rdw.conf.dist /rdw.conf.dist
COPY server/docker-entrypoint.sh /docker-entrypoint.sh
COPY server/pull_backups.sh /usr/local/bin/pull_backups.sh
COPY server/pull_scheduler.py /usr/local/bin/pull_scheduler.py
COPY server/pairing_server.py /usr/local/bin/pairing_server.py
COPY server/restore_engine.py /usr/local/bin/restore_engine.py
RUN chmod +x /docker-entrypoint.sh /usr/local/bin/pull_backups.sh /usr/local/bin/pull_scheduler.py /usr/local/bin/pairing_server.py /usr/local/bin/restore_engine.py

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/login/ >/dev/null || exit 1

CMD ["/docker-entrypoint.sh"]
