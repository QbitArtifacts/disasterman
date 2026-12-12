FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        rdiff-backup \
        openssh-client \
        cron \
        gettext-base \
        util-linux \
    && rm -rf /var/lib/apt/lists/*

COPY agent/backups.cron /backups.cron
COPY agent/docker-entrypoint.sh /docker-entrypoint.sh
COPY agent/copy_all_volumes_except_untagged.sh /copy_all_volumes_except_untagged.sh

RUN chmod +x /docker-entrypoint.sh /copy_all_volumes_except_untagged.sh \
    && mkdir -p /root/.ssh /var/lock \
    && chmod 700 /root/.ssh

CMD ["/docker-entrypoint.sh"]
