FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl \
        rdiff-backup \
        openssh-client \
        openssh-server \
        cron \
        gettext-base \
        util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/ssh/ssh_host_*

RUN groupadd -r disasterman \
    && useradd -r -g disasterman -m -d /home/disasterman -s /bin/bash disasterman \
    && mkdir -p /run/sshd /root/.ssh /home/disasterman/.ssh /etc/ssh/agent_host_keys /etc/disasterman /var/lock /var/lib/disasterman \
    && chmod 700 /root/.ssh /home/disasterman/.ssh /etc/ssh/agent_host_keys \
    && chown -R disasterman:disasterman /home/disasterman/.ssh

COPY agent/backups.cron /backups.cron
COPY agent/docker-entrypoint.sh /docker-entrypoint.sh
COPY agent/copy_all_volumes_except_untagged.sh /copy_all_volumes_except_untagged.sh
COPY agent/disasterman-ssh-command.sh /usr/local/bin/disasterman-ssh-command.sh
COPY agent/sync_server_key.sh /usr/local/bin/sync_server_key.sh

RUN chmod +x /docker-entrypoint.sh /copy_all_volumes_except_untagged.sh /usr/local/bin/disasterman-ssh-command.sh /usr/local/bin/sync_server_key.sh

EXPOSE 2222

CMD ["/docker-entrypoint.sh"]
