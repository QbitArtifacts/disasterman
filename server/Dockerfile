FROM debian:bullseye-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        gettext-base \
        wget \
        curl \
        sqlite3 \
        rdiff-backup \
        openssh-server \
        python3-pip \
        python3-ldap \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/ssh/ssh_host_*

RUN pip3 install --no-cache-dir rdiffweb==1.1.0

RUN mkdir -p /run/sshd /root/.ssh /etc/ssh/host_keys \
    && chmod 700 /root/.ssh /etc/ssh/host_keys

COPY server/rdw.conf.dist /rdw.conf.dist
COPY server/docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

CMD ["/docker-entrypoint.sh"]
